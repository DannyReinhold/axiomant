"""Integration tests for durable memory and automatic topics."""
from __future__ import annotations

import io
import json

from rich.console import Console

from axiomant.agent import Agent, build_system_prompt
from axiomant.config import AppConfig
from axiomant.context_tools import execute_memory_tool, execute_topic_tool
from axiomant.database import Database, Topic
from axiomant.storage import ChatStore
from axiomant.ui import InteractiveApp, SlashCompleter


class Renderer:
    def __init__(self):
        self.notices = []
    def __getattr__(self, name):
        if name == "notice":
            return self.notices.append
        return lambda *args, **kwargs: None


class ToolClient:
    def __init__(self, name, args):
        self.name, self.args, self.calls = name, args, 0
    def stream_chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            yield ("tool_calls", [{"id": "call-1", "function": {
                "name": self.name, "arguments": json.dumps(self.args)}}])
        else:
            yield ("content", "done")


def cfg_for(tmp_path):
    cfg = AppConfig()
    cfg.chat_dir = tmp_path / "chats"
    cfg.reminders_dir = tmp_path / "reminders"
    cfg.shell.enabled = False
    cfg.reminders.enabled = False
    cfg.shell.confirm = False
    cfg.compaction.enabled = False
    cfg.llm.model = "test"
    return cfg


def test_memory_tool_records_source_and_supersedes(tmp_path):
    db = Database(tmp_path)
    text, ok = execute_memory_tool("remember", {
        "key": "hardware.gpu", "content": "RTX 4080", "tags": ["hardware"]}, db, "chat-1")
    assert ok and "source=chat" in text and "source_chat_id=chat-1" in text
    execute_memory_tool("remember", {"key": "hardware.gpu", "content": "RTX 5080"}, db, "chat-2")
    current = db.get_memory("hardware.gpu", key="hardware.gpu")
    assert current.content == "RTX 5080"
    assert len(db.list_memory(include_inactive=True)) == 2


def test_topic_tool_creates_and_assigns_without_confirmation(tmp_path):
    store = ChatStore(tmp_path)
    chat = store.create(title="architecture")
    text, ok = execute_topic_tool("set_chat_topic", {
        "name": "Development", "description": "Coding and architecture"}, store.db, chat.id)
    assert ok and "source=model" in text
    saved = store.get(chat.id)
    assert saved.topic == "development" and saved.topic_source == "model"
    assert store.db.get_topic("development").description == "Coding and architecture"


def test_agent_topic_tool_preserves_manual_override(tmp_path):
    cfg = cfg_for(tmp_path)
    store = ChatStore(cfg.chat_dir)
    chat = store.create(title="test")
    store.db.save_topic(Topic(name="manual", description="manual choice"))
    store.db.set_chat_topic(chat.id, "manual", source="user")
    agent = Agent(cfg, store, ToolClient("set_chat_topic", {"name": "automatic"}))
    agent.chat = chat
    agent._renderer = Renderer()
    text, _, ok = agent._execute_tool("set_chat_topic", '{"name":"automatic"}')
    assert ok and "manual" in text
    assert store.get(chat.id).topic == "manual"


def test_agent_memory_write_requires_approval(tmp_path):
    cfg = cfg_for(tmp_path)
    cfg.shell.confirm = True
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None, confirm_fn=lambda _: "no")
    agent.chat = store.create(title="test")
    agent._renderer = Renderer()
    text, _, ok = agent._execute_tool("remember", '{"key":"x","content":"y"}')
    assert not ok and "declined" in text
    assert store.db.list_memory() == []


def test_system_prompt_contains_global_and_topic_but_not_memory(tmp_path):
    cfg = cfg_for(tmp_path)
    store = ChatStore(cfg.chat_dir)
    store.db.set_global_context("Windows administration")
    store.db.save_topic(Topic(name="development", description="Coding"))
    chat = store.create(title="test")
    store.db.set_chat_topic(chat.id, "development", source="model")
    store.db.add_memory("secret.fact", "not automatically injected", "user")
    prompt = build_system_prompt(cfg, chat=chat, store=store)
    assert "Windows administration" in prompt
    assert "development" in prompt
    assert "not automatically injected" not in prompt


def test_new_slash_commands_and_topic_toolbar(tmp_path):
    cfg = cfg_for(tmp_path)
    app = InteractiveApp(cfg, None)
    app.console = Console(file=io.StringIO(), width=120)
    chat = app.store.create(title="test")
    app.chat = chat
    app.store.db.save_topic(Topic(name="development", description="Coding"))
    app._topic_command("set development")
    assert app.chat.topic == "development" and app.chat.topic_source == "user"
    app._memory_command("add hardware.gpu RTX 4080")
    assert app.store.db.get_memory("hardware.gpu", key="hardware.gpu").source == "user"
    app._context_command("Use PowerShell")
    assert app.store.db.get_global_context() == "Use PowerShell"
    toolbar = app._toolbar()
    assert any("development" in text for _, text in toolbar)
    assert {"/context", "/topic", "/memory"}.issubset(SlashCompleter.COMMANDS)

def test_topic_shorthand_on_unsaved_draft(tmp_path):
    cfg = cfg_for(tmp_path)
    app = InteractiveApp(cfg, None)
    app.console = Console(file=io.StringIO(), width=120)
    app.chat = None
    app.store.db.save_topic(Topic(name="development", description="Coding"))
    app._topic_command("development")
    assert app.chat is not None
    assert app.chat.topic == "development"
    assert app.chat.topic_source == "user"
    assert app.store.get(app.chat.id).topic == "development"


def test_agent_topic_tool_roundtrip_persists_and_updates_live_chat(tmp_path):
    cfg = cfg_for(tmp_path)
    store = ChatStore(cfg.chat_dir)
    client = ToolClient("set_chat_topic", {
        "name": "Development", "description": "Coding and architecture"})
    agent = Agent(cfg, store, client)
    agent.chat = store.draft("test")
    agent.run("design the architecture", Renderer())
    saved = store.get(agent.chat.id)
    assert saved.topic == "development"
    assert saved.topic_source == "model"
    assert agent.chat.revision == saved.revision
    assert any(m.get("role") == "tool" and "Assigned chat" in m.get("content", "")
               for m in saved.messages)


def test_topic_instructions_and_no_draft_persistence_on_list(tmp_path):
    cfg = cfg_for(tmp_path)
    app = InteractiveApp(cfg, None)
    app.console = Console(file=io.StringIO(), width=120)
    app.store.db.save_topic(Topic(name="development", description="Coding"))
    app.chat = None
    app._topic_command("list")
    assert app.chat is None
    app._topic_command("instructions development Be concise")
    assert app.store.db.get_topic("development").instructions == "Be concise"
