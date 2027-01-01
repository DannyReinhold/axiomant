import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from starlette.testclient import TestClient

from dataclasses import replace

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
    assert agent.tools(include_hidden=True) == []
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
        ws.wait(key, 3)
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


@pytest.mark.parametrize('model,voice,total', [
    ('gpt-4o-mini-tts', 'marin', 13),
    ('qwen/qwen-audio-3.1-tts-flash', 'Emily_v3.1', 153),
    ('elevenlabs/eleven-v4', 'sarah', 21),
    ('mistralai/voxtral-mini-tts-3-1', 'en_paul_neutral', 66),
])
def test_voice_audition_and_send(cfg, monkeypatch, model, voice, total):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'router')
    requests = []

    def handle(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, content=MP3)

    mock_http(monkeypatch, handle)
    ws = Workspace(cfg, None)
    with TestClient(create_app(ws, TOKEN)) as browser:
        models = browser.get('/api?models=1', headers=AUTH).json()['models']
        fields = next(m['options'] for m in models if m['id'] == model)
        assert len(fields['voice']['values']) == total
        options = {'voice': voice}
        if model == 'mistralai/voxtral-mini-tts-3-1':
            options['custom_voice_id'] = 'custom-voice-123'
        if model not in ('elevenlabs/eleven-v4', 'mistralai/voxtral-mini-tts-3-1'):
            options.update(speed=0.9, instructions='Warm, friendly')
        else:
            assert 'speed' not in fields and 'instructions' not in fields
        sample = dict(op='voice_preview', text='Sample', model=model, options=options)
        assert browser.post('/api', json=sample).status_code == 401
        preview = browser.post('/api', headers=AUTH, json=sample)
        assert preview.content == MP3 and preview.headers['content-type'] == 'audio/mpeg'
        assert not ws.store.list() and not cfg.files_dir.exists()
        expected = dict(options, model=model, input='Sample', response_format='mp3')
        expected.pop('custom_voice_id', None)
        if model == 'mistralai/voxtral-mini-tts-3-1':
            expected['voice'] = 'custom-voice-123'
        assert requests == [expected]
        response = browser.post('/api', headers=AUTH, json=dict(prompt='Real', model=model, options=options))
        ws.wait(response.json()['id'], 3)
        assert requests[-1] == dict(requests[0], input='Real')
        assert ws.chat(response.json()['id']).messages[-1]['media'].endswith('.mp3')
        if model != 'mistralai/voxtral-mini-tts-3-1':
            assert resolve_model(ws.cfg.catalog, model).extra_body['voice'] != voice
        assert ws.cfg.llm.model == 'text-default'


def test_preview_and_media_option_validation(cfg, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'router')
    mock_http(monkeypatch, lambda req: pytest.fail('Unexpected billable request'))
    ws = Workspace(cfg, None)
    with TestClient(create_app(ws, TOKEN), headers=AUTH) as browser:
        preview = dict(op='voice_preview', text='Hi', model='gpt-4o-mini-tts')
        for bad in [dict(text=' '), dict(text='x'*161), dict(model='gpt-image-2'),
                    dict(options={'voice':'fake'}), dict(options={'speed':True}),
                    dict(options={'instructions':'a'*401}), dict(options={'input':'other'})]:
            assert browser.post('/api', json={**preview, **bad}).status_code == 400
        for model, options in [('gpt-image-2', {'voice':'alloy'}), ('text-default', {'speed':1}),
                               ('meta/muse-video-2', {'duration':999}), ('gpt-image-2', {'n':50}),
                               ('elevenlabs/eleven-v4', {'speed':1.5}), ('music_v1', {'force_instrumental':1})]:
            assert browser.post('/api', json=dict(prompt='test', model=model, options=options)).status_code == 400
        assert not ws.store.list()


def test_media_controls_per_model(cfg):
    from axiomant.media_options import controls, with_options
    for spec in cfg.catalog:
        fields = controls(spec)
        assert spec.output != 'text' or not fields
        defaults = {k: f['default'] for k, f in fields.items() if f['default'] is not None}
        with_options(spec, defaults)
    video = resolve_model(cfg.catalog, 'meta/muse-video-2')
    changed = with_options(video, {'aspect_ratio':'9:16', 'duration':8})
    assert changed.extra_body == {'aspect_ratio':'9:16', 'duration':8, 'resolution':'720p'}
    assert video.extra_body['duration'] == 4
    image = resolve_model(cfg.catalog, 'gpt-image-2')
    assert with_options(image, {'size':'1536x1024', 'quality':'high'}).extra_body['quality'] == 'high'


def test_named_presets_shared_and_versioned(cfg):
    def request(client, action='list', **data):
        return client.post('/api', json=dict(op='presets', action=action, **data), headers=AUTH)

    laptop = Workspace(cfg, None)
    phone = Workspace(cfg, None)
    with TestClient(create_app(laptop, TOKEN)) as a, TestClient(create_app(phone, TOKEN)) as b:
        assert a.post('/api', json={'op':'presets'}).status_code == 401
        starters = request(a).json()['presets']
        assert {p['name'] for p in starters} == {
            'German narrator', 'Audiobook', 'Desktop wallpaper', 'Smartphone wallpaper',
            'Short video', 'Cinematic video'}
        example = next(p for p in starters if p['name'] == 'Audiobook')
        options = dict(example['options'], speed=1.1)
        fields = dict(name='My reader', model=example['model'], options=options)
        saved = request(a, 'create', **fields).json()['presets'][0]
        assert saved['revision'] == 1 and saved['options'] == options
        assert request(b).json()['presets'][0] == saved
        assert request(b, 'create', **dict(fields, name=' MY READER ')).status_code == 409
        update = dict(saved, name='Evening', options=dict(options, speed=0.75))
        changed = request(b, 'update', **update).json()['presets'][0]
        assert changed['name'] == 'Evening' and changed['revision'] == 2
        assert request(a, 'update', **saved).status_code == 409
        assert request(a, 'delete', **saved).status_code == 409
        assert not laptop.store.list() and not cfg.files_dir.exists()
    with TestClient(create_app(Workspace(cfg, None), TOKEN)) as restarted:
        assert request(restarted).json()['presets'][0] == changed
        assert request(restarted, 'delete', **changed).json()['presets'] == starters


def test_presets_reject_invalid_data(cfg):
    with TestClient(create_app(Workspace(cfg, None), TOKEN), headers=AUTH) as client:
        body = dict(op='presets', action='create', name='Sample', model='gpt-4o-mini-tts', options={})
        for invalid in (dict(name=' '), dict(name='a'*65), dict(options={'voice':'invalid'}),
                        dict(options={'api_key':'secret'}), dict(model='missing'), dict(model='gpt-6-luna'),
                        dict(action='update'), dict(action='delete'), dict(options=None)):
            assert client.post('/api', json={**body, **invalid}).status_code == 400
        assert all(p['starter'] for p in client.post('/api', json={'op':'presets'}).json()['presets'])


def test_web_text_finishes_while_video_is_running(cfg, monkeypatch):
    from threading import Event

    started, release = Event(), Event()

    def generate(cfg, spec, prompt):
        assert spec.output == 'video'
        started.set()
        assert release.wait(10)
        return 'a'*32 + '.mp4'

    class Text:
        def stream_chat(self, messages, tools):
            yield 'content', 'text reply'
            yield 'done', 'stop'

    monkeypatch.setattr(media, 'generate', generate)
    ws = Workspace(cfg, Text())
    with TestClient(create_app(ws, TOKEN), headers=AUTH) as browser:
        video = browser.post('/api', json={'model':'grok-imagine-video-1.5', 'prompt':'movie'}).json()['id']
        try:
            assert started.wait(3)
            text = browser.post('/api', json={'prompt':'hello'}).json()['id']
            ws.wait(text, 3)
            assert ws.chat(text).messages[-1]['content'] == 'text reply'
            assert browser.get('/api?id='+video).json()['status'] == 'Generating video'
            assert browser.post('/api', json={'id':video,'prompt':'again'}).status_code == 409
        finally:
            release.set()
        ws.wait(video, 3)
        assert ws.chat(video).messages[-1]['media'].endswith('.mp4')


def test_stop_video_during_polling(cfg, monkeypatch):
    from threading import Event

    started = Event()
    def handler(request):
        started.set()
        return httpx.Response(200, json={'request_id':'job'})

    mock_http(monkeypatch, handler)
    ws = Workspace(cfg, None)
    try:
        key = ws.start('', 'movie', model='grok-imagine-video-1.5')['id']
        assert started.wait(3)
        ws.action(dict(op='stop', id=key, turn=ws.state(key, '')['turn']))
        ws.wait(key, 2)
        assert ws.errors[key] == 'Stopped by user'
        assert not list(cfg.files_dir.iterdir())
    finally:
        ws.close()


def sample_photo(color='blue'):
    from io import BytesIO
    from PIL import Image
    buf = BytesIO()
    Image.new('RGB', (64, 64), color).save(buf, 'PNG')
    return buf.getvalue()


def test_profile_pair_video_and_privacy(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'test')
    cfg.uploads_dir = tmp_path / 'uploads'
    ws = Workspace(cfg, None)
    sent = []

    def provider(req):
        if req.method == 'GET':
            return httpx.Response(200, content=MP4)
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={'status':'completed', 'unsigned_urls':[str(req.url)+'/test/content']})

    with TestClient(create_app(ws, TOKEN)) as browser:
        assert browser.post('/api', json={'op':'references'}).status_code == 401
        assert browser.get('/references/abc').status_code == 401
        browser.headers.update(AUTH)
        mock_http(monkeypatch, provider)
        for name, color in [('Alice','red'), ('Bob','blue'), ('Other','green')]:
            upload = browser.post('/upload?name=test.png', content=sample_photo(color)).json()['name']
            create = dict(op='references', action='create', name=name, kind='Person', uploads=[upload])
            result = browser.post('/api', json=create)
            assert result.status_code == 200
        profiles = browser.post('/api', json={'op':'references'}).json()['profiles']
        assert not sent and len(profiles) == 3
        items = [dict(photo=p['photos'][0]['id'], revision=p['revision']) for p in profiles[:2]]
        url = '/references/' + items[0]['photo']
        assert browser.get(url).headers['content-type'] == 'image/jpeg'
        body = dict(model='meta/muse-video-2', prompt='Walk', mediaInput=dict(mode='references', items=items))
        for model in ['google/veo-3.1-lite', 'music_v1', 'text-default']:
            assert browser.post('/api', json=dict(body, model=model)).status_code == 400
        key = browser.post('/api', json=body).json()['id']
        ws.wait(key, 3)
        assert sent[0]['prompt'].endswith('#1: Alice; #2: Bob')
        parts = sent[0]['input_references']
        assert len(parts) == 2 and parts[0] != parts[1] and 'Other' not in str(sent)
        assert parts[0]['image_url']['url'].startswith('data:image/jpeg;base64,')
        assert 'frame_images' not in sent[0]
        assert browser.get('/api?id='+key).json()['items'][0]['mediaLabels'] == ['#1 · Alice', '#2 · Bob']
        history = ws.chat(key).messages
        assert 'base64' not in str(history) and 'Alice' not in str(messages_for_api(history))
        update = dict(op='references', action='update', id=profiles[0]['id'], revision=1, name='New', kind='Person')
        assert browser.post('/api', json=update).status_code == 200
        assert browser.post('/api', json=update).status_code == 400
        assert browser.post('/api', json=body).status_code == 400
        assert browser.post('/api', json=dict(update, action='delete', revision=2)).status_code == 200
        assert browser.get(url).status_code == 404
        assert browser.post('/api', json=body).status_code == 400
        assert len(sent) == 1


@pytest.mark.parametrize('model,mode,count', [
    ('google/veo-3.1-lite','frames',2), ('x-ai/grok-imagine-video-1.5','start',1),
    ('grok-imagine-video-1.5','start',1), ('meta/muse-video-2','edit',1),
    ('meta/muse-video-2','extend',1), ('meta/muse-image-2','references',2), ('gpt-image-2','references',2)])
def test_input_payloads(cfg, tmp_path, monkeypatch, model, mode, count):
    from axiomant import references, uploads
    monkeypatch.setenv('OPENROUTER_API_KEY', 'test')
    cfg.uploads_dir = tmp_path / 'uploads'
    spec = resolve_model(cfg.catalog, model)
    data = MP4 if mode in ('edit','extend') else sample_photo()
    items = [dict(upload=uploads.save(cfg.uploads_dir, 'test', data)) for _ in range(count)]
    inputs = references.prepare(cfg, spec, dict(mode=mode, items=items))
    seen = []

    def provider(req):
        seen.append(req)
        return httpx.Response(400)

    mock_http(monkeypatch, provider)
    with pytest.raises(media.MediaError, match='HTTP 400'):
        media.generate(cfg, spec, 'test', inputs)
    req, = seen
    if model == 'gpt-image-2':
        assert req.url.path.endswith('/images/edits') and req.content.count(b'name="image[]"') == 2
        return
    body = json.loads(req.content)
    if spec.provider == 'xai':
        assert body['image']['url'].startswith('data:image/jpeg;')
    elif mode in ('edit','extend'):
        assert body['task'] == mode and body['input_references'][0]['video_url']['url'].startswith('data:video/mp4;')
    elif mode == 'references':
        assert len(body['input_references']) == count
    else:
        assert [f['frame_type'] for f in body['frame_images']] == ['first_frame','last_frame'][:count]


def test_voxtral_direct_voice_id_and_openrouter_custom_id(cfg, monkeypatch):
    from axiomant.media_options import with_options
    monkeypatch.setenv('MISTRAL_API_KEY', 'mistral-key')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'router-key')
    direct = resolve_model(cfg.catalog, 'voxtral-mini-tts-3-1')
    router = resolve_model(cfg.catalog, 'mistralai/voxtral-mini-tts-3-1')
    assert with_options(direct, {'voice_id': 'gb_jane_neutral'}).extra_body['voice_id'] == 'gb_jane_neutral'
    assert with_options(direct, {'voice_id': 'custom-voice-123'}).extra_body['voice_id'] == 'custom-voice-123'
    assert with_options(router, {'custom_voice_id': 'custom-voice-123'}).extra_body['voice'] == 'custom-voice-123'
    assert 'custom_voice_id' not in with_options(router, {'custom_voice_id': 'custom-voice-123'}).extra_body
    for bad in ('https://example.com/voice', '../voice', 'voice id'):
        with pytest.raises(ValueError):
            with_options(direct, {'voice_id': bad})
    requests = []
    def handle(req):
        requests.append(req)
        return httpx.Response(200, json={'audio_data': base64.b64encode(MP3).decode()})
    mock_http(monkeypatch, handle)
    name = media.generate(cfg, with_options(direct, {'voice_id': 'gb_jane_neutral'}), 'Hello')
    assert (cfg.files_dir / name).read_bytes() == MP3
    body = json.loads(requests[0].content)
    assert requests[0].url.host == 'api.mistral.ai'
    assert requests[0].headers['authorization'] == 'Bearer mistral-key'
    assert body == {'model': 'voxtral-mini-tts-3-1', 'input': 'Hello', 'response_format': 'mp3',
                    'stream': False, 'voice_id': 'gb_jane_neutral'}


def test_voxtral_direct_default_voice(cfg, monkeypatch):
    monkeypatch.setenv('MISTRAL_API_KEY', 'mistral-key')
    spec = resolve_model(cfg.catalog, 'voxtral-mini-tts-3-1')
    requests = []
    def handle(req):
        requests.append(req)
        return httpx.Response(200, json={'audio_data': base64.b64encode(MP3).decode()})
    mock_http(monkeypatch, handle)
    name = media.generate(cfg, spec, 'Hello')
    assert (cfg.files_dir / name).read_bytes() == MP3
    body = json.loads(requests[0].content)
    assert body['voice_id'] == 'gb_jane_neutral'
    assert 'ref_audio' not in body


def test_voxtral_voice_reference_is_base64_not_openrouter_input(cfg, tmp_path, monkeypatch):
    from axiomant import references, uploads
    monkeypatch.setenv('MISTRAL_API_KEY', 'mistral-key')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'router-key')
    cfg.uploads_dir = tmp_path / 'uploads'
    spec = resolve_model(cfg.catalog, 'voxtral-mini-tts-3-1')
    spec = replace(spec, extra_body={})
    upload = uploads.save(cfg.uploads_dir, 'voice.mp3', MP3)
    inputs = references.prepare(cfg, spec, dict(mode='voice_reference', items=[dict(upload=upload)]))
    assert inputs.assets == [('audio/mpeg', MP3)]
    requests = []
    def handle(req):
        requests.append(req)
        return httpx.Response(200, json={'audio_data': base64.b64encode(MP3).decode()})
    mock_http(monkeypatch, handle)
    name = media.generate(cfg, spec, 'Hello', inputs)
    assert (cfg.files_dir / name).read_bytes() == MP3
    body = json.loads(requests[0].content)
    assert body['ref_audio'] == base64.b64encode(MP3).decode()
    assert 'input_references' not in body and 'voice_id' not in body
    # The same audio mode is not available on OpenRouter, whose Voxtral endpoint rejects references.
    router = resolve_model(cfg.catalog, 'mistralai/voxtral-mini-tts-3-1')
    with pytest.raises(ValueError):
        references.prepare(cfg, router, dict(mode='voice_reference', items=[dict(upload=upload)]))


def test_voxtral_rejects_conflicting_voice_and_invalid_audio(cfg, tmp_path, monkeypatch):
    from axiomant import references, uploads
    monkeypatch.setenv('MISTRAL_API_KEY', 'mistral-key')
    cfg.uploads_dir = tmp_path / 'uploads'
    spec = resolve_model(cfg.catalog, 'voxtral-mini-tts-3-1')
    upload = uploads.save(cfg.uploads_dir, 'voice.mp3', MP3)
    inputs = references.prepare(cfg, spec, dict(mode='voice_reference', items=[dict(upload=upload)]))
    custom = replace(spec, extra_body={'voice_id': 'custom-voice-123'})
    with pytest.raises(media.MediaError, match='not both'):
        media.generate(cfg, custom, 'Hello', inputs)
    bad = uploads.save(cfg.uploads_dir, 'not-audio.mp3', b'not audio')
    with pytest.raises(ValueError, match='MP3, WAV or OGG'):
        references.prepare(cfg, spec, dict(mode='voice_reference', items=[dict(upload=bad)]))


def test_reject_invalid_media_inputs(cfg, tmp_path):
    from axiomant import references, uploads
    cfg.uploads_dir = tmp_path / 'uploads'
    spec = resolve_model(cfg.catalog, 'meta/muse-video-2')
    bad = uploads.save(cfg.uploads_dir, 'broken.png', PNG)
    for items in [[], [{'upload':bad}], [{'upload':'../bad'}], [{'photo':'bad'}], [{}]*6]:
        with pytest.raises(ValueError):
            references.prepare(cfg, spec, dict(mode='references', items=items))
    with pytest.raises(ValueError):
        references.manage(cfg, dict(action='create', name='Test', kind='Person', uploads=[bad]))
    assert not references.manage(cfg, {})['profiles']
