"""Single-owner web adapter. The worker outlives individual HTTP connections."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager, contextmanager, suppress
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from . import cancellation, uploads, maintenance, backups, migrations
from .agent import Agent
from . import media, media_options, media_presets, references
from .dispatcher import ReminderDispatcher
from .web_controls import controls, manage, model_config, model_options
from .web_commands import command
from .web_mcp import inventory
from .web_markdown import markdown_nodes
from .events import ToolResult
from .llm import LLMClient
from .mcp_manager import MCPManager
from .screenshot_tool import content_to_text
from .storage import ChatStore

STATIC = Path(__file__).with_name("static")


def transcript(chat, thinking):
    items = []
    calls = {}
    for msg in chat.messages:
        role = msg.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        for call in msg.get("tool_calls") or []:
            fn = call["function"]
            calls[call["id"]] = f"{fn['name']} {fn.get('arguments') or ''}"
        if thinking and msg.get("thinking"):
            items.append(dict(role="thinking", text=msg["thinking"]))
        text = content_to_text(msg.get("content"))
        if role == "tool":
            items.append(dict(role=role, text=text, label=calls.get(msg.get("tool_call_id"), "Tool"),
                              ok=msg.get("tool_ok", True)))
        elif text:
            item = dict(role=role, text=text, model=msg.get("model", ""))
            if role == 'assistant' and media.valid_name(msg.get('media')):
                item['media'] = msg['media']
            if role == 'user' and msg.get('media_labels'):
                item['mediaLabels'] = msg['media_labels']
            items.append(item)
        if msg.get('round_limit'):
            items.append(dict(role='notice', text=f"Tool round limit reached ({msg['round_limit']})."))
    return items


class LiveTurn:
    def __init__(self, chat, prompt, thinking, model):
        self.model = model
        self.chat_id = chat.id
        self.items = transcript(chat, thinking) + [dict(role="user", text=prompt)]
        self.offset = len(self.items) - 1
        self.prefix = secrets.token_hex(8) + ":"
        self.show_thinking = thinking
        self.condition = threading.Condition()
        self.pending = None
        self.answer = None
        self.cancel = threading.Event()
        self.status = "Working"
        self.version = 0

    def stop(self):
        with self.condition:
            self.cancel.set()
            self.condition.notify_all()

    def confirm(self, label, *, kind=None, db=None):
        with self.condition:
            if self.cancel.is_set():
                raise cancellation.Stopped
            if db and db.web_tool_policy(kind, self.chat_id)['automatic']:
                return "yes"
            self.pending = dict(id=secrets.token_hex(16), label=label, kind=kind, canTrustChat=db is not None)
            self.answer = None
            self.version += 1
            self.condition.wait_for(lambda: self.answer or self.cancel.is_set(), timeout=120)
            self.pending = None
            self.version += 1
            cancellation.check()
            return self.answer or "no"

    def decide(self, key, allow, *, remember_db=None):
        with self.condition:
            if self.cancel.is_set() or not self.pending or self.pending["id"] != key or self.answer:
                raise HTTPException(409, "Approval expired or already answered")
            if remember_db is not None:
                if not allow or not self.pending['canTrustChat']:
                    raise HTTPException(400, 'Only interactive shell or MCP calls can be approved for a chat')
                remember_db.set_web_tool_policy(self.pending['kind'], self.chat_id, 'auto')
            self.answer = "yes" if allow else "no"
            self.condition.notify_all()

    def _add(self, role, text, **extra):
        with self.condition:
            self.items.append(dict(role=role, text=text, **extra))
            self.version += 1

    def content(self, delta):
        with self.condition:
            if self.items[-1]["role"] != "assistant":
                self._add("assistant", "", model=self.model)
            self.items[-1]["text"] += delta
            self.version += 1

    def thinking(self, text):
        if self.show_thinking:
            with self.condition:
                if self.items[-1]["role"] != "thinking":
                    self._add("thinking", "")
                self.items[-1]["text"] = text
                self.version += 1

    def notice(self, text):
        self._add("notice", text)

    def tool_start(self, label):
        with self.condition:
            self.status = label
            self.version += 1

    def tool_done(self, result: ToolResult, ok=True):
        self._add("tool", result.output + result.stderr, label=result.detail or result.name, ok=ok)
        self.tool_start("Working")

    def checkpoint(self):
        pass

    def set_stats(self, stats):
        pass


class Workspace:
    def __init__(self, cfg, client, mcp=None, *, allow_stdio=False, force_confirm=False):
        self.force_confirm = force_confirm
        self.allow_stdio = allow_stdio
        self.cfg = deepcopy(cfg)
        self.cfg.shell.confirm = True
        self.dispatcher = ReminderDispatcher(cfg.reminders_dir, cfg.reminders.poll_interval, self.dispatch)
        if not self.cfg.llm.system_prompt.strip():
            self.cfg.llm.system_prompt = (
                "You are Axiomant, a coding and general assistant accessed via a browser. "
                "Tools run on the server, not the browser device. Use available tools for "
                "server tasks, not guesses. Commands must be non-interactive. Be concise."
            )
        self.client = client
        self.store = ChatStore(cfg.chat_dir)
        self.mcp = mcp
        self.lock = threading.Lock()
        self.preview_lock = threading.Lock()
        self.turns: dict[str, LiveTurn] = {}
        self.closing = False
        self.draining_until = 0.0
        self.errors = {}

    def policy(self, kind, key=''):
        enabled = self.cfg.shell.enabled if kind == 'shell' else not self.cfg.mcp_disabled
        if not enabled or self.force_confirm:
            return dict(locked=True, automatic=False, enabled=enabled)
        return dict(locked=False, enabled=True, **self.store.db.web_tool_policy(kind, key))

    def confirm_interactive(self, turn, kind, label):
        if self.force_confirm or (kind == 'mcp' and self.cfg.mcp_disabled):
            return turn.confirm(label)
        return turn.confirm(label, kind=kind, db=self.store.db)

    def chat(self, key):
        chat = self.store.db.get_chat(key)
        if chat is None:
            raise HTTPException(404, "Chat not found")
        return chat

    def dispatch(self):
        with self.lock:
            if not self.closing and time.monotonic() >= self.draining_until and self.cfg.reminders.enabled and not self.dispatcher.closed.is_set():
                self.dispatcher.dispatch_one(self.store, self.cfg.llm.model, self.launch, busy=set(self.turns))

    def turn_config(self, chat, model=None):
        # An empty draft has no previously used model. Never change the global
        # client or its endpoint while selecting a model for a single chat.
        if model is None:
            model = (chat.model if chat.messages else '') or self.cfg.llm.model
        if model == self.cfg.llm.model:
            return self.cfg
        return model_config(self.cfg, model)

    @contextmanager
    def client_for(self, cfg):
        if cfg is self.cfg or media.generator(cfg):
            yield self.client
            return
        client = LLMClient(cfg.llm)
        try:
            yield client
        finally:
            client.close()

    def preview(self, body):
        with self.lock:
            spec = next((m for m in self.cfg.catalog if m.id == body.get('model') and m.enabled), None)
            if not spec or spec.output != 'speech':
                raise ValueError('Choose a speech model')
            spec = media_options.with_options(spec, body.get('options', {}))
        if not self.preview_lock.acquire(blocking=False):
            raise HTTPException(409, 'A preview is already being generated')
        try:
            return media.preview_speech(spec, body.get('text'))
        finally:
            self.preview_lock.release()

    def launch(self, chat, prompt, reminder=None, *, model=None, options=None, attachments=None, media_input=None):
        if self.closing or time.monotonic() < self.draining_until:
            raise HTTPException(503, "Workspace shutting down")
        if chat.id in self.turns:
            raise HTTPException(409, "This chat is already running")
        cfg = self.turn_config(chat, model)
        spec = media.generator(cfg)
        if options is not None:
            custom = media_options.with_options(spec, options)
            if custom is not spec:
                cfg = replace(cfg, selected=custom, catalog=[custom if m is spec else m for m in cfg.catalog])
        images = []
        if attachments is not None:
            if spec:
                raise ValueError('Attachments require a chat model')
            files, images = uploads.resolve(cfg.uploads_dir, attachments, cfg.llm.supports_vision)
            if files:
                prompt += '\n\nTemporary server files (24h):\n' + '\n'.join(map(str, files))
            if images:
                prompt += '\n\n' + '\n'.join('[Image: ' + path.name[36:] + ']' for path in images)
        inputs = references.prepare(cfg, spec, media_input) if media_input is not None else None
        if not chat.revision:
            chat.model = cfg.llm.model
            self.store.save(chat)
        self.errors.pop(chat.id, None)
        turn = LiveTurn(chat, prompt, cfg.ui.show_thinking, cfg.llm.model)
        turn.images = images
        turn.media_input = inputs
        if inputs:
            turn.items[-1]['mediaLabels'] = inputs.labels
        if spec:
            turn.status = "Generating " + spec.output
        turn.worker = threading.Thread(target=self.run, args=(chat, prompt, turn, reminder, cfg))
        self.turns[chat.id] = turn
        try:
            turn.worker.start()
        except Exception:
            del self.turns[chat.id]
            raise
        return dict(id=chat.id)

    def start(self, key, prompt, project='', model=None, options=None, attachments=None, media_input=None):
        with self.lock:
            if key:
                chat = self.chat(key)
            else:
                if not isinstance(project, str):
                    raise HTTPException(400)
                if project:
                    self.store.db.project_directory(project)
                chat = self.store.draft(self.cfg.llm.model)
                chat.title, chat.project = prompt[:48], project
            return self.launch(chat, prompt, model=model, options=options, attachments=attachments,
                               media_input=media_input)

    def run(self, chat, prompt, turn, reminder, cfg):
        error = None
        token = cancellation.current.set(turn.cancel)
        try:
            cancellation.check()
            with self.client_for(cfg) as client:
                agent = Agent(cfg, self.store, client, mcp=self.mcp, confirm_fn=turn.confirm,
                              detailed_review=True, reminder_store=self.dispatcher.store)
                if reminder:
                    agent.reminder_lease = (reminder, self.dispatcher.store)
                else:
                    agent.confirm_interactive = lambda kind, label: self.confirm_interactive(turn, kind, label)
                agent.input_images = turn.images
                agent.media_input = turn.media_input
                agent.chat = chat
                agent.run(prompt, turn)
        except cancellation.Stopped:
            error = "Stopped by user"
        except media.MediaError as exc:
            error = str(exc)
        except Exception as exc:
            logging.exception("Web turn failed")
            error = f"{type(exc).__name__}: turn failed. Check the server log."
        finally:
            cancellation.current.reset(token)
            if reminder:
                try:
                    self.dispatcher.store.complete(reminder, error=error or '', session_id=chat.id)
                except Exception:
                    logging.exception("Failed to finalize reminder %s", reminder.id)
            with self.lock:
                if error:
                    self.errors[chat.id] = error
                try:
                    if reminder or not turn.cancel.is_set():
                        self.notify(turn, reminder, error)
                except Exception:
                    logging.exception("Failed to record web notification for %s", chat.id)
                del self.turns[chat.id]
                self.dispatcher.wake.set()

    def notify(self, turn, reminder, error):
        # Track completed turns, not revisions (also changed by tools and renames).
        with self.store.db.transaction() as db:
            db.execute("INSERT OR REPLACE INTO web_unread(chat_id,turn) VALUES (?,?)",
                       (turn.chat_id, turn.prefix))
            if reminder:
                db.execute("INSERT INTO web_alerts(turn,chat_id,preview,failed) VALUES (?,?,?,?)",
                           (turn.prefix, turn.chat_id, reminder.prompt[:240], bool(error)))

    def wait(self, key, timeout=None):
        with self.lock:
            turn = self.turns.get(key)
        if turn:
            turn.worker.join(timeout)
            if turn.worker.is_alive():
                raise TimeoutError(f"Chat {key} still running")

    def close(self):
        self.dispatcher.stop()
        with self.lock:
            self.closing = True
            turns = list(self.turns.values())
            for turn in turns:
                turn.stop()
        for turn in turns:
            turn.worker.join()
        if self.mcp:
            self.mcp.stop()

    def controls(self, key=''):
        with self.lock:
            return dict(controls(self), shell=self.policy('shell', key), mcpPolicy=self.policy('mcp', key))

    def state(self, key, known, *, include_models=False):
        with self.lock:
            rows = self.store.db.read("""SELECT id,title,revision,project,model,turn AS unread
                FROM chats LEFT JOIN web_unread ON chat_id=id ORDER BY updated_at DESC,id""")
            alerts = self.store.db.read("SELECT * FROM web_alerts ORDER BY rowid")
            turn = self.turns.get(key)
            chats = [dict(r) for r in rows]
            for chat in chats:
                running = self.turns.get(chat['id'])
                if running:
                    with running.condition:
                        chat['running'] = 'Approval needed' if running.pending else 'Running'
            ui = self.cfg.ui
            saved = next((r['model'] for r in rows if r['id'] == key), '')
            data = dict(shell=self.policy('shell', key or ''), mcpPolicy=self.policy('mcp', key or ''),
                        vision=bool(self.cfg.llm.supports_vision), model=self.cfg.llm.model, chatModel=saved or self.cfg.llm.model,
                        projects=self.store.db.projects(), alerts=[dict(a) for a in alerts],
                        foldTools=ui.fold_tools, foldThinking=ui.fold_thinking, chats=chats,
                        active=key if turn else next(iter(self.turns), None), error=self.errors.get(key))
            if include_models:
                data['models'] = model_options(self.cfg)
            if turn:
                with turn.condition:
                    version = turn.prefix + str(turn.version)
                    stopping = turn.cancel.is_set()
                    data.update(version=version, turn=turn.prefix, stopping=stopping,
                                status='Stopping' if stopping else turn.status,
                                approval=None if stopping else turn.pending, chatModel=turn.model)
                    if known != version:
                        # A reconnect needs history; subsequent polls only need the live tail.
                        offset = turn.offset if (known or "").startswith(turn.prefix) else 0
                        data["offset"] = offset
                        data["items"] = [item.copy() for item in turn.items[offset:]]
            elif key:
                version = next((str(r["revision"]) for r in rows if r["id"] == key), None)
                if version:
                    version += f":{ui.markdown}:{ui.show_thinking}:{ui.fold_thinking}:{ui.fold_tools}"
                data.update(version=version)
                if version is None or known != version:
                    chat = self.chat(key)
                    data["items"] = transcript(chat, self.cfg.ui.show_thinking)
                    last = chat.messages[-1] if chat.messages else {}
                    if last.get('round_limit') and not last.get('limit_dismissed'):
                        data['roundLimit'] = dict(limit=last['round_limit'], revision=chat.revision)
                data['nextRounds'] = self.cfg.llm.max_tool_rounds
        if ui.markdown:
            for item in data.get('items', []):
                if item['role'] == 'assistant':
                    item['nodes'] = markdown_nodes(item['text'])
        return data

    def action(self, body):
        if not isinstance(body, dict) or not isinstance(body.get("id", ""), str):
            raise HTTPException(400)
        if body.get('op') == 'maintenance':
            if body.get('action') == 'backup':
                with self.lock:
                    if self.turns:
                        raise HTTPException(409, 'Wait for running chats before taking a snapshot')
                    backups.create(self.cfg, backups.default_root())
            report = maintenance.diagnostics(self.cfg)
            report['backups'] = sorted((p.parent.name for p in backups.default_root().glob('*/manifest.json')), reverse=True)[:10]
            report['sizes'] = {key: path.stat().st_size if path.exists() else 0
                               for key, path in migrations.paths(self.cfg).items()}
            report['mcp'] = inventory(self)
            return report
        if body.get('op') == 'references':
            return references.manage(self.cfg, body)
        if 'op' in body:
            with self.lock:
                if body['op'] in ('continue_rounds', 'finish_rounds'):
                    key = body.get('id', '')
                    if not key or key in self.turns:
                        raise HTTPException(409, 'This decision is no longer available')
                    self.chat(key)  # Validate the id before constructing a lock path.
                    with self.store.turn_lock(key):
                        chat = self.chat(key)
                        last = chat.messages[-1] if chat.messages else {}
                        if (chat.revision != body.get('revision') or not last.get('round_limit')
                                or last.get('limit_dismissed')):
                            raise HTTPException(409, 'This decision is no longer available')
                        if body['op'] == 'continue_rounds':
                            return self.launch(chat, 'Continue the previous task from the last result. '
                                               'Do not repeat completed actions. Respond in the original language.')
                        last['limit_dismissed'] = True
                        self.store.save(chat)
                        return {}
                if body['op'] == 'stop':
                    turn = self.turns.get(body.get('id'))
                    if not turn or turn.prefix != body.get('turn'):
                        raise HTTPException(409, 'This turn has ended')
                    turn.stop()
                    return {}
                if body["op"] in ("read", "dismiss"):
                    # A delayed acknowledgement must never clear a newer turn.
                    query = ("DELETE FROM web_unread WHERE chat_id=? AND turn=?" if body["op"] == "read"
                             else "DELETE FROM web_alerts WHERE chat_id=? AND turn=?")
                    if not isinstance(body.get("turn"), str):
                        raise HTTPException(400, "Missing turn")
                    with self.store.db.transaction() as db:
                        db.execute(query, (body.get("id"), body["turn"]))
                    return {}
                if body["op"] in ("shell_policy", "mcp_policy"):
                    kind = body["op"].split('_')[0]
                    if self.policy(kind)['locked']:
                        raise HTTPException(403, 'Tool policy locked by server')
                    key = body.get('id')
                    if body.get('scope') == 'global' and key is None:
                        key = ''
                    elif body.get('scope') != 'chat' or not key:
                        raise HTTPException(400, 'Specify a chat or the global policy')
                    self.store.db.set_web_tool_policy(kind, key, body.get('mode'))
                    return self.policy(kind, key)
                if body["op"] == "presets":
                    return media_presets.manage(self.store.db, self.cfg.catalog, body)
                if body["op"] == "command":
                    return command(self, body)
                if body["op"] == "mcp_status":
                    return inventory(self)
                return manage(self, body)
        if isinstance(body.get("prompt"), str) and body["prompt"].strip():
            return self.start(body.get("id"), body["prompt"].strip(), body.get("project", ""),
                              model=body.get("model"), options=body.get("options"), attachments=body.get("attachments"),
                              media_input=body.get("mediaInput"))
        if isinstance(body.get("allow"), bool):
            with self.lock:
                remember = body.get('scope', 'once')
                if remember not in ('once', 'chat'):
                    raise HTTPException(400)
                for turn in self.turns.values():
                    with turn.condition:
                        if turn.pending and turn.pending['id'] == body.get('id'):
                            turn.decide(body['id'], body['allow'],
                                        remember_db=self.store.db if remember == 'chat' else None)
                            return {}
                raise HTTPException(409, "Approval expired or already answered")
        raise HTTPException(400)


def create_app(workspace, token):
    if len(token) < 32 or not token.isascii() or not token.isprintable() or ' ' in token:
        raise ValueError("Set AXIOMANT_WEB_TOKEN to a random token of at least 32 ASCII characters")

    def authenticate(request):
        if not secrets.compare_digest(request.headers.get("authorization", "").encode(),
                                      f"Bearer {token}".encode()):
            raise HTTPException(401, "Invalid access token")

    async def health(request):
        if request.url.path == '/health/live':
            return JSONResponse({'status': 'live'})
        try:
            report = await run_in_threadpool(maintenance.diagnostics, workspace.cfg, False)
            ready = (not workspace.closing and workspace.draining_until <= time.monotonic()
                     and report['healthy'] and report['databases']['workspace']['exists'])
            degraded = any(s['enabled'] and s['status'] != 'connected' for s in inventory(workspace)['servers'])
        except Exception:
            ready = degraded = False
        status = ('degraded' if degraded else 'ready') if ready else 'unavailable'
        return JSONResponse({'status': status}, status_code=200 if ready else 503,
                            headers={'Cache-Control':'no-store'})

    async def drain(request):
        authenticate(request)
        with workspace.lock:
            if workspace.turns:
                raise HTTPException(409, 'Active turns')
            # Expire the barrier if the operator aborts before stopping the service.
            workspace.draining_until = time.monotonic() + 60
        return Response(status_code=204)

    async def photo(request):
        authenticate(request)
        thumb = await run_in_threadpool(references.thumbnail, workspace.cfg, request.path_params['key'])
        if not thumb:
            raise HTTPException(404)
        return Response(thumb, media_type='image/jpeg', headers={
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})

    async def generated(request):
        authenticate(request)
        name = request.path_params['name']
        try:
            path = await run_in_threadpool(media.file_path, workspace.cfg.files_dir, name)
        except (ValueError, OSError):
            raise HTTPException(404) from None
        return FileResponse(path, media_type=media.MIME[path.suffix[1:]], headers={
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
            'Content-Security-Policy': "default-src 'none'"})

    async def upload(request):
        authenticate(request)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > uploads.MAX_BYTES:
                raise HTTPException(413, 'File exceeds 20 MiB')
            data.extend(chunk)
        if not data:
            raise HTTPException(400, 'Empty file')
        try:
            name = await run_in_threadpool(uploads.save, workspace.cfg.uploads_dir,
                                           request.query_params.get('name', 'file'), data)
        except (OSError, ValueError):
            raise HTTPException(500, 'Cannot store attachment') from None
        return JSONResponse({'name': name}, headers={'Cache-Control': 'no-store'})

    async def cleanup_uploads():
        while True:
            try:
                await run_in_threadpool(uploads.cleanup, workspace.cfg.uploads_dir)
            except OSError:
                logging.exception('Upload cleanup failed')
            await asyncio.sleep(3600)

    async def api(request):
        authenticate(request)
        if request.method == "GET":
            q = request.query_params
            if 'controls' in q:
                result = await run_in_threadpool(workspace.controls, q.get("id", ""))
            else:
                result = await run_in_threadpool(workspace.state, q.get("id"), q.get("version"),
                                                 include_models='models' in q)
        else:
            buf = bytearray()
            async for chunk in request.stream():
                if len(buf) + len(chunk) > 128 * 1024:
                    raise HTTPException(413)
                buf.extend(chunk)
            try:
                body = json.loads(buf)
            except (ValueError, RecursionError):
                raise HTTPException(400)
            try:
                if isinstance(body, dict) and body.get('op') == 'voice_preview':
                    audio = await run_in_threadpool(workspace.preview, body)
                    return Response(audio, media_type='audio/mpeg', headers={'Cache-Control': 'no-store'})
                result = await run_in_threadpool(workspace.action, body)
            except media.MediaError as exc:
                raise HTTPException(502, str(exc)) from exc
            except (ValueError, OverflowError) as exc:
                raise HTTPException(400, str(exc)) from exc
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def asset(request):
        name = request.url.path[1:] or "index.html"
        if name not in ("index.html", "app.js", "references.js", "compact.js", "style.css"):
            raise HTTPException(404)
        return FileResponse(STATIC / name, headers={
            "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @asynccontextmanager
    async def lifespan(app):
        # Browser reconnects don't affect the lifetime of this server task.
        if workspace.cfg.reminders.enabled:
            workspace.dispatcher.start()
        cleanup = asyncio.create_task(cleanup_uploads())
        try:
            yield
        finally:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup
            await run_in_threadpool(workspace.close)

    return Starlette(lifespan=lifespan, routes=[Route('/health/live', health), Route('/health/ready', health),
                             Route('/maintenance/drain', drain, methods=['POST']),
                             Route("/api", api, methods=["GET", "POST"]),
                             Route("/references/{key}", photo),
                             Route("/upload", upload, methods=["POST"]),
                             Route("/files/{name}", generated), Route("/", asset), Route("/{file}", asset)])


def serve(cfg, port, *, allow_stdio=False, force_confirm=False):
    token = os.environ.pop("AXIOMANT_WEB_TOKEN", "")
    client = LLMClient(cfg.llm)
    mcp = workspace = None
    try:
        servers = [s for s in cfg.mcp_servers if s.enabled]
        if servers:
            mcp = MCPManager(servers, call_timeout=cfg.mcp_call_timeout)
        workspace = Workspace(cfg, client, mcp, allow_stdio=allow_stdio, force_confirm=force_confirm)
        if migrations.paths(cfg)['references'].exists():
            with references.library(cfg):
                pass
        app = create_app(workspace, token)
        if not cfg.llm.model:
            models = client.models()
            if not models:
                raise ValueError("Configure a model with --model")
            cfg.llm.model = workspace.cfg.llm.model = models[0]
        if mcp:
            mcp.start(connect_timeout=cfg.mcp_connect_timeout)
        uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, ws="none")
    finally:
        if workspace:
            workspace.close()
        (workspace.client if workspace else client).close()
    return 0
