"""Authenticated workspace management. Credentials and endpoints stay server-side."""
from copy import deepcopy
import math
import time

from starlette.exceptions import HTTPException

from .catalog import apply_spec, missing_key_warning, save_selected_id
from .config_io import (SETTINGS, _BY_KEY, _validate, apply_title_settings,
                        get_setting, apply_setting, save_setting, save_title_settings)
from .llm import LLMClient
from .media_options import controls as media_controls
from . import sharing
from .database import FUTURE_PERMISSIONS
from .reminders import parse_trigger_at
from .web_mcp import inventory, manage_mcp
from .web_apps import app_actions


EDITABLE = {s.key: s for s in SETTINGS if s.section in ('compaction', 'context', 'titles', 'queue', 'tool_discovery') or s.key in {
    'llm.temperature', 'llm.max_tokens', 'llm.max_tool_rounds', 'llm.request_timeout',
    'llm.supports_vision', 'llm.system_prompt', 'shell.timeout', 'shell.max_output_chars',
    'ui.show_thinking', 'ui.fold_thinking', 'ui.fold_tools', 'ui.markdown', 'reminders.poll_interval',
}}


def model_options(cfg):
    return [dict(id=m.id, name=m.name, provider=m.provider, context=m.context,
                 costIn=m.cost_in, costOut=m.cost_out, inputs=m.inputs,
                 mediaInputs=m.media_inputs, output=m.output, capabilities=m.capabilities,
                 toolProfile=m.tool_profile, options=media_controls(m))
            for m in cfg.catalog if m.enabled]


def controls(ws):
    cfg = ws.cfg
    return dict(
        project_auto=dict(enabled=cfg.project_auto.enabled, mode=cfg.project_auto.mode, create_new=cfg.project_auto.create_new, confidence_auto=cfg.project_auto.confidence_auto, confidence_suggest=cfg.project_auto.confidence_suggest),
        model=cfg.llm.model, mcp=inventory(ws),
        models=model_options(cfg),
        settings=[dict(key=k, kind=s.kind, help=s.help, value=get_setting(cfg, k))
                  for k, s in EDITABLE.items()],
        projects=ws.store.db.projects(), projectBase=str(cfg.projects_dir),
        shares=sharing.list_shares(sharing.shares_dir(cfg.files_dir), ws.store.db),
        enabled=cfg.reminders.enabled,
        futurePermissions=list(FUTURE_PERMISSIONS),
        reminders=[dict(id=r.id, status=r.status, prompt=r.prompt, trigger=r.trigger_at,
                        recurrence=r.recurrence, target=r.target_session_id, last=r.last_trigger_at,
                        result=r.last_session_id, source=r.source_session_id,
                        future=r.future_permissions, approved=r.approved_permissions)
                   for r in ws.dispatcher.store.list()],
    )


def model_config(base, model_id, *, endpoint=False):
    """Resolve credentials and provider-specific options on an isolated copy."""
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError('Model ID required')
    cfg = deepcopy(base)
    if endpoint:
        if any(m.id in (cfg.llm.model, model_id) and m.output != 'text' for m in cfg.catalog):
            raise ValueError('Switch to or from a media provider using the catalog')
        cfg.llm.model = model_id
        cfg.selected = None
    else:
        model = next((m for m in cfg.catalog if m.id == model_id and m.enabled), None)
        if model is None:
            raise ValueError('Model unavailable. Choose a different model for this prompt.')
        warning = missing_key_warning(model)
        if warning:
            raise ValueError(warning)
        apply_spec(cfg.llm, model)
        cfg.selected = model
    return cfg


def configure(ws, op, key, value, persist):
    if op == 'model':
        cfg = model_config(ws.cfg, value, endpoint=key == 'endpoint')
    else:
        if key == 'titles':
            cfg = deepcopy(ws.cfg)
            apply_title_settings(cfg, value)
            save_title_settings(cfg.config_path, value)
            ws.cfg = cfg
            return {}
        if key not in EDITABLE:
            raise ValueError('Setting not available')
        cfg = deepcopy(ws.cfg)
        value = apply_setting(cfg, key, value)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError('Enter a finite number')
    replace = op == 'model' or (key.startswith('llm.') and key != 'llm.max_tool_rounds')
    if spec := _BY_KEY.get(key):
        if key == 'titles.model' and str(value).strip() and get_setting(cfg, 'titles.mode') == 'never':
            raise ValueError('Set the update interval before choosing a title model')
        if key == 'titles.mode' and str(value).lower() == 'never' and get_setting(cfg, 'titles.model'):
            raise ValueError("Pick the chat's own model as the title model first")
        _validate(spec, value, cfg)
    client = LLMClient(cfg.llm) if replace else ws.client
    try:
        if op == 'setting':
            save_setting(cfg.config_path, EDITABLE[key], value)
        elif persist and cfg.selected:
            save_selected_id(cfg.selected.id)
    except Exception:
        if replace:
            client.close()
        raise
    previous = ws.client
    ws.cfg, ws.client = cfg, client
    if replace:
        previous.close()
    if key == 'reminders.poll_interval':
        ws.dispatcher.interval = value
        ws.dispatcher.wake.set()
    if key.startswith('queue.'):
        # The queue worker reads its window and interval from the live config
        # copy; refresh the dispatcher view so changes take effect at once.
        with ws.ticket_queue.lock:
            ws.ticket_queue.work_start = cfg.queue.start_hour
            ws.ticket_queue.work_end = cfg.queue.end_hour
            ws.ticket_queue.poll_interval = cfg.queue.poll_interval


def manage(ws, body):
    op = body['op']
    key = body.get('id', '')
    # Title settings are structured JSON; all other controls keep string-only input.
    if op == 'setting' and key == 'titles':
        if not isinstance(body.get('value'), dict):
            raise HTTPException(400)
        configure(ws, op, key, body['value'], body.get('persist') is True)
        return {}
    if not all(isinstance(v, str) or (k in ('requested', 'approved') and isinstance(v, list))
               for k, v in body.items() if k != 'persist'):
        raise HTTPException(400)
    value = body.get('value', '').strip()
    if op == 'mcp':
        return manage_mcp(ws, body)
    if op == 'schedule':
        if not ws.cfg.reminders.enabled:
            raise ValueError('Reminders disabled on this server')
        when = parse_trigger_at(body.get('trigger'))
        if not value or when <= time.time():
            raise ValueError('Enter a prompt and a future time')
        source = body.get('source', '')
        if source:
            ws.chat(source)
        elif key:
            source = key
            ws.chat(key)
        requested = body.get('requested', [])
        if not isinstance(requested, list) or not all(isinstance(k, str) for k in requested):
            raise ValueError('Future permission requests must be a list of category names')
        unknown = sorted(set(requested) - set(FUTURE_PERMISSIONS))
        if unknown:
            raise ValueError('Unsupported future permission(s): ' + ', '.join(unknown))
        approved = body.get('approved', [])
        if not isinstance(approved, list) or not all(isinstance(k, str) for k in approved):
            raise ValueError('Approved future permissions must be a list of category names')
        if not set(approved) <= set(requested):
            raise ValueError('Approved future permissions must be a subset of the request')
        unavailable = sorted({k for k in approved
                              if ws.policy(k, source)['locked'] or not ws.policy(k, source)['enabled']})
        if unavailable:
            raise ValueError('Future permissions are unavailable: ' + ', '.join(unavailable))
        # The model's request is only a hint. Persist only the subset explicitly
        # confirmed by the user; this does not change the chat's saved policy.
        ws.dispatcher.store.add(
            value, when, target_session_id=key, recurrence=body.get('repeat', '').strip(),
            source_session_id=source, future_permissions=requested,
            approved_permissions=approved)
        ws.dispatcher.wake.set()
    elif op == 'cancel':
        cancelled = ws.dispatcher.store.cancel(key)
        if not cancelled or cancelled.status != 'CANCELLED':
            raise HTTPException(409, 'Reminder is no longer pending')
    elif op == 'create_project':
        if value:
            raise ValueError('New projects use the configured base directory')
        return dict(project=ws.store.db.add_project(key, create_under=ws.cfg.projects_dir))
    elif op == 'project':
        if not value:
            raise ValueError('Directory required')
        return dict(project=ws.store.db.add_project(key, value))
    elif op in ('model', 'setting', 'rename', 'delete'):
        if (ws.turns if op in ('model', 'setting') else key in ws.turns):
            raise HTTPException(409, 'Wait for the current turn to finish')
        if op in ('model', 'setting'):
            configure(ws, op, key, value, body.get('persist') is True)
        else:
            ws.chat(key)
            with ws.store.turn_lock(key):
                ws.chat(key)
                if op == 'delete':
                    ws.store.delete(key)
                    ws.errors.pop(key, None)
                elif value:
                    ws.store.rename(key, value[:200])
                else:
                    raise ValueError('Enter a title')
    else:
        raise HTTPException(400)
    return {}

TICKET_STATUSES = ('draft', 'ready', 'running', 'review', 'done', 'needs-human', 'blocked')

# Statuses the UI may set manually. 'running' belongs to the queue worker
# (exclusive-model claims); manual transitions into it are rejected.
MANUAL_STATUSES = ('draft', 'ready', 'review', 'done', 'needs-human', 'blocked')


def ticket_list(ws, project, status=None):
    db = ws.store.db
    if status and status not in TICKET_STATUSES:
        raise ValueError('Unknown ticket status')
    tickets = db.list_tickets(project, status=status)
    return [dict(t.to_dict()) for t in tickets]


def queue_config(ws):
    cfg = ws.cfg.queue
    return {'enabled': bool(cfg.enabled), 'start_hour': int(cfg.start_hour),
            'end_hour': int(cfg.end_hour), 'poll_interval': float(cfg.poll_interval),
            'claim_timeout': float(cfg.claim_timeout)}


def queue_status(ws):
    """Full queue picture for the UI: config, live status, in-window flag."""
    with ws.ticket_queue.lock:
        status = ws._queue_status_locked()
    status.update(window_open=ws.ticket_queue.is_queue_window(),
                  config=queue_config(ws))
    return status


def ticket_actions(ws, body):
    """Handle ticket/queue control actions posted from the web UI.

    Locking: queue start/stop/config swap shared state with the worker, so
    they run under the workspace lock. Everything else touches only the
    SQLite layer (own transactions) and the dispatcher lock, and must never
    queue behind a busy worker tick.
    """
    action = str(body.get('action', ''))
    if action == 'list':
        project = str(body.get('project', '')).strip()
        if not project:
            raise ValueError('project required')
        return {'tickets': ticket_list(ws, project, body.get('status'))}
    if action == 'detail':
        t = ticket_detail(ws, str(body.get('tid', '')), str(body.get('project', '')))
        if t is None:
            raise HTTPException(404, 'Ticket not found')
        return {'ticket': t}
    if action == 'queue_status':
        return queue_status(ws)
    if action in ('queue_start', 'queue_stop'):
        # Never hold ws.lock while queue_control joins cancelled agent turns.
        return ws.queue_control(action[len('queue_'):],
                                cancel_current=bool(body.get('cancel_current')))
    if action == 'queue_config_set':
        return ws.queue_config_set(body)
    if action == 'update_status':
        tid = str(body.get('tid', ''))
        project = str(body.get('project', ''))
        status = str(body.get('status', ''))
        if status not in MANUAL_STATUSES:
            raise ValueError(f'Manual status changes to {status!r} are not allowed')
        _release_manual_claim(ws, tid, project, status)
        t = ws.store.db.update_ticket_status(tid, project, status,
                                             body.get('blocked_reason'))
        if t is None:
            raise HTTPException(404, 'Ticket not found')
        return {'ok': True, 'status': t.status}
    if action == 'update_description':
        t = ws.store.db.update_ticket_description(str(body.get('tid', '')),
                                                  str(body.get('project', '')),
                                                  str(body.get('description', '')))
        if t is None:
            raise HTTPException(404, 'Ticket not found')
        return {'ok': True}
    if action == 'create':
        title = str(body.get('title', '')).strip()
        if not title:
            raise ValueError('Ticket title required')
        project = str(body.get('project', '')).strip()
        if not project:
            raise ValueError('project required')
        t = ws.store.db.create_ticket(project, title,
                                      str(body.get('description', '')),
                                      int(body.get('priority', 0)),
                                      str(body.get('model_hint', '')).strip() or None,
                                      created_by='web')
        return {'ok': True, 'ticket': dict(t.to_dict())}
    raise ValueError('Unknown ticket action')


def _release_manual_claim(ws, tid, project, status):
    """Reject manual edits while a queue turn still owns the ticket."""
    with ws.lock:
        turn = getattr(ws, '_ticket_turns', {}).get(tid)
        claimed = any(t.id == tid for t in ws.ticket_queue.claims.values())
    if turn is not None or claimed:
        raise ValueError('Cannot manually change a running ticket; stop its queue turn first')


def ticket_detail(ws, ticket_id, project):
    t = ws.store.db.get_ticket(ticket_id, project)
    if not t:
        return None
    return dict(t.to_dict())
