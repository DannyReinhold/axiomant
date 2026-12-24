"""Portable, private snapshots. Restores always target a NEW directory."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import tempfile
import uuid

from . import __version__, migrations
from .catalog import state_path, user_catalog_path
from .config import config_dir, tomllib
from .fileutil import file_lock

DATABASES = {'home/chats/axiomant.sqlite3': 'workspace', 'files/.references/library.sqlite3': 'references'}


def default_root():
    return Path(os.getenv('AXIOMANT_BACKUPS') or config_dir() / 'backups').expanduser()


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def files(cfg, media, full):
    for src, name in [(cfg.config_path, 'config.toml'), (state_path(), 'state.toml'),
                      (user_catalog_path(), 'models.toml')]:
        if src and src.is_file():
            yield src, 'home/' + name
    for name, kind in DATABASES.items():
        src = migrations.paths(cfg)[kind]
        if src.is_file():
            yield src, name
    for folder, label in [(cfg.chat_dir, 'chats'), (cfg.reminders_dir, 'reminders')]:
        for src in folder.glob('*.json'):
            yield src, 'home/' + label + '/' + src.name
    if media or full:
        from .media import valid_name
        for src in cfg.files_dir.glob('*'):
            if valid_name(src.name):
                yield src, 'files/' + src.name
    if full:
        for src in cfg.projects_dir.rglob('*'):
            name = src.relative_to(cfg.projects_dir)
            if not set(name.parts).intersection({'.venv', '__pycache__', '.pytest_cache', '.ruff_cache'}) and src.is_file():
                yield src, 'projects/' + name.as_posix()


def create(cfg, root, media=False, full=False):
    root = root.resolve()
    if any(root.is_relative_to(d.resolve()) for d in (cfg.projects_dir, cfg.files_dir, cfg.chat_dir, cfg.reminders_dir)):
        raise ValueError('Backup location overlaps source')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = datetime.now(timezone.utc)
    target = root / (now.strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:12])
    with file_lock(root / 'backup.lock'), tempfile.TemporaryDirectory(dir=root) as work:
        stage = Path(work) / 'data'
        stage.mkdir(mode=0o700)
        manifest = dict(format=1, software=__version__, created=now.isoformat(), media=media or full,
                        projects=full, schemas={}, files={})
        for src, name in files(cfg, media, full):
            if src.is_symlink():
                raise ValueError('Cannot back up symbolic links')
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if name in DATABASES:
                migrations.snapshot(src, dest)
                with closing(migrations.readonly(dest)) as db:
                    kind = DATABASES[name]
                    manifest['schemas'][kind] = migrations.version(db, kind)
            else:
                shutil.copyfile(src, dest)
                dest.chmod(0o700 if src.stat().st_mode & 0o100 else 0o600)
            manifest['files'][name] = digest(dest)
        (stage / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True), encoding='utf8')
        verify(stage)
        stage.rename(target)
    return target


def verify(source):
    index = source / 'manifest.json'
    if source.is_symlink() or index.is_symlink():
        raise ValueError('Unsafe backup')
    manifest = json.loads(index.read_text(encoding='utf8'))
    if manifest['format'] != 1 or not isinstance(manifest['files'], dict):
        raise ValueError('Unknown backup format')
    actual = set()
    for path in source.rglob('*'):
        if path.is_symlink():
            raise ValueError('Symbolic link in backup')
        if not path.is_dir() and path != index:
            if not path.is_file():
                raise ValueError('Invalid backup entry')
            actual.add(path.relative_to(source).as_posix())
    if actual != set(manifest['files']):
        raise ValueError('Backup file list mismatch')
    for name, sha in manifest['files'].items():
        rel = PurePosixPath(name)
        if rel.parts[0] not in ('home','files','projects') or '\\' in name or ':' in name or '..' in rel.parts:
            raise ValueError('Invalid backup path')
        path = source / name
        if digest(path) != sha:
            raise ValueError('Backup checksum mismatch')
        if name in DATABASES:
            kind = DATABASES[name]
            with closing(migrations.readonly(path)) as db:
                migrations.check(db)
                if migrations.version(db, kind) != manifest['schemas'][kind]:
                    raise ValueError('Schema mismatch')
        elif name.startswith('home/') and name.endswith('.toml'):
            tomllib.loads(path.read_text(encoding='utf-8-sig'))
    return manifest


def restore(source, target, dry_run=False):
    manifest = verify(source)
    if dry_run:
        return len(manifest['files'])
    if not target or target.exists() or target.is_symlink() or target.resolve().is_relative_to(source.resolve()):
        raise ValueError('Restore requires a new, separate --to directory')
    target.mkdir(mode=0o700, parents=True)
    try:
        for name, sha in manifest['files'].items():
            dst = target / name
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(source / name, dst, follow_symlinks=False)
            if dst.is_symlink() or digest(dst) != sha:
                raise ValueError('Restored checksum mismatch')
            dst.chmod(0o700 if (source / name).stat().st_mode & 0o100 else 0o600)
            if name in DATABASES:
                with closing(migrations.readonly(dst)) as db:
                    migrations.check(db)
    except BaseException:
        shutil.rmtree(target)
        raise
    return len(manifest['files'])
