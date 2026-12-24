"""Dedicated text-to-media requests and private, opaque file references."""
from __future__ import annotations

from . import cancellation

import base64
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit
import uuid

import httpx

from . import audio_tools, problems
from .llm import LLMError


class MediaError(LLMError):
    """Safe to display: no response bodies, temporary URLs or credentials."""


FORMATS = {'image': 'png', 'speech': 'mp3', 'music': 'mp3', 'video': 'mp4'}
MIME = {'jpg': 'image/jpeg', 'webp': 'image/webp', 'png': 'image/png', 'mp3': 'audio/mpeg', 'wav': 'audio/wav', 'mp4': 'video/mp4'}
MAX_BYTES = 128 * 1024 * 1024


def generator(cfg):
    return next((m for m in cfg.catalog if m.id == cfg.llm.model and m.output != 'text'), None)


def valid_name(name):
    return isinstance(name, str) and bool(re.fullmatch(r'[0-9a-f]{32}\.(png|jpg|webp|mp3|wav|mp4)', name))


def file_path(directory: Path, name: str) -> Path:
    if not valid_name(name):
        raise ValueError('Invalid media identifier')
    path = directory.resolve() / name
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError('Media file not found')
    return path


def _signature(ext, data):
    if ext == 'png':
        return data.startswith(b'\x89PNG\r\n\x1a\n')
    if ext == 'jpg':
        return data.startswith(b'\xff\xd8\xff')
    if ext == 'webp':
        return data.startswith(b'RIFF') and data[8:12] == b'WEBP'
    if ext == 'mp4':
        return data[4:8] == b'ftyp'
    if ext == 'wav':
        return len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WAVE'
    return data.startswith(b'ID3') or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224)


def _chunks(client, method, url, deadline, **kwargs):
    cancellation.check()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise MediaError('Media generation timed out')
    with client.stream(method, url, timeout=remaining, **kwargs) as response:
        if not response.is_success:
            host = urlsplit(str(url)).hostname or ''
            provider = next((p for p, h in (('openai', 'api.openai.com'), ('openrouter', 'openrouter.ai'),
                                            ('elevenlabs', 'api.elevenlabs.io'), ('mistral', 'api.mistral.ai')) if h == host), 'xai' if 'grok' in host else 'Media provider')
            raise MediaError(problems.from_response(
                provider, response, f'Media provider returned HTTP {response.status_code}. Check model access, quota and input.'))
        size = 0
        for chunk in response.iter_bytes(65536):
            cancellation.check()
            if time.monotonic() >= deadline:
                raise MediaError('Media generation timed out')
            size += len(chunk)
            if size > MAX_BYTES:
                raise MediaError('Media response exceeds 128 MiB')
            yield chunk


def _router_music(chunks):
    """Lyria streams individually padded base64 audio frames over SSE."""
    pending = bytearray()
    finished = False
    for chunk in chunks:
        pending.extend(chunk)
        if b'\n' not in chunk:
            continue
        lines = pending.split(b'\n')
        pending = lines.pop()
        for line in lines:
            if not line.startswith(b'data:'):
                continue
            data = line[5:].strip()
            if data == b'[DONE]':
                return
            if not data:
                continue
            event = json.loads(data)
            if event.get('error'):
                raise MediaError('Music generation failed')
            for choice in event.get('choices', [])[:1]:
                if choice.get('finish_reason') in ('error', 'content_filter', 'length'):
                    raise MediaError('Music generation interrupted')
                finished |= choice.get('finish_reason') == 'stop'
                audio = (choice.get('delta') or {}).get('audio') or {}
                if audio.get('data'):
                    yield base64.b64decode(audio['data'], validate=True)
    if not finished and pending.strip() != b'data: [DONE]':
        raise MediaError('Incomplete music stream')


def _router_video(client, base, body, auth, deadline):
    endpoint = base + '/videos'

    def fetch(url):
        # Only send the key to the configured OpenRouter videos API, never
        # to arbitrary signed download hosts or redirects.
        if not isinstance(url, str) or not url.startswith(endpoint + '/'):
            raise MediaError('Unexpected OpenRouter video URL')
        return _chunks(client, 'GET', url, deadline, headers=auth)

    job = json.loads(b''.join(_chunks(client, 'POST', endpoint, deadline, headers=auth, json=body)))
    status = job
    while status['status'] in ('pending', 'queued', 'in_progress', 'processing'):
        cancellation.sleep(min(5, max(0, deadline - time.monotonic())))
        status = json.loads(b''.join(fetch(job['polling_url'])))
    if status['status'] != 'completed':
        raise MediaError('OpenRouter video generation did not succeed')
    yield from fetch(status['unsigned_urls'][0])


def _add_inputs(body, spec, inputs):
    body['prompt'] = inputs.prompt(body['prompt'])
    parts = []
    for i, (mime, data) in enumerate(inputs.assets):
        kind = mime.split('/')[0] + '_url'
        url = f'data:{mime};base64,' + base64.b64encode(data).decode('ascii')
        if spec.provider == 'xai' and inputs.mode == 'start':
            body['image'] = {'url': url}
            return
        if spec.provider != 'openrouter':
            raise MediaError('Unsupported media input provider')
        part = {'type': kind, kind: {'url': url}}
        if inputs.mode in ('start', 'frames'):
            part['frame_type'] = ('first_frame', 'last_frame')[i]
        parts.append(part)
    body['frame_images' if inputs.mode in ('start', 'frames') else 'input_references'] = parts
    if inputs.mode in ('edit', 'extend'):
        body['task'] = inputs.mode


def _generate(client, spec, prompt, key, deadline, inputs=None):
    base = spec.base_url.rstrip('/')
    if not base.startswith('https://'):
        raise MediaError('Media providers require an HTTPS base URL')
    auth = {'Authorization': 'Bearer ' + key}
    body = dict(spec.extra_body, model=spec.id, prompt=prompt)
    router = spec.provider == 'openrouter'
    if router and base != 'https://openrouter.ai/api/v1':
        raise MediaError('Unexpected OpenRouter media endpoint')
    edits = inputs and spec.provider == 'openai' and spec.output == 'image'
    if inputs and not edits and spec.provider != 'mistral':
        _add_inputs(body, spec, inputs)
    if spec.provider == 'mistral' and spec.output != 'speech':
        raise MediaError('Unsupported Mistral media input')
    if spec.output == 'image':
        if router:
            body.update(n=1, response_format='b64_json')
        else:
            body.update(n=1, output_format='png')
        url = base + ('/images' if router else '/images/generations')
        if edits:
            body['prompt'] = inputs.prompt(prompt)
            files = [('image[]', (f'input{i}.{mime.split("/")[1]}', data, mime))
                     for i, (mime, data) in enumerate(inputs.assets)]
            chunks = _chunks(client, 'POST', base + '/images/edits', deadline, headers=auth, data=body, files=files)
        else:
            chunks = _chunks(client, 'POST', url, deadline, headers=auth, json=body)
        data = json.loads(b''.join(chunks))
        yield base64.b64decode(data['data'][0]['b64_json'], validate=True)
    elif spec.output == 'speech':
        if spec.provider == 'mistral':
            if spec.id != 'voxtral-mini-tts-3-1':
                raise MediaError('Unsupported Mistral speech model')
            body = dict(spec.extra_body, model=spec.id, input=prompt,
                        response_format=spec.extra_body.get('response_format', 'mp3'), stream=False)
            voice_id = body.pop('voice_id', '')
            if inputs:
                if len(inputs.assets) != 1 or inputs.assets[0][0] not in ('audio/mpeg', 'audio/wav', 'audio/ogg'):
                    raise MediaError('Choose one MP3, WAV or OGG voice reference')
                if voice_id:
                    raise MediaError('Use either a voice reference or a saved voice ID, not both')
                mime, data = inputs.assets[0]
                if mime == 'audio/ogg':
                    try:
                        data = audio_tools.ogg_to_wav(data)
                    except ValueError as exc:
                        raise MediaError(str(exc)) from None
                    mime = 'audio/wav'
                body['ref_audio'] = base64.b64encode(data).decode('ascii')
            elif not voice_id:
                # Mistral requires a voice. The catalog leaves this unset so an
                # uploaded reference can be used without a conflicting default.
                body['voice_id'] = 'gb_jane_neutral'
            else:
                body['voice_id'] = voice_id
            try:
                result = json.loads(b''.join(_chunks(client, 'POST', base + '/audio/speech', deadline,
                                                      headers=auth, json=body)))
            except (ValueError, TypeError, KeyError, IndexError):
                raise MediaError('Mistral returned an invalid speech response') from None
            audio = result.get('audio_data')
            if not isinstance(audio, str):
                raise MediaError('Mistral returned no audio')
            yield base64.b64decode(audio, validate=True)
        else:
            body = {'voice': 'alloy', **spec.extra_body}
            body.update(model=spec.id, input=prompt, response_format='mp3')
            yield from _chunks(client, 'POST', base + '/audio/speech', deadline, headers=auth, json=body)
    elif router and spec.output == 'music':
        body = dict(spec.extra_body, model=spec.id, modalities=['audio', 'text'], stream=True,
                    messages=[{'role': 'user', 'content': prompt}])
        yield from _router_music(_chunks(client, 'POST', base + '/chat/completions', deadline,
                                         headers=auth, json=body))
    elif router and spec.output == 'video':
        yield from _router_video(client, base, body, auth, deadline)
    elif spec.output == 'music':
        body = dict(spec.extra_body, model_id=spec.id, prompt=prompt)
        yield from _chunks(client, 'POST', base + '/music', deadline, headers={'xi-api-key': key},
                           params={'output_format': 'mp3_44100_128'}, json=body)
    elif spec.output == 'video':
        result = json.loads(b''.join(_chunks(client, 'POST', base + '/videos/generations', deadline,
                                            headers=auth, json=body)))
        job = result['request_id']
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,160}', job):
            raise MediaError('Invalid video job identifier')
        while True:
            cancellation.sleep(min(3, max(0, deadline - time.monotonic())))
            progress = json.loads(b''.join(_chunks(client, 'GET', base + '/videos/' + job,
                                                  deadline, headers=auth)))
            if progress['status'] != 'pending':
                break
        if progress['status'] != 'done' or not isinstance(progress.get('video'), dict):
            raise MediaError('Video generation did not succeed')
        if progress['video'].get('respect_moderation') is False:
            raise MediaError('Video generation did not succeed')
        url = progress['video']['url']
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or parsed.netloc not in ('vidgen.x.ai', 'vidgen.grok.com'):
            raise MediaError('Unexpected video download host')
        # No Authorization header, provider cookies, redirects or arbitrary URLs.
        with httpx.Client(follow_redirects=False) as download:
            yield from _chunks(download, 'GET', url, deadline)


def preview_speech(spec, text: str) -> bytes:
    """Short, explicit audition. Never write the sample to disk or history."""
    if not spec.enabled or spec.output != 'speech':
        raise ValueError('Choose a speech model')
    if not isinstance(text, str) or not text.strip() or len(text) > 160:
        raise ValueError('Preview text must be 1 to 160 characters')
    key = spec.resolve_api_key()
    if not key:
        raise MediaError(f'Set {spec.api_key_env or "the catalog API key"} to use {spec.id}')
    audio = bytearray()
    try:
        with httpx.Client(follow_redirects=False) as client:
            for chunk in _generate(client, spec, text, key, time.monotonic() + 60):
                audio.extend(chunk)
                if len(audio) > 4 * 1024 * 1024:
                    raise MediaError('Preview too large. Try a shorter sample.')
    except httpx.HTTPError:
        raise MediaError('Voice preview failed or timed out') from None
    preview_format = spec.extra_body.get('response_format', 'mp3') if spec.provider == 'mistral' else 'mp3'
    if preview_format not in ('mp3', 'wav') or not _signature(preview_format, audio):
        raise MediaError('Expected an MP3 or WAV preview')
    return bytes(audio)


def generate(cfg, spec, prompt: str, inputs=None) -> str:
    """Publish a complete file or nothing. Never retry a billable POST."""
    if not spec.enabled or spec.output not in FORMATS:
        raise MediaError('Unsupported media model')
    key = spec.resolve_api_key()
    if not key:
        raise MediaError(f'Set {spec.api_key_env or "the catalog API key"} to use {spec.id}')
    directory = cfg.files_dir
    ext = FORMATS[spec.output]
    if spec.provider == 'mistral' and spec.output == 'speech':
        ext = spec.extra_body.get('response_format', 'mp3')
        if ext not in ('mp3', 'wav'):
            raise MediaError('Unsupported speech output format')
    deadline = time.monotonic() + cfg.llm.request_timeout
    tmp = None
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
            tmp = Path(f.name)
            with httpx.Client(follow_redirects=False) as client:
                for chunk in _generate(client, spec, prompt, key, deadline, inputs):
                    f.write(chunk)
            f.seek(0)
            header = f.read(16)
            if (spec.provider == 'openrouter' and spec.output == 'image') or (spec.provider == 'mistral' and spec.output == 'speech'):
                # Some providers choose the encoding and reject output_format.
                choices = ('mp3', 'wav') if spec.provider == 'mistral' else ('png', 'jpg', 'webp')
                ext = next((fmt for fmt in choices if _signature(fmt, header)), ext)
            if not _signature(ext, header):
                raise MediaError('Media provider returned an unexpected file format')
        name = f'{uuid.uuid4().hex}.{ext}'
        cancellation.check()
        os.replace(tmp, directory / name)
        return name
    except httpx.HTTPError:
        raise MediaError('Media request failed or timed out. Check the provider before retrying.') from None
    except (ValueError, KeyError, IndexError, TypeError):
        raise MediaError('Invalid media provider response') from None
    except OSError:
        raise MediaError('Cannot save media. Check files_dir, permissions and disk space.') from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
