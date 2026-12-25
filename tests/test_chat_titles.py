"""Chat titles: the model names the topic; a manual rename always wins."""

import sqlite3
import time
from pathlib import Path

import pytest

from axiomant import titles
from axiomant.config import AppConfig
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


def test_rename_wins_even_while_titling_runs(ws, monkeypatch):
    # A rename before any generated title must survive every later attempt.
    key = ws.action({'prompt': 'Erste Nachricht.'})['id']
    ws.wait(key, timeout=10)
    deadline = time.monotonic() + 5
    while ws.title_workers and time.monotonic() < deadline:
        time.sleep(0.01)
    ws.action({'op': 'rename', 'id': key, 'value': 'Mein Titel'})
    assert ws.store.get(key).title == 'Mein Titel'
    assert ws.store.db.chat_row(key)['title_auto'] == 'manual'  # Renamed counts as manual now.

    def generate(messages):
        return 'Waehrend der Anfrage generiert'

    monkeypatch.setattr(ws.titles, 'generate', generate)
    start(ws, 'Zweite Nachricht.', key)
    start(ws, 'Dritte Nachricht.', key)
    start(ws, 'Vierte Nachricht.', key)
    assert ws.store.get(key).title == 'Mein Titel'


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
    """A database from the previous schema keeps its titles untouched."""
    db_dir = tmp_path / 'db'
    store = ChatStore(db_dir)
    old = store.draft()
    old.title = 'Frueher angelegt'
    old.messages = [{'role': 'user', 'content': 'hallo'}, {'role': 'assistant', 'content': 'hi'},
                    {'role': 'user', 'content': 'hey'}]
    store.save(old)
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
    row = ChatStore(db_dir).db.chat_row(old.id)
    assert (row['title'], row['title_auto'], row['turns']) == ('Frueher angelegt', '', 2)

