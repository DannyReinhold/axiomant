"""Offline end-to-end coverage through the real web and agent boundaries.

These tests use canned model clients, never a provider. They complement the
unit tests by exercising HTTP routes, persistence, background workers and tool
calls together.
"""

from __future__ import annotations

import time

from starlette.testclient import TestClient

from axiomant.config import AppConfig
from axiomant.web import Workspace, create_app
from axiomant import shell_tool

TOKEN = "t" * 48
AUTH = {"Authorization": "Bearer " + TOKEN}


class CannedModel:
    """Deterministic model used at the same boundary as a real LLM client."""

    def __init__(self):
        self.requests = []

    def stream_chat(self, messages, tools=None, **kwargs):
        self.requests.append(messages)
        if messages[-1]["role"] == "user":
            yield "content", "offline answer"
        else:
            yield "content", "offline follow-up"
        yield "done", "stop"

    def close(self):
        pass


def make_workspace(tmp_path):
    cfg = AppConfig(
        chat_dir=tmp_path / "chats",
        reminders_dir=tmp_path / "reminders",
        config_path=tmp_path / "config.toml",
        projects_dir=tmp_path / "projects",
    )
    cfg.reminders.enabled = False
    cfg.project_auto.enabled = False
    cfg.llm.model = "offline-test"
    cfg.shell.confirm = False
    cfg.compaction.enabled = False
    return Workspace(cfg, CannedModel())


def wait_until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met")


def test_web_chat_turn_persists_answer_and_reload(tmp_path):
    ws = make_workspace(tmp_path)
    try:
        with TestClient(create_app(ws, TOKEN), headers=AUTH) as browser:
            created = browser.post("/api", json={"prompt": "hello offline"})
            assert created.status_code == 200
            chat_id = created.json()["id"]
            ws.wait(chat_id, 3)

            state = browser.get("/api?id=" + chat_id).json()
            answers = [item["text"] for item in state["items"] if item["role"] == "assistant"]
            assert "offline answer" in answers
            saved = ws.store.get(chat_id)
            assert saved.messages[-1]["content"] == "offline answer"

            # A new workspace over the same SQLite file sees the persisted chat.
            restarted = Workspace(ws.cfg, CannedModel())
            try:
                with TestClient(create_app(restarted, TOKEN), headers=AUTH) as other:
                    reloaded = other.get("/api?id=" + chat_id).json()
                    assert any(item["role"] == "user" and item["text"] == "hello offline"
                               for item in reloaded["items"])
            finally:
                restarted.close()
    finally:
        ws.close()


def test_agent_tool_round_trip_uses_canned_client(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore

    class ToolModel:
        def __init__(self):
            self.calls = 0

        def stream_chat(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield "tool_calls", [{"id": "offline-tool", "function": {
                    "name": shell_tool.tool_name(""), "arguments": "{\"command\":\"pwd\"}"}}]
            else:
                yield "content", "tool finished offline"
            yield "done", "stop"

    class Renderer:
        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    cfg = AppConfig(chat_dir=tmp_path / "chats", reminders_dir=tmp_path / "reminders")
    cfg.reminders.enabled = False
    cfg.project_auto.enabled = False
    cfg.llm.model = "offline-test"
    cfg.shell.confirm = False
    cfg.compaction.enabled = False
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, ToolModel())
    agent.chat = store.draft("offline-test")
    agent.run("inspect other chats", Renderer())

    saved = store.get(agent.chat.id)
    assert saved.messages[-1]["content"] == "tool finished offline"
    tool_results = [m for m in saved.messages if m.get("role") == "tool"]
    assert tool_results and tool_results[-1]["tool_ok"] is True
    assert "pwd" in tool_results[-1]["content"] or "command" in tool_results[-1]["content"]


def test_background_title_and_project_helpers_stay_offline(tmp_path, monkeypatch):
    ws = make_workspace(tmp_path)
    try:
        # The real background paths run, but their provider boundary is canned.
        import axiomant.llm as llm_module
        monkeypatch.setattr(llm_module, "LLMClient", lambda cfg: CannedModel())
        ws.cfg.project_auto.enabled = True
        ws.cfg.titles.mode = "first"
        with TestClient(create_app(ws, TOKEN), headers=AUTH) as browser:
            created = browser.post("/api", json={"prompt": "title me offline"})
            chat_id = created.json()["id"]
            ws.wait(chat_id, 3)
            wait_until(lambda: not ws.title_workers)
            wait_until(lambda: not ws._suggest_pending)
            saved = ws.store.get(chat_id)
            assert saved.messages[-1]["content"] == "offline answer"
            assert ws.errors.get(chat_id) is None
    finally:
        ws.close()
