import json
import subprocess
from types import SimpleNamespace

import pytest

from axiomant import github_push as push
from axiomant.agent import Agent
from axiomant.config import AppConfig


TARGET = dict(owner='sample', repo='project', branch='web/test')


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                                        '-c', 'core.autocrlf=false', *args], cwd=tmp_path).decode().strip()
    git('init', '-q')
    git('remote', 'add', 'origin', 'https://github.com/sample/project.git')
    (tmp_path / 'a.txt').write_bytes(b'first\n')
    git('add', 'a.txt')
    git('commit', '-qm', 'first')
    return git


def test_publish_snapshot(repo, tmp_path):
    parent = repo('rev-parse', 'HEAD')
    data = 'Grüße\n' * 10000
    file = tmp_path / 'a.txt'
    file.write_bytes(data.encode())
    repo('commit', '-qam', 'second')
    file.write_bytes(b'not committed')
    base, payload = push.prepare(tmp_path, push.COMMIT, dict(TARGET, commit='HEAD'))
    assert base == parent and payload['files'] == [dict(path='a.txt', content=data)]
    sha = 'f' * 40
    calls = []

    def call(tool, args):
        calls.append(tool)
        if tool == 'get_commit':
            return json.dumps(dict(sha=parent))
        if tool == 'push_files':
            return json.dumps({'object': {'sha': sha}, 'ref': 'refs/heads/web/test'})
        assert args['ref'] == sha
        return f"successfully downloaded text file (SHA: {repo('rev-parse', 'HEAD:a.txt')})"

    assert push.publish(call, '0'*40, payload).startswith('ERROR') and calls == ['get_commit']
    assert push.publish(call, base, payload).startswith('Verified 1')
    assert calls.count('push_files') == 1
    repo('rm', '-f', 'a.txt')
    repo('commit', '-qm', 'delete')
    with pytest.raises(ValueError):
        push.prepare(tmp_path, push.COMMIT, dict(TARGET, commit='HEAD'))


def test_local_files_and_denial(repo, tmp_path):
    args = dict(TARGET, base=repo('rev-parse', 'HEAD'), message='test', files=['a.txt'])
    file = tmp_path / 'a.txt'
    file.write_bytes(b'local text')
    assert push.prepare(tmp_path, push.FILES, args)[1]['files'][0]['content'] == 'local text'
    for invalid in [dict(files=['../a.txt']), dict(files=['.env']), dict(files=['untracked']),
                    dict(repo='other'), dict(base='stale'), dict(branch='../test')]:
        with pytest.raises(ValueError):
            push.prepare(tmp_path, push.FILES, {**args, **invalid})
    decisions = []

    def approve(kind, label):
        assert 'local text' not in label and 'a.txt' in label
        decisions.append(kind)
        return 'yes' if kind == 'shell' else 'no'

    agent = Agent(AppConfig(), SimpleNamespace(db=SimpleNamespace(project_directory=lambda _: tmp_path)),
                  None, mcp=SimpleNamespace(github_publisher=lambda: pytest.fail), confirm_interactive=approve)
    agent.chat = SimpleNamespace(project='test')
    agent._renderer = object()
    assert not agent._execute_tool(push.FILES, json.dumps(args))[2]
    assert decisions == ['shell', 'mcp']
    for bad in [b'\0binary', b'ghp_' + b'x'*32, b'x' * (push.LIMIT + 1)]:
        file.write_bytes(bad)
        with pytest.raises(ValueError):
            push.prepare(tmp_path, push.FILES, args)
    file.unlink()
    try:
        file.symlink_to(tmp_path / 'other')
    except OSError:
        return  # Windows without symlink privileges
    (tmp_path / 'other').write_bytes(b'other')
    with pytest.raises(ValueError):
        push.prepare(tmp_path, push.FILES, args)
