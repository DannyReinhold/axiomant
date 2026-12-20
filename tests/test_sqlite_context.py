"""Tests for SQLite persistence and durable context."""
from __future__ import annotations

import json

import pytest

from axiomant.database import Chat, Database, Topic
from axiomant.storage import ChatStore


def test_sqlite_chat_crud_and_revision_guard(tmp_path):
    store = ChatStore(tmp_path)
    chat = store.create(title="one", model="m")
    chat.messages.append({"role": "user", "content": "hello"})
    store.save(chat)
    loaded = store.get(chat.id)
    assert loaded.messages == chat.messages
    assert (tmp_path / "axiomant.sqlite3").is_file()
    stale = store.get(chat.id)
    fresh = store.get(chat.id)
    fresh.title = "new"
    store.save(fresh)
    with pytest.raises(RuntimeError, match="changed on disk"):
        store.save(stale)
    assert store.get(chat.id).title == "new"


def test_legacy_json_is_migrated_and_preserved(tmp_path):
    old = {
        "id": "legacy1", "title": "old", "created_at": 1.0, "updated_at": 2.0,
        "model": "m", "messages": [{"role": "user", "content": "hi"}], "revision": 4,
    }
    (tmp_path / "legacy1.json").write_text(json.dumps(old), encoding="utf-8")
    (tmp_path / "broken.json").write_text("not json", encoding="utf-8")
    store = ChatStore(tmp_path)
    migrated = store.get("legacy1")
    assert migrated.title == "old"
    assert migrated.messages[0]["content"] == "hi"
    assert (tmp_path / "json-backup" / "legacy1.json").is_file()
    assert not (tmp_path / "legacy1.json").exists()
    assert (tmp_path / "broken.json").read_text(encoding="utf-8") == "not json"
    ChatStore(tmp_path)
    assert (tmp_path / "json-backup" / "legacy1.json").is_file()


def test_global_context_and_topics_roundtrip(tmp_path):
    db = Database(tmp_path)
    db.set_global_context("Windows; PowerShell")
    assert db.get_global_context() == "Windows; PowerShell"
    db.save_topic(Topic(name="Development", description="Coding", instructions="Be concise"))
    assert db.get_topic("development").description == "Coding"
    chat = Chat(id="c1", title="c", created_at=1, updated_at=1)
    db.save_chat(chat)
    updated = db.set_chat_topic("c1", "development", source="model")
    assert updated.topic == "development"
    assert updated.topic_source == "model"
    assert db.get_chat("c1").revision == updated.revision
    assert db.delete_topic("development")
    assert db.get_chat("c1").topic == ""


def test_memory_sources_timestamps_and_newest_wins(tmp_path):
    db = Database(tmp_path)
    old = db.add_memory("hardware.gpu", "old", "user", timestamp="2026-01-01T00:00:00+00:00")
    new = db.add_memory("hardware.gpu", "new", "chat", "chat-1",
                        timestamp="2026-02-01T00:00:00+00:00", tags=["hardware"])
    assert db.get_memory("hardware.gpu", key="hardware.gpu").content == "new"
    assert db.get_memory_by_id(old.id).active is False
    assert new.source == "chat" and new.source_chat_id == "chat-1"
    assert new.tags == ["hardware"]
    older = db.add_memory("hardware.gpu", "older", "tool", timestamp="2025-01-01T00:00:00+00:00")
    assert older.active is False
    assert db.get_memory("hardware.gpu", key="hardware.gpu").content == "new"
    assert len(db.list_memory(include_inactive=True)) == 3
    db.set_memory_active(new.id, False)
    assert db.get_memory("hardware.gpu", key="hardware.gpu") is None


def test_memory_validation(tmp_path):
    db = Database(tmp_path)
    with pytest.raises(ValueError):
        db.add_memory("", "x", "user")
    with pytest.raises(ValueError):
        db.add_memory("valid", "", "user")
    with pytest.raises(ValueError):
        db.add_memory("valid", "x", "unknown")