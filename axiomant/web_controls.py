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
from .reminders import parse_trigger_at
from .web_mcp import inventory, manage_mcp


EDITABLE = {s.key: s for s in SETTINGS if s.section in ('compaction', 'context', 'titles') or s.key in {
    'llm.temperature', 'llm.max_tokens', 'llm.max_tool_rounds', 'llm.request_timeout',
    'llm.supports_vision', 'llm.system_prompt', 'shell.timeout', 'shell.max_output_chars',
    'ui.show_thinking', 'ui.fold_thinking', 'ui.fold_tools', 'ui.markdown', 'reminders.poll_interval',
}}


def model_options(cfg):
    return [dict(id=m.id, name=m.name, provider=m.provider, context=m.context,
                 costIn=m.cost_in, costOut=m.cost_out, inputs=m.inputs,
                 mediaInputs=m.media_inputs, output=m.output, capabilities=m.capabilities, options=media_controls(m))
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
        enabled=cfg.reminders.enabled,
        reminders=[dict(id=r.id, status=r.status, prompt=r.prompt, trigger=r.trigger_at,
                        recurrence=r.recurrence, target=r.target_session_id, last=r.last_trigger_at,
                        result=r.last_session_id)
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


def manage(ws, body):
    op = body['op']
    key = body.get('id', '')
    # Title settings are structured JSON; all other controls keep string-only input.
    if op == 'setting' and key == 'titles':
        if not isinstance(body.get('value'), dict):
            raise HTTPException(400)
        configure(ws, op, key, body['value'], body.get('persist') is True)
        return {}
    if not all(isinstance(v, str) for k, v in body.items() if k != 'persist'):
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
        if key:
            ws.chat(key)
        ws.dispatcher.store.add(value, when, target_session_id=key, recurrence=body.get('repeat', '').strip())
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

def ticket_list(ws, project):
    db=ws.store.db
    tickets=db.list_tickets(project)
    return [{'id':t.id,'status':t.status,'priority':t.priority,'title':t.title} for t in tickets]


def queue_config(ws):
    cfg = ws.cfg.queue
    return {'enabled': bool(cfg.enabled), 'start_hour': int(cfg.start_hour),
            'end_hour': int(cfg.end_hour), 'poll_interval': float(cfg.poll_interval)}


def ticket_actions(ws, body):
    """Handle ticket/queue control actions posted from the web UI."""
    action = str(body.get('action', ''))
    if action == 'list':
        project = str(body.get('project', '')).strip()
        if not project:
            raise ValueError('project required')
        return {'tickets': ticket_list(ws, project)}
    if action == 'detail':
        t = ticket_detail(ws, str(body.get('tid', '')), str(body.get('project', '')))
        if t is None:
            raise HTTPException(404, 'Ticket not found')
        return {'ticket': t}
    if action == 'queue_status':
        return ws.queue_status()
    if action == 'queue_start' or action == 'queue_stop':
        return ws.queue_control(action[6:] if action.startswith('queue_') else action,
                                cancel_current=bool(body.get('cancel_current')))
    if action == 'queue_config_set':
        return ws.queue_config_set(body)
    if action == 'update_status':
        t = ws.store.db.update_ticket_status(str(body.get('tid', '')),
                                             str(body.get('project', '')),
                                             str(body.get('status', '')),
                                             body.get('blocked_reason'))
        if t is None:
            raise ValueError('Ticket not found')
        return {'ok': True, 'status': t.status}
    if action == 'update_description':
        t = ws.store.db.update_ticket_description(str(body.get('tid', '')),
                                                  str(body.get('project', '')),
                                                  str(body.get('description', '')))
        if t is None:
            raise ValueError('Ticket not found')
        return {'ok': True}
    raise ValueError('Unknown ticket action')


def ticket_detail(ws, ticket_id, project):
    t=ws.store.db.get_ticket(ticket_id, project)
    if not t:
        return None
    return {'id':t.id,'status':t.status,'title':t.title,'description':t.description,'priority':t.priority}
