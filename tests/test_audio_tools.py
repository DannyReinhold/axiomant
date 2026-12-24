import base64
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import wave

import httpx
import pytest

from axiomant import audio_tools, media, references, uploads
from axiomant.catalog import resolve_model
from axiomant.config import load_config


FFMPEG = os.environ.get('AXIOMANT_TEST_FFMPEG', 'ffmpeg')


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / 'config.toml'
    path.write_text('[media]\nfiles_dir = "generated files"\n')
    monkeypatch.delenv('AXIOMANT_MODEL', raising=False)
    config = load_config(type('A', (), {'config': str(path), 'base_url': None, 'model': None})())
    config.reminders.enabled = False
    config.llm.model = 'text-default'
    config.uploads_dir = tmp_path / 'uploads'
    return config


@pytest.fixture
def ogg(tmp_path, monkeypatch):
    if not Path(FFMPEG).is_file() and not shutil.which(FFMPEG):
        pytest.skip('ffmpeg is not installed for the OGG integration tests')
    source = tmp_path / 'source.wav'
    subprocess.run([
        FFMPEG, '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
        'sine=frequency=440:duration=2', '-c:a', 'pcm_s16le', '-y', str(source),
    ], check=True, capture_output=True)
    output = tmp_path / 'reference.ogg'
    subprocess.run([
        FFMPEG, '-hide_banner', '-loglevel', 'error', '-i', str(source),
        '-c:a', 'libvorbis', '-y', str(output),
    ], check=True, capture_output=True)
    monkeypatch.setenv('AXIOMANT_FFMPEG', FFMPEG)
    return output.read_bytes()


def mock_http(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(media.httpx, 'Client', lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


def test_ogg_to_wav_is_bounded_mono_pcm(ogg):
    converted = audio_tools.ogg_to_wav(ogg)
    with wave.open(BytesIO(converted), 'rb') as audio:
        assert audio.getnchannels() == 1
        assert audio.getframerate() == audio_tools.SAMPLE_RATE
        assert audio.getsampwidth() == 2
        assert 0 < audio.getnframes() / audio.getframerate() <= audio_tools.MAX_SECONDS


def test_ogg_conversion_rejects_invalid_input(monkeypatch):
    monkeypatch.setenv('AXIOMANT_FFMPEG', FFMPEG)
    with pytest.raises(ValueError, match='OGG'):
        audio_tools.ogg_to_wav(b'not an ogg file')


def test_missing_ffmpeg_has_actionable_error(monkeypatch):
    monkeypatch.delenv('AXIOMANT_FFMPEG', raising=False)
    monkeypatch.setattr(audio_tools.shutil, 'which', lambda _: None)
    with pytest.raises(ValueError, match='ffmpeg'):
        audio_tools.ogg_to_wav(b'OggS test')


def test_ogg_voice_reference_is_converted_before_mistral(cfg, monkeypatch, ogg):
    monkeypatch.setenv('MISTRAL_API_KEY', 'mistral-key')
    spec = resolve_model(cfg.catalog, 'voxtral-mini-tts-3-1')
    upload = uploads.save(cfg.uploads_dir, 'voice.ogg', ogg)
    inputs = references.prepare(cfg, spec, dict(mode='voice_reference', items=[dict(upload=upload)]))
    assert inputs.assets[0][0] == 'audio/ogg'
    requests = []
    def handle(req):
        requests.append(req)
        return httpx.Response(200, json={'audio_data': base64.b64encode(b'ID3example').decode()})
    mock_http(monkeypatch, handle)
    media.generate(cfg, spec, 'Hello', inputs)
    body = json.loads(requests[0].content)
    converted = base64.b64decode(body['ref_audio'])
    with wave.open(BytesIO(converted), 'rb') as audio:
        assert audio.getnchannels() == 1
        assert audio.getframerate() == audio_tools.SAMPLE_RATE
    assert 'input_references' not in body


def test_failed_ogg_conversion_does_not_call_mistral(cfg, monkeypatch, ogg):
    monkeypatch.setenv('MISTRAL_API_KEY', 'mistral-key')
    spec = resolve_model(cfg.catalog, 'voxtral-mini-tts-3-1')
    upload = uploads.save(cfg.uploads_dir, 'voice.ogg', ogg)
    inputs = references.prepare(cfg, spec, dict(mode='voice_reference', items=[dict(upload=upload)]))
    def fail(_):
        raise ValueError('conversion failed')
    monkeypatch.setattr(audio_tools, 'ogg_to_wav', fail)
    called = False
    def handle(req):
        nonlocal called
        called = True
        return httpx.Response(200)
    mock_http(monkeypatch, handle)
    with pytest.raises(media.MediaError, match='conversion failed'):
        media.generate(cfg, spec, 'Hello', inputs)
    assert not called
