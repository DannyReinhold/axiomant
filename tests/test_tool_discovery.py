"""Tests for deferred tool discovery and optional small-model routing."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from axiomant.agent import Agent
from axiomant.catalog import ModelSpec
from axiomant.config import AppConfig
from axiomant.storage import ChatStore
from axiomant import shell_tool, tool_discovery


class Renderer:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class FakeMCP:
    def __init__(self):
        self.openai_tools = [{
            "type": "function",
            "function": {
                "name": "mcp_github_create_pull_request",
                "description": "Create a GitHub pull request from a branch",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string", "description": "Repository owner"},
                        "title": {"type": "string"},
                    },
                    "required": ["owner", "title"],
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            },
        }, {
            "type": "function",
            "function": {
                "name": "mcp_github_delete_repository",
                "description": "Delete a repository",
                "parameters": {"type": "object", "properties": {}},
            },
        }]
        self.tool_map = {
            "mcp_github_create_pull_request": ("github", "create_pull_request"),
            "mcp_github_delete_repository": ("github", "delete_repository"),
        }


def make_agent(tmp_path, profile="compact"):
    cfg = AppConfig(chat_dir=tmp_path / "chats", reminders_dir=tmp_path / "reminders")
    cfg.llm.model = "discovery-model"
    cfg.selected = ModelSpec(id="discovery-model", tool_profile=profile)
    cfg.catalog = [cfg.selected]
    cfg.compaction.enabled = False
    cfg.shell.confirm = False
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None, mcp=FakeMCP())
    agent._renderer = Renderer()
    return cfg, store, agent


def test_search_returns_compact_ranked_metadata_and_server_filter(tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    text, _, ok = agent._execute_tool(
        "search_tools", json.dumps({"query": "create pull request", "server": "github"})
    )
    assert ok
    payload = json.loads(text)
    assert payload["results"][0]["id"] == "mcp_github_create_pull_request"
    assert payload["results"][0]["server"] == "github"
    assert payload["results"][0]["parameters"][0]["name"] == "owner"
    assert "properties" not in payload["results"][0]
    assert all(key in payload["results"][0] for key in ("id", "description", "annotations"))


def test_browse_and_router_fallback_never_expose_internal_schema_fields(tmp_path, monkeypatch):
    cfg, store, agent = make_agent(tmp_path)
    text, _, ok = agent._execute_tool("search_tools", "{}")
    assert ok
    assert all(not any(key.startswith("_") for key in item)
               for item in json.loads(text)["results"])

    cfg.tool_discovery.router_enabled = True
    cfg.tool_discovery.router_model = "tiny-router"

    class BrokenClient:
        def __init__(self, cfg):
            pass

        def stream_chat(self, messages, tools=None):
            raise RuntimeError("router unavailable")

        def close(self):
            pass

    monkeypatch.setattr(tool_discovery, "LLMClient", BrokenClient)
    text, _, ok = agent._execute_tool("search_tools", '{"query":"create pull request"}')
    assert ok
    payload = json.loads(text)
    assert payload["warning"]
    assert all(not any(key.startswith("_") for key in item)
               for item in payload["results"])


def test_load_tools_ack_does_not_repeat_full_schema_and_unload_works(tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    text, _, ok = agent._execute_tool(
        "load_tools", '{"names":["mcp_github_create_pull_request"]}'
    )
    assert ok
    payload = json.loads(text)
    assert payload["loaded"] == ["mcp_github_create_pull_request"]
    assert "Create a GitHub pull request" not in text
    assert "function" not in payload
    assert "mcp_github_create_pull_request" in {
        item["function"]["name"] for item in agent.request_tools()
    }
    agent.chat = store.draft("discovery-model")
    agent.chat.messages.append({"role": "tool", "tool_call_id": "x", "content": text})
    assert "Create a GitHub pull request" not in json.dumps(agent.chat.messages)
    text, _, ok = agent._execute_tool(
        "unload_tools", '{"names":["mcp_github_create_pull_request"]}'
    )
    assert ok
    assert "mcp_github_create_pull_request" not in {
        item["function"]["name"] for item in agent.request_tools()
    }


def test_count_budget_evicts_oldest_optional_schema(tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    cfg.tool_discovery.max_loaded_tools = 1
    agent.activate_tool("create_ticket")
    agent.activate_tool("list_tickets")
    names = {item["function"]["name"] for item in agent.request_tools()}
    assert "list_tickets" in names
    assert "create_ticket" not in names
    assert "search_tools" in names
    assert shell_tool.tool_name(cfg.shell.shell) in names


def test_server_allowlist_rejects_hidden_mcp_tool(tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    cfg.tool_discovery.server_filter = "filesystem"
    assert agent.activate_tool("mcp_github_create_pull_request") is None
    text, _, ok = agent._execute_tool("search_tools", '{"query":"pull request"}')
    assert ok
    assert json.loads(text)["results"] == []
    text, _, ok = agent._execute_tool("search_tools", '{"query":"create ticket"}')
    assert ok
    assert any(item["server"] == "builtin" for item in json.loads(text)["results"])


def test_full_profile_keeps_legacy_behavior(tmp_path):
    cfg, store, agent = make_agent(tmp_path, profile="full")
    assert not agent.compact_tools
    assert len(agent.tools()) == len(agent.all_tools())


def test_router_reranks_only_valid_candidate_ids(monkeypatch, tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    cfg.tool_discovery.router_enabled = True
    cfg.tool_discovery.router_model = "tiny-router"
    candidates = tool_discovery.catalog_from_schemas(FakeMCP().openai_tools, server="github")

    class FakeClient:
        def __init__(self, router_cfg):
            self.cfg = router_cfg
            self.messages = None

        def stream_chat(self, messages, tools=None):
            self.messages = messages
            assert tools is None
            assert "properties" not in messages[-1]["content"]
            yield "content", '{"ids":["mcp_github_delete_repository","not-a-tool"]}'
            yield "done", "stop"

        def close(self):
            pass

    monkeypatch.setattr(tool_discovery, "LLMClient", FakeClient)
    ranked, warning = tool_discovery.rank_with_router(cfg, "delete repository", candidates)
    assert not warning
    assert ranked[0]["name"] == "mcp_github_delete_repository"
    assert len(ranked) == 2


def test_router_failure_falls_back_to_lexical_order(monkeypatch, tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    cfg.tool_discovery.router_enabled = True
    cfg.tool_discovery.router_model = "tiny-router"
    candidates = tool_discovery.catalog_from_schemas(FakeMCP().openai_tools, server="github")

    class BrokenClient:
        def __init__(self, cfg):
            pass

        def stream_chat(self, messages, tools=None):
            raise RuntimeError("endpoint unavailable")

        def close(self):
            pass

    monkeypatch.setattr(tool_discovery, "LLMClient", BrokenClient)
    ranked, warning = tool_discovery.rank_with_router(cfg, "pull request", candidates)
    assert [item["id"] for item in ranked] == [item["id"] for item in candidates]
    assert all(not any(key.startswith("_") for key in item) for item in ranked)
    assert "lexical ranking" in warning


def test_discovery_config_is_loaded_and_validated(tmp_path, monkeypatch):
    from axiomant.config import load_config

    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    path.write_text(
        "[tool_discovery]\n"
        "mode = 'compact'\n"
        "max_loaded_tools = 3\n"
        "max_schema_tokens = 2048\n"
        "search_limit = 4\n"
        "max_search_results = 20\n"
        "server_filter = 'github, filesystem'\n"
        "router_enabled = true\n"
        "router_model = 'tiny'\n"
        "router_base_url = 'http://localhost:9999/v1'\n"
        "router_api_key_env = 'TINY_KEY'\n",
        encoding="utf-8",
    )
    cfg = load_config(SimpleNamespace(config=str(path)))
    assert cfg.tool_discovery.mode == "compact"
    assert cfg.tool_discovery.max_loaded_tools == 3
    assert cfg.tool_discovery.server_filter == "github, filesystem"
    assert cfg.tool_discovery.router_enabled
    path.write_text("[tool_discovery]\nmode = 'invalid'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="tool_discovery.mode"):
        load_config(SimpleNamespace(config=str(path)))


def test_discovery_turn_searches_loads_and_calls_mcp_tool(tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    calls = []

    class Model:
        def stream_chat(self, messages, tools=None, **kwargs):
            names = {item["function"]["name"] for item in tools or []}
            calls.append(names)
            if len(calls) == 1:
                assert "search_tools" in names
                assert "mcp_github_create_pull_request" not in names
                yield "tool_calls", [{"id": "search-1", "function": {
                    "name": "search_tools",
                    "arguments": '{"query":"create pull request","server":"github"}',
                }}]
                yield "done", "tool_calls"
            elif len(calls) == 2:
                assert "load_tools" in names
                yield "tool_calls", [{"id": "load-1", "function": {
                    "name": "load_tools",
                    "arguments": '{"names":["mcp_github_create_pull_request"]}',
                }}]
                yield "done", "tool_calls"
            elif len(calls) == 3:
                assert "mcp_github_create_pull_request" in names
                yield "tool_calls", [{"id": "call-1", "function": {
                    "name": "mcp_github_create_pull_request",
                    "arguments": '{"owner":"DannyReinhold","title":"Discovery"}',
                }}]
                yield "done", "tool_calls"
            else:
                yield "content", "done"
                yield "done", "stop"

    agent.client = Model()
    agent.mcp.validate_arguments = lambda name, args: ""
    agent.mcp.call = lambda name, args: "created"
    agent.chat = store.draft("discovery-model")
    agent.run("create a pull request", Renderer())
    assert len(calls) == 4
    assert "mcp_github_create_pull_request" in calls[2]
    # The load acknowledgement is linked to the assistant call that requested
    # it; tool result messages themselves only contain call IDs and content.
    load_call = next(message for message in agent.chat.messages
                     if message.get("role") == "assistant"
                     and any(call.get("function", {}).get("name") == "load_tools"
                             for call in message.get("tool_calls") or []))
    load_id = load_call["tool_calls"][0]["id"]
    load_result = next(message for message in agent.chat.messages
                       if message.get("role") == "tool"
                       and message.get("tool_call_id") == load_id)
    assert "loaded" in load_result["content"]
    assert "parameters" not in load_result["content"]
    assert "function" not in load_result["content"]


def test_rich_mcp_metadata_is_used_for_discovery(tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    agent.mcp.tool_metadata = [{
        "name": "mcp_github_create_pull_request",
        "server": "github",
        "title": "Open a pull request",
        "description": "Create a GitHub pull request from a branch",
        "parameters": {"owner": {"type": "string"}},
        "required": ["owner"],
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    }]
    text, _, ok = agent._execute_tool("search_tools", '{"query":"open pull request"}')
    assert ok
    result = json.loads(text)["results"][0]
    assert result["title"] == "Open a pull request"
    assert result["annotations"]["readOnlyHint"] is False
    assert result["parameters"][0]["required"] is True


def test_project_and_chat_write_tools_are_core_in_compact_profile(tmp_path):
    cfg, store, agent = make_agent(tmp_path)
    names = {item["function"]["name"] for item in agent.request_tools()}
    assert {"create_project", "move_chat"} <= names

    # Loading another optional tool must not evict these write capabilities.
    cfg.tool_discovery.max_loaded_tools = 1
    agent.activate_tool("create_ticket")
    names = {item["function"]["name"] for item in agent.request_tools()}
    assert {"create_project", "move_chat"} <= names
