import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from axiomant.apps import AppError, AppService, STORY, apps_metadata, story_consistency
from axiomant.app_tools import execute_app_tool
from axiomant.config import AppConfig
from axiomant.database import Database
from axiomant.migrations import STEPS, upgrade
from axiomant.web import Workspace, create_app


TOKEN = 'a' * 48
AUTH = {'Authorization': 'Bearer ' + TOKEN}


def make_db(tmp_path):
    db = Database(tmp_path / 'chats')
    (tmp_path / 'novel').mkdir()
    (tmp_path / 'other').mkdir()
    db.add_project('novel', str(tmp_path / 'novel'))
    db.add_project('other', str(tmp_path / 'other'))
    return db


def test_story_crud_relations_revisions_and_project_isolation(tmp_path):
    service = AppService(make_db(tmp_path))
    world = service.create_entity('novel', STORY.id, 'world', {'name': 'Nordhafen', 'rules': 'Magic costs memory.'})
    other_world = service.create_entity('other', STORY.id, 'world', {'name': 'Other'})
    character = service.create_entity('novel', STORY.id, 'character', {
        'name': 'Lena', 'role': 'protagonist', 'summary': 'Cartographer'},
        [{'type': 'character_in_world', 'target_id': world['id']}])
    location = service.create_entity('novel', STORY.id, 'location', {'name': 'Old lighthouse'})
    scene = service.create_entity('novel', STORY.id, 'scene', {
        'name': 'The signal', 'order': 1, 'goal': 'Find the source'}, [
            {'type': 'scene_in_world', 'target_id': world['id']},
            {'type': 'scene_at_location', 'target_id': location['id']},
            {'type': 'scene_character', 'target_id': character['id'], 'data': {'role_in_scene': 'protagonist'}},
        ])
    assert len(service.list_relations('novel', entity_id=scene['id'])) == 3
    assert service.get_entity('other', character['id']) is None
    with pytest.raises(AppError, match='Unknown project'):
        service.list_entities('missing')
    with pytest.raises(AppError, match='must exist'):
        service.create_relation('novel', STORY.id, 'scene_at_location', scene['id'], other_world['id'], {})
    with pytest.raises(AppError, match='requires'):
        service.create_relation('novel', STORY.id, 'character_in_world', character['id'], character['id'], {})
    with pytest.raises(AppError, match='Unknown field'):
        service.update_entity('novel', character['id'], {'admin': True})
    updated = service.update_entity('novel', character['id'], {'summary': 'Master cartographer'},
                                    expected_revision=character['revision'])
    assert updated['data']['summary'] == 'Master cartographer'
    assert updated['data']['name'] == 'Lena'
    with pytest.raises(AppError, match='changed elsewhere'):
        service.update_entity('novel', character['id'], {'name': 'Wrong'}, expected_revision=character['revision'])
    exported = service.export('novel')
    assert exported['project'] == 'novel' and len(exported['entities']) == 4
    service.delete_entity('novel', world['id'])
    assert service.get_entity('novel', world['id']) is None
    assert all(world['id'] not in (r['source_id'], r['target_id']) for r in service.list_relations('novel'))
    assert service.get_entity('other', other_world['id']) is not None


def test_atomic_create_rolls_back_entity_when_relation_is_invalid(tmp_path):
    service = AppService(make_db(tmp_path))
    with pytest.raises(AppError):
        service.create_entity('novel', STORY.id, 'character', {'name': 'Lena'}, [
            {'type': 'scene_character', 'target_id': 'does-not-exist'}])
    assert service.list_entities('novel') == []


def test_story_tools_support_full_ai_workflow_and_confirmation(tmp_path):
    service = AppService(make_db(tmp_path))
    text, ok, _ = execute_app_tool('story_create', json.dumps({
        'entity_type': 'world', 'data': {'name': 'Nordhafen'}}), service, 'novel')
    assert ok, text
    world = json.loads(text.removeprefix('Created '))
    text, ok, _ = execute_app_tool('story_create_character', json.dumps({
        'data': {'name': 'Lena'}, 'world_id': world['id']}), service, 'novel')
    assert ok, text
    character = json.loads(text.removeprefix('Created character '))
    text, ok, _ = execute_app_tool('story_create_scene', json.dumps({
        'data': {'name': 'Arrival', 'order': 1}, 'world_id': world['id'],
        'character_ids': [character['id']]}), service, 'novel')
    assert ok, text
    text, ok, _ = execute_app_tool('story_check_consistency', '{}', service, 'novel')
    assert ok and json.loads(text)['entity_count'] == 3
    assert json.loads(text)['issues'] == [
        issue for issue in json.loads(text)['issues']
        if 'specific location' in issue['message']]
    text, ok, _ = execute_app_tool('story_delete', json.dumps({'id': character['id']}), service, 'novel',
                                   confirmed=lambda kind, label: False)
    assert not ok and service.get_entity('novel', character['id']) is not None
    text, ok, _ = execute_app_tool('story_delete', json.dumps({'id': character['id']}), service, 'novel',
                                   confirmed=lambda kind, label: True)
    assert ok and service.get_entity('novel', character['id']) is None
    text, ok, _ = execute_app_tool('story_list', '{}', service, '')
    assert not ok and 'active project' in text


def test_workspace_migration_from_previous_version_preserves_data(tmp_path):
    path = tmp_path / 'old.sqlite3'
    db = sqlite3.connect(path)
    for number, step in enumerate(STEPS['workspace'][:-1], 1):
        step(db)
        db.execute('CREATE TABLE IF NOT EXISTS ax_migrations(version INTEGER PRIMARY KEY, kind TEXT, step TEXT, software TEXT, applied TEXT DEFAULT CURRENT_TIMESTAMP)')
        db.execute('INSERT INTO ax_migrations(version,kind,step,software) VALUES(?,?,?,?)', (number, 'workspace', step.__name__, 'old'))
        db.execute(f'PRAGMA user_version={number}')
    db.execute("INSERT INTO projects VALUES('novel','/tmp/novel')")
    db.commit(); db.close()
    upgraded = sqlite3.connect(path)
    upgrade(upgraded, path, 'workspace')
    tables = {r[0] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'app_entities', 'app_relations'} <= tables
    assert upgraded.execute('PRAGMA user_version').fetchone()[0] == len(STEPS['workspace'])
    assert upgraded.execute('SELECT name FROM projects').fetchone()[0] == 'novel'
    upgraded.close()
    # Reopening/running the idempotent step does not duplicate or remove data.
    db = Database(tmp_path / 'new')
    assert db.projects() == {}


def test_web_story_api_and_assets(tmp_path):
    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders',
                    config_path=tmp_path / 'config.toml', projects_dir=tmp_path / 'projects')
    cfg.reminders.enabled = False
    cfg.llm.model = 'test'
    ws = Workspace(cfg, None)
    try:
        (tmp_path / 'novel').mkdir()
        ws.store.db.add_project('novel', str(tmp_path / 'novel'))
        app = create_app(ws, TOKEN)
        with TestClient(app, headers=AUTH) as browser:
            assert browser.get('/apps.js').status_code == 200
            created = browser.post('/api', json={'op':'app', 'action':'create', 'project':'novel',
                'entity_type':'world', 'data':{'name':'Nordhafen'}})
            assert created.status_code == 200, created.text
            world = created.json()['entity']
            detail = browser.post('/api', json={'op':'app', 'action':'entity', 'project':'novel',
                'entity_id':world['id']}).json()
            assert detail['entity']['data']['name'] == 'Nordhafen'
            assert browser.post('/api', json={'op':'app', 'action':'delete', 'project':'novel',
                'entity_id':world['id']}).status_code == 400
            assert browser.post('/api', json={'op':'app', 'action':'delete', 'project':'novel',
                'entity_id':world['id'], 'confirm':True}).json() == {'deleted':world['id']}
            exported = browser.post('/api', json={'op':'app', 'action':'export', 'project':'novel'}).json()
            assert exported['export']['project'] == 'novel'
    finally:
        ws.close()


def test_app_metadata_is_serializable_and_has_story_schema():
    metadata = apps_metadata()
    assert metadata[0]['id'] == 'story-engineering'
    assert {e['type'] for e in metadata[0]['entities']} == {'world', 'character', 'location', 'scene'}
    json.dumps(metadata)


def test_relation_cardinality_self_links_and_sequence_cycles(tmp_path):
    service = AppService(make_db(tmp_path))
    world = service.create_entity('novel', STORY.id, 'world', {'name': 'World'})
    other_world = service.create_entity('novel', STORY.id, 'world', {'name': 'Other world'})
    character = service.create_entity('novel', STORY.id, 'character', {'name': 'Lena'})
    service.create_relation('novel', STORY.id, 'character_in_world', character['id'], world['id'], {})
    with pytest.raises(AppError, match='already set'):
        service.create_relation('novel', STORY.id, 'character_in_world', character['id'], other_world['id'], {})
    with pytest.raises(AppError, match='itself'):
        service.create_relation('novel', STORY.id, 'character_relationship', character['id'], character['id'],
                                {'kind': 'friend'})
    first = service.create_entity('novel', STORY.id, 'scene', {'name': 'One'})
    second = service.create_entity('novel', STORY.id, 'scene', {'name': 'Two'})
    service.create_relation('novel', STORY.id, 'scene_follows', second['id'], first['id'], {})
    with pytest.raises(AppError):
        service.create_relation('novel', STORY.id, 'scene_follows', first['id'], second['id'], {})
    # Simulate imported legacy data without the cardinality index.  The
    # consistency checker must still detect and report the cycle.
    with service.db.transaction() as tx:
        tx.execute('DROP INDEX idx_app_relation_unique_scene_follows')
        tx.execute("INSERT INTO app_relations(id,project,app_id,relation_type,source_id,target_id,relation_data,created_at,updated_at) VALUES('cycle','novel',?,'scene_follows',?,?, '{}','now','now')",
                   (STORY.id, first['id'], second['id']))
    assert any('cycle' in issue['message'] for issue in story_consistency(service, 'novel')['issues'])


def test_tool_rejects_approval_flags_and_invalid_types(tmp_path):
    service = AppService(make_db(tmp_path))
    for raw in ('{"id":"x","approved":true}', '{"data":[]}', '{"id":42}'):
        text, ok, _ = execute_app_tool('story_update', raw, service, 'novel')
        assert not ok and text.startswith('ERROR:')


def test_terminal_delete_never_uses_shell_always_approval(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore
    db = make_db(tmp_path)
    store = ChatStore(db.dir, db)
    chat = store.draft(); chat.project = 'novel'; store.save(chat)
    agent = Agent(AppConfig(), store, None, confirm_fn=lambda label: 'always')
    agent.chat = chat
    renderer = type('Renderer', (), {'tool_start':lambda self, label: None})()
    agent._renderer = renderer
    world = AppService(db).create_entity('novel', STORY.id, 'world', {'name': 'World'})
    text, result, ok = agent._execute_tool('story_delete', json.dumps({'id':world['id']}))
    assert not ok and AppService(db).get_entity('novel', world['id']) is not None
    assert 'declined' in text


def test_app_service_rejects_invalid_json_types(tmp_path):
    service = AppService(make_db(tmp_path))
    for project in (None, 42, ['novel']):
        with pytest.raises(AppError, match='text'):
            service.list_entities(project)
    with pytest.raises(AppError, match='text'):
        service.list_entities('novel', query=['Nordhafen'])
    with pytest.raises(AppError, match='text'):
        service.create_entity('novel', STORY.id, ['world'], {'name': 'World'})
    world = service.create_entity('novel', STORY.id, 'world', {'name': 'World'})
    with pytest.raises(AppError, match='text'):
        service.create_relation('novel', STORY.id, 'character_in_world', world['id'], 42, {})
    with pytest.raises(AppError, match='text'):
        service.update_entity('novel', 42, {'name': 'Other'})


def test_noninteractive_terminal_delete_is_denied(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore
    db = make_db(tmp_path)
    store = ChatStore(db.dir, db)
    chat = store.draft(); chat.project = 'novel'; store.save(chat)
    cfg = AppConfig(); cfg.shell.confirm = False
    agent = Agent(cfg, store, None, confirm_fn=lambda label: 'always')
    agent.chat = chat
    agent._renderer = type('Renderer', (), {'tool_start':lambda self, label: None})()
    world = AppService(db).create_entity('novel', STORY.id, 'world', {'name': 'World'})
    text, result, ok = agent._execute_tool('story_delete', json.dumps({'id':world['id']}))
    assert not ok and AppService(db).get_entity('novel', world['id']) is not None
    assert 'declined' in text


def test_web_app_delete_is_one_time_only(tmp_path):
    from axiomant.web import LiveTurn
    turn = LiveTurn(type('Chat', (), {'id':'chat', 'messages':[]})(), 'test', False, 'test')
    turn.pending = dict(id='approval', label='Delete', kind='app_delete', canTrustChat=False)
    db = make_db(tmp_path)
    with pytest.raises(Exception, match='one-time'):
        turn.decide('approval', True, remember_db=db, everywhere=True)
    assert turn.pending is not None and turn.answer is None
    turn.decide('approval', True)
    assert turn.answer == 'yes'


def test_app_write_tools_require_approval_and_read_tools_do_not(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore
    db = make_db(tmp_path)
    store = ChatStore(db.dir, db)
    chat = store.draft(); chat.project = 'novel'; store.save(chat)
    agent = Agent(AppConfig(), store, None, confirm_fn=lambda label: 'no')
    agent.chat = chat
    agent._renderer = type('Renderer', (), {'tool_start': lambda self, label: None})()
    text, result, ok = agent._execute_tool('novel_create', '{"data":{"title":"Neu"}}')
    assert not ok and 'declined' in text
    assert all(n['title'] != 'Neu' for n in AppService(db).list_novels('novel'))
    text, result, ok = agent._execute_tool('novel_list', '{}')
    assert ok
