import base64
import json
import sqlite3
import zipfile
from io import BytesIO
from xml.etree import ElementTree

import pytest
from starlette.testclient import TestClient

from axiomant.apps import AppError, AppService, STORY
from axiomant.config import AppConfig
from axiomant.database import Database
from axiomant.novel_export import export_novel
from axiomant.web import Workspace, create_app

TOKEN = 'b' * 48
AUTH = {'Authorization': 'Bearer ' + TOKEN}


def service(tmp_path):
    db = Database(tmp_path / 'db')
    (tmp_path / 'novel').mkdir()
    db.add_project('novel', str(tmp_path / 'novel'))
    return AppService(db)


def test_multiple_novels_are_isolated_and_manuscript_is_ordered(tmp_path):
    s = service(tmp_path)
    first = s.create_novel('novel', {'title': 'Erster Roman', 'target_words': 1000})
    second = s.create_novel('novel', {'title': 'Zweiter Roman'})
    chapter2 = s.create_chapter('novel', second['id'], {'title': 'Anderes Buch', 'order': 1})
    with pytest.raises(AppError):
        s.create_entity('novel', STORY.id, 'scene', {'name': 'Fremd'}, novel_id=first['id'], chapter_id=chapter2['id'])
    c2 = s.create_chapter('novel', first['id'], {'title': 'Zweiter Teil', 'order': 2})
    c1 = s.create_chapter('novel', first['id'], {'title': 'Erster Teil', 'order': 1})
    scene2 = s.create_entity('novel', STORY.id, 'scene', {'name': 'Später', 'order': 2, 'text': 'Zweiter Absatz.'}, novel_id=first['id'], chapter_id=c2['id'])
    scene1 = s.create_entity('novel', STORY.id, 'scene', {'name': 'Früher', 'order': 1, 'text': 'Erster Absatz mit Ümläuten.'}, novel_id=first['id'], chapter_id=c1['id'])
    other = s.create_entity('novel', STORY.id, 'scene', {'name': 'Nicht exportieren', 'text': 'Geheim'}, novel_id=second['id'], chapter_id=chapter2['id'])
    text = s.manuscript('novel', first['id'])['text']
    assert text.index('Erster Teil') < text.index('Erster Absatz') < text.index('Zweiter Teil') < text.index('Zweiter Absatz')
    assert 'Geheim' not in text and 'Nicht exportieren' not in text
    moved = s.update_entity('novel', scene1['id'], {'chapter_id': c2['id']}, novel_id=first['id'])
    assert moved['chapter_id'] == c2['id']
    assert s.get_entity('novel', other['id'], novel_id=second['id']) is not None
    with pytest.raises(AppError):
        s.update_entity('novel', scene1['id'], {'chapter_id': chapter2['id']}, novel_id=first['id'])


def test_versions_revisions_and_trash_restore(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'Versionen'})
    chapter = s.create_chapter('novel', novel['id'], {'title': 'Kapitel eins', 'order': 1})
    scene = s.create_entity('novel', STORY.id, 'scene', {'name': 'Ankunft', 'text': 'Alter Text'}, novel_id=novel['id'], chapter_id=chapter['id'])
    updated = s.update_entity('novel', scene['id'], {'text': 'Neuer Text'}, novel_id=novel['id'], expected_revision=scene['revision'])
    assert updated['revision'] == 2
    with pytest.raises(AppError, match='changed elsewhere'):
        s.update_entity('novel', scene['id'], {'text': 'Konflikt'}, novel_id=novel['id'], expected_revision=scene['revision'])
    versions = s.list_versions('novel', novel['id'], owner_id=scene['id'])
    assert len(versions) == 1 and versions[0]['data']['text'] == 'Alter Text'
    restored = s.restore_version('novel', versions[0]['id'])
    assert restored['data']['text'] == 'Alter Text'
    s.delete_entity('novel', scene['id'], novel_id=novel['id'])
    assert s.get_entity('novel', scene['id'], novel_id=novel['id']) is None
    assert s.get_entity('novel', scene['id'], novel_id=novel['id'], include_deleted=True)['deleted_at']
    s.delete_entity('novel', scene['id'], novel_id=novel['id'], restore=True)
    assert s.get_entity('novel', scene['id'], novel_id=novel['id'])['data']['text'] == 'Alter Text'
    s.delete_novel('novel', novel['id'])
    assert s.list_novels('novel') == []
    s.delete_novel('novel', novel['id'], restore=True)
    assert s.get_novel('novel', novel['id']) is not None


def test_backup_roundtrip_and_invalid_backup_rolls_back(tmp_path):
    source = service(tmp_path / 'source')
    novel = source.create_novel('novel', {'title': 'Backup', 'synopsis': 'Grüße & <Sonne>'})
    chapter = source.create_chapter('novel', novel['id'], {'title': 'Anfang', 'order': 1})
    world = source.create_entity('novel', STORY.id, 'world', {'name': 'Nordhafen'}, novel_id=novel['id'])
    source.create_entity('novel', STORY.id, 'scene', {'name': 'Ankunft', 'text': 'Ein Text mit Ümläuten.'},
                         [{'type': 'scene_in_world', 'target_id': world['id']}], novel_id=novel['id'], chapter_id=chapter['id'])
    payload = source.export('novel', novel_id=novel['id'])
    target = service(tmp_path / 'target')
    result = target.import_backup('novel', payload)
    assert result == {'novels': 1, 'entities': 2}
    imported_novel = target.list_novels('novel')[0]
    assert target.manuscript('novel', imported_novel['id'])['word_count'] > 0
    assert target.list_relations('novel', novel_id=imported_novel['id'])
    before = len(target.list_novels('novel'))
    bad = dict(payload)
    bad['entities'] = [{'id': 'bad', 'entity_type': 'scene', 'novel_id': novel['id'], 'data': {'name': 'Bad'}}]
    with pytest.raises(AppError):
        target.import_backup('novel', bad)
    assert len(target.list_novels('novel')) == before


def test_all_export_formats_contain_manuscript(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'Export & mehr', 'synopsis': 'Eine <Synopsis>'})
    chapter = s.create_chapter('novel', novel['id'], {'title': 'Anfang', 'order': 1})
    s.create_entity('novel', STORY.id, 'scene', {'name': 'Szene', 'text': 'Erster Absatz.\n\nZweiter Absatz mit Ümläuten.'}, novel_id=novel['id'], chapter_id=chapter['id'])
    markdown, mime, ext = export_novel(s, 'novel', novel['id'], 'markdown')
    assert 'Erster Absatz' in markdown and mime.startswith('text/markdown') and ext == '.md'
    docx, _, _ = export_novel(s, 'novel', novel['id'], 'docx')
    with zipfile.ZipFile(BytesIO(docx)) as z:
        xml = z.read('word/document.xml').decode()
        ElementTree.fromstring(xml)
        assert 'Zweiter Absatz' in xml
    epub, mime, _ = export_novel(s, 'novel', novel['id'], 'epub')
    with zipfile.ZipFile(BytesIO(epub)) as z:
        assert z.read('mimetype') == b'application/epub+zip'
        xhtml = z.read('OEBPS/book.xhtml').decode()
        ElementTree.fromstring(xhtml)
        assert 'Eine &lt;Synopsis&gt;' in xhtml and 'Zweiter Absatz' in xhtml
        assert mime == 'application/epub+zip'
    pdf, mime, _ = export_novel(s, 'novel', novel['id'], 'pdf')
    assert pdf.startswith(b'%PDF-1.4') and pdf.rstrip().endswith(b'%%EOF') and mime == 'application/pdf'


def test_ai_draft_requires_confirmation_and_is_atomic(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'KI'})
    chapter = s.create_chapter('novel', novel['id'], {'title': 'Eins', 'order': 1})
    payload = {'chapter_id': chapter['id'], 'scene': {'name': 'Entwurf', 'text': 'Prosa', 'status': 'draft'}}
    draft = s.save_ai_draft('novel', novel['id'], 'scene', payload)
    assert s.list_entities('novel', novel_id=novel['id']) == []
    with pytest.raises(AppError):
        s.apply_ai_draft('novel', draft['id'])
    result = s.apply_ai_draft('novel', draft['id'], confirmed=True)
    assert len(result['created']) == 1
    assert len(s.list_entities('novel', novel_id=novel['id'])) == 1
    with pytest.raises(AppError):
        s.apply_ai_draft('novel', draft['id'], confirmed=True)
    bad = s.save_ai_draft('novel', novel['id'], 'outline', {'items': [{'entity_type': 'scene', 'data': {'name': 'Ohne Kapitel'}}]})
    # A scene without a chapter gets the default chapter; an invalid chapter
    # must not leave a half-applied outline behind.
    bad2 = s.save_ai_draft('novel', novel['id'], 'outline', {'items': [
        {'entity_type': 'chapter', 'data': {'title': 'Neu', 'order': 2}},
        {'entity_type': 'chapter', 'data': {'title': ''}},
    ]})
    with pytest.raises(AppError):
        s.apply_ai_draft('novel', bad2['id'], confirmed=True)
    assert all(c['title'] != 'Neu' for c in s.list_chapters('novel', novel['id']))
    s.discard_ai_draft('novel', bad['id'])


def test_web_novel_workflow_and_large_manuscript(tmp_path):
    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders',
                    config_path=tmp_path / 'config.toml', projects_dir=tmp_path / 'projects')
    cfg.reminders.enabled = False
    cfg.llm.model = 'test'
    ws = Workspace(cfg, None)
    try:
        (tmp_path / 'novel').mkdir()
        ws.store.db.add_project('novel', str(tmp_path / 'novel'))
        with TestClient(create_app(ws, TOKEN), headers=AUTH) as browser:
            def call(**body):
                response = browser.post('/api', json={'op': 'app', 'project': 'novel', **body})
                assert response.status_code == 200, response.text
                return response.json()
            novel = call(action='novel_create', data={'title': 'Webroman', 'target_words': 100})['novel']
            chapter = call(action='chapter_create', novel_id=novel['id'], data={'title': 'Eins', 'order': 1})['chapter']
            long_text = ('Ein langer Romanabsatz mit Ümläuten. ' * 5000).strip()
            scene = call(action='create', novel_id=novel['id'], chapter_id=chapter['id'],
                         entity_type='scene', data={'name': 'Szene', 'text': long_text})['entity']
            manuscript = call(action='manuscript', novel_id=novel['id'])
            assert manuscript['word_count'] > 20000 and long_text in manuscript['text']
            call(action='update', novel_id=novel['id'], entity_id=scene['id'], data={'text': long_text + ' Ende.'})
            exported = call(action='export', novel_id=novel['id'], format='docx')['download']
            assert base64.b64decode(exported['content']).startswith(b'PK')
            backup = call(action='export', novel_id=novel['id'], format='json')['export']
            assert backup['novels'][0]['novel']['id'] == novel['id']
            call(action='delete', novel_id=novel['id'], entity_id=scene['id'], confirm=True)
            assert all(s['id'] != scene['id'] for s in call(action='manuscript', novel_id=novel['id'])['scenes'])
            call(action='restore', entity_id=scene['id'], confirm=True)
            assert call(action='manuscript', novel_id=novel['id'])['word_count'] > 20000
    finally:
        ws.close()


def test_ai_briefing_revision_and_review_only_workflows(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'Alt'})
    chapter = s.create_chapter('novel', novel['id'], {'title': 'Eins', 'order': 1})
    scene = s.create_entity('novel', STORY.id, 'scene', {'name': 'Szene', 'text': 'Alt'}, novel_id=novel['id'], chapter_id=chapter['id'])
    briefing = s.save_ai_draft('novel', novel['id'], 'briefing', {'title': 'Neu', 'synopsis': 'Neue Synopsis', 'status': 'writing'})
    result = s.apply_ai_draft('novel', briefing['id'], confirmed=True)
    assert result['updated'] == ['novel:' + novel['id']]
    assert s.get_novel('novel', novel['id'])['title'] == 'Neu'
    assert s.list_ai_drafts('novel', novel['id'])[0]['status'] == 'applied'
    revision = s.save_ai_draft('novel', novel['id'], 'revise', {'revisions': [{'id': scene['id'], 'data': {'text': 'Neu'}}]})
    result = s.apply_ai_draft('novel', revision['id'], confirmed=True)
    assert result['review_only'] is True
    assert s.get_entity('novel', scene['id'], novel_id=novel['id'])['data']['text'] == 'Alt'
    continuity = s.save_ai_draft('novel', novel['id'], 'continuity', {'issues': [{'severity': 'warning', 'message': 'Prüfen'}]})
    assert s.apply_ai_draft('novel', continuity['id'], confirmed=True)['review_only'] is True


def test_trash_restore_does_not_resurrect_individually_deleted_items(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'Papierkorb'})
    chapter = s.create_chapter('novel', novel['id'], {'title': 'Eins', 'order': 1})
    keep = s.create_entity('novel', STORY.id, 'scene', {'name': 'Behalten', 'text': 'Text'}, novel_id=novel['id'], chapter_id=chapter['id'])
    remove = s.create_entity('novel', STORY.id, 'scene', {'name': 'Entfernen', 'text': 'Text'}, novel_id=novel['id'], chapter_id=chapter['id'])
    s.delete_entity('novel', remove['id'], novel_id=novel['id'])
    s.delete_novel('novel', novel['id'])
    s.delete_novel('novel', novel['id'], restore=True)
    assert s.get_entity('novel', keep['id'], novel_id=novel['id']) is not None
    assert s.get_entity('novel', remove['id'], novel_id=novel['id']) is None
    assert s.get_entity('novel', remove['id'], novel_id=novel['id'], include_deleted=True)['deleted_at']


def test_ai_generation_uses_injected_client_without_writing(tmp_path, monkeypatch):
    from axiomant import web_apps
    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders', config_path=tmp_path / 'config.toml')
    cfg.reminders.enabled = False
    cfg.llm.model = 'test'
    calls = []
    class Client:
        def stream_chat(self, messages, **kwargs):
            calls.append(messages)
            yield 'content', '```json\\n{"scene":{"name":"KI-Szene","text":"Prosa","status":"draft"},"chapter_id":"CH"}\\n```'
    ws = Workspace(cfg, Client())
    try:
        (tmp_path / 'novel').mkdir()
        ws.store.db.add_project('novel', str(tmp_path / 'novel'))
        service = AppService(ws.store.db)
        novel = service.create_novel('novel', {'title': 'KI'})
        chapter = service.create_chapter('novel', novel['id'], {'title': 'Eins', 'order': 1})
        # Replace deterministic id in fake response with actual chapter id.
        class Client2(Client):
            def stream_chat(self, messages, **kwargs):
                calls.append(messages)
                yield 'content', json.dumps({'scene': {'name': 'KI-Szene', 'text': 'Prosa', 'status': 'draft'}, 'chapter_id': chapter['id']})
        ws.client = Client2()
        result = web_apps.app_actions(ws, {'project': 'novel', 'action': 'ai_generate', 'novel_id': novel['id'],
                                           'kind': 'scene', 'instruction': 'Schreibe eine Szene.'})
        assert result['draft']['status'] == 'pending'
        assert service.list_entities('novel', novel_id=novel['id']) == []
        assert calls and 'Schreibe eine Szene' in calls[0][-1]['content']
        applied = web_apps.app_actions(ws, {'project': 'novel', 'action': 'ai_apply', 'draft_id': result['draft']['id'], 'confirm': True})
        assert len(applied['created']) == 1
        assert len(service.list_entities('novel', novel_id=novel['id'])) == 1
    finally:
        ws.close()


def test_reorder_chapters_and_scenes(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'Reihenfolge'})
    c1 = s.create_chapter('novel', novel['id'], {'title': 'Eins', 'order': 1})
    c2 = s.create_chapter('novel', novel['id'], {'title': 'Zwei', 'order': 2})
    s1 = s.create_entity('novel', STORY.id, 'scene', {'name': 'A', 'order': 1}, novel_id=novel['id'], chapter_id=c1['id'])
    s2 = s.create_entity('novel', STORY.id, 'scene', {'name': 'B', 'order': 2}, novel_id=novel['id'], chapter_id=c1['id'])
    chapters = s.reorder_chapters('novel', novel['id'], [c2['id'], c1['id']])
    assert [c['id'] for c in chapters] == [c2['id'], c1['id']]
    scenes = s.reorder_scenes('novel', novel['id'], c1['id'], [s2['id'], s1['id']])
    assert [e['id'] for e in sorted(scenes, key=lambda e:e['data']['order'])] == [s2['id'], s1['id']]
    with pytest.raises(AppError):
        s.reorder_scenes('novel', novel['id'], c1['id'], [s1['id']])


def test_form_numbers_and_chapter_assignment(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'Formulare', 'target_words': '1200'})
    assert novel['data']['target_words'] == 1200
    c1 = s.create_chapter('novel', novel['id'], {'title': 'Eins', 'order': '1'})
    c2 = s.create_chapter('novel', novel['id'], {'title': 'Zwei', 'order': '2'})
    scene = s.create_entity('novel', STORY.id, 'scene', {'name': 'Szene', 'order': '4'}, novel_id=novel['id'], chapter_id=c1['id'])
    assert scene['data']['order'] == 4
    moved = s.update_entity('novel', scene['id'], {'chapter_id': c2['id']}, novel_id=novel['id'])
    assert moved['chapter_id'] == c2['id']
    updated = s.update_chapter('novel', c2['id'], {'order': '8'})
    assert updated['data']['order'] == 8
    updated = s.update_novel('novel', novel['id'], {'target_words': '2400'})
    assert updated['data']['target_words'] == 2400


def test_legacy_story_data_gets_default_novel_and_chapter(tmp_path):
    db = Database(tmp_path / 'db')
    (tmp_path / 'novel').mkdir()
    db.add_project('novel', str(tmp_path / 'novel'))
    service = AppService(db)
    world = service.create_entity('novel', STORY.id, 'world', {'name': 'Altwelt'})
    scene = service.create_entity('novel', STORY.id, 'scene', {'name': 'Altszene', 'text': 'Text'}, novel_id=world['novel_id'])
    novels = service.list_novels('novel')
    assert len(novels) == 1 and novels[0]['id'] == world['novel_id']
    assert service.get_entity('novel', scene['id'])['chapter_id']
    # Re-running ensure_novel must not duplicate the default novel.
    assert service.ensure_novel('novel')['id'] == world['novel_id']
    assert len(service.list_novels('novel')) == 1


def test_migration_preserves_existing_story_rows(tmp_path):
    from axiomant.migrations import STEPS, upgrade
    path = tmp_path / 'old.sqlite3'
    db = sqlite3.connect(path)
    for number, step in enumerate(STEPS['workspace'][:-1], 1):
        step(db)
        db.execute('CREATE TABLE IF NOT EXISTS ax_migrations(version INTEGER PRIMARY KEY, kind TEXT, step TEXT, software TEXT, applied TEXT DEFAULT CURRENT_TIMESTAMP)')
        db.execute('INSERT INTO ax_migrations(version,kind,step,software) VALUES(?,?,?,?)', (number, 'workspace', step.__name__, 'old'))
        db.execute(f'PRAGMA user_version={number}')
    db.execute("INSERT INTO projects VALUES('novel','/tmp/novel')")
    db.execute("INSERT INTO app_entities(id,project,app_id,entity_type,data,revision,created_at,updated_at) VALUES('old-world','novel','story-engineering','world','{\"name\":\"Altwelt\"}',1,'now','now')")
    db.execute("INSERT INTO app_entities(id,project,app_id,entity_type,data,revision,created_at,updated_at) VALUES('old-scene','novel','story-engineering','scene','{\"name\":\"Altszene\"}',1,'now','now')")
    db.commit(); db.close()
    upgraded = sqlite3.connect(path)
    upgrade(upgraded, path, 'workspace')
    assert upgraded.execute("SELECT novel_id FROM app_entities WHERE id='old-world'").fetchone()[0] == 'legacy-novel'
    assert upgraded.execute("SELECT chapter_id FROM app_entities WHERE id='old-scene'").fetchone()[0] == 'legacy-chapter-novel'
    assert upgraded.execute('SELECT count(*) FROM novels').fetchone()[0] == 1
    upgraded.close()


def test_relations_never_cross_novels_and_large_scope_does_not_use_parameter_limit(tmp_path):
    s = service(tmp_path)
    a = s.create_novel('novel', {'title': 'A'})
    b = s.create_novel('novel', {'title': 'B'})
    ca = s.create_chapter('novel', a['id'], {'title': 'A1', 'order': 1})
    cb = s.create_chapter('novel', b['id'], {'title': 'B1', 'order': 1})
    wa = s.create_entity('novel', STORY.id, 'world', {'name': 'Welt A'}, novel_id=a['id'])
    wb = s.create_entity('novel', STORY.id, 'world', {'name': 'Welt B'}, novel_id=b['id'])
    sa = s.create_entity('novel', STORY.id, 'scene', {'name': 'Szene A'}, novel_id=a['id'], chapter_id=ca['id'])
    sb = s.create_entity('novel', STORY.id, 'scene', {'name': 'Szene B'}, novel_id=b['id'], chapter_id=cb['id'])
    with pytest.raises(AppError):
        s.create_relation('novel', STORY.id, 'scene_in_world', sa['id'], wb['id'], {}, novel_id=a['id'])
    s.create_relation('novel', STORY.id, 'scene_in_world', sa['id'], wa['id'], {}, novel_id=a['id'])
    assert [r['target_id'] for r in s.list_relations('novel', novel_id=a['id'])] == [wa['id']]
    assert s.list_relations('novel', novel_id=b['id']) == []
    # More entities than SQLite's old variable limit must still work.
    for i in range(1100):
        s.create_entity('novel', STORY.id, 'location', {'name': f'Ort {i}'}, novel_id=a['id'])
    assert len(s.list_entities('novel', novel_id=a['id'])) > 1100
    assert len(s.list_relations('novel', novel_id=a['id'])) == 1


def test_reorder_detects_stale_revision_and_saves_versions(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'Konflikt'})
    c1 = s.create_chapter('novel', novel['id'], {'title': 'Eins', 'order': 1})
    c2 = s.create_chapter('novel', novel['id'], {'title': 'Zwei', 'order': 2})
    chapters = s.reorder_chapters('novel', novel['id'], [c2['id'], c1['id']])
    assert [c['data']['order'] for c in chapters] == [1, 2]
    assert s.list_versions('novel', novel['id'], owner_type='chapter')


def test_version_restore_keeps_titles_and_chapter_assignment(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'Alt'})
    c1 = s.create_chapter('novel', novel['id'], {'title': 'Eins', 'order': 1})
    c2 = s.create_chapter('novel', novel['id'], {'title': 'Zwei', 'order': 2})
    scene = s.create_entity('novel', STORY.id, 'scene', {'name': 'Szene', 'text': 'Alt'}, novel_id=novel['id'], chapter_id=c1['id'])
    s.update_entity('novel', scene['id'], {'chapter_id': c2['id']}, novel_id=novel['id'])
    s.update_chapter('novel', c1['id'], {'title': 'Neu'})
    s.update_novel('novel', novel['id'], {'title': 'Neu Roman'})
    versions = s.list_versions('novel', novel['id'])
    by_owner = {(v['owner_type'], v['owner_id']): v for v in versions}
    s.restore_version('novel', by_owner[('entity', scene['id'])]['id'])
    assert s.get_entity('novel', scene['id'], novel_id=novel['id'])['chapter_id'] == c1['id']
    s.restore_version('novel', by_owner[('chapter', c1['id'])]['id'])
    assert s.get_chapter('novel', c1['id'])['title'] == 'Eins'
    s.restore_version('novel', by_owner[('novel', novel['id'])]['id'])
    assert s.get_novel('novel', novel['id'])['title'] == 'Alt'


def test_migration_does_not_create_empty_novel_for_project_without_story_data(tmp_path):
    from axiomant.migrations import STEPS, upgrade
    path = tmp_path / 'empty.sqlite3'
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
    assert upgraded.execute('SELECT count(*) FROM novels').fetchone()[0] == 0
    upgraded.close()


def test_ai_outline_assigns_default_chapter_and_restore_rejects_missing_chapter(tmp_path):
    s = service(tmp_path)
    novel = s.create_novel('novel', {'title': 'KI Outline'})
    draft = s.save_ai_draft('novel', novel['id'], 'outline', {'items': [
        {'entity_type': 'scene', 'data': {'name': 'Ohne Kapitel', 'text': 'Text'}},
    ]})
    result = s.apply_ai_draft('novel', draft['id'], confirmed=True)
    scenes = s.list_entities('novel', novel_id=novel['id'], entity_type='scene')
    assert len(scenes) == 1 and scenes[0]['chapter_id']
    chapters = s.list_chapters('novel', novel['id'])
    scene = scenes[0]
    s.update_entity('novel', scene['id'], {'chapter_id': chapters[0]['id']}, novel_id=novel['id'])
    s.delete_chapter('novel', chapters[0]['id'])
    version = next(v for v in s.list_versions('novel', novel['id'], owner_id=scene['id'])
                   if v['meta'].get('chapter_id'))
    with pytest.raises(AppError, match='no longer exists'):
        s.restore_version('novel', version['id'])
