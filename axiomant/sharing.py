"""Managed, unguessable downloads. Only server-issued tokens can be served."""
import json
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from .database import Database

MAX_BYTES = 200 * 1024 * 1024
TTL = 7 * 86400
TOKEN = re.compile(r'[A-Za-z0-9_-]{32}')
NAME_MAX = 200

TOOL_NAME = 'share_file'
POLICY_KIND = 'share_file'
TOOL_SCHEMA = {
    'type': 'function',
    'function': {
        'name': TOOL_NAME,
        'description': ('Make a local file downloadable from the chat UI. Copies the file into a '
                        'managed share folder and returns a one-time-capable download entry; the '
                        'browser receives it through an authenticated, unguessable token. Use for '
                        'reports, archives or generated documents the user should fetch.'),
        'parameters': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': 'Path of the file to share'},
                'title': {'type': 'string', 'description': 'Optional friendly display name'},
            },
            'required': ['path'],
            'additionalProperties': False,
        },
    },
}


def shares_dir(files_dir: Path) -> Path:
    return files_dir / 'shares'


def _meta_key(token: str) -> str:
    return f'share.{token}'


def publish(directory: Path, db: Database, source, *, title: str = '') -> dict:
    """Copy one regular file into the share folder under a fresh random token."""
    path = Path(source).expanduser()
    if path.is_symlink() or not path.is_file():
        raise ValueError('Share a regular file, not links or directories')
    size = path.stat().st_size
    if size == 0:
        raise ValueError('Empty files cannot be shared')
    if size > MAX_BYTES:
        raise ValueError(f'Files above {MAX_BYTES // (1024 * 1024)} MiB cannot be shared')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError('Invalid share directory')
    # The download always keeps the original file name (extension intact);
    # the title is a display-only label for cards and panels.
    name = path.name
    label = str(title or '').strip()[:NAME_MAX] or name
    for _ in range(5):
        token = secrets.token_urlsafe(24)
        dest = directory / f'{token}.dat'
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False, prefix='ax-share-') as fh:
                tmp = Path(fh.name)
                with path.open('rb') as src, tmp.open('wb') as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
            tmp.replace(dest)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        meta = dict(token=token, name=name, title=label, size=size, created=time.time())
        with db.transaction() as conn:
            taken = conn.execute('SELECT 1 FROM app_state WHERE key=?', (_meta_key(token),)).fetchone()
            if taken:
                continue
            conn.execute('INSERT INTO app_state(key,value) VALUES(?,?)',
                         (_meta_key(token), json.dumps(meta)))
        return meta
    raise ValueError('Could not allocate a share token')


def resolve(directory: Path, db: Database, token: str) -> tuple[Path, dict]:
    """Look up one share strictly by its opaque token; never by any other input."""
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError('Invalid share token')
    rows = db.read('SELECT value FROM app_state WHERE key=?', (_meta_key(token),))
    if not rows:
        raise FileNotFoundError('Share not found')
    meta = json.loads(rows[0]['value'])
    path = directory / f"{token}.dat"
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise FileNotFoundError('Share file missing')
    return path, meta


def list_shares(directory: Path, db: Database) -> list[dict]:
    """All live shares, newest first. Entries whose file vanished are dropped."""
    out = []
    for row in db.read("SELECT value FROM app_state WHERE key LIKE 'share.%'"):
        try:
            meta = json.loads(row['value'])
            token = str(meta['token'])
        except (TypeError, ValueError, KeyError):
            continue
        if not TOKEN.fullmatch(token):
            continue
        path = directory / f'{token}.dat'
        if directory.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        out.append(dict(token=token, name=str(meta.get('name') or 'download'),
                        title=str(meta.get('title') or meta.get('name') or 'download'),
                        size=int(meta.get('size') or 0), created=float(meta.get('created') or 0)))
    out.sort(key=lambda item: item['created'], reverse=True)
    return out


def cleanup(directory: Path, db: Database) -> None:
    if not directory.is_dir() or directory.is_symlink():
        return
    cutoff = time.time() - TTL
    rows = db.read("SELECT key,value FROM app_state WHERE key LIKE 'share.%'")
    for row in rows:
        try:
            meta = json.loads(row['value'])
            token = str(meta['token'])
        except (TypeError, ValueError, KeyError):
            continue
        if not TOKEN.fullmatch(token) or float(meta.get('created') or 0) >= cutoff:
            continue
        with db.transaction() as conn:
            conn.execute('DELETE FROM app_state WHERE key=?', (row['key'],))
        try:
            (directory / f'{token}.dat').unlink(missing_ok=True)
        except OSError:
            pass
