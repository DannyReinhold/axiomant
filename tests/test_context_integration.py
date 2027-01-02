"""Integration tests for durable memory and automatic topics."""
from __future__ import annotations

import io
import json

from rich.console import Console

from axiomant.agent import Agent, build_system_prompt
from axiomant import shell_tool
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
    cfg.tool_discovery.mode = "full"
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
    chat = store.get(chat.id)
    store.db.add_memory("secret.fact", "not automatically injected", "user")
    prompt = build_system_prompt(cfg, chat=chat, store=store)
    assert "Windows administration" in prompt
    assert "Current chat topic:" in prompt and "development" in prompt
    assert "Available topics for set_chat_topic" not in prompt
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


def test_chat_and_project_read_tools_do_not_modify_state(tmp_path):
    from axiomant.context_tools import execute_chat_context_tool

    store = ChatStore(tmp_path)
    other = store.create(title="Other chat")
    other.project = "alpha"
    other.messages = [{"role": "user", "content": "needle in another chat"}]
    store.save(other)
    store.db.add_project("alpha", str(tmp_path))
    store.db.add_memory("deploy.command", "other project fact", "user", project="alpha")

    text, ok = execute_chat_context_tool("search_chats", {"query": "needle"}, store.db)
    assert ok and other.id in text and "needle in another chat" in text
    text, ok = execute_chat_context_tool("get_chat", {"chat_id": other.id}, store.db)
    assert ok and "needle in another chat" in text
    text, ok = execute_chat_context_tool("list_projects", {}, store.db)
    assert ok and "alpha" in text
    text, ok = execute_chat_context_tool("get_project", {"project": "alpha"}, store.db)
    assert ok and "other project fact" in text
    assert store.get(other.id).messages == other.messages


def test_memory_read_tools_can_be_explicitly_cross_project_but_default_is_scoped(tmp_path):
    db = Database(tmp_path)
    db.add_project("alpha", str(tmp_path))
    db.add_project("beta", str(tmp_path))
    db.add_memory("shared.key", "alpha fact", "user", project="alpha")
    db.add_memory("shared.key", "beta fact", "user", project="beta")

    text, ok = execute_memory_tool("list_memory", {}, db, project="alpha")
    assert ok and "alpha fact" in text and "beta fact" not in text
    text, ok = execute_memory_tool("list_memory", {"project": "*"}, db, project="alpha")
    assert ok and "alpha fact" in text and "beta fact" in text
    text, ok = execute_memory_tool("get_memory", {"key": "shared.key", "project": "beta"}, db, project="alpha")
    assert ok and "beta fact" in text


# ------------------------------------------------------------- compact profile


def _profile_config(tmp_path, profile):
    from axiomant.catalog import ModelSpec

    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders')
    cfg.llm.model = 'profile-model'
    cfg.selected = ModelSpec(id='profile-model', tool_profile=profile)
    cfg.catalog = [cfg.selected]
    return cfg


def test_compact_profile_filters_initial_tools_and_activates_hidden_tool(tmp_path):
    from axiomant.agent import Agent

    class MCP:
        openai_tools = [{'type': 'function', 'function': {
            'name': 'mcp_Github_large', 'description': 'x' * 500,
            'parameters': {'type': 'object', 'properties': {}}}}]
        tool_map = {'mcp_Github_large': ('Github', 'large')}

    cfg = _profile_config(tmp_path, 'compact')
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None, mcp=MCP())
    initial = {tool['function']['name'] for tool in agent.tools()}
    assert shell_tool.tool_name(cfg.shell.shell) in initial
    assert 'list_memory' in initial
    assert 'create_ticket' not in initial
    assert 'story_list' not in initial
    assert 'mcp_Github_large' not in initial
    assert len(agent.all_tools()) > len(initial)

    assert agent.activate_tool('mcp_Github_large')['function']['name'] == 'mcp_Github_large'
    assert 'mcp_Github_large' in {tool['function']['name'] for tool in agent.request_tools()}
    assert agent.activate_tool('not-a-tool') is None


def test_full_profile_keeps_all_tools_and_activation_is_a_noop(tmp_path):
    from axiomant.agent import Agent

    cfg = _profile_config(tmp_path, 'full')
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None)
    assert len(agent.tools()) == len(agent.all_tools())
    assert agent.activate_tool('create_ticket') is None


def test_compact_system_prompt_omits_topic_and_memory_previews(tmp_path):
    from axiomant.agent import build_system_prompt

    cfg = _profile_config(tmp_path, 'compact')
    store = ChatStore(cfg.chat_dir)
    store.db.add_project('alpha', str(tmp_path))
    store.db.add_memory('secret-preview', 'DO NOT SEND THIS PREVIEW', 'user', project='alpha')
    store.db.save_topic(Topic(name='large-topic', description='TOPIC CATALOG SHOULD NOT BE SENT'))
    chat = store.draft('profile-model')
    chat.project = 'alpha'
    full = build_system_prompt(cfg, chat=chat, store=store, compact=False)
    compact = build_system_prompt(cfg, chat=chat, store=store, compact=True)
    assert 'TOPIC CATALOG SHOULD NOT BE SENT' not in full
    assert 'list_topics/get_topic' in full
    assert 'DO NOT SEND THIS PREVIEW' in full
    assert 'TOPIC CATALOG SHOULD NOT BE SENT' not in compact
    assert 'DO NOT SEND THIS PREVIEW' not in compact
    assert 'Active project: alpha' in compact


def test_compact_agent_loads_requested_mcp_schema_on_next_round(tmp_path):
    class MCP:
        openai_tools = [{'type': 'function', 'function': {
            'name': 'mcp_Github_large', 'description': 'large schema',
            'parameters': {'type': 'object', 'properties': {}}}}]
        tool_map = {'mcp_Github_large': ('Github', 'large')}

        def validate_arguments(self, name, args):
            return ''

        def call(self, name, args):
            return 'mcp result'

    class Model:
        def __init__(self):
            self.calls = []

        def stream_chat(self, messages, tools=None, **kwargs):
            self.calls.append({tool['function']['name'] for tool in tools or []})
            if len(self.calls) == 1:
                assert 'mcp_Github_large' not in self.calls[0]
                yield 'tool_calls', [{'id': 'call-1', 'function': {
                    'name': 'mcp_Github_large', 'arguments': '{}'}}]
                yield 'done', 'tool_calls'
            else:
                assert 'mcp_Github_large' in self.calls[1]
                yield 'content', 'finished'
                yield 'done', 'stop'

    cfg = _profile_config(tmp_path, 'compact')
    cfg.compaction.enabled = False
    cfg.shell.confirm = False
    store = ChatStore(cfg.chat_dir)
    model = Model()
    agent = Agent(cfg, store, model, mcp=MCP(), confirm_fn=lambda _: 'yes')
    agent.chat = store.draft('profile-model')

    class Renderer:
        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    agent.run('use the hidden tool', Renderer())
    assert len(model.calls) == 2
    assert agent.chat.messages[-1]['content'] == 'finished'



def test_compact_load_tool_browses_metadata_and_returns_compact_ack(tmp_path):
    cfg = _profile_config(tmp_path, 'compact')
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None)
    agent._renderer = type('Renderer', (), {'tool_start': lambda *args: None})()
    agent._loaded_tools = set()
    text, result, ok = agent._execute_tool('load_tool', '{}')
    assert ok
    payload = json.loads(text)
    assert any(item['id'] == 'create_ticket' for item in payload['results'])
    assert any(item['id'] == 'story_list' for item in payload['results'])
    assert 'load_tool' not in {item['id'] for item in payload['results']}
    assert all('parameters' not in item or isinstance(item['parameters'], list)
               for item in payload['results'])

    text, result, ok = agent._execute_tool('load_tool', '{"name":"create_ticket"}')
    assert ok
    payload = json.loads(text)
    assert payload['loaded'] == ['create_ticket']
    assert 'function' not in payload
    assert 'create_ticket' in {tool['function']['name'] for tool in agent.request_tools()}



def test_compact_profile_retries_uncompactable_short_chat_once(tmp_path):
    class MCP:
        openai_tools = [{'type': 'function', 'function': {
            'name': 'mcp_large', 'description': 'z' * 5000,
            'parameters': {'type': 'object', 'properties': {}}}}]
        tool_map = {'mcp_large': ('Github', 'large')}

    cfg = _profile_config(tmp_path, 'compact')
    cfg.compaction.context_tokens = 2000
    cfg.compaction.reserve_tokens = 100
    cfg.compaction.min_messages = 20
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None, mcp=MCP())
    agent.chat = store.draft('profile-model')
    agent.chat.messages = [{'role': 'user', 'content': 'hello'}]
    agent.activate_tool('mcp_large')
    renderer = Renderer()

    assert agent._compact_if_needed(agent.chat, renderer, system_prompt='x' * 5000)
    assert agent._compact_retry_prompt
    assert not any(tool['function']['name'].startswith('mcp_')
                   for tool in agent.request_tools())
    assert any('retrying once' in notice for notice in renderer.notices)
    assert not agent._compact_if_needed(agent.chat, renderer, system_prompt='x' * 5000)



def test_topic_catalog_is_loaded_only_on_demand(tmp_path):
    from axiomant.context_tools import (
        build_chat_context_tool_schemas, execute_chat_context_tool,
    )

    store = ChatStore(tmp_path)
    store.db.save_topic(Topic(name="development", description="Coding", instructions="Be concise"))
    store.db.save_topic(Topic(name="operations", description="Server work"))
    names = {tool["function"]["name"] for tool in build_chat_context_tool_schemas()}
    assert {"list_topics", "get_topic"} <= names

    text, ok = execute_chat_context_tool("list_topics", {}, store.db)
    assert ok and "development" in text and "operations" in text and "Be concise" in text
    text, ok = execute_chat_context_tool("get_topic", {"name": "development"}, store.db)
    assert ok and "Coding" in text and "Be concise" in text and "operations" not in text
    text, ok = execute_chat_context_tool("get_topic", {"name": "missing"}, store.db)
    assert not ok and "unknown topic" in text



def test_system_prompt_does_not_include_full_topic_catalog(tmp_path):
    cfg = cfg_for(tmp_path)
    store = ChatStore(cfg.chat_dir)
    store.db.save_topic(Topic(name="development", description="Current topic"))
    store.db.save_topic(Topic(name="operations", description="TOPIC CATALOG MUST NOT BE SENT"))
    chat = store.create(title="test")
    store.db.set_chat_topic(chat.id, "development", source="model")
    chat = store.get(chat.id)
    prompt = build_system_prompt(cfg, chat=chat, store=store)
    assert "Current chat topic:" in prompt and "development" in prompt
    assert "TOPIC CATALOG MUST NOT BE SENT" not in prompt
    assert "Use list_topics/get_topic" in prompt


def test_model_project_and_chat_write_tools(tmp_path):
    from axiomant.context_tools import (
        build_chat_context_tool_schemas, execute_chat_context_tool,
    )

    cfg = cfg_for(tmp_path)
    cfg.projects_dir = tmp_path / "projects"
    store = ChatStore(cfg.chat_dir)
    chat = store.create(title="Deployment notes")
    chat.messages = [{"role": "user", "content": "Keep this conversation"}]
    store.save(chat)

    names = {tool["function"]["name"] for tool in build_chat_context_tool_schemas()}
    assert {"create_project", "move_chat"} <= names

    text, ok = execute_chat_context_tool(
        "create_project", {"name": "Operations"}, store.db, projects_dir=cfg.projects_dir)
    assert ok and "operations" in text
    assert store.db.project_directory("operations") == str((cfg.projects_dir / "operations").resolve())
    assert store.get(chat.id).project == ""

    text, ok = execute_chat_context_tool(
        "move_chat", {"chat_id": chat.id, "project": "operations"}, store.db)
    assert ok and chat.id in text and "Messages were preserved" in text
    moved = store.get(chat.id)
    assert moved.project == "operations"
    assert moved.messages == chat.messages
    assert moved.revision == chat.revision + 1

    # Unknown projects, missing chats and ambiguous titles never change state.
    text, ok = execute_chat_context_tool(
        "move_chat", {"chat_id": chat.id, "project": "missing"}, store.db)
    assert not ok and "unknown project" in text
    assert store.get(chat.id).project == "operations"
    text, ok = execute_chat_context_tool(
        "move_chat", {"chat_id": "not-a-chat", "project": "operations"}, store.db)
    assert not ok and "expected one chat, found 0" in text

    other = store.create(title="Deployment notes")
    store.save(other)
    text, ok = execute_chat_context_tool(
        "move_chat", {"chat_id": "Deployment notes", "project": "operations"}, store.db)
    assert not ok and "expected one chat, found 2" in text
    assert store.get(other.id).project == ""

    text, ok = execute_chat_context_tool(
        "create_project", {"name": "../escape"}, store.db, projects_dir=cfg.projects_dir)
    assert not ok and not (tmp_path / "escape").exists()


def test_agent_project_writes_require_separate_approval_and_sync_current_chat(tmp_path):
    cfg = cfg_for(tmp_path)
    cfg.projects_dir = tmp_path / "projects"
    cfg.shell.confirm = True
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None, confirm_fn=lambda _: "no")
    agent.chat = store.create(title="current")
    agent._renderer = Renderer()

    text, _, ok = agent._execute_tool("create_project", '{"name":"operations"}')
    assert not ok and "declined" in text
    assert store.db.projects() == {}

    decisions = []
    agent.confirm_fn = lambda label: decisions.append(label) or "yes"
    text, _, ok = agent._execute_tool("create_project", '{"name":"Operations"}')
    assert ok and "operations" in text
    assert decisions[-1].startswith("create_project:")

    text, _, ok = agent._execute_tool(
        "move_chat", json.dumps({"chat_id": agent.chat.id, "project": "operations"}))
    assert ok and decisions[-1].startswith("move_chat:")
    assert store.get(agent.chat.id).project == "operations"
    assert agent.chat.project == "operations"
    assert agent.chat.revision == store.get(agent.chat.id).revision

    # Saving the active turn after the move preserves both the assignment and
    # the messages appended by the rest of that turn.
    agent.chat.messages.append({"role": "assistant", "content": "done"})
    store.save(agent.chat)
    saved = store.get(agent.chat.id)
    assert saved.project == "operations"
    assert saved.messages[-1]["content"] == "done"
