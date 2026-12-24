"""Operator diagnostics. Never serialize effective configuration or exception text."""
from pathlib import Path
import json
import os
import re
import shutil
import sys

from . import __version__, backups, migrations
from .config import CONFIG_VERSION, tomllib
from .fileutil import file_lock


def build():
    commit = os.environ.get('AXIOMANT_BUILD', '')
    return dict(version=__version__, build=commit if re.fullmatch('[0-9a-f]{7,40}', commit) else 'source',
                python=sys.version.split()[0], configSchema=CONFIG_VERSION,
                schemas={k: len(v) for k, v in migrations.STEPS.items()})


def diagnostics(cfg, deep=True, macos=None):
    dbs = migrations.status(cfg, verify=deep)
    dirs = [cfg.chat_dir, cfg.reminders_dir, cfg.files_dir, cfg.uploads_dir]
    ancestors = []
    for folder in dirs:
        while not folder.exists() and folder.parent != folder:
            folder = folder.parent
        ancestors.append(folder)
    writable = all(p.is_dir() and os.access(p, os.W_OK | os.X_OK) for p in ancestors)
    pending = any(v['exists'] and v['pending'] for v in dbs.values())
    ok = writable and not pending and bool(cfg.catalog)
    return dict(**build(), healthy=ok, writable=writable, models=len(cfg.catalog), databases=dbs,
                freeBytes=shutil.disk_usage(ancestors[0]).free,
                connectors=[c.name for c in cfg.mcp_servers if c.enabled],
                macos=macos)


def parsers(add):
    for name, choices in [('db', ['status','migrate','check','history']), ('config',['validate','diff','migrate']),
                          ('backup',['create','list','verify','restore']), ('doctor',[]), ('version',[]),
                          ('mcp',['status','diagnose','reconnect'])]:
        p = add(name, help='maintenance: ' + name)
        if choices:
            p.add_argument('action', choices=choices)
        p.add_argument('--json', action='store_true')
        if name in ('config','db','backup'):
            p.add_argument('--dry-run', action='store_true')
        if name == 'backup':
            p.add_argument('source', nargs='?', type=Path)
            p.add_argument('--root', type=Path, default=backups.default_root())
            p.add_argument('--to', type=Path)
            p.add_argument('--include-media', action='store_true')
            p.add_argument('--full', action='store_true')
        if name == 'mcp':
            p.add_argument('name', nargs='?')
            p.add_argument('--port', type=int, default=8765)


def run(cfg, args):
    cmd = args.command
    if cmd == 'doctor':
        return diagnostics(cfg)
    if cmd == 'version':
        return build()
    action = args.action
    if cmd == 'mcp':
        import httpx
        token = os.environ['AXIOMANT_WEB_TOKEN']
        with httpx.Client(base_url=f'http://127.0.0.1:{args.port}', trust_env=False,
                          headers={'Authorization':'Bearer ' + token}) as client:
            payload = {'op':'mcp_status'}
            if action == 'reconnect':
                if not args.name:
                    raise ValueError('Name required')
                payload = dict(op='mcp', action='reconnect', id=args.name)
            return client.post('/api', json=payload).raise_for_status().json()
    if cmd == 'db':
        if action == 'migrate' and not args.dry_run:
            from .database import Database
            from .references import library
            migrations.status(cfg, verify=True)
            Database(cfg.chat_dir)
            with library(cfg):
                pass
        return migrations.status(cfg, verify=action in ('check','migrate'))
    if cmd == 'config':
        from .config_io import _read_text, _write
        path = cfg.config_path
        with file_lock(path.with_name(path.name + '.lock')):
            text = _read_text(path)
            current = tomllib.loads(text).get('axiomant_schema', 0)
            if current == 0 and action == 'migrate' and not args.dry_run:
                _write(path, f'axiomant_schema = {CONFIG_VERSION}\n' + text, locked=True)
                current = CONFIG_VERSION
            return dict(valid=True, current=current, target=CONFIG_VERSION, pending=current < CONFIG_VERSION)
    if action == 'list':
        return dict(backups=sorted(p.parent.name for p in args.root.glob('*/manifest.json')))
    if action == 'create':
        if args.dry_run:
            return dict(files=sum(1 for _ in backups.files(cfg,args.include_media,args.full)))
        return dict(backup=str(backups.create(cfg,args.root,args.include_media,args.full)))
    if not args.source:
        raise ValueError('Specify backup')
    if action == 'verify':
        return dict(verified=len(backups.verify(args.source)['files']))
    return dict(files=backups.restore(args.source, args.to, args.dry_run), dryRun=args.dry_run)


def main(args):
    from .config import load_config
    try:
        offline = args.command == 'version' or (args.command == 'backup' and args.action != 'create')
        result = run(None if offline else load_config(args), args)
        print(json.dumps(result, indent=None if args.json else 2))
        return 0 if result.get('healthy',True) else 1
    except Exception as exc:
        print(json.dumps({'error':type(exc).__name__,'operation':args.command}), file=sys.stderr)
        return 1
