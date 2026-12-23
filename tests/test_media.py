import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from starlette.testclient import TestClient

from axiomant import media
from axiomant.agent import Agent
from axiomant.catalog import load_catalog, resolve_model, save_selected_id
from axiomant.config import load_config
from axiomant.storage import ChatStore, messages_for_api
from axiomant.ui import InteractiveApp
from axiomant.web import Workspace, create_app

PNG = b'\x89PNG\r\n\x1a\nexample'
MP3 = b'ID3example'
MP4 = b'\x00\x00\x00\x20ftypisom'
TOKEN = 't' * 40
AUTH = {'Authorization': 'Bearer ' + TOKEN}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / 'config.toml'
    path.write_text('[media]\nfiles_dir = "generated files"\n')
    for key in ('OPENAI_API_KEY', 'ELEVENLABS_API_KEY', 'XAI_API_KEY'):
        monkeypatch.setenv(key, 'key-' + key)
    monkeypatch.delenv('AXIOMANT_MODEL', raising=False)
    c = load_config(SimpleNamespace(config=path))
    c.reminders.enabled = False
    c.llm.model = 'text-default'
    assert c.files_dir == tmp_path / 'generated files'
    return c


def mock_http(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(media.httpx, 'Client', lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


def test_catalog_modalities(cfg):
    assert {m.output for m in load_catalog()} == {'image', 'music', 'video', 'speech', 'text'}
    for model in cfg.catalog:
        assert 'text' in model.inputs and model.output in model.capabilities
        assert ('image' in model.inputs) == model.supports_vision
        if model.output != 'text':
            assert not model.supports_tools and model.api_key_env
    save_selected_id('music_v1')
    assert load_config().llm.api_key == 'key-ELEVENLABS_API_KEY'
    override = load_config(SimpleNamespace(model='gpt-image-2'))
    assert override.llm.api_key == 'key-OPENAI_API_KEY'
    assert media.generator(override).output == 'image'


@pytest.mark.parametrize('model,endpoint,expected', [
    ('gpt-image-2', '/v1/images/generations', PNG),
    ('gpt-4o-mini-tts', '/v1/audio/speech', MP3),
    ('music_v1', '/v1/music', MP3),
    ('grok-imagine-video-1.5', '/v1/videos/generations', MP4),
])
def test_routes_and_persistence(cfg, monkeypatch, model, endpoint, expected):
    cfg.llm.model = model
    spec = media.generator(cfg)
    requests = []
    monkeypatch.setattr(media.time, 'sleep', lambda n: None)

    def handler(request):
        requests.append(request)
        if request.url.host == 'vidgen.x.ai':
            assert 'authorization' not in request.headers
            return httpx.Response(200, content=MP4)
        if spec.output == 'music':
            assert request.headers['xi-api-key'] == 'key-ELEVENLABS_API_KEY'
            assert request.url.params['output_format'] == 'mp3_44100_128'
        else:
            assert request.headers['authorization'] == 'Bearer key-' + spec.api_key_env
        if request.method == 'GET':
            assert request.url.path == '/v1/videos/job1'
            if len(requests) == 2:
                return httpx.Response(200, json={'status':'pending'})
            return httpx.Response(200, json={'status':'done','video':{'url':'https://vidgen.x.ai/demo.mp4'}})
        assert request.url.path == endpoint
        body = json.loads(request.content)
        assert body.get('model_id', body.get('model')) == model
        assert body.get('input', body.get('prompt')) == 'demo'
        assert 'private' not in str(body) and 'tools' not in body
        if spec.output == 'image':
            return httpx.Response(200, json={'data':[{'b64_json':base64.b64encode(PNG).decode()}]})
        if spec.output == 'video':
            return httpx.Response(200, json={'request_id':'job1'})
        return httpx.Response(200, content=MP3)

    mock_http(monkeypatch, handler)
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None)
    agent.chat = store.draft()
    agent.chat.messages.append({'role':'user','content':'private'})
    assert agent.tools() == []
    agent.run('demo', Mock())
    saved = store.get(agent.chat.id)
    name = saved.messages[-1]['media']
    assert media.file_path(cfg.files_dir, name).read_bytes() == expected
    assert 'media' not in messages_for_api(saved.messages)[-1]
    assert sum(r.method == 'POST' for r in requests) == 1


def test_bad_video_url_and_error_cleanup(cfg, monkeypatch):
    spec = resolve_model(cfg.catalog, 'grok-imagine-video-1.5')
    monkeypatch.setattr(media.time, 'sleep', lambda n: None)
    results = iter([{'request_id':'job'}, {'status':'done','video':{'url':'https://other.invalid/video.mp4'}}])
    mock_http(monkeypatch, lambda r: httpx.Response(200, json=next(results)))
    with pytest.raises(media.MediaError, match='host'):
        media.generate(cfg, spec, 'test')
    assert not list(cfg.files_dir.iterdir())


@pytest.mark.parametrize('status,body', [(200,b'<html>bad</html>'), (401,b'secret'), (429,b'secret')])
def test_bad_audio(cfg, monkeypatch, status, body):
    mock_http(monkeypatch, lambda r: httpx.Response(status, content=body))
    with pytest.raises(media.MediaError) as exc:
        media.generate(cfg, resolve_model(cfg.catalog,'music_v1'), 'test')
    assert 'secret' not in str(exc.value)
    assert not list(cfg.files_dir.iterdir())


def test_web_file_access(cfg, monkeypatch):
    def fake_generate(cfg, spec, prompt):
        cfg.files_dir.mkdir()
        name = 'a'*32 + '.mp3'
        (cfg.files_dir / name).write_bytes(MP3)
        return name
    monkeypatch.setattr(media, 'generate', fake_generate)
    ws = Workspace(cfg, None)
    with TestClient(create_app(ws, TOKEN)) as browser:
        result = browser.post('/api', headers=AUTH, json={'model':'music_v1', 'prompt':'demo'})
        key = result.json()['id']
        ws.worker.join(3)
        transcript = browser.get('/api?id=' + key, headers=AUTH).json()
        name = transcript['items'][-1]['media']
        url = '/files/' + name
        assert browser.get(url).status_code == 401
        assert browser.get('/files/config.toml', headers=AUTH).status_code == 404
        data = browser.get(url, headers=AUTH)
        assert data.content == MP3 and data.headers['content-type'] == 'audio/mpeg'
        assert data.headers['x-content-type-options'] == 'nosniff'
        (cfg.files_dir / name).unlink()
        assert browser.get(url, headers=AUTH).status_code == 404


def test_terminal_open_only_generated_files(cfg, monkeypatch):
    cfg.files_dir.mkdir()
    name = '1'*32 + '.png'
    path = cfg.files_dir / name
    path.write_bytes(PNG)
    app = InteractiveApp.__new__(InteractiveApp)
    app.cfg, app.console = cfg, Mock()
    app.chat = SimpleNamespace(messages=[{'role':'assistant','media':name},
                                         {'role':'assistant','media':'../program.exe'}])
    launch = Mock()
    monkeypatch.setattr('axiomant.ui.sys.platform', 'linux')
    monkeypatch.setattr('axiomant.ui.subprocess.Popen', launch)
    app._handle_command('/files')
    app._handle_command('/open 2')
    launch.assert_not_called()
    app._handle_command('/open')
    assert launch.call_args.args[0] == ['xdg-open', str(path.resolve())]


@pytest.mark.parametrize('spec', [m for m in load_catalog() if m.provider == 'openrouter' and m.output != 'text'],
                         ids=lambda m: m.id)
def test_router_media(cfg, spec, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'router-only')
    monkeypatch.setattr(media.time, 'sleep', lambda _: None)
    requests = []
    url = 'https://openrouter.ai/api/v1/videos/job1'
    jpeg = b'\xff\xd8\xffexample'

    def handle(req):
        requests.append(req)
        assert req.url.host == 'openrouter.ai'
        assert req.headers['authorization'] == 'Bearer router-only'
        if req.method == 'GET':
            if str(req.url) == url:
                return httpx.Response(200, json={'status':'completed', 'unsigned_urls':[url + '/content']})
            assert str(req.url) == url + '/content'
            return httpx.Response(200, content=MP4)
        body = json.loads(req.content)
        assert body['model'] == spec.id
        if spec.output == 'video':
            assert req.url.path == '/api/v1/videos' and body['duration'] == 4
            return httpx.Response(200, json={'status':'pending', 'polling_url':url})
        if spec.output == 'image':
            assert req.url.path == '/api/v1/images' and body['response_format'] == 'b64_json'
            return httpx.Response(200, json={'data':[{'b64_json':base64.b64encode(jpeg).decode()}]})
        if spec.output == 'speech':
            assert req.url.path == '/api/v1/audio/speech' and body['input'] == 'test'
            assert body['voice'] != 'alloy'
            return httpx.Response(200, content=MP3)
        assert req.url.path == '/api/v1/chat/completions'
        assert body['stream'] and body['modalities'] == ['audio','text']
        stream = ': keepalive\n\n'
        for part in (MP3[:4], MP3[4:]):
            audio = {'data':base64.b64encode(part).decode()}
            stream += 'data: ' + json.dumps({'choices':[{'delta':{'audio':audio}}]}) + '\r\n\r\n'
        return httpx.Response(200, text=stream + 'data: [DONE]\n\n')

    mock_http(monkeypatch, handle)
    name = media.generate(cfg, spec, 'test')
    assert (cfg.files_dir / name).read_bytes() == {'image':jpeg, 'video':MP4}.get(spec.output, MP3)
    assert sum(req.method == 'POST' for req in requests) == 1


def test_router_rejects_foreign_video_url_and_truncated_music(cfg, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'router-only')
    def handle(req):
        assert req.url.host == 'openrouter.ai'
        return httpx.Response(200, json={'status':'completed','unsigned_urls':['https://other.invalid/file']})
    mock_http(monkeypatch, handle)
    with pytest.raises(media.MediaError, match='URL'):
        media.generate(cfg, resolve_model(cfg.catalog, 'meta/muse-video-2'), 'demo')
    with pytest.raises(media.MediaError, match='Incomplete'):
        list(media._router_music([b'data: {"choices":[]}', b'\n\n']))
    assert not list(cfg.files_dir.iterdir())
