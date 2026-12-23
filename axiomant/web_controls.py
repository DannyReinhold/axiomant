"""Authenticated workspace management. Credentials and endpoints stay server-side."""
from copy import deepcopy
import math
import time

from starlette.exceptions import HTTPException

from .catalog import apply_spec, missing_key_warning, save_selected_id
from .config_io import SETTINGS, get_setting, apply_setting, save_setting
from .llm import LLMClient
from .reminders import parse_trigger_at


EDITABLE = {s.key: s for s in SETTINGS if s.section in ('compaction', 'context', 'options') or s.key in {
    'llm.temperature', 'llm.max_tokens', 'llm.max_tool_rounds', 'llm.request_timeout',
    'llm.supports_vision', 'llm.system_prompt', 'shell.timeout', 'shell.max_output_chars',
    'ui.show_thinking', 'ui.fold_thinking', 'ui.fold_tools', 'ui.markdown', 'reminders.poll_interval',
}}


def controls(ws):
    cfg = ws.cfg
    return dict(
        model=cfg.llm.model,
        models=[dict(id=m.id, name=m.name, provider=m.provider, context=m.context) for m in cfg.catalog],
        settings=[dict(key=k, kind=s.kind, help=s.help, value=get_setting(cfg, k))
                  for k, s in EDITABLE.items()],
        projects=ws.store.db.projects(),
        enabled=cfg.reminders.enabled,
        reminders=[dict(id=r.id, status=r.status, prompt=r.prompt, trigger=r.trigger_at,
                        recurrence=r.recurrence, target=r.target_session_id, last=r.last_trigger_at,
                        result=r.last_session_id)
                   for r in ws.dispatcher.store.list()],
    )


def configure(ws, op, key, value, persist):
    cfg = deepcopy(ws.cfg)
    if op == 'model':
        if key == 'endpoint':
            if not value:
                raise ValueError('Model ID required')
            cfg.llm.model = value
            cfg.selected = None
        else:
            model = next((m for m in cfg.catalog if m.id == value), None)
            if model is None:
                raise ValueError('Unknown catalog model')
            warning = missing_key_warning(model)
            if warning:
                raise ValueError(warning)
            apply_spec(cfg.llm, model)
            cfg.selected = model
    else:
        if key not in EDITABLE:
            raise ValueError('Setting not available')
        value = apply_setting(cfg, key, value)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError('Enter a finite number')
    replace = op == 'model' or key.startswith('llm.')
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
    if not all(isinstance(v, str) for k, v in body.items() if k != 'persist'):
        raise HTTPException(400)
    op = body['op']
    key = body.get('id', '')
    value = body.get('value', '').strip()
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
    elif op == 'project':
        if not value:
            raise ValueError('Directory required')
        return dict(project=ws.store.db.add_project(key, value))
    elif op in ('model', 'setting', 'rename', 'delete'):
        if ws.turn:
            raise HTTPException(409, 'Wait for the current turn to finish')
        if op in ('model', 'setting'):
            configure(ws, op, key, value, body.get('persist') is True)
        else:
            ws.chat(key)
            with ws.store.turn_lock(key):
                chat = ws.chat(key)
                if op == 'delete':
                    ws.store.delete(key)
                    ws.errors.pop(key, None)
                elif value:
                    chat.title = value[:200]
                    ws.store.save(chat)
                else:
                    raise ValueError('Enter a title')
    else:
        raise HTTPException(400)
    return {}
