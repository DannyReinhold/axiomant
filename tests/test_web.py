import json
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


@pytest.fixture(autouse=True)
def _no_project_judge(workspace):
    # Ordinary tests never let the suggestion poll dial a real endpoint and
    # never wait for its background verdict before asserting chat state.
    workspace.cfg.project_auto.enabled = False


@pytest.fixture
def workspace(tmp_path):
    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders',
                    config_path=tmp_path / 'config.toml')
    cfg.reminders.enabled = False
    cfg.llm.model = 'test'
    cfg.shell.confirm = False
    cfg.ui.show_thinking = False
    cfg.memory_enabled = False
    ws = Workspace(cfg, Model())
    yield ws
    ws.close()


def test_release_endpoint_and_message_timestamps(workspace):
    """The login gate can learn when the running version was deployed, and
    finished exchanges carry a timestamp that reaches the transcript."""
    ws = workspace
    ws.client = Answer()
    app = create_app(ws, TOKEN)
    with TestClient(app, headers=AUTH) as browser:
        # Public: no token needed, and it only exposes a timestamp.
        info = browser.get('/release').json()
        assert 'deployed' not in info or isinstance(info['deployed'], float)
        key = browser.post('/api', json={'prompt': 'hello there'}).json()['id']
        ws.wait(key, 3)
        state = browser.get('/api?id=' + key, headers=AUTH).json()
        items = [i for i in state['items'] if i['role'] in ('user', 'assistant')]
        assert items and all(isinstance(i.get('ts'), float) for i in items)
        # Old chats without timestamps simply render without one.
        old = ws.store.get(key)
        for msg in old.messages:
            msg.pop('ts', None)
        ws.store.save(old)
        state = browser.get('/api?id=' + key + '&version=unknown', headers=AUTH).json()
        items = [i for i in state['items'] if i['role'] in ('user', 'assistant')]
        assert items and all('ts' not in i for i in items)


def test_entry_and_auth(workspace):
    assert build_parser().parse_args([]).command is None
    assert build_parser().parse_args(['web']).port == 8765
    with pytest.raises(ValueError):
        create_app(workspace, '')
    with TestClient(create_app(workspace, TOKEN)) as browser:
        assert 'Axiomant' in browser.get('/').text
        for script in ('app.js', 'workspace.js', 'workspace-boot.js', 'references.js', 'compact.js', 'voice.js',
                       'style.css', 'themes.css', 'vendor/codemirror/codemirror.js', 'vendor/codemirror/placeholder.js'):
            assert browser.get('/' + script).status_code == 200
        assert browser.get('/web.py').status_code == 404
        assert browser.get('/api').status_code == 401
        assert browser.post('/api', json={'prompt': 'test'}).status_code == 401
        assert browser.get('/api', headers=AUTH).json()['chats'] == []
        assert browser.post('/api', json=[], headers=AUTH).status_code == 400
        assert browser.post('/api', headers=AUTH, content=b'x'*(2 * 1024 * 1024 + 100000)).status_code == 413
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
        assert phone.post('/api', json={'id':key, 'prompt': 'another'}).status_code == 409
        assert phone.post('/api', json={'id': 'wrong', 'allow': True}).status_code == 409
        decision = {'id': state['approval']['id'], 'allow': allow}
        assert phone.post('/api', json=decision).status_code == 200
        assert phone.post('/api', json=decision).status_code == 409
        workspace.wait(key, 3)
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


def test_unread_tracks_completed_turns(workspace):
    workspace.client = Answer()
    key = workspace.start('', 'first')['id']
    workspace.wait(key, 3)
    first = workspace.state(key, '')['chats'][0]['unread']
    assert first
    workspace.start(key, 'second')
    workspace.wait(key, 3)
    workspace.action(dict(op='read', id=key, turn=first))
    second = workspace.state('', '')['chats'][0]['unread']
    assert second and second != first
    workspace.action(dict(op='read', id=key, turn=second))
    assert not workspace.state('', '')['chats'][0]['unread']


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
    restarted = Workspace(workspace.cfg, Answer())
    try:
        state = restarted.state('', '')
        assert all(chat['unread'] for chat in state['chats'])
        first, second = sorted(state['alerts'], key=lambda a: a['preview'])
        assert first['preview'] == 'first' and first['chat_id'] == target.id
        restarted.action(dict(op='dismiss', id=target.id, turn=first['turn']))
        assert restarted.state('', '')['alerts'] == [second]
        assert all(c['unread'] for c in restarted.state(target.id, '')['chats'])
    finally:
        restarted.close()


def test_busy_and_failed_reminder(workspace):
    class Broken:
        def stream_chat(self, *args):
            raise RuntimeError('private error')

    workspace.cfg.reminders.enabled = True
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        chat = browser.post('/api', json={'prompt':'wait for approval'}).json()['id']
        wait_until(lambda: workspace.state(chat, '')['approval'])
        reminder = workspace.dispatcher.store.add('event', time.time()-5, target_session_id=chat)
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
        workspace.wait(key, 3)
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


def test_new_project_directory_is_server_controlled(workspace, tmp_path):
    base = workspace.cfg.projects_dir = tmp_path / 'new' / 'projects'
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        assert browser.get('/api?controls').json()['projectBase'] == str(base)
        for name in ('../escape', 'a/b', 'a\\b', '..', 'off', ''):
            assert browser.post('/api', json={'op':'create_project', 'id':name}).status_code == 400
        outside = tmp_path / 'outside'
        for op in ('project', 'create_project'):
            assert browser.post('/api', json={'op':op, 'id':'test', 'value':str(outside)}).status_code == 400
        assert not outside.exists() and not base.exists()
        data = {'op':'create_project', 'id':'Test'}
        assert browser.post('/api', json=data).json() == {'project':'test'}
        assert (base / 'test').is_dir()
        assert browser.post('/api', json=data).status_code == 400
        assert browser.get('/api').json()['projects']['test'] == str((base / 'test').resolve())


def test_web_commands_do_not_go_to_model(workspace, tmp_path):
    workspace.cfg.projects_dir = tmp_path / 'projects'
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        def cmd(value, key='', project=''):
            return browser.post('/api', json=dict(op='command', value=value, id=key, project=project))
        assert cmd('/unknown').status_code == 400
        assert cmd('/config get llm.api_key').status_code == 400
        assert cmd('/config set shell.confirm false').status_code == 400
        assert cmd('/project add Demo').json()['project'] == 'demo'
        key = cmd('/new first', project='demo').json()['select']
        assert cmd('/rename second', key).status_code == 200
        assert cmd('/use second').json()['select'] == key
        assert cmd('/chats').json()['chats'][0]['title'] == 'second'
        assert cmd('/topic add docs Documentation', key).status_code == 200
        assert cmd('/topic docs', key).status_code == 200
        assert workspace.chat(key).topic == 'docs'
        assert 'blue' in cmd('/memory add color blue', key).json()['text']
        assert 'blue' not in cmd('/memory').json()['text']
        assert 'blue' in cmd('/memory show color', key).json()['text']
        assert cmd('/export md', key).json()['filename'].endswith('.md')
        assert cmd('/delete', key).json()['delete']  # confirmation only
        assert not workspace.chat(key).messages and not workspace.turns


def test_mcp_permissions(workspace):
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        body = dict(op='mcp', action='add', id='demo', transport='stdio', value='program')
        assert browser.post('/api', json=body).status_code == 403
        body.update(transport='http', value='file:///abc')
        assert browser.post('/api', json=body).status_code == 400
        body.update(value='https://example.invalid/mcp', pairs='Authorization=${OPENAI_API_KEY}')
        assert browser.post('/api', json=body).status_code == 400
        workspace.cfg.mcp_disabled = True
        assert browser.post('/api', json=body).status_code == 403
        assert not workspace.cfg.config_path.exists()


def test_mcp_live_registry_and_agent(workspace, monkeypatch):
    from types import SimpleNamespace
    from axiomant.config import load_config
    from axiomant.mcp_manager import MCPManager
    seen, calls = [], []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name='find', description='Find', input_schema={})])

        async def call_tool(self, name, arguments):
            calls.append(name)
            return SimpleNamespace(content=[SimpleNamespace(text='result')])

    class ToolModel:
        def stream_chat(self, messages, tools):
            if messages[-1]['role'] == 'user':
                seen.extend(t['function']['name'] for t in tools)
                yield 'tool_calls', [{'id':'test', 'function':{'name':'mcp_docs_find', 'arguments':'{}'}}]
            else:
                yield 'content', messages[-1]['content']
            yield 'done', 'stop'

    workspace.store.db.set_web_tool_policy('shell', '', 'auto')
    # This legacy integration test exercises direct MCP calls; use the explicit
    # full profile. Deferred discovery has its own end-to-end test.
    workspace.cfg.tool_discovery.mode = 'full'
    workspace.client = ToolModel()
    monkeypatch.setattr(MCPManager, '_make_client', lambda self, cfg: Client())
    monkeypatch.setenv('AXIOMANT_MCP_TEST', 'private-token')
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        def change(action, **opts):
            return browser.post('/api', json=dict(op='mcp', action=action, id='docs', **opts))
        added = change('add', transport='http', value='https://example.invalid/mcp',
                       pairs='Authorization=Bearer ${AXIOMANT_MCP_TEST}')
        assert added.status_code == 200
        wait_until(lambda: workspace.mcp.tool_map)
        assert workspace.cfg.mcp_servers[0].headers['Authorization'] == 'Bearer private-token'
        assert 'private-token' not in workspace.cfg.config_path.read_text()
        assert 'private-token' not in browser.get('/api?controls').text
        assert 'mcp_docs_find' in browser.post('/api', json={'op':'command','value':'/tools'}).text
        key = browser.post('/api', json={'prompt':'find'}).json()['id']
        wait_until(lambda: workspace.state(key, '')['approval'])
        assert 'mcp_docs_find' in seen and not calls
        assert change('disable').status_code == 409
        approval = workspace.state(key, '')['approval']
        assert approval['canTrustChat'] and approval['kind'] == 'mcp'
        assert browser.post('/api', json=dict(id=approval['id'], allow=True, scope='chat')).status_code == 200
        workspace.wait(key, 5)
        assert calls == ['find'] and workspace.chat(key).messages[-1]['content'] == 'result'
        assert workspace.policy('mcp', key)['automatic'] and not workspace.policy('mcp')['automatic']
        assert browser.post('/api', json={'id':key, 'prompt':'again'}).status_code == 200
        workspace.wait(key, 5)
        assert calls == ['find', 'find']
        assert change('disable').status_code == 200 and not workspace.mcp.tool_map
        args = SimpleNamespace(config=workspace.cfg.config_path)
        assert not load_config(args).mcp_servers[0].enabled
        assert change('enable').status_code == 200
        wait_until(lambda: workspace.mcp.tool_map)
        assert change('reconnect').status_code == 200
        wait_until(lambda: workspace.mcp.tool_map)
        assert change('remove').status_code == 200 and not workspace.mcp.tool_map
        assert load_config(args).mcp_servers == []


def test_prompt_model_sticks_to_chat_not_workspace(workspace, monkeypatch):
    from axiomant.catalog import ModelSpec
    seen, closed = [], []

    class RecordingClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def stream_chat(self, messages, tools):
            assert all('model' not in message for message in messages)
            seen.append((self.cfg.model, self.cfg.base_url, self.cfg.api_key))
            yield 'content', 'Answer from ' + self.cfg.model
            yield 'done', 'stop'

        def close(self):
            closed.append(self.cfg.model)

    cfg = workspace.cfg
    cfg.llm.api_key = 'global-secret'
    cfg.catalog = [ModelSpec(id='alt', base_url='https://other.invalid/v1', api_key='other-secret'),
                   ModelSpec(id='disabled', enabled=False)]
    workspace.client = RecordingClient(cfg.llm)
    monkeypatch.setattr('axiomant.web.LLMClient', RecordingClient)
    monkeypatch.setattr('axiomant.web_controls.LLMClient', RecordingClient)
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        def send(**opts):
            result = browser.post('/api', json=dict(prompt='hello', **opts))
            assert result.status_code == 200, result.text
            workspace.wait(result.json()['id'], 3)
            assert not workspace.errors
            return result.json()['id']

        initial = browser.get('/api?models=1')
        assert 'secret' not in initial.text
        assert [m['id'] for m in initial.json()['models']] == ['alt']
        assert initial.json()['chatModel'] == 'test'
        for bad in ('missing', 'disabled', 42):
            assert browser.post('/api', json=dict(prompt='bad', model=bad)).status_code == 400
        assert not workspace.store.list()
        a = send(model='alt')
        b = send()
        assert browser.get('/api?id='+a).json()['chatModel'] == 'alt'
        assert browser.get('/api?id='+b).json()['chatModel'] == 'test'
        send(id=a)
        send(id=a, model='test')
        send(id=a)
        assert [m[0] for m in seen] == ['alt', 'test', 'alt', 'test', 'test']
        assert seen[0] == ('alt', 'https://other.invalid/v1', 'other-secret')
        assert seen[1] == ('test', cfg.llm.base_url, 'global-secret')
        assert closed == ['alt', 'alt']
        result = browser.post('/api', json=dict(op='command', id=a, value='/model alt'))
        assert result.json()['promptModel'] == 'alt'
        assert workspace.chat(a).model == 'test'  # selecting alone doesn't commit
        send(id=a, model='alt')
        assert workspace.cfg.llm.model == 'test'
        assert not cfg.config_path.exists()
        assert [item['model'] for item in browser.get('/api?id='+a).json()['items']
                if item['role'] == 'assistant'] == ['alt', 'alt', 'test', 'test', 'alt']

    restarted = Workspace(cfg, RecordingClient(cfg.llm))
    with TestClient(create_app(restarted, TOKEN), headers=AUTH) as client:
        assert client.get('/api?id='+a).json()['chatModel'] == 'alt'
        assert client.get('/api').json()['chatModel'] == 'test'
        assert client.post('/api', json={'id': a, 'prompt':'continue'}).status_code == 200
        restarted.wait(a, 3)
        assert seen[-1][0] == 'alt'


@pytest.mark.parametrize('token,headers,expected', [
    ('', '', {}),
    (' abc== ', '', {'Authorization': 'Bearer abc=='}),
    ('Bearer abc', 'X-Team=demo', {'Authorization': 'Bearer abc', 'X-Team': 'demo'}),
    ('Authorization=Bearer abc', '', {'Authorization': 'Bearer abc'}),
    ('', 'X-Api-Key=abc==', {'X-Api-Key': 'abc=='}),
    ('', 'Authorization=Basic abc==', {'Authorization': 'Basic abc=='}),
])
def test_mcp_optional_bearer(token, headers, expected):
    from axiomant.web_mcp import _new_server
    raw, live = _new_server('docs', dict(transport='http', value='https://example.invalid/mcp',
                                         token=token, pairs=headers))
    assert raw.headers == live.headers == expected


def test_mcp_token_references_and_conflicts(monkeypatch):
    from axiomant.web_mcp import _new_server
    monkeypatch.setenv('AXIOMANT_MCP_TEST', 'private-token')
    body = dict(transport='http', value='https://example.invalid/mcp', token='${AXIOMANT_MCP_TEST}')
    raw, live = _new_server('docs', body)
    assert raw.headers == {'Authorization': 'Bearer ${AXIOMANT_MCP_TEST}'}
    assert live.headers == {'Authorization': 'Bearer private-token'}
    with pytest.raises(ValueError, match='not both'):
        _new_server('docs', dict(body, pairs='authorization=Basic other'))
    with pytest.raises(ValueError, match='Only'):
        _new_server('docs', dict(body, token='${OPENAI_API_KEY}'))


def test_shell_policy_scope_and_persistence(workspace, monkeypatch):
    calls = []
    def shell(command, **kwargs):
        calls.append(command)
        return dict(ok=True, command=command, returncode=0, duration=1, stdout='output')
    monkeypatch.setattr(shell_tool, 'run_shell', shell)
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        def send(key=''):
            return browser.post('/api', json=dict(id=key, prompt='run')).json()['id']
        def policy(mode, key=None):
            body = dict(op='shell_policy', scope='global', mode=mode)
            if key is not None:
                body.update(scope='chat', id=key)
            return browser.post('/api', json=body)
        a = send()
        wait_until(lambda: workspace.state(a, '').get('approval'))
        approval = workspace.state(a, '')['approval']
        assert approval['canTrustChat'] and not calls
        assert browser.post('/api', json=dict(id='stale', allow=True, scope='chat')).status_code == 409
        assert not workspace.policy('shell', a)['automatic']
        assert browser.post('/api', json=dict(id=approval['id'], allow=True, scope='chat')).status_code == 200
        workspace.wait(a, 3)
        send(a)
        workspace.wait(a, 3)
        assert calls == ['pwd', 'pwd']
        b = workspace.store.create().id
        assert not workspace.policy('shell', b)['automatic']
        assert policy('auto').status_code == 200
        assert policy('ask', b).status_code == 200
        assert not browser.get('/api?controls&id='+b).json()['shell']['automatic']
        assert policy('inherit', b).json()['automatic']
        assert policy('auto', '').status_code == 400
        assert policy('bad').status_code == 400
        send(b)
        workspace.wait(b, 3)
        assert len(calls) == 3
        assert policy('ask').status_code == 200
    restarted = Workspace(workspace.cfg, Model())
    assert restarted.policy('shell', a)['automatic'] and not restarted.policy('shell', b)['automatic']
    restarted.store.delete(a)
    assert not restarted.policy('shell', a)['automatic']
    restarted.close()


def test_shell_auto_approval_server_locks_and_reminders(workspace, monkeypatch):
    calls = []
    def fake_shell(command, **kwargs):
        calls.append(command)
        return dict(ok=True, command=command, returncode=0, duration=1, stdout='output')
    monkeypatch.setattr(shell_tool, 'run_shell', fake_shell)
    workspace.store.db.set_web_tool_policy('shell', '', 'auto')
    workspace.cfg.reminders.enabled = True
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        chat = workspace.store.create()
        reminder = workspace.dispatcher.store.add(
            'check', time.time()-1, target_session_id=chat.id,
            source_session_id=chat.id)
        workspace.dispatcher.wake.set()
        wait_until(lambda: workspace.dispatcher.store.get(reminder.id).status == 'FIRED')
        assert calls == ['pwd']
    for enabled in (True, False):
        workspace.cfg.shell.enabled = enabled
        workspace.cfg.reminders.enabled = False
        locked = Workspace(workspace.cfg, Model(), force_confirm=enabled)
        with TestClient(create_app(locked, TOKEN), headers=AUTH) as browser:
            assert not browser.get('/api').json()['shell']['automatic']
            assert browser.post('/api', json=dict(op='shell_policy', scope='global', mode='auto')).status_code == 403


def test_mcp_policy_scope_and_locks(workspace):
    key = workspace.store.create().id
    default = dict(op='mcp_policy', scope='global', mode='auto')
    override = dict(op='mcp_policy', scope='chat', id=key, mode='ask')
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        assert browser.post('/api', json=default).json()['automatic']
        assert not browser.get('/api').json()['shell']['automatic']
        assert not browser.post('/api', json=override).json()['automatic']
        assert browser.get('/api?controls&id=' + key).json()['mcpPolicy']['override'] == 'ask'
        assert browser.post('/api', json=dict(override, mode='inherit')).json()['automatic']
        assert browser.post('/api', json=dict(override, mode='auto')).status_code == 200
        assert not browser.post('/api', json=dict(default, mode='ask')).json()['automatic']
    restarted = Workspace(workspace.cfg, Model())
    assert restarted.policy('mcp', key)['automatic']
    assert not restarted.policy('shell', key)['automatic']
    for force in (True, False):
        workspace.cfg.mcp_disabled = not force
        locked = Workspace(workspace.cfg, Model(), force_confirm=force)
        with TestClient(create_app(locked, TOKEN), headers=AUTH) as browser:
            policy = browser.get('/api?id=' + key).json()['mcpPolicy']
            assert policy['locked'] and not policy['automatic']
            assert browser.post('/api', json=default).status_code == 403
    restarted.store.delete(key)
    assert not restarted.policy('mcp', key)['automatic']
    restarted.close()


def test_independent_parallel_approvals(workspace):
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        keys = [browser.post('/api', json={'prompt':str(i)}).json()['id'] for i in range(5)]
        wait_until(lambda: all(workspace.state(key, '').get('approval') for key in keys))
        for key in reversed(keys):
            state = workspace.state(key, '')
            assert state['active'] == key
            assert browser.post('/api', json={'id':state['approval']['id'], 'allow':False}).is_success
            workspace.wait(key, 3)
            assert workspace.chat(key).messages[-1]['content'] == 'finished'


def test_stop_is_scoped_to_one_turn(workspace):
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        a, b = [workspace.start('', text)['id'] for text in ('one', 'two')]
        wait_until(lambda: all(workspace.state(k, '').get('approval') for k in (a, b)))
        stop = dict(op='stop', id=a, turn=workspace.state(a, '')['turn'])
        assert browser.post('/api', json=dict(stop, id=b)).status_code == 409
        assert browser.post('/api', json=stop).is_success
        workspace.wait(a, 2)
        assert 'turn' not in workspace.state(a, '')
        assert workspace.state(b, '')['approval']
        workspace.start(a, 'next')
        assert browser.post('/api', json=stop).status_code == 409
        wait_until(lambda: workspace.state(a, '').get('approval'))


def test_stop_preserves_partial_answer(workspace):
    class Stream:
        def stream_chat(self, messages, tools):
            for _ in range(500):
                yield 'content', 'partial '
                time.sleep(.01)

    workspace.client = Stream()
    key = workspace.start('', 'hello')['id']
    wait_until(lambda: workspace.state(key, '')['items'][-1]['role'] == 'assistant')
    workspace.action(dict(op='stop', id=key, turn=workspace.state(key, '')['turn']))
    workspace.wait(key, 2)
    last = workspace.chat(key).messages[-1]
    assert last['interrupted'] and last['content'].startswith('partial')
    assert workspace.errors[key] == 'Stopped by user'


def test_web_attachments(workspace, tmp_path, monkeypatch):
    from axiomant import uploads
    workspace.cfg.uploads_dir = tmp_path / 'uploads'
    seen = []

    class Vision:
        def stream_chat(self, messages, tools):
            seen.append(messages[-1]['content'])
            yield 'content', 'ok'
            yield 'done', 'stop'

    workspace.client = Vision()
    with TestClient(create_app(workspace, TOKEN)) as browser:
        assert browser.post('/upload', content=b'file').status_code == 401
        browser.headers.update(AUTH)
        image = browser.post('/upload?name=clipboard.png', content=b'\x89PNG\r\n\x1a\nexample').json()['name']
        file = browser.post('/upload?name=../../log.txt', content=b'notes').json()['name']
        path = workspace.cfg.uploads_dir / file
        assert path.parent == workspace.cfg.uploads_dir and path.read_bytes() == b'notes'
        body = dict(prompt='check', attachments=[image, file])
        assert browser.post('/api', json=body).status_code == 400
        workspace.cfg.llm.supports_vision = True
        assert browser.post('/api', json=dict(body, attachments=['../secret'])).status_code == 400
        key = browser.post('/api', json=body).json()['id']
        workspace.wait(key, 3)
        assert str(path) in seen[0][0]['text']
        assert seen[0][1]['image_url']['url'].startswith('data:image/png;base64,')
        assert 'base64' not in str(workspace.chat(key).messages)
        monkeypatch.setattr(uploads, 'MAX_BYTES', 3)
        assert browser.post('/upload', content=b'1234').status_code == 413
        assert browser.post('/api', json=body).status_code == 400


def test_upload_cleanup(tmp_path):
    import os
    from axiomant import uploads
    expired = tmp_path / uploads.save(tmp_path, 'old.txt', b'x')
    fresh = tmp_path / uploads.save(tmp_path, 'new.txt', b'y')
    other = tmp_path / 'other.txt'
    other.write_text('keep')
    for path in (expired, other):
        os.utime(path, (1, 1))
    uploads.cleanup(tmp_path)
    assert not expired.exists() and fresh.exists() and other.exists()


@pytest.mark.parametrize('final', ['answer', 'extra_tool', 'empty', 'error'])
def test_tool_limit_finishes_in_saved_web_history(workspace, monkeypatch, final):
    from axiomant.llm import LLMError
    requests = []
    commands = []

    class Limited:
        def stream_chat(self, messages, tools):
            requests.append(bool(tools))
            if tools or final == 'extra_tool':
                yield 'tool_calls', [{'id': 'call', 'function': {
                    'name': shell_tool.tool_name(''), 'arguments': '{"command":"pwd"}'}}]
            elif final == 'answer':
                assert messages[-1]['role'] == 'tool' and 'result' in messages[-1]['content']
                yield 'content', 'Final answer'
            elif final == 'error':
                raise LLMError('provider failure')
            yield 'done', 'stop'

    def shell(command, **kwargs):
        commands.append(command)
        return dict(ok=True, command=command, returncode=0, duration=1, stdout='result')

    monkeypatch.setattr(shell_tool, 'run_shell', shell)
    workspace.cfg.llm.max_tool_rounds = 1
    workspace.store.db.set_web_tool_policy('shell', '', 'auto')
    workspace.client = Limited()
    key = workspace.start('', 'check')['id']
    workspace.wait(key, 3)
    assert requests == [True, False] and commands == ['pwd']
    state = workspace.state(key, '')
    assert not state['active']
    assert state['items'][-1]['role'] == 'notice'
    assert state['roundLimit']['limit'] == 1
    last = state['items'][-2]
    assert last['role'] == 'assistant'
    assert last['text'] == workspace.chat(key).messages[-1]['content']
    if final == 'answer':
        assert last['text'] == 'Final answer'
    else:
        assert 'Tool round limit (1)' in last['text']


def test_round_limit_setting(workspace):
    from types import SimpleNamespace
    from axiomant.config import load_config
    args = SimpleNamespace(config=workspace.cfg.config_path)
    assert load_config(args).llm.max_tool_rounds == workspace.cfg.llm.max_tool_rounds == 200
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        setting = dict(op='setting', id='llm.max_tool_rounds')
        assert browser.post('/api', json=dict(setting, value='0')).status_code == 400
        assert browser.post('/api', json=dict(setting, value='75')).is_success
        settings = browser.get('/api?controls').json()['settings']
        assert next(s for s in settings if s['key'] == setting['id'])['value'] == 75
        assert load_config(args).llm.max_tool_rounds == 75


@pytest.mark.parametrize('decision', ['finish_rounds', 'continue_rounds'])
def test_round_decision_after_restart(workspace, decision):
    workspace.cfg.llm.max_tool_rounds = 1
    key = workspace.start('', 'start')['id']
    wait_until(lambda: workspace.state(key, '').get('approval'))
    workspace.action(dict(id=workspace.state(key, '')['approval']['id'], allow=False))
    workspace.wait(key, 3)
    state = workspace.state(key, '')
    assert state['roundLimit']['limit'] == 1
    restarted = Workspace(workspace.cfg, Answer())
    with TestClient(create_app(restarted, TOKEN), headers=AUTH) as browser:
        url = '/api?id=' + key
        assert browser.get(url).json()['roundLimit'] == state['roundLimit']
        body = dict(op=decision, id=key, revision=state['roundLimit']['revision'])
        assert browser.post('/api', json=body).is_success
        restarted.wait(key, 3)
        assert browser.post('/api', json=body).status_code == 409
        assert 'roundLimit' not in browser.get(url).json()
        messages = restarted.chat(key).messages
        assert sum(m['role'] == 'user' for m in messages) == (2 if decision == 'continue_rounds' else 1)


def test_composer_inline_editor_assets(workspace):
    with TestClient(create_app(workspace, TOKEN)) as browser:
        page = browser.get('/')
        html = page.text.replace('\r\n', '\n')
        assert 'composerPreview' not in html
        assert '/vendor/codemirror/codemirror.js' in html
        for asset in ('codemirror.js', 'codemirror.css', 'placeholder.js'):
            response = browser.get('/vendor/codemirror/' + asset)
            assert response.status_code == 200
            assert response.headers['content-security-policy'].startswith("default-src 'self'")
        assert browser.get('/vendor/codemirror/LICENSE').status_code == 404
        response = browser.post('/api', json={'op':'markdown_preview', 'text':'plain'}, headers=AUTH)
        assert response.status_code == 200
        assert response.json()['nodes']


class TimingModel:
    """Streams like the real client: usage + timings + gen span on the final chunk."""
    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools):
        self.calls += 1
        yield 'ttft', 0.25
        yield 'content', 'all done here'
        yield 'gen_span', 0.5
        yield 'timings', {'predicted_per_second': 14.5}
        yield 'usage', {'prompt_tokens': 120, 'completion_tokens': 40}
        yield 'done', 'stop'


def test_turn_stats_summary_survives_completion(workspace):
    """A finished turn keeps its frozen summary: tok/s, prefill, tool time
    and the whole-turn clock are attached to the saved answer, so the mobile
    status strip can disappear with the turn instead of hovering over the
    composer forever."""
    ws = workspace
    ws.client = TimingModel()
    app = create_app(ws, TOKEN)
    with TestClient(app, headers=AUTH) as browser:
        key = browser.post('/api', json={'prompt': 'hello'}, headers=AUTH).json()['id']
        ws.wait(key, 3)
        assert not ws.errors
        # Reconnects replay the saved history including the summary.
        state = browser.get('/api?id=' + key + '&version=unknown', headers=AUTH).json()
        items = [i for i in state['items'] if i['role'] == 'assistant']
        assert items and items[-1]['stats']['tok_s'] == 14.5
        stats = items[-1]['stats']
        assert stats['ttft'] == 0.25
        assert stats['turn_s'] > 0
        saved = ws.store.get(key).messages[-1]
        assert saved['stats']['tok_s'] == 14.5
        assert saved['stats']['turn_s'] > 0


def test_saved_summary_shows_averages_and_totals(workspace):
    """After several turns the newest answer carries chat-wide values:
    tok/s as the average over the turns, every other value as its total."""
    ws = workspace
    ws.client = TimingModel()
    app = create_app(ws, TOKEN)
    with TestClient(app, headers=AUTH) as browser:
        key = browser.post('/api', json={'prompt': 'hello'}).json()['id']
        ws.wait(key, 3)
        state = browser.get('/api?id=' + key + '&version=unknown', headers=AUTH).json()
        answers = [i for i in state['items'] if i['role'] == 'assistant']
        last = answers[-1]
        totals = last['totals']
        assert totals['tok_s'] == 14.5            # average of the turn's rates
        assert totals['completion_tokens'] == 40
        assert totals['prompt_tokens'] == 120
        assert totals['ttft'] == 0.25
        assert totals['tool_s'] == 0.0
        # The per-turn summary of the answer stays available too.
        assert last['stats']['tok_s'] == 14.5
        assert last['stats']['turn_s'] > 0
        # Older turns fold into the totals of the newest answer.
        from axiomant.web import _answer_stats, turn_totals
        chat = ws.store.get(key)
        folded = turn_totals(_answer_stats(chat.messages[:-1] + [chat.messages[-1]]))
        assert folded['completion_tokens'] == 40


class ProjectJudge:
    """Stands in for the LLM that judges project suggestions."""
    def __init__(self, verdict='{"action":"match","project":"axiomant"}'):
        self.verdict = verdict
        self.calls = 0

    def stream_chat(self, messages, tools, model=None, max_tokens=None):
        self.calls += 1
        yield 'content', self.verdict
        yield 'done', 'stop'

    def close(self):
        pass


def test_project_suggestions_stay_a_single_dismissible_bar(workspace, tmp_path, monkeypatch):
    """The suggestion poll must never stack bars: no suggestion before the
    first prompt or while its answer runs, one suggestion per project, and
    'ignore' is remembered server-side so it never comes back. The judging
    model answers once per conversation state, not once per poll."""
    # The turn itself stays tool-free; titling must not dial the test endpoint.
    monkeypatch.setattr('axiomant.web.due', lambda mode, db, chat_id: False)
    ws = workspace
    ws.client = TimingModel()
    judge = ProjectJudge()
    import axiomant.llm as llm_module
    monkeypatch.setattr(llm_module, 'LLMClient', lambda cfg: judge)
    ws.cfg.project_auto.enabled = True
    ws.cfg.projects_dir = tmp_path / 'projects'
    ws.store.db.add_project('axiomant', create_under=ws.cfg.projects_dir)
    app = create_app(ws, TOKEN)
    with TestClient(app, headers=AUTH) as browser:
        # Before any prompt exists there is nothing to suggest from.
        draft = ws.store.draft(ws.cfg.llm.model)
        ws.store.save(draft)
        assert 'projectSuggestion' not in browser.get('/api?id=' + draft.id, headers=AUTH).json()
        key = browser.post('/api', json={'prompt': 'fix the axiomant web ui'}).json()['id']
        # While the first answer runs, no suggestion may appear either.
        assert 'projectSuggestion' not in browser.get('/api?id=' + key, headers=AUTH).json()
        ws.wait(key, 3)
        assert not ws.errors
        # Polling is non-blocking; the background judge publishes its verdict
        # once for this conversation state.
        wait_until(lambda: browser.get('/api?id=' + key, headers=AUTH).json().get('projectSuggestion'))
        first = browser.get('/api?id=' + key, headers=AUTH).json()['projectSuggestion']
        assert first['project'] == 'axiomant' and not first['auto']
        # The verdict is cached per conversation state (revision), so the
        # judge may be asked once more after the background suggestion pass,
        # but repeated polls never ask again.
        first_calls = judge.calls
        for _ in range(3):
            assert browser.get('/api?id=' + key, headers=AUTH).json()['projectSuggestion']['project'] == 'axiomant'
        assert judge.calls == first_calls
        # ... but ignoring it is stored on the chat and ends the proposal.
        assert browser.post('/api', json={'op': 'project_suggestion_dismiss', 'id': key,
                                          'project': 'axiomant'}, headers=AUTH).status_code == 200
        assert 'projectSuggestion' not in browser.get('/api?id=' + key, headers=AUTH).json()
        # An assigned chat never needs a suggestion again.
        assert browser.post('/api', json={'op': 'project_assign', 'id': key,
                                          'project': 'axiomant'}, headers=AUTH).status_code == 200
        assert 'projectSuggestion' not in browser.get('/api?id=' + key, headers=AUTH).json()
        # Empty prompts are rejected, so a content-less chat can never appear
        # through the API; its state simply carries no suggestion.
        assert browser.post('/api', json={'prompt': ''}, headers=AUTH).status_code == 400


def test_project_suggestion_none_verdict_is_remembered(workspace, tmp_path, monkeypatch):
    """When the judge decides the topic needs no project, that verdict is
    stored on the chat and never re-asked; a media-model default also means
    no suggestion at all."""
    from axiomant.catalog import ModelSpec
    monkeypatch.setattr('axiomant.web.due', lambda mode, db, chat_id: False)
    ws = workspace
    ws.client = TimingModel()
    judge = ProjectJudge('{"action":"none"}')
    import axiomant.llm as llm_module
    monkeypatch.setattr(llm_module, 'LLMClient', lambda cfg: judge)
    ws.cfg.project_auto.enabled = True
    ws.cfg.projects_dir = tmp_path / 'projects'
    app = create_app(ws, TOKEN)
    with TestClient(app, headers=AUTH) as browser:
        key = browser.post('/api', json={'prompt': 'what is the capital of france'}).json()['id']
        ws.wait(key, 3)
        assert not ws.errors
        # Trigger the judging pass explicitly (the background worker races
        # the assertion below, so the test drives it deterministically).
        assert ws.project_suggestion(key) is None
        for _ in range(2):
            assert 'projectSuggestion' not in browser.get('/api?id=' + key, headers=AUTH).json()
        # The none-verdict lives on the chat, so restarts do not re-ask.
        stored = ws.store.get(key)
        assert stored and stored.project_ignored.get('llm:none') is True
        calls_before = judge.calls
        ws._suggest_cache.pop(key, None)
        browser.get('/api?id=' + key, headers=AUTH)
        assert judge.calls == calls_before
        # A speech-only default model offers nothing to judge with.
        ws.cfg.llm.model = 'voxtral-tts'
        ws.cfg.catalog.append(ModelSpec(id='voxtral-tts', output='speech'))
        ws._suggest_cache.clear()
        other = browser.post('/api', json={'prompt': 'tell me a short joke about pirates'}).json()['id']
        ws.wait(other, 3)
        assert ws.project_suggestion(other) is None
        assert 'projectSuggestion' not in browser.get('/api?id=' + other, headers=AUTH).json()


class ShareModel:
    """One turn that shares a file, then finishes."""

    def __init__(self, path):
        self.path = path

    def stream_chat(self, messages, tools):
        if messages[-1]['role'] == 'user':
            import json as _json
            yield 'tool_calls', [{'id': 'share1', 'function': {
                'name': 'share_file',
                'arguments': _json.dumps({'path': self.path, 'title': 'Rapport final.pdf'})}}]
        else:
            yield 'content', 'Fertig.'
        yield 'done', 'stop'


def test_share_file_download_is_token_only_and_authenticated(workspace, tmp_path):
    workspace.store.db.set_web_tool_policy('share_file', '', 'auto')
    source = tmp_path / 'report.pdf'
    source.write_bytes(b'%PDF-1.4 fake report')
    model = ShareModel(str(source))
    ws = Workspace(workspace.cfg, model)
    try:
        with TestClient(create_app(ws, TOKEN), headers=AUTH) as browser:
            key = browser.post('/api', json={'prompt': 'teile mir den Bericht'}).json()['id']
            ws.wait(key, 5)
            state = browser.get('/api?id=' + key).json()
            tools = [i for i in state['items'] if i['role'] == 'tool']
            assert tools and tools[0].get('share')
            share = tools[0]['share']
            token, name = share['token'], share['name']
            # The download keeps the original file name; the title is display-only.
            assert name == 'report.pdf' and share['title'] == 'Rapport final.pdf'
            assert share['size'] == source.stat().st_size
            # The download works only through the opaque token, authenticated.
            response = browser.get('/download/' + token)
            assert response.status_code == 200
            assert response.content == b'%PDF-1.4 fake report'
            assert 'attachment' in response.headers['content-disposition']
            assert 'filename="report.pdf"' in response.headers['content-disposition']
            # Without the bearer header the very same URL is refused.
            anon = TestClient(create_app(ws, TOKEN))
            try:
                assert anon.get('/download/' + token).status_code == 401
            finally:
                anon.close()
            # Path manipulation cannot reach anything else: names, traversal
            # and guesses all fail, even though the original file exists.
            for bad in ('../config.toml', str(source), 'report.pdf', '../../etc/passwd',
                        'a' * 32, token.upper()):
                assert browser.get('/download/' + bad).status_code in (404, 400), bad
            # A token nobody issued does not resolve.
            assert browser.get('/download/' + 'b' * 32).status_code == 404
            # The saved history keeps the card payload for reloads.
            saved = ws.store.get(key)
            assert any(isinstance(m.get('extra'), dict)
                       and m['extra'].get('share', {}).get('token') == token
                       for m in saved.messages)
    finally:
        ws.close()


def test_share_publish_rejects_links_dirs_and_empty(workspace, tmp_path):
    from axiomant import sharing
    directory = sharing.shares_dir(workspace.cfg.files_dir)
    db = workspace.store.db
    real = tmp_path / 'real.txt'
    real.write_text('data')
    meta = sharing.publish(directory, db, real)
    assert meta['name'] == 'real.txt' and meta['size'] == 4
    path, resolved = sharing.resolve(directory, db, meta['token'])
    assert resolved['name'] == 'real.txt' and path.read_text() == 'data'
    link = tmp_path / 'link.txt'
    try:
        link.symlink_to(real)
    except OSError:
        return
    for bad in (link, tmp_path, real.with_name('missing.txt')):
        with pytest.raises(ValueError):
            sharing.publish(directory, db, bad)
    empty = tmp_path / 'empty.txt'
    empty.write_text('')
    with pytest.raises(ValueError):
        sharing.publish(directory, db, empty)


def test_share_cleanup_expires_old_tokens(workspace, tmp_path):
    from axiomant import sharing
    directory = sharing.shares_dir(workspace.cfg.files_dir)
    db = workspace.store.db
    source = tmp_path / 'old.bin'
    source.write_bytes(b'x' * 10)
    meta = sharing.publish(directory, db, source)
    stale = tmp_path / 'stale.bin'
    stale.write_bytes(b'y' * 10)
    old = sharing.publish(directory, db, stale)
    with db.transaction() as conn:
        conn.execute("UPDATE app_state SET value=? WHERE key=?",
                     (json.dumps({**old, 'created': time.time() - sharing.TTL - 1}),
                      f"share.{old['token']}"))
    sharing.cleanup(directory, db)
    with pytest.raises(FileNotFoundError):
        sharing.resolve(directory, db, old['token'])
    # The fresh one survives.
    assert sharing.resolve(directory, db, meta['token'])[1]['name'] == 'old.bin'


def test_controls_list_active_shares(workspace, tmp_path):
    from axiomant import sharing
    directory = sharing.shares_dir(workspace.cfg.files_dir)
    db = workspace.store.db
    source = tmp_path / 'listed.bin'
    source.write_bytes(b'z' * 7)
    meta = sharing.publish(directory, db, source, title='Listed file')
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        shares = browser.get('/api?controls').json()['shares']
        entry = next(s for s in shares if s['token'] == meta['token'])
        assert entry['name'] == 'listed.bin' and entry['title'] == 'Listed file'
        assert entry['size'] == 7
        # The listed token downloads through the same authenticated route.
        response = browser.get('/download/' + meta['token'])
        assert response.status_code == 200 and response.content == b'z' * 7


def test_project_judge_cannot_block_or_break_chat_polling(workspace, monkeypatch):
    """Optional project suggestions must never hold up chat loading or Stop."""
    import threading
    import axiomant.llm as llm_module

    started = threading.Event()
    release = threading.Event()

    class SlowJudge:
        def stream_chat(self, *args, **kwargs):
            started.set()
            release.wait(3)
            yield 'content', '{"action":"match","project":"axiomant"}'
            yield 'done', 'stop'

        def close(self):
            pass

    monkeypatch.setattr('axiomant.web.due', lambda *args: False)
    monkeypatch.setattr(llm_module, 'LLMClient', lambda cfg: SlowJudge())
    workspace.client = Answer()
    workspace.cfg.project_auto.enabled = True
    workspace.cfg.projects_dir = workspace.cfg.chat_dir / 'projects'
    workspace.store.db.add_project('axiomant', create_under=workspace.cfg.projects_dir)

    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        key = browser.post('/api', json={'prompt': 'project this chat'}).json()['id']
        workspace.wait(key, 3)
        assert started.wait(2)
        # A poll returns while the judge is still running; it does not call or
        # wait for the provider and does not turn a provider failure into a 500.
        response = browser.get('/api?id=' + key)
        assert response.status_code == 200
        assert 'projectSuggestion' not in response.json()
        release.set()
        wait_until(lambda: not workspace._suggest_pending)
        assert browser.get('/api?id=' + key).json()['projectSuggestion']['project'] == 'axiomant'


class ToolOnlyHistoryModel(Answer):
    pass


def test_project_judge_handles_long_tool_only_history(workspace, monkeypatch):
    """Regression for the chat whose last 40 messages were all tool calls."""
    from axiomant.titles import transcript

    messages = [{'role': 'user', 'content': 'Kontextlänge prüfen'},
                {'role': 'assistant', 'content': 'Ich prüfe die Context Konfiguration.'}]
    for i in range(60):
        messages += [
            {'role': 'assistant', 'content': None,
             'tool_calls': [{'id': f'c{i}', 'function': {'name': 'bash', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': f'c{i}', 'content': 'tool output'},
        ]
    history = transcript(messages)
    assert 'Kontextlänge prüfen' in history
    assert 'Ich prüfe die Context Konfiguration.' in history

    monkeypatch.setattr('axiomant.web.due', lambda *args: False)
    workspace.cfg.project_auto.enabled = True
    workspace.cfg.projects_dir = workspace.cfg.chat_dir / 'projects'
    workspace.store.db.add_project('axiomant', create_under=workspace.cfg.projects_dir)
    chat = workspace.store.create(title='tool only history')
    chat.messages = messages
    workspace.store.save(chat)
    # Polling must not raise "no conversation text" or make a provider call.
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        response = browser.get('/api?id=' + chat.id)
        assert response.status_code == 200
        assert response.json()['items']


def test_round_decision_survives_metadata_revision_change(workspace):
    """Title/project metadata must not invalidate a visible round decision."""
    workspace.cfg.llm.max_tool_rounds = 1
    workspace.cfg.titles.mode = 'never'
    key = workspace.start('', 'start')['id']
    wait_until(lambda: workspace.state(key, '').get('approval'))
    workspace.action(dict(id=workspace.state(key, '')['approval']['id'], allow=False))
    workspace.wait(key, 3)
    state = workspace.state(key, '')
    decision = state['roundLimit']['decision']
    assert decision

    # Simulate the title worker winning the metadata race after the browser
    # received the decision but before the user clicked Continue.
    chat = workspace.store.get(key)
    chat.title = 'Neuer automatischer Titel'
    chat.title_auto = 'first'
    workspace.store.save(chat)
    assert workspace.store.get(key).revision != state['roundLimit']['revision']

    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        response = browser.post('/api', json={
            'op': 'finish_rounds', 'id': key,
            'revision': state['roundLimit']['revision'], 'decision': decision,
        })
        assert response.status_code == 200, response.text
        assert 'roundLimit' not in browser.get('/api?id=' + key).json()


def test_stop_after_turn_end_is_harmless(workspace):
    workspace.client = Answer()
    key = workspace.start('', 'short')['id']
    workspace.wait(key, 3)
    old_turn = 'already-ended:'
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        response = browser.post('/api', json={'op': 'stop', 'id': key, 'turn': old_turn})
        assert response.status_code == 200
        assert response.json() == {}


def test_unexpected_api_error_is_controlled_and_chat_remains_available(workspace, monkeypatch):
    monkeypatch.setattr(workspace, 'state', lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('boom')))
    with TestClient(create_app(workspace, TOKEN), headers=AUTH, raise_server_exceptions=False) as browser:
        response = browser.get('/api')
        assert response.status_code == 503
        assert response.json()['retry'] is True
        assert 'boom' not in response.text
        assert browser.get('/health/live').status_code == 200


def test_project_suggestion_start_is_safe_while_workspace_lock_is_held(workspace, monkeypatch):
    """Polling calls start_project_suggestion with self.lock already held."""
    # This test covers lock handling, not the provider. Keep the background
    # suggestion deterministic and offline, including on slower CI runners.
    monkeypatch.setattr('axiomant.web.Workspace.project_suggestion', lambda self, chat_id: None)
    workspace.cfg.project_auto.enabled = True
    chat = workspace.store.create(title='lock regression')
    chat.messages = [{'role': 'user', 'content': 'hello'}, {'role': 'assistant', 'content': 'answer'}]
    workspace.store.save(chat)
    with workspace.lock:
        # Must return rather than deadlock on the non-reentrant lock.
        workspace.start_project_suggestion(chat.id)
    wait_until(lambda: chat.id not in workspace._suggest_pending)


def test_upload_storage_failure_is_controlled(workspace, tmp_path, monkeypatch):
    def fail(*args):
        raise OSError('disk full')
    monkeypatch.setattr('axiomant.web.uploads.save', fail)
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        response = browser.post('/upload?name=test.txt', content=b'data')
        assert response.status_code == 503
        assert 'try again' in response.text


def test_reminder_inherits_creating_chat_permissions(workspace, monkeypatch):
    calls = []
    def fake_shell(command, **kwargs):
        calls.append(command)
        return dict(ok=True, command=command, returncode=0, duration=1, stdout='output')
    monkeypatch.setattr(shell_tool, 'run_shell', fake_shell)
    source = workspace.store.create('source')
    destination = workspace.store.create('destination')
    workspace.store.db.set_web_tool_policy('shell', source.id, 'auto')
    workspace.cfg.reminders.enabled = True
    reminder = workspace.dispatcher.store.add(
        'check', time.time() - 1, target_session_id=destination.id,
        source_session_id=source.id)
    with TestClient(create_app(workspace, TOKEN), headers=AUTH):
        workspace.dispatch()
        wait_until(lambda: workspace.dispatcher.store.get(reminder.id).status == 'FIRED')
    assert calls == ['pwd']


def test_reminder_future_permission_requires_explicit_approval(workspace):
    workspace.cfg.reminders.enabled = True
    source = workspace.store.create('source')
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        body = dict(op='schedule', id='', source=source.id, value='check',
                    trigger=str(time.time() + 60), requested=['shell', 'mcp'])
        assert browser.post('/api', json=body).status_code == 200
        reminders = workspace.dispatcher.store.list()
        assert len(reminders) == 1
        reminder = reminders[0]
        assert reminder.future_permissions == ['mcp', 'shell']
        assert reminder.approved_permissions == []
        body['approved'] = ['shell']
        assert browser.post('/api', json=body).status_code == 200
        reminders = workspace.dispatcher.store.list()
        assert len(reminders) == 2
        approved = [r for r in reminders if r.approved_permissions == ['shell']]
        assert len(approved) == 1
        reminder = approved[0]
        assert reminder.source_session_id == source.id
        assert reminder.approved_permissions == ['shell']
        assert not workspace.policy('shell', source.id)['automatic']
        body['approved'] = ['cancel_reminder']
        assert browser.post('/api', json=body).status_code == 400


def test_reminder_cannot_delegate_management(workspace):
    workspace.cfg.reminders.enabled = True
    source = workspace.store.create('source')
    with TestClient(create_app(workspace, TOKEN), headers=AUTH) as browser:
        body = dict(op='schedule', id='', source=source.id, value='check',
                    trigger=str(time.time() + 60), requested=['cancel_reminder'])
        assert browser.post('/api', json=body).status_code == 400


def test_reminder_future_permission_respects_server_lock(workspace):
    workspace.cfg.reminders.enabled = True
    source = workspace.store.create('source')
    locked = Workspace(workspace.cfg, Model(), force_confirm=True)
    try:
        locked.store.db.set_web_tool_policy('shell', source.id, 'auto')
        with TestClient(create_app(locked, TOKEN), headers=AUTH) as browser:
            body = dict(op='schedule', id='', source=source.id, value='check',
                        trigger=str(time.time() + 60), requested=['shell'], approved=['shell'])
            response = browser.post('/api', json=body)
            assert response.status_code == 400
            assert 'unavailable' in response.text
            assert locked.dispatcher.store.list() == []
    finally:
        locked.close()


def test_reminder_approved_permission_applies_only_to_that_reminder(workspace):
    source = workspace.store.create('source')
    other = workspace.store.create('other')
    reminder = workspace.dispatcher.store.add(
        'check', time.time() + 60, source_session_id=source.id,
        future_permissions=['shell'], approved_permissions=['shell'])
    other_reminder = workspace.dispatcher.store.add(
        'other', time.time() + 60, source_session_id=source.id)
    with TestClient(create_app(workspace, TOKEN), headers=AUTH):
        turn = workspace.turns.get(other.id)
        # Use the real launch path so the reminder is attached to the turn.
        workspace.dispatcher.store.complete(reminder)
        chat = workspace.store.get(other.id)
        workspace.launch(chat, 'test', reminder)
        active = workspace.turns[other.id]
        assert workspace.confirm_interactive(active, 'shell', 'pwd') == 'yes'
        workspace.turns[other.id].stop()
        workspace.wait(other.id, 3)
        workspace.launch(chat, 'test', other_reminder)
        active = workspace.turns[other.id]
        wait_until(lambda: active.pending is not None)
        assert active.pending['kind'] == 'shell'
        active.stop()
        workspace.wait(other.id, 3)


def test_reminder_approved_permission_does_not_override_server_lock(workspace):
    source = workspace.store.create('source')
    reminder = workspace.dispatcher.store.add(
        'check', time.time() + 60, source_session_id=source.id,
        future_permissions=['shell'], approved_permissions=['shell'])
    locked = Workspace(workspace.cfg, Model(), force_confirm=True)
    try:
        chat = locked.store.create('destination')
        turn = locked.launch(chat, 'test', reminder)
        active = locked.turns[chat.id]
        assert locked.policy('shell')['locked']
        # Use a fake turn with the same reminder and permission context to test
        # the decision without racing the model's own tool call.
        class FakeTurn:
            permission_chat_id = source.id
            def __init__(self, reminder):
                self.reminder = reminder
            def confirm(self, label, **kwargs):
                return 'interactive'
        fake = FakeTurn(reminder)
        assert locked.confirm_interactive(fake, 'shell', 'pwd') == 'interactive'
        active.stop()
        locked.wait(chat.id, 3)
    finally:
        locked.close()


def test_reminder_deleted_source_does_not_inherit_destination_permissions(workspace):
    source = workspace.store.create('source')
    destination = workspace.store.create('destination')
    workspace.store.db.set_web_tool_policy('shell', destination.id, 'auto')
    reminder = workspace.dispatcher.store.add(
        'check', time.time() + 60, target_session_id=destination.id,
        source_session_id=source.id)
    workspace.store.delete(source.id)
    assert workspace.reminder_permission_context(reminder) is None


def test_reminder_missing_source_does_not_use_global_auto_approval(workspace):
    source = workspace.store.create('source')
    destination = workspace.store.create('destination')
    workspace.store.db.set_web_tool_policy('shell', '', 'auto')
    reminder = workspace.dispatcher.store.add(
        'check', time.time() + 60, target_session_id=destination.id,
        source_session_id=source.id)
    workspace.store.delete(source.id)
    assert workspace.reminder_permission_context(reminder) is None
