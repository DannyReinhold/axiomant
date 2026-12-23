import io
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rich.console import Console

from axiomant import shell_tool
from axiomant.agent import Agent, build_system_prompt
from axiomant.config import AppConfig, load_config
from axiomant.database import Database, SCHEMA
from axiomant.ui import InteractiveApp


@pytest.fixture
def app(tmp_path):
    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders')
    ui = InteractiveApp(cfg)
    ui.console = Console(file=io.StringIO(), width=150)
    ui.chat = ui.store.draft()
    return ui


def test_switch_resume_and_new(app, tmp_path):
    path = tmp_path / 'two words'
    path.mkdir()
    cmd = app._handle_command
    cmd(f'/project add Alpha "{path}"')
    assert app.chat.project == 'alpha'
    cmd('/rename first')
    first = app.chat.id
    cmd(f'/project add beta {tmp_path}')
    assert app.chat.id != first and app.chat.project == 'beta'
    cmd('/projects')
    assert 'beta *' in app.console.file.getvalue()
    cmd('/project alpha')
    assert app.chat.id == first
    cmd('/new separate')
    assert app.chat.project == 'alpha' and app.chat.id != first
    cmd('/project off')
    assert not app.chat.project
    cmd('/use ' + first)
    assert app.chat.project == 'alpha'
    assert Database(app.cfg.chat_dir).projects()['alpha'] == str(path.resolve())


def test_memory_history_and_prompt_isolation(app, tmp_path):
    db = app.store.db
    global_fact = db.add_memory('build', 'global-fact', 'user')
    cmd = app._handle_command
    cmd(f'/project add alpha {tmp_path}')
    cmd('/memory add build first-fact')
    first = db.get_memory('build', project='alpha')
    cmd('/memory add build second-fact')
    cmd(f'/project add beta {tmp_path}')
    cmd('/memory add build other-fact')
    cmd('/memory restore ' + first.id)
    assert not db.get_memory_by_id(first.id, project='beta')
    assert db.get_memory('build', project='alpha').content == 'second-fact'
    cmd('/project alpha')
    cmd('/memory restore ' + first.id)
    assert db.get_memory('build', project='beta').content == 'other-fact'
    assert db.get_memory('build').id == global_fact.id
    prompt = build_system_prompt(app.cfg, app.chat, app.store)
    assert 'first-fact' in prompt and str(tmp_path.resolve()) in prompt
    assert all(x not in prompt for x in ('second-fact', 'global-fact', 'other-fact'))
    app.cfg.memory_enabled = False
    assert 'first-fact' not in build_system_prompt(app.cfg, app.chat, app.store)


def test_agent_project_tools(app, tmp_path, monkeypatch):
    app._handle_command(f'/project add alpha {tmp_path}')
    app.cfg.shell.confirm = True
    agent = Agent(app.cfg, app.store, None, confirm_fn=lambda _: 'no')
    agent.chat = app.chat
    agent._renderer = Mock()
    args = json.dumps(dict(key='test', content='pytest', project='beta'))
    assert not agent._execute_tool('remember', args)[2]
    assert not app.store.db.list_memory(project='alpha')
    agent.confirm_fn = lambda _: 'yes'
    assert agent._execute_tool('remember', args)[2]
    fact = app.store.db.get_memory('test', project='alpha')
    assert fact.source_chat_id == app.chat.id and fact.source == 'chat'
    assert 'pytest' in agent._execute_tool('list_memory', '{}')[0]
    run = Mock(return_value=dict(ok=True, command='pwd', returncode=0, duration=0))
    monkeypatch.setattr(shell_tool, 'run_shell', run)
    agent._execute_tool(shell_tool.tool_name(app.cfg.shell.shell), '{"command":"pwd"}')
    assert run.call_args.kwargs['cwd'] == str(tmp_path.resolve())


def test_invalid_or_missing_directory_keeps_context(app, tmp_path):
    path = tmp_path / 'repo'
    path.mkdir()
    cmd = app._handle_command
    cmd(f'/project add alpha {path}')
    cmd('/project off')
    path.rmdir()
    for action in ('alpha', 'unknown', f'add beta {path}', f'add alpha {tmp_path}'):
        cmd('/project ' + action)
        assert not app.chat.project
    assert app.store.db.projects() == {'alpha': str(path)}


def test_legacy_sqlite_upgrade(tmp_path):
    with sqlite3.connect(tmp_path / 'axiomant.sqlite3') as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO chats(id,title,created_at,updated_at,messages) VALUES('a','a',0,0,'[]')")
        conn.execute("INSERT INTO memory(id,key,content,source,created_at,updated_at) "
                     "VALUES('b','key','legacy','user','','')")
    conn.close()
    db = Database(tmp_path)
    assert db.get_chat('a').project == ''
    assert db.get_memory('key').content == 'legacy'


def test_create_project_in_configured_base(app, tmp_path):
    config = tmp_path / 'config.toml'
    args = SimpleNamespace(config=config)
    assert load_config(args).projects_dir == Path.home() / 'axiomant' / 'projects'
    config.write_text('[projects]\nbase_dir = "my workspace/projects"\n')
    app.cfg.projects_dir = load_config(args).projects_dir
    base = tmp_path / 'my workspace' / 'projects'
    assert not base.exists()
    app._handle_command('/project add MyApp')
    assert app.chat.project == 'myapp'
    assert (base / 'myapp').is_dir()
    assert app.store.db.project_directory('myapp') == str((base / 'myapp').resolve())
    app.cfg.projects_dir = tmp_path / 'other'
    app._handle_command('/project add myapp')
    assert not app.cfg.projects_dir.exists()


def test_directory_collision_rolls_back_registration(app, tmp_path):
    db = app.store.db
    existing = tmp_path / 'existing'
    existing.mkdir()
    (existing / 'keep').write_text('safe')
    with pytest.raises(ValueError, match='already exists'):
        db.add_project('existing', create_under=tmp_path)
    assert (existing / 'keep').read_text() == 'safe'
    assert not db.projects()
    assert db.add_project('existing', str(existing)) == 'existing'
