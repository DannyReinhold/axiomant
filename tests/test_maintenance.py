from contextlib import closing
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from axiomant import backups, migrations, references
from axiomant.cli import main
from axiomant.config import load_config
from axiomant.database import Database, SCHEMA
from axiomant.web import create_app, Workspace


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME',str(tmp_path))
    monkeypatch.setenv('USERPROFILE',str(tmp_path))
    monkeypatch.delenv('AXIOMANT_MODEL',raising=False)
    cfg = load_config()
    cfg.reminders.enabled = False
    cfg.config_path.parent.mkdir(parents=True,exist_ok=True)
    cfg.config_path.write_text('# keep\n[other]\nx = 1\n')
    cfg.files_dir = tmp_path / 'media'
    cfg.projects_dir = tmp_path / 'code'
    return cfg


def test_upgrade_existing_and_downgrade(cfg):
    path = migrations.paths(cfg)['workspace']
    path.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        db.execute("INSERT INTO app_state VALUES ('test','kept')")
        db.commit()
    assert migrations.status(cfg)['workspace']['current'] == 0
    for _ in range(2):
        store = Database(cfg.chat_dir)
        assert store.read("SELECT value FROM app_state WHERE key='test'")[0][0] == 'kept'
    assert len(list((path.parent/'.pre-migration').glob('*.sqlite3'))) == 1
    with closing(sqlite3.connect(path)) as db:
        db.execute('pragma user_version=1234')
    with pytest.raises(ValueError,match='downgrade'):
        Database(cfg.chat_dir)


def test_transactional_migration(cfg, monkeypatch):
    Database(cfg.chat_dir)
    target = len(migrations.STEPS['workspace'])  # version reached before the failing step
    def broken(db):
        db.execute('DROP TABLE chats')
        raise RuntimeError('failure')
    monkeypatch.setitem(migrations.STEPS,'workspace',migrations.STEPS['workspace']+(broken,))
    with pytest.raises(RuntimeError):
        Database(cfg.chat_dir)
    with closing(migrations.readonly(migrations.paths(cfg)['workspace'])) as db:
        assert migrations.version(db,'workspace') == target
        assert db.execute('SELECT count(*) FROM chats').fetchone()[0] == 0


def test_snapshot_restore(cfg,tmp_path):
    Database(cfg.chat_dir)
    with references.library(cfg) as db:
        db.execute("INSERT INTO profiles VALUES ('1','name','Person',1)")
    cfg.projects_dir.mkdir()
    (cfg.projects_dir/'code').write_text('doc')
    dest = backups.create(cfg,tmp_path/'backups',full=True)
    target = tmp_path/'restored'
    backups.restore(dest,target)
    assert (target/'projects/code').read_text() == 'doc'
    with closing(migrations.readonly(target/'files/.references/library.sqlite3')) as db:
        assert db.execute('select name from profiles').fetchone()[0] == 'name'
    with pytest.raises(ValueError):
        backups.restore(dest,target)
    (dest/'home/config.toml').write_text('tamper')
    with pytest.raises(ValueError):
        backups.verify(dest)


def test_config_guard(cfg):
    original = cfg.config_path.read_bytes()
    assert main(['config','migrate','--dry-run']) == 0
    assert cfg.config_path.read_bytes() == original
    assert main(['config','migrate']) == 0
    assert cfg.config_path.read_text().endswith('# keep\n[other]\nx = 1\n')
    assert cfg.config_path.with_suffix('.toml.previous').read_bytes() == original
    cfg.config_path.write_text('axiomant_schema=999')
    assert main(['config','validate']) == 1


def test_health_and_drain(cfg):
    token = 'x'*42
    workspace = Workspace(cfg,None)
    with TestClient(create_app(workspace,token)) as client:
        assert client.get('/health/live').status_code == 200
        assert client.get('/health/ready').json() == {'status':'ready'}
        assert client.post('/maintenance/drain').status_code == 401
        client.headers['Authorization'] = 'Bearer '+token
        report = client.post('/api',json={'op':'maintenance','action':'backup'}).json()
        assert report['healthy'] and report['backups'] and token not in json.dumps(report)
        assert client.post('/maintenance/drain').status_code == 204
        assert client.get('/health/ready').status_code == 503
        assert client.post('/api',json={'prompt':'not now'}).status_code == 503
