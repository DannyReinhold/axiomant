import time

import pytest
from starlette.testclient import TestClient

from axiomant import shell_tool
from axiomant.cli import build_parser
from axiomant.config import AppConfig
from axiomant.web import Workspace, create_app

TOKEN = 'a' * 48
AUTH = {'Authorization': 'Bearer ' + TOKEN}


class Model:
    def stream_chat(self, messages, tools):
        if messages[-1]['role'] == 'user':
            yield 'thinking', 'considering'
            yield 'content', 'checking'
            yield 'tool_calls', [{'id': 'call1', 'function': {
                'name': shell_tool.tool_name(''), 'arguments': '{"command":"pwd"}'}}]
        else:
            yield 'content', 'finished'
        yield 'done', 'stop'


@pytest.fixture
def workspace(tmp_path):
    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders',
                    config_path=tmp_path / 'config.toml')
    cfg.reminders.enabled = False
    cfg.llm.model = 'test'
    cfg.shell.confirm = False
    cfg.ui.show_thinking = False
    ws = Workspace(cfg, Model())
    yield ws
    ws.close()


def test_entry_and_auth(workspace):
    assert build_parser().parse_args([]).command is None
    assert build_parser().parse_args(['web']).port == 8765
    with pytest.raises(ValueError):
        create_app(workspace, '')
    with TestClient(create_app(workspace, TOKEN)) as browser:
        assert 'Axiomant' in browser.get('/').text
        assert browser.get('/app.js').status_code == 200
        assert browser.get('/web.py').status_code == 404
        assert browser.get('/api').status_code == 401
        assert browser.post('/api', json={'prompt': 'test'}).status_code == 401
        assert browser.get('/api', headers=AUTH).json()['chats'] == []
        assert browser.post('/api', json=[], headers=AUTH).status_code == 400
        assert browser.post('/api', headers=AUTH, content=b'x'*140000).status_code == 413
        assert browser.get('/api?id=no', headers=AUTH).status_code == 404


@pytest.mark.parametrize('allow', [True, False])
def test_resume_and_decide(workspace, monkeypatch, allow):
    calls = []

    def fake_shell(command, **kwargs):
        calls.append(command)
        return dict(ok=True, command=command, returncode=0, duration=1, stdout='output')

    monkeypatch.setattr(shell_tool, 'run_shell', fake_shell)
    app = create_app(workspace, TOKEN)
    with TestClient(app, headers=AUTH) as laptop, TestClient(app, headers=AUTH) as phone:
        key = laptop.post('/api', json={'prompt': 'hello'}).json()['id']
        url = '/api?id=' + key
        for _ in range(100):
            state = phone.get(url).json()
            if state.get('approval'):
                break
            time.sleep(.02)
        assert not calls
        assert state['active'] == key
        assert state['items'][-1]['text'] == 'checking'
        assert state['approval']['label'].endswith('pwd')
        assert phone.post('/api', json={'prompt': 'another'}).status_code == 409
        assert phone.post('/api', json={'id': 'wrong', 'allow': True}).status_code == 409
        decision = {'id': state['approval']['id'], 'allow': allow}
        assert phone.post('/api', json=decision).status_code == 200
        assert phone.post('/api', json=decision).status_code == 409
        workspace.worker.join(3)
        assert calls == (['pwd'] if allow else [])
        state = phone.get(url).json()
        assert not state['active'] and not state['error']
        assert 'considering' not in str(state)
        assert state['items'][-2]['ok'] == allow
        assert state['items'][-1]['text'] == 'finished'
        assert workspace.store.get(key).messages[-1]['content'] == 'finished'
        assert 'items' not in phone.get(url + '&version=' + state['version']).json()


class Answer:
    def stream_chat(self, messages, tools):
        yield 'content', '## Result\n\n**ok** <script>bad()</script>\n\n|a|b|\n|-|-|\n|1|2|'
        yield 'done', 'stop'

    def close(self):
        pass


def wait_until(predicate):
    for _ in range(200):
        if predicate():
            return
        time.sleep(.02)
    pytest.fail('condition not met')


def test_background_reminders(workspace):
    workspace.client = Answer()
    workspace.cfg.reminders.enabled = True
    target = workspace.store.create('existing')
    store = workspace.dispatcher.store
    one = store.add('first', time.time()-20, target_session_id=target.id)
    two = store.add('second', time.time()-10, recurrence='1h')
    with TestClient(create_app(workspace, TOKEN)):
        # No requests at all; the application lifespan owns the scheduler.
        wait_until(lambda: store.get(one.id).status == 'FIRED' and
                   store.get(two.id).trigger_epoch() > time.time() and store.get(two.id).status == 'PENDING')
        assert len(workspace.store.list()) == 2
        assert store.get(one.id).last_session_id == target.id
        assert workspace.store.get(store.get(two.id).last_session_id).title.startswith('reminder:')
        messages = workspace.store.get(target.id).messages
        assert 'first' in messages[0]['content'] and messages[-1]['role'] == 'assistant'
    assert not workspace.dispatcher.thread.is_alive()


def test_busy_and_failed_reminder(workspace):
    class Broken:
        def stream_chat(self, *args):
            raise RuntimeError('private error')

    workspace.cfg.reminders.enabled = True
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        chat = browser.post('/api', json={'prompt':'wait for approval'}).json()['id']
        wait_until(lambda: workspace.state(chat, '')['approval'])
        reminder = workspace.dispatcher.store.add('event', time.time()-5)
        workspace.dispatch()
        assert workspace.dispatcher.store.get(reminder.id).status == 'PENDING'
        workspace.client = Broken()
        approval = workspace.state(chat, '')['approval']
        browser.post('/api', json={'id': approval['id'], 'allow':False})
        wait_until(lambda: workspace.dispatcher.store.get(reminder.id).status == 'FAILED')
        assert 'private error' not in browser.get('/api?controls').text


def test_controls(workspace, tmp_path, monkeypatch):
    from axiomant.catalog import ModelSpec
    workspace.cfg.llm.api_key = 'private-key'
    workspace.cfg.catalog = [ModelSpec(id='other', api_key='catalog-secret')]
    workspace.client = Answer()
    workspace.cfg.reminders.enabled = True
    monkeypatch.setattr('axiomant.web_controls.LLMClient', lambda cfg: Answer())
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        def action(op, **kwargs):
            return browser.post('/api', json={'op':op, **kwargs})
        info = browser.get('/api?controls')
        assert info.status_code == 200 and 'private-key' not in info.text and 'catalog-secret' not in info.text
        assert action('setting', id='shell.confirm', value='false').status_code == 400
        assert action('setting', id='llm.base_url', value='https://invalid').status_code == 400
        assert action('setting', id='reminders.poll_interval', value='nan').status_code == 400
        assert action('setting', id='ui.fold_tools', value='false').status_code == 200
        assert not workspace.cfg.ui.fold_tools and 'fold_tools' in workspace.cfg.config_path.read_text()
        assert action('model', id='catalog', value='other').status_code == 200
        assert workspace.cfg.llm.model == 'other'
        assert action('project', id='myproject', value=str(tmp_path)).status_code == 200
        key = browser.post('/api', json={'prompt':'hey','project':'myproject'}).json()['id']
        workspace.worker.join(3)
        assert workspace.store.get(key).project == 'myproject'
        result = browser.get('/api?id='+key).json()['items'][-1]['nodes']
        tags = [node[0] for node in result]
        assert 'table' in tags and 'strong' in tags and 'script' not in tags
        assert action('rename', id=key, value='new title').status_code == 200
        assert workspace.store.get(key).title == 'new title'
        assert action('schedule', id=key, value='later', trigger=str(time.time()+500), repeat='1d').status_code == 200
        record = browser.get('/api?controls').json()['reminders'][0]
        assert record['target'] == key and record['recurrence'] == '1d'
        assert action('cancel', id=record['id']).status_code == 200
        assert workspace.dispatcher.store.get(record['id']).status == 'CANCELLED'
        assert action('delete', id=key).status_code == 200
        assert not workspace.store.get(key)
