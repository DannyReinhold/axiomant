"""Single-owner web adapter. The worker outlives individual HTTP connections."""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import math
import os
import re
import secrets
import urllib.parse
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
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from . import cancellation, uploads, maintenance, backups, migrations, web_controls
from .agent import Agent
from . import media, media_options, media_presets, problems, references, sharing, voice
from .database import WEB_POLICIES
from .dispatcher import ReminderDispatcher, TicketQueueDispatcher
from .config_io import save_queue_settings
from .web_controls import controls, manage, model_config, model_options, ticket_actions, app_actions
from .web_commands import command
from .web_mcp import inventory
from .web_markdown import markdown_nodes

def _answer_stats(messages):
    """Frozen per-turn summaries of every completed answer in the chat,
    oldest first. The live turn is not part of the history yet."""
    out = []
    for msg in messages:
        if msg.get('role') == 'assistant':
            stats = msg.get('stats')
            if isinstance(stats, dict) and stats:
                out.append(stats)
    return out


def turn_totals(stats_list):
    """Averages and totals across all turns of the chat: tok/s is the
    average over all generation time, every other value the accumulated
    total. Returns a summary dict, empty when nothing was measured."""
    gen_s = ttft = prompt = completion = 0.0
    rates = []
    measured = False
    for stats in stats_list:
        gen = float(stats.get('gen_s') or 0)
        if not gen and stats.get('tok_s') and stats.get('completion_tokens'):
            # No generation span recorded: reconstruct it from the rate.
            gen = float(stats['completion_tokens']) / float(stats['tok_s'])
        gen_s += gen
        ttft += float(stats.get('ttft') or 0)
        prompt += float(stats.get('prompt_tokens') or 0)
        completion += float(stats.get('completion_tokens') or 0)
        if stats.get('tok_s'):
            rates.append(float(stats['tok_s']))
        measured = True
    if not measured:
        return {}
    total = {'gen_s': gen_s, 'tool_s': sum(float(s.get('tool_s') or 0) for s in stats_list),
             'ttft': ttft, 'prompt_tokens': int(prompt), 'completion_tokens': int(completion)}
    if rates:
        # Mean of the per-turn rates; equal weight per turn keeps slow and
        # fast answers alike visible instead of hiding them under token counts.
        total['tok_s'] = sum(rates) / len(rates)
        total['tok_est'] = all(s.get('tok_est') for s in stats_list if s.get('tok_s'))
    return total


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
from .project_auto import best_project_for_text, judge_with_llm
from .titles import due

STATIC = Path(__file__).with_name("static")
APP_ASSETS = {"apps.js"}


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
            item = dict(role=role, text=text, label=calls.get(msg.get("tool_call_id"), "Tool"),
                        ok=msg.get("tool_ok", True))
            extra = msg.get("extra")
            if isinstance(extra, dict) and isinstance(extra.get("share"), dict):
                item["share"] = {k: v for k, v in extra["share"].items()
                                 if k in ("token", "name", "title", "size")}
            items.append(item)
        elif text:
            item = dict(role=role, text=text, model=msg.get("model", ""))
            if isinstance(msg.get("ts"), (int, float)):
                item["ts"] = msg["ts"]
            if role == 'assistant' and isinstance(msg.get('stats'), dict):
                item['stats'] = msg['stats']
            if role == 'assistant' and isinstance(msg.get('totals'), dict):
                item['totals'] = msg['totals']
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
    def __init__(self, chat, prompt, thinking, model, *, permission_chat_id=None):
        self.model = model
        self.chat_id = chat.id
        # None means no permission context: do not fall back to global
        # auto-approval. Normal turns always use their own chat id.
        self.permission_chat_id = chat.id if permission_chat_id is None else permission_chat_id
        self.items = transcript(chat, thinking) + [dict(role="user", text=prompt, ts=time.time())]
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
        # Whole-turn wall clock, summed across tool rounds.
        self.t_start = time.monotonic()
        self.turn_s = None

    def stop(self):
        with self.condition:
            self.cancel.set()
            self.condition.notify_all()

    def confirm(self, label, *, kind=None, db=None):
        with self.condition:
            if self.cancel.is_set():
                raise cancellation.Stopped
            if (kind != 'app_delete' and db and self.permission_chat_id is not None
                    and db.web_tool_policy(kind, self.permission_chat_id)['automatic']):
                return "yes"
            self.pending = dict(id=secrets.token_hex(16), label=label, kind=kind,
                                canTrustChat=(db is not None and self.permission_chat_id is not None
                                              and kind != 'app_delete'))
            self.answer = None
            self.version += 1
            self.condition.wait_for(lambda: self.answer or self.cancel.is_set(), timeout=120)
            self.pending = None
            self.version += 1
            cancellation.check()
            return self.answer or "no"

    def decide(self, key, allow, *, remember_db=None, everywhere=False, permission_chat_id=''):
        with self.condition:
            if self.cancel.is_set() or not self.pending or self.pending["id"] != key or self.answer:
                raise HTTPException(409, "This request has expired or was already answered")
            if remember_db is not None:
                if self.pending.get('kind') == 'app_delete':
                    raise HTTPException(403, 'App deletion always requires a one-time approval')
                if not allow or not self.pending['canTrustChat']:
                    raise HTTPException(400, 'Only eligible interactive calls can be approved for a chat')
                if everywhere:
                    remember_db.set_web_tool_policy(self.pending['kind'], '', 'auto')
                # A chat-specific "ask" must not silently defeat "always allow".
                remember_db.set_web_tool_policy(self.pending['kind'], permission_chat_id or self.chat_id,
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
        extra = {}
        if result.extra and isinstance(result.extra.get("share"), dict):
            share = result.extra["share"]
            extra["share"] = {k: share[k] for k in ("token", "name", "title", "size") if k in share}
        if result.extra and isinstance(result.extra, dict) and result.extra.get("app"):
            extra["appChanged"] = True
        self._add("tool", result.output + result.stderr, label=result.detail or result.name,
                  ok=ok, **extra)
        self.tool_start("Working")

    def checkpoint(self):
        pass

    def set_stats(self, stats):
        with self.condition:
            stats = dict(stats or {})
            if self.turn_s is not None:
                # The answer is on its way: freeze the whole-turn clock so the
                # summary survives into the final poll and the saved turn.
                stats["turn_s"] = self.turn_s
            else:
                stats["turn_s"] = time.monotonic() - self.t_start
            self.stats = stats
            self.version += 1

    def finish_stats(self):
        """Freeze the final per-round and whole-turn summary of a finished turn."""
        with self.condition:
            self.turn_s = time.monotonic() - self.t_start
            stats = dict(self.stats)
            if stats:
                stats["turn_s"] = self.turn_s
                self.stats = stats


class Workspace:
    def __init__(self, cfg, client, mcp=None, *, allow_stdio=False, force_confirm=False):
        self.force_confirm = force_confirm
        self.allow_stdio = allow_stdio
        self.cfg = deepcopy(cfg)
        self.cfg.shell.confirm = True
        self.store = ChatStore(cfg.chat_dir)
        self.ticket_queue = TicketQueueDispatcher(self.store.db, self.cfg, work_hours=(self.cfg.queue.start_hour, self.cfg.queue.end_hour))
        self.ticket_claims: dict[str, object] = {}  # chat id -> ticket
        self._ticket_turns: dict[str, LiveTurn] = {}  # ticket id -> LiveTurn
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
        # Project suggestion answers, cached per chat revision so repeated
        # polls reuse one LLM verdict instead of asking again. Value:
        # (revision, suggestion-or-None).
        self._suggest_cache: dict[str, tuple] = {}
        self._suggest_pending: set[str] = set()
        self.mcp = mcp
        self.lock = threading.RLock()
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
            # Deleting app data is always an explicit interactive decision;
            # saved auto-approval for other tools must never bypass it.
            locked = self.force_confirm or not enabled or kind == 'app_delete'
            values[kind] = (dict(locked=True, automatic=False, enabled=enabled) if locked
                            else dict(locked=False, enabled=True, **values[kind]))
        return values

    def policy(self, kind, key=''):
        return self.policies(key)[kind]

    def reminder_permission_context(self, reminder):
        """Return the creating chat whose saved permissions a reminder inherits.

        A deleted source never falls back to another chat or global auto-approval.
        Legacy reminders without a source retain their destination-chat behavior.
        """
        if reminder.source_session_id:
            return reminder.source_session_id if self.store.db.get_chat(reminder.source_session_id) else None
        # Legacy reminders had no source field. Only those may use their
        # destination chat as the permission context; new reminders always
        # record a source explicitly.
        target = reminder.target_session_id
        return target if target and self.store.db.get_chat(target) else None

    def confirm_interactive(self, turn, kind, label):
        if self.policy(kind)['locked']:
            return turn.confirm(label)
        if (turn.permission_chat_id is not None
                and self.policy(kind, turn.permission_chat_id)['automatic']):
            return "yes"
        # A reminder's explicitly approved future categories are scoped to that
        # reminder, not to the destination chat or its global policy.
        reminder = getattr(turn, 'reminder', None)
        if reminder is not None and kind in reminder.approved_permissions:
            return "yes"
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

    def suggestion_model(self, chat):
        """The model that judges project suggestions: the chat's own text
        model when it has one, else the configured default when that is a
        text model, else None (no suggestion at all)."""
        from .catalog import missing_key_warning
        if any(m.output != 'text' for m in self.cfg.catalog if m.id == self.cfg.llm.model):
            return None
        candidates = [(chat.model if chat.messages else ''), self.cfg.llm.model]
        for model_id in candidates:
            model_id = (model_id or '').strip()
            if not model_id:
                continue
            spec = next((m for m in self.cfg.catalog if m.id == model_id and m.enabled), None)
            if spec is not None:
                if spec.output != 'text' or missing_key_warning(spec):
                    return None
                cfg = model_config(self.cfg, model_id).llm
            elif model_id == self.cfg.llm.model:
                # A custom default outside the catalog still serves this server.
                cfg = deepcopy(self.cfg.llm)
            else:
                continue
            cfg.temperature = None
            return cfg, model_id
        return None

    def remember_suggestion(self, chat_id, verdict):
        """Persist a settled LLM verdict so later polls do not re-ask.
        'llm:none' means the model decided the topic needs no project."""
        try:
            with self.store.turn_lock(chat_id):
                rows = self.store.db.read("SELECT project, project_ignored FROM chats WHERE id=?",
                                          (chat_id,))
                if rows and not rows[0]['project']:
                    ignored = json.loads(rows[0]['project_ignored'] or '{}')
                    ignored[verdict] = True
                    with self.store.db.transaction() as db:
                        db.execute("UPDATE chats SET project_ignored=? WHERE id=?",
                                   (json.dumps(ignored), chat_id))
        except Exception:
            logging.warning('Could not store suggestion verdict for %s', chat_id, exc_info=True)

    def project_suggestion(self, chat_id):
        if not self.cfg.project_auto.enabled:
            return None
        db = self.store.db
        chat = self.store.get(chat_id)
        if not chat or chat.project:
            return None
        ignored = chat.project_ignored or {}
        mode = self.cfg.project_auto.mode
        auto_thr = self.cfg.project_auto.confidence_auto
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
        if mode == 'auto':
            # Instant assignment stays deterministic and cheap: token overlap
            # only, never an extra model call.
            text = '\n'.join(texts[:3])
            name, score, reason = best_project_for_text(text, db)
            if not name or name in ignored or score < auto_thr:
                return None
            with self.store.turn_lock(chat_id):
                chat = self.store.get(chat_id)
                if not chat or chat.project:
                    return None
                chat.project = name
                self.store.save(chat)
            return {'project': name, 'confidence': score, 'reason': reason, 'auto': True, 'new': False}
        # Suggest mode: one LLM call decides match / new named project / none.
        if not chat.messages or len(chat.messages) < 2:
            return None  # The first exchange is still running; wait for it.
        if 'llm:none' in ignored:
            return None
        chosen = self.suggestion_model(chat)
        if not chosen:
            return None
        cfg, model_id = chosen
        action, name = judge_with_llm(chat.messages, db.projects(), db, cfg, model_id)
        if action == 'none':
            self.remember_suggestion(chat_id, 'llm:none')
            return None
        if name in ignored:
            return None
        if action == 'project':
            return {'project': name, 'confidence': 1.0, 'reason': f"Suggested by {model_id}",
                    'auto': False, 'new': False}
        if not self.cfg.project_auto.create_new:
            return None
        return {'project': name, 'confidence': 1.0, 'reason': f"Suggested by {model_id}",
                'auto': False, 'new': True}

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

    def launch(self, chat, prompt, reminder=None, *, model=None, options=None, attachments=None, media_input=None, spoken=False, ticket=None):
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
        permission_chat_id = chat.id
        if reminder is not None:
            permission_chat_id = self.reminder_permission_context(reminder)
        turn = LiveTurn(chat, prompt, cfg.ui.show_thinking, cfg.llm.model,
                        permission_chat_id=permission_chat_id)
        turn.reminder = reminder
        turn.spoken = spoken
        turn.images = images
        turn.media_input = inputs
        if inputs:
            turn.items[-1]['mediaLabels'] = inputs.labels
        if spec:
            turn.status = "Generating " + spec.output
        if ticket is not None:
            ticket.turn = turn
            self._ticket_turns[ticket.id] = turn
            self.ticket_claims[chat.id] = ticket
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
                # Reminder turns need category-aware approval too; LiveTurn
                # resolves saved policies against the creating chat.
                agent.confirm_interactive = lambda kind, label: self.confirm_interactive(turn, kind, label)
                agent.reminder_source_session_id = (turn.permission_chat_id or "") if reminder else ""
                agent.voice_turn = turn.prefix if turn.spoken else False
                agent.input_images = turn.images
                agent.media_input = turn.media_input
                agent.chat = chat
                agent.ticket_queue = self.ticket_queue
                agent.run(prompt, turn)
                # A successful turn ends with its saved summary; the stats
                # snapshot is frozen first so the last poll carries it too.
                if not turn.cancel.is_set():
                    turn.finish_stats()
                    summary = dict(turn.stats)
                    fresh = self.store.get(chat.id)
                    if summary and fresh and fresh.messages:
                        fresh.messages[-1]['stats'] = summary
                        # The newest answer also carries the chat-wide totals:
                        # tok/s as the average over all turns, everything else
                        # accumulated across the whole conversation.
                        totals = turn_totals(_answer_stats(fresh.messages))
                        if totals:
                            fresh.messages[-1]['totals'] = totals
                        self.store.save(fresh)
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
                self.release_ticket_claim(chat.id, error=error, cancelled=turn.cancel.is_set())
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

                # Project auto suggestion never blocks. The cache must not
                # serve a pre-turn verdict for the new conversation state.
                self._suggest_cache.pop(chat.id, None)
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

    def _start_background(self, target, chat_id):
        """Register and start workers under the same lock used by close()."""
        with self.lock:
            if self.closing:
                return
            worker = threading.Thread(target=target, args=(chat_id,), daemon=True)
            self.title_workers.add(worker)
            try:
                worker.start()
            except Exception:
                self.title_workers.discard(worker)
                raise

    def start_title_turn(self, chat_id):
        """Titling is best effort: it never blocks or fails the chat itself."""
        self._start_background(self.safe_title, chat_id)

    def start_project_suggestion(self, chat_id):
        # This method is called both from request handlers (already holding
        # self.lock) and from the background worker (not holding it). Use the
        # reentrant lock so both paths are safe and no nested acquire deadlocks.
        with self.lock:
            if self.closing or chat_id in self._suggest_pending:
                return
            self._suggest_pending.add(chat_id)
        try:
            self._start_background(self.safe_project_suggestion, chat_id)
        except Exception:
            with self.lock:
                self._suggest_pending.discard(chat_id)
            raise

    def safe_project_suggestion(self, chat_id):
        try:
            chat = self.store.get(chat_id)
            if chat is None:
                return
            suggestion = self.project_suggestion(chat_id)
            with self.lock:
                fresh = self.store.get(chat_id)
                if (not self.closing and fresh is not None and fresh.revision == chat.revision
                        and not fresh.project and not self.turns.get(chat_id)):
                    self._suggest_cache[chat_id] = (chat.revision, suggestion)
        except Exception:
            logging.warning('Project suggestion failed for %s', chat_id, exc_info=True)
            with self.lock:
                # Cache a failed verdict for this revision too. Otherwise every
                # poll retries a broken provider and can delay the chat again.
                fresh = self.store.get(chat_id)
                if fresh is not None and fresh.revision == chat.revision and not fresh.project:
                    self._suggest_cache[chat_id] = (chat.revision, None)
        finally:
            with self.lock:
                self._suggest_pending.discard(chat_id)
                # If the chat changed while the request ran, schedule one fresh
                # pass for the new revision. This also covers a restart where
                # the first poll arrived before the original worker finished.
                fresh = self.store.get(chat_id)
                needed = (not self.closing and fresh is not None and not fresh.project
                          and not self.turns.get(chat_id)
                          and self._suggest_cache.get(chat_id, (None, None))[0] != fresh.revision)
            if needed:
                self.start_project_suggestion(chat_id)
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
        self.ticket_queue.stop()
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
                if worker.ident is not None:
                    worker.join(max(0, deadline - time.monotonic()))
                else:
                    self.title_workers.discard(worker)
        if self.mcp:
            self.mcp.stop()

    def controls(self, key=''):
        with self.lock:
            policies = self.policies(key)
            return dict(controls(self), shell=policies['shell'], mcpPolicy=policies['mcp'], policies=policies)

    def state(self, key, known, *, include_models=False):
        with self.lock:
            rows = self.store.db.read("""SELECT id,title,revision,project,model,turn AS unread,
                CASE WHEN messages IN ('[]','') THEN 0 ELSE 1 END AS has_messages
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
                        data['roundLimit'] = dict(limit=last['round_limit'], revision=chat.revision,
                                            decision=last.get('round_decision') or
                                            f"legacy:{chat.id}:{len(chat.messages) - 1}:{last['round_limit']}")
                data['nextRounds'] = self.cfg.llm.max_tool_rounds
        # Project suggestions are best-effort background work. Polling only
        # reads the cache and schedules a missing pass; a slow or broken
        # provider must never make a chat unloadable or block Stop.
        if key:
            row = next((r for r in rows if r['id'] == key), None)
            with self.lock:
                cached = self._suggest_cache.get(key)
                running = key in self.turns or key in self._suggest_pending
            sug = cached[1] if row and cached and cached[0] == row['revision'] else None
            if row and row['has_messages'] and not row['project'] and not running and sug:
                data['projectSuggestion'] = {'project': sug['project'], 'confidence': sug['confidence'], 'reason': sug.get('reason',''), 'auto': sug.get('auto', False), 'new': sug.get('new', False)}
            elif (row and row['has_messages'] and not row['project'] and not running
                  and not data.get('error') and (cached is None or cached[0] != row['revision'])):
                self.start_project_suggestion(key)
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
        if body.get('op') == 'app':
            return app_actions(self, body)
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
                        decision = last.get('round_decision') or f"legacy:{chat.id}:{len(chat.messages) - 1}:{last.get('round_limit')}"
                        valid = (decision == body.get('decision') if 'decision' in body
                                 else chat.revision == body.get('revision'))
                        if not valid or not last.get('round_limit') or last.get('limit_dismissed'):
                            raise HTTPException(409, 'This decision is no longer available')
                        if body['op'] == 'continue_rounds':
                            return self.launch(chat, 'Continue the previous task from the last result. '
                                               'Do not repeat completed actions. Respond in the original language.')
                        last['limit_dismissed'] = True
                        self.store.save(chat)
                        return {}
                if body['op'] == 'stop':
                    turn = self.turns.get(body.get('id'))
                    if not turn:
                        return {}  # already ended; a repeated Stop is safe
                    if turn.prefix != body.get('turn'):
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
                    self._suggest_cache.pop(key, None)
                    if key and proj:
                        db = self.store.db
                        try:
                            db.add_project(proj, create_under=self.cfg.projects_dir)
                        except ValueError as exc:
                            # A name that cannot be created must not silently
                            # strand the chat; report it instead of pretending.
                            raise HTTPException(400, str(exc))
                        with self.store.turn_lock(key):
                            chat = self.chat(key)
                            chat.project = proj
                            self.store.save(chat)
                    return {}
                if body["op"] == "project_assign":
                    key = body.get("id","")
                    proj = body.get("project","")
                    self._suggest_cache.pop(key, None)
                    if key and proj:
                        with self.store.turn_lock(key):
                            chat = self.chat(key)
                            chat.project = proj
                            self.store.save(chat)
                    return {}
                if body["op"] == "project_suggestion_dismiss":
                    key = body.get("id","")
                    proj = body.get("project","")
                    self._suggest_cache.pop(key, None)
                    if key and proj:
                        with self.store.turn_lock(key):
                            chat = self.chat(key)
                            ignored = dict(chat.project_ignored or {})
                            ignored[proj] = True
                            chat.project_ignored = ignored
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
                                        everywhere=remember == 'global',
                                        permission_chat_id=turn.permission_chat_id)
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
                'active_models': len(self.ticket_queue.active_model_uses),
                'active_tickets': len(self.ticket_queue.claims)}

    def queue_config_get(self):
        return web_controls.queue_config(self)

    def queue_config_set(self, body: dict):
        """Validate and persist queue settings before applying them live."""
        queue = self.cfg.queue
        start_hour = int(body.get('start_hour', queue.start_hour))
        end_hour = int(body.get('end_hour', queue.end_hour))
        poll_interval = float(body.get('poll_interval', queue.poll_interval))
        claim_timeout = float(body.get('claim_timeout', queue.claim_timeout))
        if not 0 <= start_hour <= 23 or not 0 <= end_hour <= 23:
            raise ValueError('queue hours must be between 0 and 23')
        if not math.isfinite(poll_interval) or poll_interval < 1.0:
            raise ValueError('queue.poll_interval must be at least 1 second')
        if not math.isfinite(claim_timeout) or claim_timeout < 0:
            raise ValueError('queue.claim_timeout must not be negative')
        enabled = bool(body['enabled']) if 'enabled' in body else queue.enabled
        new_queue = replace(queue, enabled=enabled, start_hour=start_hour,
                            end_hour=end_hour, poll_interval=poll_interval,
                            claim_timeout=claim_timeout)
        save_queue_settings(self.cfg.config_path, new_queue)
        with self.lock:
            with self.ticket_queue.lock:
                self.cfg.queue = new_queue
                self.ticket_queue.work_start, self.ticket_queue.work_end = start_hour, end_hour
                self.ticket_queue.poll_interval = poll_interval
                if not enabled:
                    self.ticket_queue.stop()
                self._reclaim_stale_tickets_locked()
        return self.queue_config_get()

    def queue_control(self, action: str, cancel_current: bool = False):
        """Start/pause the scheduler and optionally cancel active ticket turns."""
        turns = []
        with self.lock:
            if action == 'start':
                self._reclaim_stale_tickets_locked()
            with self.ticket_queue.lock:
                if action == 'start':
                    self.ticket_queue.start(allow_outside_window=True)
                elif action == 'stop':
                    self.ticket_queue.stop(cancel_current=cancel_current)
                    if cancel_current:
                        turns = list(self._ticket_turns.values())
                else:
                    raise ValueError('Unknown queue action')
                status = self._queue_status_locked()
        # Agent finalizers need self.lock; never join while holding it.
        for turn in turns:
            turn.stop()
            turn.worker.join()
        return status

    def queue_worker_tick(self):
        """Claim and launch at most one ticket per project per scheduler tick."""
        started = []
        with self.lock:
            if self.closing or not self.cfg.queue.enabled or not self.ticket_queue.is_running():
                return started
            projects = sorted(self.store.db.projects())
            self._reclaim_stale_tickets_locked()
        for project in projects:
            ticket = self.ticket_queue.dispatch_one(project)
            if ticket is None:
                continue
            try:
                with self.lock:
                    if self.closing or not self.ticket_queue.is_running():
                        self._restore_ticket_claim(ticket.id, project)
                        break
                    chat = self.store.db.latest_in_project(project)
                    if chat is None:
                        chat = self.store.draft(ticket.effective_model)
                        chat.title, chat.project = f"ticket: {ticket.title}"[:48], project
                        self.store.save(chat)
                    if chat.id in self.turns:
                        self._restore_ticket_claim(ticket.id, project)
                        continue
                    prompt = (f'Process project ticket {ticket.id} titled "{ticket.title}".\n'
                              f'{ticket.description}'.strip())
                    # launch registers the actual LiveTurn and chat claim before
                    # starting the thread. Do not hold self.lock while starting:
                    # a fast finalizer needs that same lock to finish the claim.
                    self.ticket_claims[chat.id] = ticket
                try:
                    result = self.launch(chat, prompt, model=ticket.effective_model,
                                         ticket=ticket)
                except Exception:
                    logging.exception('queue could not start ticket %s', ticket.id)
                    self._restore_ticket_claim(ticket.id, project)
                    continue
                with self.lock:
                    if result is not None:
                        started.append({'project': project, 'id': ticket.id, 'chat': chat.id})
                break
            except Exception:
                logging.exception('queue worker tick failed for %s', project)
                self._restore_ticket_claim(ticket.id, project)
        return started

    def _restore_ticket_claim(self, ticket_id, project):
        """Return a claim to ready when its turn could not be launched."""
        try:
            ticket = self.store.db.get_ticket(ticket_id, project)
            if ticket is not None and ticket.status == 'running':
                self.store.db.update_ticket_status(
                    ticket_id, project, 'ready', 'queue turn could not be started',
                    expected_status='running')
            with self.lock:
                self._ticket_turns.pop(ticket_id, None)
                for chat_id, claimed in list(self.ticket_claims.items()):
                    if claimed.id == ticket_id:
                        self.ticket_claims.pop(chat_id, None)
            if ticket is not None:
                self.ticket_queue.release(ticket, getattr(ticket, 'effective_model', ''))
        except Exception:
            logging.exception('could not restore ticket %s', ticket_id)

    def reclaim_stale_tickets(self):
        with self.lock:
            return self._reclaim_stale_tickets_locked()

    def _reclaim_stale_tickets_locked(self):
        """Recover stale rows; caller must hold ``self.lock``."""
        timeout = self.cfg.queue.claim_timeout
        if timeout <= 0:
            return []
        for ticket in list(self.ticket_queue.claims.values()):
            try:
                self.store.db.touch_ticket(ticket)
            except Exception:
                logging.exception('could not refresh ticket claim %s', ticket.id)
        # Live claims registered in either map are never reclaimed, whatever
        # their timestamps say: a long turn must survive any small
        # claim_timeout, whether or not touch_ticket reached it in time.
        live = {claimed.id for claimed in list(self.ticket_queue.claims.values())}
        live.update(claimed.id for claimed in self.ticket_claims.values())
        recovered = self.store.db.reclaim_stale_tickets(timeout, tuple(live))
        if recovered:
            self.ticket_queue.forget_claims([ticket.id for ticket in recovered])
            for ticket in recovered:
                turn = self._ticket_turns.pop(ticket.id, None)
                for chat_id, claimed in list(self.ticket_claims.items()):
                    if claimed.id == ticket.id:
                        self.ticket_claims.pop(chat_id, None)
                if turn is not None:
                    turn.stop()
        return recovered

    def _queue_worker_loop(self):
        while not self._queue_stop.wait(max(1.0, float(self.cfg.queue.poll_interval))):
            try:
                self.queue_worker_tick()
            except Exception:
                logging.exception('queue worker tick failed')

    def release_ticket_claim(self, chat_id, error=None, cancelled=False):
        """Finalize a ticket and release its model ownership exactly once.

        Keep the chat claim registered until the database transition and model
        release complete, so observers never see an empty chat map with a live
        exclusive-model lock.
        """
        with self.lock:
            ticket = self.ticket_claims.get(chat_id)
            if ticket is None:
                return
            if error is None and not cancelled:
                updated = self.store.db.update_ticket_status(
                    ticket.id, ticket.project, 'review', expected_status='running')
            else:
                updated = self.store.db.update_ticket_status(
                    ticket.id, ticket.project, 'ready', 'queue turn stopped or failed',
                    expected_status='running')
            if updated is None:
                current = self.store.db.get_ticket(ticket.id, ticket.project)
                if current is None or current.status != 'running':
                    # Already finalized or manually transitioned: release this
                    # exact claim without overwriting the newer state.
                    self.ticket_claims.pop(chat_id, None)
                    self._ticket_turns.pop(ticket.id, None)
                    self.ticket_queue.release(ticket, getattr(ticket, 'effective_model', ''))
                    return
            self.ticket_queue.release(ticket, getattr(ticket, 'effective_model', ''))
            self.ticket_claims.pop(chat_id, None)
            self._ticket_turns.pop(ticket.id, None)


class ControlledErrorMiddleware:
    """Return a controlled response instead of an opaque server exception."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        started = False

        async def send_wrapper(message):
            nonlocal started
            if message['type'] == 'http.response.start':
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if started:
                raise
            logging.exception('Unhandled HTTP request failure')
            if scope.get('path') == '/api':
                response = JSONResponse({
                    'error': 'Axiomant could not complete this request. Your chat is still available; please try again.',
                    'retry': True,
                }, status_code=503, headers={'Cache-Control': 'no-store'})
            else:
                response = PlainTextResponse(
                    'Axiomant could not complete this request. Please try again.',
                    status_code=503,
                )
            await response(scope, receive, send)


def create_app(workspace, token):
    if len(token) < 32 or not token.isascii() or not token.isprintable() or ' ' in token:
        raise ValueError("Set AXIOMANT_WEB_TOKEN to a random token of at least 32 ASCII characters")

    def authenticate(request):
        if not secrets.compare_digest(request.headers.get("authorization", "").encode(),
                                      f"Bearer {token}".encode()):
            raise HTTPException(401, "Invalid access token")

    def release_info():
        """When the running release was activated, read from the deploy
        layout (~/axiomant-ops/current). Absent outside deployments."""
        try:
            current = Path.home() / 'axiomant-ops' / 'current'
            if not current.exists():
                return {}
            activated = current / 'activated'
            info = {'deployed': activated.stat().st_mtime if activated.exists()
                    else current.stat().st_mtime}
            built = (current / 'built')
            if built.exists():
                sha = built.read_text().strip()
                if re.fullmatch(r'[0-9a-f]{7,40}', sha):
                    info['sha'] = sha[:12]
            return info
        except OSError:
            return {}

    async def release(request):
        # Public on purpose: the login gate shows the deploy time before any
        # token exists. It exposes nothing but a timestamp and a commit prefix.
        return JSONResponse(release_info(), headers={'Cache-Control': 'no-store'})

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

    async def download(request):
        # The token is the only addressing scheme: it must exist in app_state
        # and match the stored copy. No path or filename input reaches this.
        authenticate(request)
        token = request.path_params['token']
        try:
            path, meta = await run_in_threadpool(sharing.resolve, sharing.shares_dir(workspace.cfg.files_dir),
                                                 workspace.store.db, token)
        except (ValueError, OSError):
            raise HTTPException(404) from None
        # RFC 6266: ASCII fallback plus UTF-8 name for modern browsers.
        safe = re.sub(r'[^\w .()\[\]-]', '_', str(meta.get('name') or 'download'))[:180].strip() or 'download'
        quoted = urllib.parse.quote(safe, safe='')
        return FileResponse(path, headers={
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
            'Content-Security-Policy': "default-src 'none'",
            'Content-Disposition': f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quoted}"})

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
            raise HTTPException(503, 'Cannot store attachment right now; please try again') from None
        return JSONResponse({'name': name}, headers={'Cache-Control': 'no-store'})

    async def cleanup_uploads():
        while True:
            try:
                await run_in_threadpool(uploads.cleanup, workspace.cfg.uploads_dir)
                await run_in_threadpool(sharing.cleanup, sharing.shares_dir(workspace.cfg.files_dir),
                                        workspace.store.db)
            except OSError:
                logging.exception('Upload cleanup failed')
            await asyncio.sleep(3600)

    async def api(request):
        try:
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
                    if len(buf) + len(chunk) > 2 * 1024 * 1024 + 64 * 1024:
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
        except HTTPException:
            raise
        except media.MediaError as exc:
            raise HTTPException(502, str(exc)) from exc
        except (ValueError, OverflowError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            # Keep the traceback in the server log, but do not expose provider
            # credentials or internal details to the browser.
            logging.exception('Unhandled API request failure')
            return JSONResponse({
                'error': 'Axiomant could not complete this request. Your chat is still available; please try again.',
                'retry': True,
            }, status_code=503, headers={'Cache-Control': 'no-store'})

    async def asset(request):
        name = request.url.path[1:] or "index.html"
        if name not in ("index.html", "app.js", "workspace.js", "workspace-boot.js", "references.js", "compact.js", "voice.js",
                         "style.css", "themes.css", "vendor/codemirror/codemirror.js",
                         "vendor/codemirror/codemirror.css", "vendor/codemirror/placeholder.js") and name not in APP_ASSETS:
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

    app = Starlette(lifespan=lifespan, routes=[Route('/health/live', health), Route('/health/ready', health),
                             Route('/release', release),
                             Route('/maintenance/drain', drain, methods=['POST']),
                             Route("/api", api, methods=["GET", "POST"]),
                             Route("/references/{key}", photo),
                             Route("/voice/{action}", audio, methods=["POST"]),
                             Route("/upload", upload, methods=["POST"]),
                             Route("/files/{name}", generated),
                             Route("/download/{token}", download), Route("/", asset),
                             Route("/vendor/{file:path}", asset), Route("/{file}", asset)])
    app.add_middleware(ControlledErrorMiddleware)
    return app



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
