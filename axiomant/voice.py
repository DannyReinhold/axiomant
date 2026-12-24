"""Short, authenticated, memory-only audio chat requests."""
import os
import httpx

from . import problems
from .media import MediaError, _signature

VOICES = ('marin', 'cedar', 'coral', 'verse')
MAX_INPUT = 5 * 1024 * 1024
STYLE = ('Speak naturally in the language of the text. Warm, conversational, curious and lively, '
         'with a subtle smile, varied intonation and short thoughtful pauses. No announcer voice.')


def request(endpoint, limit, **kwargs):
    key = os.getenv('OPENAI_API_KEY')
    if not key:
        raise MediaError('Voice chat needs OPENAI_API_KEY on the server.')
    try:
        with httpx.Client(timeout=60, follow_redirects=False) as client, client.stream(
                'POST', 'https://api.openai.com/v1/audio/' + endpoint,
                headers={'Authorization':'Bearer ' + key}, **kwargs) as response:
            if not response.is_success:
                raise MediaError(problems.from_response(
                    'openai', response, f'Voice service returned HTTP {response.status_code}. Try again.'))
            data = bytearray()
            for chunk in response.iter_bytes(65536):
                data.extend(chunk)
                if len(data) > limit:
                    raise MediaError('Voice response too large.')
            return bytes(data)
    except httpx.HTTPError:
        raise MediaError('Voice provider unavailable or timed out.') from None


def transcribe(audio):
    if not 32 <= len(audio) <= MAX_INPUT:
        raise ValueError('Invalid recording size')
    if audio.startswith(b'\x1aE\xdf\xa3'):
        ext = 'webm'
    elif audio[4:8] == b'ftyp':
        ext = 'mp4'
    elif audio.startswith(b'RIFF') and audio[8:12] == b'WAVE':
        ext = 'wav'
    elif _signature('mp3', audio):
        ext = 'mp3'
    else:
        raise ValueError('Expected WebM, MP4, WAV or MP3 audio')
    result = request('transcriptions', 32768,
                     data={'model':'gpt-4o-mini-transcribe','response_format':'text'},
                     files={'file':('turn.' + ext, audio, 'audio/' + ext)})
    text = result.decode('utf8').strip()
    if not text or len(text)>6000:
        raise MediaError('No usable speech detected. Please try again.')
    return text


def speak(text, voice):
    if voice not in VOICES or not isinstance(text,str) or not 1 <= len(text.strip()) <= 3000:
        raise ValueError('Invalid voice or reply length')
    result = request('speech', 12*1024*1024, json=dict(model='gpt-4o-mini-tts', voice=voice,
                     input=text, instructions=STYLE, response_format='mp3'))
    if not _signature('mp3',result):
        raise MediaError('Invalid audio response')
    return result
