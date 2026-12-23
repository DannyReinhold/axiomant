"""Temporary private web uploads. Only server-issued basenames can be attached."""
import logging
from pathlib import Path
import re
import tempfile
import time
import uuid

from .screenshot_tool import media_type, ScreenshotError

MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 5
TTL = 86400
NAME = re.compile(r'ax-[0-9a-f]{32}-[A-Za-z0-9_.-]{1,100}')


def save(directory: Path, name: str, data: bytes) -> str:
    safe = re.sub(r'[^A-Za-z0-9_.-]', '_', name)[-100:].strip('.') or 'file'
    path = directory / f'ax-{uuid.uuid4().hex}-{safe}'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError('Invalid upload directory')
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False, prefix='ax-part-') as f:
            tmp = Path(f.name)
            f.write(data)
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return path.name


def resolve(directory, names, vision):
    if not isinstance(names, list) or not 1 <= len(names) <= MAX_FILES:
        raise ValueError('Attach up to five files')
    total, files, images = 0, [], []
    for name in names:
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError('Invalid attachment')
        path = directory / name
        try:
            if directory.is_symlink() or path.is_symlink() or not path.is_file():
                raise ValueError('Missing attachment')
            stat = path.stat()
            if stat.st_mtime < time.time() - TTL:
                raise ValueError('Upload expired; attach it again')
            total += stat.st_size
            if total > MAX_BYTES:
                raise ValueError('Attachments exceed 20 MiB')
            with path.open('rb') as f:
                header = f.read(12)
        except OSError:
            raise ValueError('Cannot open attachment') from None
        try:
            media_type(header)
        except ScreenshotError:
            files.append(path)
        else:
            if not vision:
                raise ValueError('Choose a model with image input for this attachment')
            images.append(path)
    return files, images


def cleanup(directory):
    if directory.is_symlink() or not directory.is_dir():
        return
    cutoff = time.time() - TTL
    for path in directory.iterdir():
        if not NAME.fullmatch(path.name) and not re.fullmatch(r'ax-part-[a-z0-9_]{8}', path.name):
            continue
        try:
            if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except OSError:
            logging.warning('Cannot remove expired upload %s', path.name)
