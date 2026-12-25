"""Chat titles: the model names the topic; a manual rename always wins."""

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from axiomant import titles
from axiomant.config import AppConfig, load_config
from axiomant.config_io import apply_setting
from axiomant.migrations import STEPS
from axiomant.storage import ChatStore


class Model:
    """One short answer per request."""

    def __init__(self):
        self.seen = []

    def stream_chat(self, messages, tools=None, **kwargs):
        self.seen.append(messages)
        yield 'content', 'Der Fehler steht im Dockerfile.'
        yield 'done', 'stop'


# The release venv also has an installed axiomant package; the checkout must win.
@pytest.fixture(autouse=True)
def local_source(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def store(ws):
    return ws.store


@pytest.fixture
def ws(tmp_path):
    from axiomant.web import Workspace
    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders',
                    config_path=tmp_path / 'config.toml')
    cfg.llm.model = 'test'
    cfg.reminders.enabled = False
    workspace = Workspace(cfg, Model())
    yield workspace
    workspace.close()


def start(ws, prompt='Mein Deployment bricht mit Fehler 137 ab.', key=''):
    """Run one real turn in a chat and wait until titling has finished."""
    key = ws.action({'id': key, 'prompt': prompt})['id'] if key else ws.action({'prompt': prompt})['id']
    ws.wait(key, timeout=10)
    deadline = time.monotonic() + 5
    while ws.title_workers and time.monotonic() < deadline:
        time.sleep(0.01)
    return key


def test_first_turn_renames_to_the_topic(ws, monkeypatch):
    monkeypatch.setattr(ws.titles, 'generate', lambda messages: 'Deploy-Fehler im Dockerfile')
    key = start(ws)
    row = ws.store.db.chat_row(key)
    assert (row['title'], row['title_auto'], row['turns']) == ('Deploy-Fehler im Dockerfile', 'first', 1)
    assert ws.store.get(key).title == 'Deploy-Fehler im Dockerfile'


def test_rename_during_title_generation_wins(ws, monkeypatch):
    """A rename and a newer save must win while the title request is blocked."""
    key = start(ws, 'Erste Nachricht.')
    ws.action({'op': 'rename', 'id': key, 'value': 'Vor dem Titel'})
    # Force another automatic title attempt despite the manual lock in this test.
    with ws.store.db.transaction() as db:
        db.execute("UPDATE chats SET title_auto='' WHERE id=?", (key,))
    ws.cfg.titles.mode = '2'
    entered = threading.Event()
    release = threading.Event()
    original_generate = ws.titles.generate

    def generate(messages):
        entered.set()
        assert release.wait(5)
        return original_generate(messages)

    monkeypatch.setattr(ws.titles, 'generate', generate)
    ws.action({'id': key, 'prompt': 'Zweite Nachricht.'})
    assert entered.wait(2)
    ws.action({'op': 'rename', 'id': key, 'value': 'Manuelles Ziel'})
    chat = ws.store.get(key)
    chat.messages.append({'role': 'tool', 'content': 'spaeteres Tool-Ergebnis'})
    ws.store.save(chat)
    release.set()
    deadline = time.monotonic() + 5
    while ws.title_workers and time.monotonic() < deadline:
        time.sleep(0.01)
    row = ws.store.db.chat_row(key)
    assert row['title'] == 'Manuelles Ziel'
    assert row['title_auto'] == 'manual'
    assert any(m.get('content') == 'spaeteres Tool-Ergebnis' for m in ws.store.get(key).messages)


def test_never_counts_but_never_renames(ws, monkeypatch):
    calls = []
    monkeypatch.setattr(ws.titles, 'generate', lambda messages: calls.append(1) or 'Neu')
    ws.cfg.titles.mode = 'never'
    key = start(ws)
    assert not calls
    assert ws.store.db.chat_row(key)['turns'] == 1
    assert ws.store.get(key).title.startswith('Mein Deployment')


def test_failure_keeps_the_turn_usable(ws):
    def broken(messages):
        raise RuntimeError('Titelmodell antwortet nicht')

    ws.titles.generate = broken
    key = start(ws)
    assert ws.errors.get(key) is None
    assert ws.store.get(key).title.startswith('Mein Deployment')


def test_only_conversation_text_is_sent(ws, monkeypatch):
    seen = []
    monkeypatch.setattr(ws.titles, 'generate', lambda messages: seen.append(messages) or 'Thema')
    key = start(ws)
    chat = ws.store.get(key)
    chat.messages += [{'role': 'tool', 'content': 'geheim'},
                      {'role': 'assistant', 'content': '', 'thinking': 'intern'}]
    ws.store.save(chat)
    history = titles.transcript(chat.messages)
    assert 'Fehler 137' in history
    assert 'geheim' not in history and 'intern' not in history
    assert not titles.transcript([{'role': 'tool', 'content': 'x'}])


def test_clean_rejects_code_tables_and_noise():
    assert titles.clean('**Titel**\n') == 'Titel'
    assert titles.clean('```py\nprint(1)\n```') == ''
    assert titles.clean('| a | b |') == ''
    assert titles.clean('1. Nummeriert') == 'Nummeriert'
    assert len(titles.clean('W' * 300, limit=40)) <= 40


def test_settings_guard_modes():
    cfg = AppConfig()
    for bad in ('0', '1', 'immer', ''):
        with pytest.raises(ValueError):
            apply_setting(cfg, 'titles.mode', bad)
    apply_setting(cfg, 'titles.mode', '5')
    cfg.titles.model = ''
    apply_setting(cfg, 'titles.mode', 'first')


def test_model_needs_a_mode_other_than_never():
    cfg = AppConfig()
    apply_setting(cfg, 'titles.mode', 'first')
    cfg.titles.model = 'mini'
    cfg.titles.mode = 'never'
    cfg.titles.model = ''
    apply_setting(cfg, 'titles.mode', 'never')


def test_every_message_mode_needs_no_model():
    cfg = AppConfig()
    apply_setting(cfg, 'titles.mode', 'never')
    apply_setting(cfg, 'titles.model', 'mini')
    apply_setting(cfg, 'titles.mode', 'first')


def test_existing_titles_stay_manual(tmp_path):
    """Migration preserves titles and counts every chat's user messages."""
    db_dir = tmp_path / 'db'
    store = ChatStore(db_dir)
    named = store.draft()
    named.title = 'Frueher angelegt'
    named.messages = [{'role': 'user', 'content': 'hallo'}, {'role': 'assistant', 'content': 'hi'},
                      {'role': 'user', 'content': 'hey'}]
    store.save(named)
    fallback = store.draft()
    fallback.messages = [{'role': 'user', 'content': 'noch einer'}]
    store.save(fallback)
    path = db_dir / 'axiomant.sqlite3'
    raw = sqlite3.connect(path)
    try:
        with raw:
            raw.execute("UPDATE chats SET turns=0, title_auto=''")
            raw.execute('DELETE FROM ax_migrations WHERE version>=3')
            raw.execute('PRAGMA user_version=2')
    finally:
        raw.close()
    conn = sqlite3.connect(path)
    try:
        with conn:
            STEPS['workspace'][-1](conn)
    finally:
        conn.close()
    db = ChatStore(db_dir).db
    assert dict(db.chat_row(named.id))['turns'] == 2
    assert dict(db.chat_row(named.id))['title_auto'] == ''
    assert dict(db.chat_row(fallback.id))['turns'] == 1


def test_stale_full_save_cannot_replace_a_manual_title(store):
    chat = store.create(title='fallback')
    chat.messages = [{'role': 'user', 'content': ' Frage '}]
    store.save(chat)
    store.rename(chat.id, 'Manuell')

    # This is an agent holding an older in-memory Chat object.
    stale = store.get(chat.id)
    stale.title = 'fallback'
    stale.title_auto = ''
    stale.messages.append({'role': 'assistant', 'content': 'Antwort'})
    store.save(stale)
    row = store.db.chat_row(chat.id)
    assert row['title'] == 'Manuell'
    assert row['title_auto'] == 'manual'


def test_automatic_title_cannot_overwrite_a_concurrent_rename(store):
    chat = store.create(title='fallback')
    before = store.db.chat_row(chat.id)
    store.rename(chat.id, 'Manuell waehrend Generierung')
    changed = store.db.record_turn(chat.id, 'Automatisch', '2')
    assert not changed
    row = store.db.chat_row(chat.id)
    assert row['title'] == 'Manuell waehrend Generierung'
    assert row['title_auto'] == 'manual'
    assert row['turns'] == before['turns'] + 1


def test_only_one_automatic_title_wins_a_concurrent_update(store):
    chat = store.create(title='fallback')
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def update(title):
        try:
            barrier.wait(timeout=5)
            results.append(store.db.record_turn(chat.id, title, '2'))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=update, args=(name,)) for name in ('Erstes Thema', 'Zweites Thema')]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    row = store.db.chat_row(chat.id)
    assert sum(results) == 1
    assert row['title'] in ('Erstes Thema', 'Zweites Thema')
    assert row['title_auto'] == '2'


def test_title_settings_are_applied_and_persisted_together(ws):
    response = ws.action({'op': 'setting', 'id': 'titles', 'value': {'model': '', 'mode': '3'}})
    assert response == {}
    assert ws.cfg.titles.model == ''
    assert ws.cfg.titles.mode == '3'
    assert 'mode = "3"' in ws.cfg.config_path.read_text()
    with pytest.raises(ValueError):
        ws.action({'op': 'setting', 'id': 'titles', 'value': {'model': '', 'mode': '1'}})
    assert ws.cfg.titles.mode == '3'


def test_title_settings_survive_a_config_reload(ws):
    ws.action({'op': 'setting', 'id': 'titles', 'value': {'model': '', 'mode': '3'}})
    class Args:
        config = ws.cfg.config_path
    assert load_config(Args()).titles.mode == '3'


def test_title_generation_uses_and_closes_a_dedicated_client(ws, monkeypatch):
    import axiomant.llm as llm_module

    created = []

    class Client:
        def __init__(self, cfg):
            self.cfg = cfg
            self.closed = False
            created.append(self)

        def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
            assert model == 'test'
            assert max_tokens == 120
            yield 'content', '  **Docker-Titel**  '
            yield 'done', 'stop'

        def close(self):
            self.closed = True

    monkeypatch.setattr(llm_module, 'LLMClient', Client)
    title = ws.titles.generate([{'role': 'user', 'content': 'Docker Problem'}])
    assert title == 'Docker-Titel'
    assert len(created) == 1
    assert created[0].closed
    assert created[0] is not ws.client
