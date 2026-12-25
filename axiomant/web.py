"""Single-owner web adapter. The worker outlives individual HTTP connections."""
from __future__ import annotations

import asyncio
import datetime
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

from . import cancellation, uploads, maintenance, backups, migrations, web_controls
from .agent import Agent
from . import media, media_options, media_presets, problems, references, voice
from .database import WEB_POLICIES
from .dispatcher import ReminderDispatcher, TicketQueueDispatcher
from .config_io import save_queue_settings
from .web_controls import controls, manage, model_config, model_options, ticket_actions
from .web_commands import command
from .web_mcp import inventory
from .web_markdown import markdown_nodes

def _iso_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='microseconds')

def _iso_before(seconds):
    delta = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    return delta.isoformat(timespec='microseconds')

from .events import ToolResult
from .llm import LLMClient
from .mcp_manager import MCPManager
from .screenshot_tool import content_to_text
from .storage import ChatStore
from .titles import TitleGenerator
from .project_auto import best_project_for_text, suggest_new_project_name
from .titles import due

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
            if role == 'assistant' and msg.get('voice_turn'):
                item['voiceTurn'] = msg['voice_turn']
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
        self.stats = {}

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

    def decide(self, key, allow, *, remember_db=None, everywhere=False):
        with self.condition:
            if self.cancel.is_set() or not self.pending or self.pending["id"] != key or self.answer:
                raise HTTPException(409, "This request has expired or was already answered")
            if remember_db is not None:
                if not allow or not self.pending['canTrustChat']:
                    raise HTTPException(400, 'Only eligible interactive calls can be approved for a chat')
                if everywhere:
                    remember_db.set_web_tool_policy(self.pending['kind'], '', 'auto')
                # A chat-specific "ask" must not silently defeat "always allow".
                remember_db.set_web_tool_policy(self.pending['kind'], self.chat_id,
                                                'inherit' if everywhere else 'auto')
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
        with self.condition:
            self.stats = dict(stats or {})
            self.version += 1


class Workspace:
    def __init__(self, cfg, client, mcp=None, *, allow_stdio=False, force_confirm=False):
        self.force_confirm = force_confirm
        self.allow_stdio = allow_stdio
        self.cfg = deepcopy(cfg)
        self.cfg.shell.confirm = True
        self.store = ChatStore(cfg.chat_dir)
        self.ticket_queue = TicketQueueDispatcher(self.store.db, self.cfg, work_hours=(self.cfg.queue.start_hour, self.cfg.queue.end_hour))
        self.ticket_claims: dict[str, object] = {}
        self._queue_stop = threading.Event()
        self.dispatcher = ReminderDispatcher(cfg.reminders_dir, cfg.reminders.poll_interval, self.dispatch)
        if not self.cfg.llm.system_prompt.strip():
            self.cfg.llm.system_prompt = (
                "You are Axiomant, a coding and general assistant accessed via a browser. "
                "Tools run on the server, not the browser device. Use available tools for "
                "server tasks, not guesses. Commands must be non-interactive. Be concise."
            )
        self.client = client
        self.titles = TitleGenerator(self)
        self.title_workers = set()
        self.mcp = mcp
        self.lock = threading.Lock()
        self.preview_lock = threading.Lock()
        self.turns: dict[str, LiveTurn] = {}
        self.closing = False
        self.draining_until = 0.0
        self.errors = {}
        # Start only after every attribute the tick reads exists.
        self._queue_thread = threading.Thread(target=self._queue_worker_loop,
                                               name='ticket-queue-worker', daemon=True)
        self._queue_thread.start()

    def policies(self, key=''):
        values = self.store.db.web_policies(key)
        for kind in values:
            enabled = {'shell': self.cfg.shell.enabled, 'mcp': not self.cfg.mcp_disabled,
                       'remember': self.cfg.memory_enabled, 'forget_memory': self.cfg.memory_enabled}.get(
                           kind, self.cfg.reminders.enabled if 'reminder' in kind else True)
            values[kind] = (dict(locked=True, automatic=False, enabled=enabled) if self.force_confirm or not enabled
                            else dict(locked=False, enabled=True, **values[kind]))
        return values

    def policy(self, kind, key=''):
        return self.policies(key)[kind]

    def confirm_interactive(self, turn, kind, label):
        if self.policy(kind)['locked']:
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

    def title_turn(self, chat_id):
        """Count an exchange and generate a title when due.

        No workspace lock is held during the model request. The final database
        update is conditional, so a rename or a newer turn wins the race.
        """
        if self.closing:
            return False
        mode = self.cfg.titles.mode
        db = self.store.db
        chat = self.store.get(chat_id)
        if chat is None:
            return False
        messages = list(chat.messages)
        title = ''
        if due(mode, db, chat_id):
            try:
                title = self.titles.generate(messages)
            except Exception:
                logging.warning('Title generation failed for %s', chat_id, exc_info=True)
        return db.record_turn(chat_id, title, mode)

    def project_suggestion(self, chat_id):
        if not self.cfg.project_auto.enabled:
            return None
        db = self.store.db
        chat = self.store.get(chat_id)
        if not chat or chat.project:
            return None
        # Use the first user messages as text. Message content may be a
        # list of content parts (vision turns), not just a plain string.
        texts = []
        for m in chat.messages:
            if m.get('role') != 'user':
                continue
            content = m.get('content', '')
            if isinstance(content, list):
                content = '\n'.join(part.get('text', '') for part in content
                                    if isinstance(part, dict))
            if content:
                texts.append(str(content))
        if not texts:
            return None
        text = '\n'.join(texts[:3])
        name, score, reason = best_project_for_text(text, db, allow_create=self.cfg.project_auto.create_new)
        if not name:
            return None
        mode = self.cfg.project_auto.mode
        auto_thr = self.cfg.project_auto.confidence_auto
        suggest_thr = self.cfg.project_auto.confidence_suggest
        # Detect new project suggestion
        is_new = reason == 'new'
        if is_new:
            # For new project, bypass score thresholds
            return {'project': name, 'confidence': 0.0, 'reason': reason, 'auto': False, 'new': True}
        if mode == 'auto' and score >= auto_thr:
            # auto assign
            chat.project = name
            self.store.save(chat)
            return {'project': name, 'confidence': score, 'reason': reason, 'auto': True, 'new': False}
        if mode in ('suggest','auto') and score >= suggest_thr:
            return {'project': name, 'confidence': score, 'reason': reason, 'auto': False, 'new': False}
        return None

    def preview(self, body):
        with self.lock:
            spec = next((m for m in self.cfg.catalog if m.id == body.get('model') and m.enabled), None)
            if not spec or spec.output != 'speech':
                raise ValueError('Choose a speech model')
            spec = media_options.with_options(spec, body.get('options', {}))
        if not self.preview_lock.acquire(blocking=False):
            raise HTTPException(409, 'A preview is already being generated')
        try:
            sound = media.preview_speech(spec, body.get('text'))
            media_type = media.MIME['wav' if spec.provider == 'mistral' and spec.extra_body.get('response_format') == 'wav' else 'mp3']
            return Response(content=sound, media_type=media_type, headers={'Cache-Control': 'no-store'})
        finally:
            self.preview_lock.release()

    def launch(self, chat, prompt, reminder=None, *, model=None, options=None, attachments=None, media_input=None, spoken=False):
        if self.closing or time.monotonic() < self.draining_until:
            raise HTTPException(503, "Axiomant is about to restart for an update. Your text is kept; try again in about a minute.")
        if chat.id in self.turns:
            raise HTTPException(409, "This chat is already running")
        cfg = self.turn_config(chat, model)
        spec = media.generator(cfg)
        if spoken and (spec or attachments is not None or media_input is not None or reminder):
            raise ValueError('Voice conversations require a text model without attachments')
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
        turn.spoken = spoken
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
        return dict(id=chat.id, voiceTurn=turn.prefix) if spoken else dict(id=chat.id)

    def start(self, key, prompt, project='', model=None, options=None, attachments=None, media_input=None, spoken=False):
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
                               media_input=media_input, spoken=spoken)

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
                agent.voice_turn = turn.prefix if turn.spoken else False
                agent.input_images = turn.images
                agent.media_input = turn.media_input
                agent.chat = chat
                agent.ticket_queue = self.ticket_queue
                agent.run(prompt, turn)
        except cancellation.Stopped:
            error = "Stopped by user"
        except media.MediaError as exc:
            error = str(exc)
        except Exception as exc:
            logging.exception("Web turn failed")
            error = problems.from_exception(exc, cfg)
        finally:
            cancellation.current.reset(token)
            if reminder:
                try:
                    self.dispatcher.store.complete(reminder, error=error or '', session_id=chat.id)
                except Exception:
                    logging.exception("Failed to finalize reminder %s", reminder.id)
            try:
                self.release_ticket_claim(chat.id)
            except Exception:
                logging.exception("Failed to release ticket claim for %s", chat.id)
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
            if not error and reminder is None:
                # Titling never blocks or fails the chat itself.
                self.start_title_turn(chat.id)

                # Project auto suggestion never blocks.
                self.start_project_suggestion(chat.id)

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

    def start_title_turn(self, chat_id):
        """Titling is best effort: it never blocks or fails the chat itself."""
        worker = threading.Thread(target=self.safe_title, args=(chat_id,), daemon=True)
        self.title_workers.add(worker)
        worker.start()

    
    def start_project_suggestion(self, chat_id):
        worker = threading.Thread(target=self.safe_project_suggestion, args=(chat_id,), daemon=True)
        self.title_workers.add(worker)
        worker.start()

    def safe_project_suggestion(self, chat_id):
        try:
            self.project_suggestion(chat_id)
        except Exception:
            logging.warning('Project suggestion failed for %s', chat_id, exc_info=True)
        finally:
            self.title_workers.discard(threading.current_thread())

    def safe_title(self, chat_id):
        try:
            self.title_turn(chat_id)
        except Exception:
            logging.warning('Title generation failed for %s', chat_id, exc_info=True)
        finally:
            self.title_workers.discard(threading.current_thread())

    def close(self):
        self.dispatcher.stop()
        self._queue_stop.set()
        self.ticket_queue.stop(cancel_current=True)
        # The worker checks _queue_stop at least every poll_interval (<= a few
        # seconds in practice); join with a grace period so it always exits.
        deadline = time.monotonic() + max(5.0, min(float(self.cfg.queue.poll_interval), 60.0) + 5.0)
        while self._queue_thread.is_alive() and time.monotonic() < deadline:
            self._queue_thread.join(max(0.0, deadline - time.monotonic()))
        if self._queue_thread.is_alive():
            logging.warning('ticket-queue worker did not exit within its grace period')
        with self.lock:
            self.closing = True
            turns = list(self.turns.values())
            for turn in turns:
                turn.stop()
        for turn in turns:
            turn.worker.join()
        deadline = time.monotonic() + 30
        while (workers := list(self.title_workers)) and time.monotonic() < deadline:
            for worker in workers:
                worker.join(max(0, deadline - time.monotonic()))
        if self.mcp:
            self.mcp.stop()

    def controls(self, key=''):
        with self.lock:
            policies = self.policies(key)
            return dict(controls(self), shell=policies['shell'], mcpPolicy=policies['mcp'], policies=policies)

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
            policies = self.policies(key or '')
            data = dict(shell=policies['shell'], mcpPolicy=policies['mcp'], policies=policies,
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
                                approval=None if stopping else turn.pending, chatModel=turn.model,
                                stats=dict(turn.stats))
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
        # project suggestion
        if key:
            sug = self.project_suggestion(key)
            if sug:
                data['projectSuggestion'] = {'project': sug['project'], 'confidence': sug['confidence'], 'reason': sug.get('reason',''), 'auto': sug.get('auto', False), 'new': sug.get('new', False)}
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
            advisory_path = Path.home() / 'axiomant-ops' / 'macos-advisory.json'
            advisory = None
            if advisory_path.is_file():
                try:
                    advisory = json.loads(advisory_path.read_text())
                except (OSError,ValueError):
                    advisory = {'status':'unavailable','summary':'Advisory result unavailable.'}
            report = maintenance.diagnostics(self.cfg, macos=advisory)
            report['backups'] = sorted((p.parent.name for p in backups.default_root().glob('*/manifest.json')), reverse=True)[:10]
            report['sizes'] = {key: path.stat().st_size if path.exists() else 0
                               for key, path in migrations.paths(self.cfg).items()}
            report['mcp'] = inventory(self)
            return report
        if body.get('op') == 'references':
            return references.manage(self.cfg, body)
        if body.get('op') == 'markdown_preview':
            # Retained for API compatibility; the composer now renders locally.
            text = body.get('text')
            if not isinstance(text, str) or len(text) > 30000:
                raise ValueError('Invalid markdown preview')
            return {'nodes': markdown_nodes(text)}
        # Ticket/queue actions take their own, finer locks inside
        # web_controls.ticket_actions; they must never queue behind the
        # workspace lock held by a busy queue worker tick.
        if body.get('op') == 'ticket':
            return ticket_actions(self, body)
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
                if body['op'] in ('shell_policy', 'mcp_policy', 'tool_policy'):
                    kind = body.get('kind') if body['op'] == 'tool_policy' else body['op'].split('_')[0]
                    if kind not in WEB_POLICIES:
                        raise ValueError('Unknown policy')
                    if self.policy(kind)['locked']:
                        raise HTTPException(403, 'Tool policy locked by server')
                    key = body.get('id')
                    if body.get('scope') == 'global' and key is None:
                        key = ''
                    elif body.get('scope') != 'chat' or not key:
                        raise HTTPException(400, 'Specify a chat or the global policy')
                    self.store.db.set_web_tool_policy(kind, key, body.get('mode'))
                    return self.policy(kind, key)
                if body["op"] == "create_project_and_assign":
                    key = body.get("id","")
                    proj = body.get("project","")
                    if key and proj:
                        db = self.store.db
                        try:
                            db.add_project(proj, create_under=self.cfg.projects_dir)
                        except Exception:
                            pass
                        with self.store.turn_lock(key):
                            chat = self.chat(key)
                            chat.project = proj
                            self.store.save(chat)
                    return {}
                if body["op"] == "project_assign":
                    key = body.get("id","")
                    proj = body.get("project","")
                    if key and proj:
                        with self.store.turn_lock(key):
                            chat = self.chat(key)
                            chat.project = proj
                            self.store.save(chat)
                    return {}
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
                              media_input=body.get("mediaInput"), spoken=body.get("spoken") is True)
        if isinstance(body.get("allow"), bool):
            with self.lock:
                remember = body.get('scope', 'once')
                if remember not in ('once', 'chat', 'global'):
                    raise HTTPException(400)
                for turn in self.turns.values():
                    with turn.condition:
                        if turn.pending and turn.pending['id'] == body.get('id'):
                            turn.decide(body['id'], body['allow'],
                                        remember_db=self.store.db if remember != 'once' else None,
                                        everywhere=remember == 'global')
                            return {}
                raise HTTPException(409, "This request has expired or was already answered")
        raise HTTPException(400)


    # -- project tickets and processing queue ----------------------------------

    def ticket_list(self, project: str):
        return web_controls.ticket_list(self, project)

    def ticket_detail(self, ticket_id: str, project: str):
        return web_controls.ticket_detail(self, ticket_id, project)

    def queue_status(self):
        with self.ticket_queue.lock:
            return self._queue_status_locked()

    def _queue_status_locked(self):
        current = self.ticket_queue.current_ticket
        return {'running': self.ticket_queue.is_running(),
                'current': current.id if current is not None else None,
                'active_models': len(self.ticket_queue.active_model_uses)}

    def queue_config_get(self):
        return web_controls.queue_config(self)

    def queue_config_set(self, body: dict):
        # Only the queue section changes. Mutating in place keeps every
        # running agent turn on the SAME config object consistent; a
        # deepcopy swap would let live turns see half-old values.
        # Caller holds the workspace lock.
        queue = self.cfg.queue
        start_hour = int(body.get('start_hour', queue.start_hour))
        end_hour = int(body.get('end_hour', queue.end_hour))
        poll_interval = float(body.get('poll_interval', queue.poll_interval))
        claim_timeout = float(body.get('claim_timeout', queue.claim_timeout))
        if not 0 <= start_hour <= 23 or not 0 <= end_hour <= 23:
            raise ValueError('queue hours must be between 0 and 23')
        if poll_interval < 1.0:
            raise ValueError('queue.poll_interval must be at least 1 second')
        if claim_timeout < 0:
            raise ValueError('queue.claim_timeout must not be negative')
        enabled = bool(body['enabled']) if 'enabled' in body else queue.enabled
        # Persist first, then apply: a failed write leaves the live config
        # untouched.
        new_queue = replace(queue, enabled=enabled, start_hour=start_hour,
                            end_hour=end_hour, poll_interval=poll_interval,
                            claim_timeout=claim_timeout)
        save_queue_settings(self.cfg.config_path, new_queue)
        self.cfg.queue = new_queue
        # The dispatcher keeps its own reference to cfg; refresh its
        # view so the new window and interval take effect immediately.
        with self.ticket_queue.lock:
            self.ticket_queue.work_start, self.ticket_queue.work_end = start_hour, end_hour
            self.ticket_queue.poll_interval = poll_interval
        if not enabled:
            self.ticket_queue.stop()
        else:
            self.reclaim_stale_tickets()
        return self.queue_config_get()

    def queue_control(self, action: str, cancel_current: bool = False):
        # Caller holds the workspace lock; reclaim first so a manual start
        # never sees a stale running ticket block the fresh claim.
        if action == 'start':
            self.reclaim_stale_tickets()
        with self.ticket_queue.lock:
            if action == 'start':
                self.ticket_queue.start(allow_outside_window=True)
            elif action == 'stop':
                self.ticket_queue.stop(cancel_current=cancel_current)
            else:
                raise ValueError('Unknown queue action')
            return self._queue_status_locked()

    def queue_worker_tick(self):
        """Start processing threads for claimed tickets. One ticket per call.

        Each ticket gets a real agent turn in its own chat (prompt + project),
        launched like a reminder turn. The turn releases the claim - and the
        exclusive-model lock - when it finishes, so claims never leak.

        Locking: the workspace lock guards the turn map, the claim map and
        launch(). The dispatcher claim happens first; if the chat turns out
        to be busy the claim is restored *after* releasing the workspace lock,
        so a busy chat can never block a UI request for the SQLite timeout.
        """
        started = []
        # One pass over the projects per tick; a tick is bounded by the
        # number of projects, never by ticket count.
        with self.lock:
            projects = sorted(self.store.db.projects())
        for project in projects:
            with self.lock:
                if self.closing or not (self.cfg.queue.enabled and self.ticket_queue.is_running()):
                    return started
            with self.lock:
                self.reclaim_stale_tickets()
            try:
                ticket = self.ticket_queue.dispatch_one(project)
            except Exception:
                logging.exception('ticket claim failed for %s', project)
                ticket = None
            if ticket is None:
                continue
            chat = None
            try:
                with self.lock:
                    if self.closing:
                        break
                    chat = self.store.db.latest_in_project(project)
                    if chat is None:
                        chat = self.store.draft(self.cfg.llm.model)
                        chat.title, chat.project = f"ticket: {ticket.title}"[:48], project
                        self.store.save(chat)
                    if chat.id in self.turns:
                        # The project chat is busy: put the ticket back so the
                        # next tick can retry it.
                        restore = (ticket.id, project)
                    else:
                        restore = None
                        prompt = (f'Process project ticket {ticket.id} titled "{ticket.title}".\n'
                                  f'{ticket.description}'.strip())
                        # Run the turn on the ticket's model hint when available
                        # so exclusive-model tickets are processed with that model.
                        hint = getattr(ticket, 'model_hint', None)
                        if hint is not None and not any(m.id == hint and m.enabled for m in self.cfg.catalog):
                            logging.warning('ticket %s model hint %r unavailable; using the default model',
                                            ticket.id, hint)
                            hint = None
                        try:
                            turn = self.launch(chat, prompt, model=hint)
                        except HTTPException as exc:
                            restore = (ticket.id, project)
                            if exc.status_code not in (409, 503):
                                logging.warning('queue launch of ticket %s failed with HTTP %s',
                                                ticket.id, exc.status_code)
                        except Exception:
                            logging.exception('queue could not start a turn for ticket %s', ticket.id)
                            restore = (ticket.id, project)
                        if restore is None:
                            self.ticket_claims[turn['id']] = ticket
                            started.append({'project': project, 'id': ticket.id, 'chat': turn['id']})
                # Never hold the workspace lock while restoring or logging.
                if restore is not None:
                    self._restore_ticket_claim(*restore)
                else:
                    break  # one claim per tick keeps stop-after-current responsive
            except Exception:
                logging.exception('queue worker tick failed for %s', project)
        return started

    def _restore_ticket_claim(self, ticket_id, project):
        """Put a claimed ticket back to ready when its turn never started."""
        try:
            ticket = self.store.db.get_ticket(ticket_id, project)
            if ticket is None or ticket.status != 'running':
                return
            self.store.db.update_ticket_status(ticket_id, project, 'ready')
            with self.ticket_queue.lock:
                # Free the dispatcher registration of this exact claim only.
                model_id = getattr(ticket, 'model_hint', None) or self.cfg.llm.model
                if self.ticket_queue.active_model_uses.get(model_id) == ticket_id:
                    del self.ticket_queue.active_model_uses[model_id]
                if self.ticket_queue.current_ticket is not None \
                        and self.ticket_queue.current_ticket.id == ticket_id:
                    self.ticket_queue.current_ticket = None
        except Exception:
            logging.exception('could not restore ticket %s', ticket_id)

    def reclaim_stale_tickets(self):
        """Move crashed 'running' tickets back to 'ready'.

        Runs every tick: reclaiming inside the same BEGIN IMMEDIATE that the
        claims use cannot race a live claim, and a running ticket whose turn
        is still registered locally is kept fresh by touching updated_at, so
        a long turn is never reclaimed mid-flight.

        The caller must hold the workspace lock (the tick, queue_control and
        queue_config_set all do); ticket_claims is only mutated there, so
        the snapshot below is race-free.
        """
        timeout = self.cfg.queue.claim_timeout
        if timeout <= 0:
            return []
        live = list(self.ticket_claims.values())
        if live:
            # Refresh the live claims so they never look stale.
            for ticket in live:
                try:
                    self.store.db.touch_ticket(ticket)
                except Exception:
                    logging.exception('could not refresh ticket claim %s', ticket)
        recovered = []
        try:
            recovered = self.store.db.reclaim_stale_tickets(timeout)
        except Exception:
            logging.exception('ticket reclaim failed')
        if recovered:
            stale_before = _iso_before(timeout)
            with self.ticket_queue.lock:
                released = self.ticket_queue.forget_claims(stale_before)
            if released:
                logging.info('reclaimed %s stale ticket(s), freed models %s',
                             [t.id for t in recovered], released)
        return recovered

    def _queue_worker_loop(self):
        while True:
            # Read the interval under the queue lock; queue_config_set swaps it.
            with self.ticket_queue.lock:
                interval = max(1.0, float(self.cfg.queue.poll_interval))
            if self._queue_stop.wait(interval):
                break
            try:
                self.queue_worker_tick()
            except Exception:
                logging.exception('queue worker tick failed')

    def release_ticket_claim(self, chat_id):
        """Release the exclusive-model lock of a finished queue turn."""
        ticket = self.ticket_claims.pop(chat_id, None)
        if ticket is None:
            return
        model_id = getattr(ticket, 'model_hint', None) or self.cfg.llm.model
        self.ticket_queue.release(ticket, model_id)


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

    audio_slots = threading.BoundedSemaphore(2)

    async def audio(request):
        authenticate(request)
        if not audio_slots.acquire(blocking=False):
            raise HTTPException(429, 'Voice service busy')
        try:
            speech = request.path_params['action'] == 'speech'
            data = bytearray()
            async for chunk in request.stream():
                if len(data) + len(chunk) > (32768 if speech else voice.MAX_INPUT):
                    raise HTTPException(413, 'Recording or reply too long')
                data.extend(chunk)
            headers = {'Cache-Control':'private, no-store'}
            if speech:
                body = json.loads(data)
                if not isinstance(body, dict):
                    raise ValueError()
                sound = await run_in_threadpool(voice.speak, body.get('text'), body.get('voice'))
                return Response(sound, media_type='audio/mpeg', headers=headers)
            if request.path_params['action'] != 'transcribe':
                raise HTTPException(404)
            text = await run_in_threadpool(voice.transcribe, bytes(data))
            return JSONResponse({'text':text}, headers=headers)
        except media.MediaError as exc:
            raise HTTPException(502, str(exc)) from exc
        except (ValueError,RecursionError):
            raise HTTPException(400, 'Invalid voice input') from None
        finally:
            audio_slots.release()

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
                    return await run_in_threadpool(workspace.preview, body)
                result = await run_in_threadpool(workspace.action, body)
            except media.MediaError as exc:
                raise HTTPException(502, str(exc)) from exc
            except (ValueError, OverflowError) as exc:
                raise HTTPException(400, str(exc)) from exc
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def asset(request):
        name = request.url.path[1:] or "index.html"
        if name not in ("index.html", "app.js", "references.js", "compact.js", "voice.js", "style.css",
                         "vendor/codemirror/codemirror.js", "vendor/codemirror/codemirror.css",
                         "vendor/codemirror/placeholder.js"):
            raise HTTPException(404)
        return FileResponse(STATIC / name, headers={
            "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @asynccontextmanager
    async def lifespan(app):
        # Browser reconnects don't affect the lifetime of this server task.
        if workspace.cfg.reminders.enabled:
            workspace.dispatcher.start()
        # With queue.enabled the scheduler opens automatically and claims only
        # inside the configured work window. "Start" in the UI force-starts the
        # queue (outside the window allowed) until stopped again. The worker
        # thread itself is owned by the Workspace and stopped in close().
        if workspace.cfg.queue.enabled:
            workspace.ticket_queue.start()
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
                             Route("/voice/{action}", audio, methods=["POST"]),
                             Route("/upload", upload, methods=["POST"]),
                             Route("/files/{name}", generated), Route("/", asset),
                             Route("/vendor/{file:path}", asset), Route("/{file}", asset)])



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
