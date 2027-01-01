"""Web slash commands. Only explicitly supported operations reach the runtime."""
from __future__ import annotations

import json

from starlette.exceptions import HTTPException

from .media import generator
from .agent import Agent, build_system_prompt
from .catalog import resolve_model
from .compaction import compact_history
from .context_tools import format_memory
from .database import Topic
from .storage import chat_to_markdown
from .web_controls import EDITABLE, manage
from .config_io import get_setting


def split(text):
    parts = text.split(maxsplit=1)
    return (parts[0].lower() if parts else '', parts[1].strip() if len(parts) > 1 else '')


def memory(db, arg, project, key):
    action, value = split(arg)
    if action in ('', 'list'):
        entries = db.list_memory(value, include_inactive=True, project=project)
        return '\n\n'.join(map(format_memory, entries)) or 'No memories'
    if action == 'add':
        name, _, content = value.partition(' ')
        if not content.strip():
            raise ValueError('Usage: /memory add <key> <content>')
        entry = db.add_memory(name, content, 'user', source_chat_id=key, project=project)
    elif action in ('show', 'get') and value:
        entry = db.get_memory(value, project=project)
    elif action in ('restore', 'remove', 'delete') and value:
        entry = db.set_memory_active(value, action == 'restore', project=project)
    else:
        raise ValueError('Usage: /memory list | add <key> <content> | show <key> | remove <id> | restore <id>')
    return format_memory(entry) if entry else 'Memory not found'


def topic(db, chat, arg):
    action, value = split(arg)
    if action in ('', 'list'):
        current = chat.topic if chat else ''
        return f'Current: {current or "none"}\n' + '\n'.join(t.prompt() for t in db.list_topics())
    if action in ('add', 'instructions'):
        name, _, text = value.partition(' ')
        item = db.get_topic(name)
        if action == 'add':
            item = item or Topic(name=name)
            if text:
                item.description = text
        elif item:
            item.instructions = text
        else:
            raise ValueError('Unknown topic')
        return db.save_topic(item).prompt()
    if action in ('delete', 'remove'):
        return 'Removed' if db.delete_topic(value) else 'Not found'
    item = db.get_topic(value if action in ('info', 'set') else arg)
    if action == 'info':
        return item.prompt() if item else 'Not found'
    if not chat or (not item and action != 'clear'):
        raise ValueError('Open a chat and choose a topic from /topic list')
    db.set_chat_topic(chat.id, '' if action == 'clear' else item.name, source='user')
    return 'Topic updated'


def command(ws, body):
    if not all(isinstance(v, str) for v in body.values()):
        raise HTTPException(400)
    cmd, arg = split(body.get('value', ''))
    sub, rest = split(arg)
    cfg, store = ws.cfg, ws.store
    db = store.db
    key = body.get('id', '')
    chat = ws.chat(key) if key else None
    project = chat.project if chat else body.get('project', '')
    if project and project not in db.projects():
        raise ValueError('Unknown project')
    if ((key in ws.turns and cmd in ('/compact', '/topic')) or
            (ws.turns and cmd in ('/thinking', '/system', '/context') and (arg or cmd == '/thinking'))):
        raise HTTPException(409, 'Wait for the current turn to finish')
    if cmd == '/tools':
        cfg = ws.turn_config(chat) if chat else cfg
        tools = Agent(cfg, store, ws.client, mcp=ws.mcp, reminder_store=ws.dispatcher.store).tools(include_hidden=True)
        return dict(text='\n'.join(t['function']['name'] for t in tools) or 'No tools')
    if cmd == '/chats':
        return dict(chats=[dict(id=r['id'], title=r['title'], project=r['project']) for r in
                           db.read('SELECT id,title,project FROM chats ORDER BY updated_at DESC')])
    if cmd in ('/use', '/delete'):
        target = store.get(arg) if arg else (chat if cmd == '/delete' else None)
        if not target:
            raise ValueError('Chat not found. Try /chats')
        return dict(select=target.id, project=target.project, delete=cmd == '/delete', title=target.title)
    if cmd == '/new':
        new = store.draft()
        # A chosen name is final; an unnamed chat keeps its fallback until it is summarised.
        new.project = project
        store.save(new)
        if arg and store.rename(new.id, arg[:60]) is None:
            raise ValueError("Chat not found")
        return dict(select=new.id, project=project)
    if cmd == '/project':
        if not arg:
            return dict(text=f'{project or "No project"}: {db.project_directory(project) if project else cfg.shell.working_dir or "default"}')
        if sub == 'add':
            name, separator, path = rest.partition(' ')
            path = path.strip()
            if len(path) > 1 and path[0] == path[-1] and path[0] in ('"', "'"):
                path = path[1:-1]
            scope = db.add_project(name, path) if separator else db.add_project(name, create_under=cfg.projects_dir)
        else:
            scope = '' if sub == 'off' else (rest if sub == 'use' else arg).lower()
            if scope:
                db.project_directory(scope)
        target = db.latest_in_project(scope)
        return dict(select=target.id if target else '', project=scope)
    if cmd == '/config':
        name, separator, value = rest.partition(' ')
        if sub not in ('set', 'get') or name not in EDITABLE:
            raise ValueError('Use /config to see editable settings')
        if sub == 'set':
            if not separator:
                raise ValueError('Usage: /config set <key> <value>')
            manage(ws, dict(op='setting', id=name, value=value))
        return dict(text=f'{name} = {get_setting(ws.cfg, name)}')
    if cmd == '/model' and arg:
        model = resolve_model(cfg.catalog, arg)
        return dict(promptModel=ws.turn_config(chat, model.id).llm.model)
    if cmd in ('/story', '/apps'):
        if not project:
            raise ValueError('Open a chat with an active project first')
        from .apps import AppService
        service = AppService(db)
        entities = service.list_entities(project)
        lines = [f'{e["id"]} [{e["entity_type"]}] {e["data"].get("name", "")}' for e in entities]
        return dict(text='\n'.join(lines) if lines else 'No story entries yet. Ask Axiomant to create a world, character, location or scene.')
    if cmd == '/memory':
        return dict(text=memory(db, arg, project, key))
    if cmd == '/topic':
        return dict(text=topic(db, chat, arg))
    if cmd == '/system':
        if arg:
            cfg.llm.system_prompt = arg
            return dict(text='System prompt updated for this server session')
        return dict(text=build_system_prompt(cfg, chat, store))
    if cmd == '/context':
        if arg:
            db.set_global_context(arg)
        return dict(text=db.get_global_context() or cfg.global_context or 'No global context')
    if cmd == '/thinking':
        if arg not in ('on', 'off', 'fold', ''):
            raise ValueError('Usage: /thinking [on|off|fold]')
        cfg.ui.show_thinking = arg != 'off' if arg else not cfg.ui.show_thinking
        cfg.ui.fold_thinking = arg == 'fold'
        return dict(text='Thinking: ' + (arg or ('on' if cfg.ui.show_thinking else 'off')))
    if cmd == '/reminders' and sub == 'cancel':
        manage(ws, dict(op='cancel', id=rest))
        return dict(text='Reminder cancelled')
    if cmd not in ('/rename', '/export', '/compact', '/history'):
        raise ValueError('Unknown command or invalid arguments. Try /help')
    if not chat:
        raise ValueError('Open a chat first')
    if cmd == '/rename':
        manage(ws, dict(op='rename', id=key, value=arg))
        return dict(text='Renamed chat')
    if cmd == '/export':
        md = arg == 'md' or arg.endswith('.md')
        return dict(filename=f'axiomant-{key}.{"md" if md else "json"}',
                    text=chat_to_markdown(chat) if md else json.dumps(chat.to_dict(), ensure_ascii=False, indent=2))
    if cmd == '/history':
        count = rest if sub == 'full' else arg
        if count and (not count.isdecimal() or len(count) > 9):
            raise ValueError('Usage: /history [full] [count]')
        if sub == 'full' and not count:
            return dict(text=chat_to_markdown(chat))
        chat.messages = chat.messages[-max(1, int(count or '10')):]
        return dict(text=chat_to_markdown(chat))
    if arg:
        raise ValueError('Usage: /compact')
    if not cfg.compaction.enabled:
        raise ValueError('Compaction disabled')
    with store.turn_lock(key):
        chat = ws.chat(key)
        cfg = ws.turn_config(chat)
        if generator(cfg):
            raise ValueError("Select a text model and send a message before compacting this chat")
        with ws.client_for(cfg) as client:
            if compact_history(cfg, chat, client):
                store.save(chat)
                return dict(text='Chat compacted')
    return dict(text='Nothing to compact yet')
