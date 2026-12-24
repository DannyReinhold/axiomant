"""Optional audio conversion for private voice-reference uploads.

MP3 and WAV references are passed through unchanged. OGG references are
converted to a bounded mono PCM WAV file with the external ``ffmpeg`` tool.
"""
from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import wave

MAX_SECONDS = 30
SAMPLE_RATE = 24000
MAX_WAV_BYTES = 4 * 1024 * 1024


def _ffmpeg() -> str:
    configured = os.environ.get('AXIOMANT_FFMPEG', '').strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        resolved = shutil.which(configured)
        if resolved:
            return resolved
        raise ValueError('AXIOMANT_FFMPEG does not point to an executable ffmpeg.')
    executable = shutil.which('ffmpeg')
    if not executable:
        raise ValueError('OGG voice references require ffmpeg on the server.')
    return executable


def ogg_to_wav(data: bytes) -> bytes:
    """Convert one OGG upload to a validated mono PCM WAV reference."""
    if not data.startswith(b'OggS'):
        raise ValueError('Choose an OGG Vorbis or Opus voice reference.')
    executable = _ffmpeg()
    try:
        with tempfile.TemporaryDirectory(prefix='axiomant-audio-') as directory:
            source = Path(directory) / 'reference.ogg'
            target = Path(directory) / 'reference.wav'
            source.write_bytes(data)
            result = subprocess.run(
                [executable, '-hide_banner', '-loglevel', 'error', '-nostdin',
                 '-i', str(source), '-map', '0:a:0', '-t', str(MAX_SECONDS), '-vn',
                 '-ac', '1', '-ar', str(SAMPLE_RATE), '-c:a', 'pcm_s16le',
                 '-y', str(target)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, timeout=45, check=False,
            )
            if result.returncode or not target.is_file():
                raise ValueError('Could not convert the OGG voice reference.')
            size = target.stat().st_size
            if size <= 44 or size > MAX_WAV_BYTES:
                raise ValueError('The OGG voice reference contains no usable audio.')
            converted = target.read_bytes()
    except (OSError, subprocess.SubprocessError):
        raise ValueError('Could not convert the OGG voice reference.') from None
    try:
        with wave.open(BytesIO(converted), 'rb') as audio:
            if (audio.getnchannels() != 1 or audio.getframerate() != SAMPLE_RATE
                    or audio.getsampwidth() != 2 or not audio.getnframes()
                    or audio.getnframes() / audio.getframerate() > MAX_SECONDS):
                raise ValueError('The OGG voice reference contains no usable audio.')
    except (wave.Error, EOFError, OSError):
        raise ValueError('Could not convert the OGG voice reference.') from None
    return converted
