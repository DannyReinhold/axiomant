import json
import time

import httpx
import pytest
from starlette.testclient import TestClient

from axiomant import media, problems, screenshot_tool, voice
from axiomant.catalog import load_catalog
from axiomant.config import AppConfig
from axiomant.llm import LLMError
from axiomant.web import Workspace, create_app

AUTH = {'Authorization': 'Bearer ' + 'v' * 40}
PNG = b'\x89PNG\r\n\x1a\nexample'
MP3 = b'ID3' + b'x' * 60


class Model:
    def __init__(self, call=None, error=None):
        self.call, self.error, self.seen = call, error, []

    def stream_chat(self, messages, tools):
        self.seen.append((messages, tools))
        if self.error:
            raise self.error
        if self.call and messages[-1]['role'] == 'user' and isinstance(messages[-1]['content'], str):
            yield 'tool_calls', [{'id': 'c1', 'function': {'name': self.call[0], 'arguments': self.call[1]}}]
        else:
            yield 'content', 'Hello there'
        yield 'done', 'stop'


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    made = []

    def build(model, **kw):
        cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders',
                        config_path=tmp_path / 'config.toml', catalog=load_catalog())
        cfg.reminders.enabled = False
        cfg.project_auto.enabled = False
        cfg.llm.model = 'test'
        cfg.llm.supports_vision = True
        made.append(Workspace(cfg, model, **kw))
        return made[-1]
    yield build
    for ws in made:
        ws.close()


def approval(ws, key):
    for _ in range(200):
        found = ws.state(key, '').get('approval')
        if found or key not in ws.turns:
            return found
        time.sleep(0.01)
    raise AssertionError('no approval')


def test_test_screenshot_scope(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    folder = tmp_path / 'axiomant' / 'test-screenshots'
    folder.mkdir(parents=True)
    (folder / 'ok.png').write_bytes(PNG)
    secret = tmp_path / 'private.png'
    secret.write_bytes(PNG)
    assert screenshot_tool.test_image(str(folder / 'ok.png'))
    assert not screenshot_tool.test_image(str(secret))
    assert not screenshot_tool.test_image(str(folder / '..' / '..' / 'private.png'))
    assert not screenshot_tool.test_image(str(folder / 'missing.png'))
    try:
        (folder / 'link.png').symlink_to(secret)
    except OSError:
        return
    assert not screenshot_tool.test_image(str(folder / 'link.png'))


def test_always_allow_test_screenshots_only(make, tmp_path):
    folder = tmp_path / 'axiomant' / 'test-screenshots'
    folder.mkdir(parents=True)
    (folder / 'ok.png').write_bytes(PNG)
    (tmp_path / 'private.png').write_bytes(PNG)
    model = Model(('read_screenshot', json.dumps({'path': str(folder / 'ok.png')})))
    ws = make(model)
    with TestClient(create_app(ws, 'v' * 40), headers=AUTH) as web:
        key = web.post('/api', json={'prompt': 'look'}).json()['id']
        pending = approval(ws, key)
        assert pending['kind'] == 'test_screenshot' and pending['canTrustChat']
        # An older chat-specific "ask" must not defeat the new global choice.
        ws.store.db.set_web_tool_policy('test_screenshot', key, 'ask')
        assert web.post('/api', json=dict(id=pending['id'], allow=True, scope='global')).status_code == 200
        ws.wait(key, 3)
        policies = web.get('/api?id=' + key).json()['policies']
        assert policies['test_screenshot']['automatic']
        assert not policies['shell']['automatic'] and not policies['mcp']['automatic']
        other = web.post('/api', json={'prompt': 'again'}).json()['id']
        assert approval(ws, other) is None
        model.call = ('read_screenshot', json.dumps({'path': str(tmp_path / 'private.png')}))
        third = web.post('/api', json={'prompt': 'private'}).json()['id']
        pending = approval(ws, third)
        assert pending and not pending['canTrustChat']
        assert web.post('/api', json=dict(id=pending['id'], allow=True, scope='global')).status_code == 400
        web.post('/api', json=dict(id=pending['id'], allow=False))
        ws.wait(third, 3)
        bad = dict(op='tool_policy', kind='everything', scope='global', mode='auto')
        assert web.post('/api', json=bad).status_code == 400
        assert web.post('/api', json=dict(bad, kind='test_screenshot', mode='ask')).status_code == 200
        assert not ws.policy('test_screenshot')['automatic']


def test_server_lock_covers_new_policies(make):
    ws = make(Model(), force_confirm=True)
    ws.store.db.set_web_tool_policy('remember', '', 'auto')
    assert all(p['locked'] and not p['automatic'] for p in ws.policies().values())


def test_voice_turn(make, monkeypatch):
    model = Model()
    ws = make(model)
    monkeypatch.setattr(voice, 'transcribe', lambda data: 'Hi')
    monkeypatch.setattr(voice, 'speak', lambda text, name: MP3)
    with TestClient(create_app(ws, 'v' * 40)) as web:
        assert web.post('/voice/transcribe', content=b'x').status_code == 401
        web.headers.update(AUTH)
        assert web.post('/voice/transcribe', content=b'x' * 99).json() == {'text': 'Hi'}
        sound = web.post('/voice/speech', json={'text': 'Hi', 'voice': 'marin'})
        assert sound.content == MP3 and 'no-store' in sound.headers['cache-control']
        assert web.post('/voice/other', content=b'x').status_code == 404
        assert web.post('/voice/speech', content=b'[]').status_code == 400
        result = web.post('/api', json={'prompt': 'Hi', 'spoken': True}).json()
        ws.wait(result['id'], 3)
        messages, tools = model.seen[0]
        # A voice turn is a normal chat turn: same tool catalog, only the
        # spoken style changes.
        assert tools and 'spoken conversation' in messages[0]['content']
        item = web.get('/api?id=' + result['id']).json()['items'][-1]
        assert item['voiceTurn'] == result['voiceTurn'] and item['text'] == 'Hello there'
        assert web.post('/api', json={'prompt': 'x', 'spoken': True, 'attachments': ['a']}).status_code == 400


REAL_CLIENT = httpx.Client


def mock_openai(monkeypatch, handler):
    monkeypatch.setenv('OPENAI_API_KEY', 'key')
    monkeypatch.setattr(voice.httpx, 'Client', lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))


def test_voice_provider(monkeypatch):
    sent = []

    def handle(req):
        sent.append(req)
        return httpx.Response(200, content=MP3 if req.url.path.endswith('speech') else b' Hallo ')
    mock_openai(monkeypatch, handle)
    assert voice.speak('Hallo', 'marin') == MP3
    assert voice.transcribe(b'\x1aE\xdf\xa3' + b'x' * 50) == 'Hallo'
    assert all(r.url.host == 'api.openai.com' for r in sent)
    for bad in (b'', b'x' * 50, b'x' * (voice.MAX_INPUT + 1)):
        with pytest.raises(ValueError):
            voice.transcribe(bad)
    with pytest.raises(ValueError):
        voice.speak('Hallo', 'unknown')
    mock_openai(monkeypatch, lambda r: httpx.Response(429, json={'error': {'code': 'insufficient_quota', 'message': 'secret'}}))
    with pytest.raises(media.MediaError, match='no credits') as exc:
        voice.speak('Hallo', 'marin')
    assert 'secret' not in str(exc.value)


@pytest.mark.parametrize('status,text,expected', [
    (None, 'You have no credits remaining.', 'no credits'), (429, 'insufficient_quota', 'no credits'),
    (402, '', 'no credits'), (429, 'slow down', 'limiting requests'), (401, '', 'API key'),
    (400, 'maximum context length is 5', '/compact'), (400, 'moderation blocked', 'content rules'),
    (404, '', 'does not offer'), (503, '', 'temporary problem'), (400, 'odd', 'did not accept')])
def test_explanations(status, text, expected):
    assert expected in problems.explain('openai', status, text)
    assert problems.explain('openai', None, 'something odd') is None


def test_turn_error_suggests_other_provider(make, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'a')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'b')
    ws = make(Model(error=LLMError('APIError: You have no credits remaining. key sk-secret')))
    ws.cfg.llm.model = 'gpt-6.3-astra'
    key = ws.action({'prompt': 'hi'})['id']
    ws.wait(key, 3)
    error = ws.state(key, '')['error']
    assert 'no credits' in error and 'platform.openai.com' in error and 'via OpenRouter' in error
    assert 'sk-secret' not in error


def test_macos_advisory_does_not_gate_deployment():
    from axiomant.problems import macos_status
    required = [
        {'name':'test (ubuntu-latest, 3.10)','conclusion':'success'},
        {'name':'dependency-floor','conclusion':'success'},
        {'name':'macos','conclusion':'failure'},
    ]
    needed = {'dependency-floor'} | {f'test (ubuntu-latest, 3.{v})' for v in range(10,13)}
    assert not needed.issubset({c['name'] for c in required if c.get('conclusion')=='success'})
    required += [{'name':f'test (ubuntu-latest, 3.{v})','conclusion':'success'} for v in range(10,13) if not any(c['name']==f'test (ubuntu-latest, 3.{v})' for c in required)]
    assert needed.issubset({c['name'] for c in required if c.get('conclusion')=='success'})
    assert not any(c.get('conclusion')!='success' and c.get('name') not in {'macos','windows'} for c in required)
    assert macos_status(required)['status']=='failure'
    assert macos_status(required+[{'name':'macos','conclusion':'success'}])['status']=='success'
    assert macos_status([])['status']=='pending'


def test_project_and_chat_write_policies_are_independent(make):
    ws = make(Model())
    db = ws.store.db
    db.set_web_tool_policy('create_project', '', 'auto')
    policies = ws.policies()
    assert policies['create_project']['automatic']
    assert not policies['move_chat']['automatic']
    assert not policies['shell']['automatic']

    db.set_web_tool_policy('move_chat', '', 'auto')
    assert ws.policy('move_chat')['automatic']
    assert ws.policy('create_project')['automatic']
