"""Tests for local screenshot input and multimodal history."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from axiomant.agent import Agent
from axiomant.compaction import estimate_tokens, render_messages_for_summary
from axiomant.config import AppConfig
from axiomant.screenshot_tool import ScreenshotError, content_to_text, load_screenshot
from axiomant.storage import ChatStore, messages_for_api

PNG = bytes([137, 80, 78, 71, 13, 10, 26, 10]) + b"test-image-data"


class Renderer:
    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


class ScreenshotClient:
    def __init__(self):
        self.requests = []

    def stream_chat(self, messages, tools=None, **kwargs):
        self.requests.append(messages)
        if len(self.requests) == 1:
            yield ("tool_calls", [{"id": "image-1", "function": {
                "name": "read_screenshot", "arguments": json.dumps({"path": self.path})}}])
        else:
            yield ("content", "done")


def config(tmp_path):
    cfg = AppConfig()
    cfg.chat_dir = tmp_path / "chats"
    cfg.reminders_dir = tmp_path / "reminders"
    cfg.shell.enabled = False
    cfg.reminders.enabled = False
    cfg.memory_enabled = False
    cfg.topics_enabled = False
    cfg.compaction.enabled = False
    cfg.llm.supports_vision = True
    return cfg


def test_load_png_from_path(tmp_path):
    path = tmp_path / "bolt.png"
    path.write_bytes(PNG)
    message = load_screenshot(str(path))
    assert message["image_media_type"] == "image/png"
    url = message["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    with path.open("rb") as handle:
        assert base64.b64decode(url.split(",", 1)[1]) == handle.read()


def test_load_screenshot_validates_path_and_format(tmp_path):
    with pytest.raises(ScreenshotError):
        load_screenshot(str(tmp_path / "missing.png"))
    invalid = tmp_path / "invalid.png"
    invalid.write_bytes(b"not an image")
    with pytest.raises(ScreenshotError):
        load_screenshot(str(invalid))


def test_agent_attaches_image_after_tool_result(tmp_path):
    image = tmp_path / "screen.png"
    image.write_bytes(PNG)
    cfg = config(tmp_path)
    store = ChatStore(cfg.chat_dir)
    client = ScreenshotClient()
    client.path = str(image)
    agent = Agent(cfg, store, client)
    agent.chat = store.draft("test")
    agent.run("What is in this screenshot?", Renderer())

    request = client.requests[1]
    assert [m["role"] for m in request[-3:]] == ["assistant", "tool", "user"]
    tool_index = next(i for i, m in enumerate(request) if m["role"] == "tool")
    assert request[tool_index + 1]["role"] == "user"
    assert request[tool_index + 1]["content"][1]["type"] == "image_url"
    assert request[tool_index + 1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    saved = store.get(agent.chat.id)
    assert any(m.get("image_path") == str(image) for m in saved.messages)
    projected = messages_for_api(saved.messages)
    assert any(isinstance(m.get("content"), list) for m in projected)


def test_non_vision_model_gets_clear_error(tmp_path):
    cfg = config(tmp_path)
    cfg.llm.supports_vision = False
    agent = Agent(cfg, None, None)
    agent._renderer = Renderer()
    text, _, ok = agent._execute_tool("read_screenshot", '{"path":"x.png"}')
    assert not ok
    assert "does not support images" in text


def test_image_history_is_not_flattened_for_api_but_is_for_summary(tmp_path):
    image_path = _write_png(tmp_path / "screen.png")
    message = load_screenshot(str(image_path))
    projected = messages_for_api([message])
    assert projected[0]["content"] == message["content"]
    assert "base64" not in render_messages_for_summary([message])
    assert "[image]" in content_to_text(message["content"])
    assert estimate_tokens([message]) > estimate_tokens([{"role": "user", "content": "hello"}])

class MultiToolClient:
    def __init__(self, image_path):
        self.image_path = image_path
        self.requests = []

    def stream_chat(self, messages, tools=None, **kwargs):
        self.requests.append(messages)
        if len(self.requests) == 1:
            yield ("tool_calls", [
                {"id": "other-1", "function": {"name": "other_tool", "arguments": "{}"}},
                {"id": "image-1", "function": {"name": "read_screenshot", "arguments": json.dumps({"path": self.image_path})}},
            ])
        else:
            yield ("content", "done")


def test_image_waits_for_all_tool_results(tmp_path, monkeypatch):
    image = tmp_path / "screen.png"
    image.write_bytes(PNG)
    cfg = config(tmp_path)
    cfg.shell.enabled = True
    store = ChatStore(cfg.chat_dir)
    client = MultiToolClient(str(image))
    agent = Agent(cfg, store, client)
    agent.chat = store.draft("test")
    original_execute = agent._execute_tool
    def execute(name, raw):
        if name == "other_tool":
            return "other result", None, True
        return original_execute(name, raw)
    monkeypatch.setattr(agent, "_execute_tool", execute)
    agent.run("inspect", Renderer())
    request = client.requests[1]
    roles = [m["role"] for m in request[-4:]]
    assert roles == ["assistant", "tool", "tool", "user"], roles
    assert request[-2]["tool_call_id"] == "image-1"
    assert request[-1]["content"][1]["type"] == "image_url"


def test_catalog_vision_tag_enables_capability():
    from axiomant.catalog import ModelSpec, apply_spec
    from axiomant.config import LLMConfig
    llm = LLMConfig()
    apply_spec(llm, ModelSpec(id="vision-test", tags=["vision"]))
    assert llm.supports_vision is True
    apply_spec(llm, ModelSpec(id="text-test"))
    assert llm.supports_vision is False


def test_explicit_vision_setting_beats_catalog_default(tmp_path, monkeypatch):
    from axiomant.config import load_config
    home = tmp_path / "home"
    home.mkdir()
    (home / "state.toml").write_text('[selected]\nmodel = "vision-test"\n', encoding="utf-8")
    (home / "models.toml").write_text('[[models]]\nid = "vision-test"\ntags = ["vision"]\n', encoding="utf-8")
    config_file = tmp_path / "config.toml"
    config_file.write_text('[llm]\nsupports_vision = false\n', encoding="utf-8")
    monkeypatch.setenv("AXIOMANT_HOME", str(home))
    monkeypatch.delenv("AXIOMANT_MODEL", raising=False)
    monkeypatch.delenv("AXIOMANT_BASE_URL", raising=False)
    cfg = load_config(type("Args", (), {"config": str(config_file)})())
    assert cfg.selected is not None
    assert cfg.llm.supports_vision is False


def _write_png(path):
    path.write_bytes(PNG)
    return path


def test_compaction_preserves_retained_image(tmp_path):
    from axiomant.compaction import compact_history
    from axiomant.database import Chat
    image = load_screenshot(str(_write_png(tmp_path / "screen.png")))
    chat = Chat(id="c", title="c", created_at=0, updated_at=0)
    chat.messages = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer"},
        image,
    ]
    cfg = config(tmp_path)
    cfg.compaction.keep_recent = 1
    cfg.compaction.min_messages = 2
    class NoSummaryClient:
        def stream_chat(self, *args, **kwargs):
            return iter(())
    assert compact_history(cfg, chat, NoSummaryClient())
    assert chat.messages[-1]["image_path"] == image["image_path"]
    assert "base64" not in str(chat.messages[0]["content"])


def test_structured_assistant_content_is_valid_for_api_and_markdown(tmp_path):
    from axiomant.storage import chat_to_markdown
    content = [{"type": "text", "text": "answer"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]
    projected = messages_for_api([{"role": "assistant", "content": content}])
    assert projected[0]["content"] == content
    chat = ChatStore(tmp_path).create(title="test")
    chat.messages = [{"role": "assistant", "content": content}]
    markdown = chat_to_markdown(chat)
    assert "answer" in markdown
    assert "base64" not in markdown


def test_tool_is_listed_by_agent_and_status_summary(tmp_path):
    cfg = config(tmp_path)
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, None)
    assert "read_screenshot" in [tool["function"]["name"] for tool in agent.tools()]
    from axiomant.ui import InteractiveApp
    app = InteractiveApp(cfg, None)
    assert "read_screenshot" in app._tools_summary()


def test_print_tools_includes_screenshot(tmp_path):
    import io
    from rich.console import Console
    from axiomant.ui import InteractiveApp
    cfg = config(tmp_path)
    app = InteractiveApp(cfg, None)
    output = io.StringIO()
    app.console = Console(file=output, width=160)
    app._print_tools()
    assert "read_screenshot" in output.getvalue()
