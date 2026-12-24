"""Publish local text snapshots via GitHub MCP without passing file bodies through the model."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

from . import cancellation

COMMIT = 'github_push_commit'
FILES = 'github_push_local_files'
LIMIT = 2 * 1024 * 1024
SHA = r'[0-9a-f]{40}'


def schemas():
    for name, description, extra in [
        (COMMIT, 'Publish one local Git commit as a new GitHub MCP commit on an existing branch. '
         'Its parent must equal the remote tip. Prefer this over sending file contents. No deletes or mode changes.',
         {'commit': {'type': 'string', 'description': 'HEAD or full commit SHA'}}),
        (FILES, 'Publish tracked UTF-8 files from the active project via GitHub MCP. '
         'Supply paths only, never contents. Base must be the remote tip and local HEAD.',
         {'files': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'maxItems': 50},
          'base': {'type': 'string', 'description': 'Expected full remote SHA'}, 'message': {'type': 'string'}}),
    ]:
        props = {k: {'type': 'string'} for k in ('owner', 'repo', 'branch')}
        props.update(extra)
        yield {'type': 'function', 'function': {'name': name, 'description': description,
               'parameters': {'type': 'object', 'properties': props, 'required': list(props),
                              'additionalProperties': False}}}


def prepare(root, name, args):
    """Freeze and validate the exact bytes before requesting approval."""
    root = Path(root).resolve(strict=True)

    def git(*cmd):
        result = subprocess.run(['git', '--no-replace-objects', '--literal-pathspecs', *cmd], cwd=root,
                                capture_output=True, timeout=15, stdin=subprocess.DEVNULL)
        if result.returncode:
            raise ValueError('Git operation failed; check repository, commit and tracked paths')
        return result.stdout

    if git('rev-parse', '--show-prefix').strip() or git('rev-parse', '--is-inside-work-tree').strip() != b'true':
        raise ValueError('Select a Git repository root as project')
    if not isinstance(args, dict) or name not in (COMMIT, FILES):
        raise ValueError('Invalid push request')
    dest = {k: args.get(k) for k in ('owner', 'repo', 'branch')}
    if not all(isinstance(v, str) and re.fullmatch(r'[\w.-]+', v, re.ASCII) and v not in ('.', '..')
               for v in (dest['owner'], dest['repo'])):
        raise ValueError('Invalid owner or repository')
    branch = dest['branch']
    if not isinstance(branch, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_./-]*', branch):
        raise ValueError('Invalid target branch')
    git('check-ref-format', 'refs/heads/' + branch)
    origins = git('remote', 'get-url', 'origin').decode().strip().lower()
    slug = f"{dest['owner']}/{dest['repo']}".lower()
    if origins.removesuffix('.git') not in ('https://github.com/' + slug, 'git@github.com:' + slug):
        raise ValueError('Target must match the GitHub origin')
    if name == COMMIT:
        rev = args.get('commit')
        if not isinstance(rev, str) or not re.fullmatch('HEAD|' + SHA, rev):
            raise ValueError('Expected HEAD or full commit SHA')
        ids = git('rev-list', '--parents', '-1', rev).decode().split()
        if len(ids) != 2:
            raise ValueError('Expected a single-parent commit')
        commit, base = ids
        message = git('log', '-1', '--format=%B', commit).decode().strip()
        paths = [p.decode() for p in git('diff', '--no-renames', '--name-only', '-z', base, commit).split(b'\0') if p]
    else:
        base, paths, message = args.get('base'), args.get('files'), args.get('message')
        if base != git('rev-parse', 'HEAD').decode().strip():
            raise ValueError('Base must equal local HEAD')
    if not isinstance(message, str) or not message.strip() or len(message) > 4096:
        raise ValueError('Invalid commit message')
    if not isinstance(paths, list) or not 1 <= len(paths) <= 50 or not all(isinstance(p, str) for p in paths):
        raise ValueError('Expected 1–50 file paths')
    if len(set(paths)) != len(paths):
        raise ValueError('Duplicate path')
    files = []
    remaining = LIMIT
    for path in paths:
        cancellation.check()
        parts = path.lower().split('/')
        if (any(p in ('', '.', '..', '.git', '.ssh', '.axiomant', 'config.toml', '.netrc', 'credentials')
                or p.startswith(('.env', 'id_rsa', 'id_ed25519')) for p in parts)
                or re.search(r'[\\:\x00-\x1f\x7f]', path) or path.lower().endswith(('.pem', '.key', '.p12', '.pfx'))):
            raise ValueError('Unsafe or sensitive path')
        old = git('ls-tree', '-z', base, '--', path)
        if name == COMMIT:
            entry = git('ls-tree', '-z', commit, '--', path)
            if not entry.startswith(b'100644 blob ') or (old and not old.startswith(b'100644 blob ')):
                raise ValueError('Only regular non-executable additions/updates supported; use native Git otherwise')
            blob = entry.split(b'\t', 1)[0].split()[2].decode()
            if int(git('cat-file', '-s', blob)) > remaining:
                raise ValueError('Push exceeds 2 MiB')
            data = git('cat-file', 'blob', blob)
        else:
            file = root / path
            if not old.startswith(b'100644 blob ') or file.resolve(strict=True) != file or not file.is_file():
                raise ValueError('Only regular tracked files without symlinks are supported')
            with file.open('rb') as stream:
                data = stream.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0 or b'\0' in data:
            raise ValueError('Only UTF-8 text up to 2 MiB per push')
        text = data.decode('utf-8')
        if re.search(r'-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:gh[pousr]_|github_pat_|sk-)[\w-]{20,}', text):
            raise ValueError('Possible credential detected; review locally')
        files.append(dict(path=path, content=text))
    return base, dict(**dest, message=message, files=files)


def publish(call, base, payload):
    """One write only. Never forward raw connector responses or validation errors."""
    repo = {k: payload[k] for k in ('owner', 'repo')}
    branch = payload['branch']
    try:
        head = json.loads(call('get_commit', dict(**repo, sha='refs/heads/' + branch, detail='none')))['sha']
    except Exception:
        return 'ERROR: cannot verify remote branch; nothing pushed'
    if head != base:
        return 'ERROR: remote tip differs from base; fetch and reconcile first'
    try:
        result = json.loads(call('push_files', payload))
        sha = result['object']['sha']
        if result['ref'] != 'refs/heads/' + branch or not re.fullmatch(SHA, sha):
            raise ValueError
    except Exception:
        return 'ERROR: push not confirmed; inspect branch before retrying'
    try:
        for item in payload['files']:
            data = item['content'].encode()
            expected = hashlib.sha1(b'blob %d\0' % len(data) + data, usedforsecurity=False).hexdigest()
            reply = call('get_file_contents', dict(**repo, ref=sha, path=item['path']))
            if not reply.startswith(f'successfully downloaded text file (SHA: {expected})'):
                raise ValueError
    except Exception:
        return f'ERROR: commit {sha} created but not verified; inspect before retrying'
    return f"Verified {len(payload['files'])} files on {branch} at {sha}"
