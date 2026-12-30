"""Regression tests for persistence, tools, reminders, shell and config."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from axiomant.agent import Agent
from axiomant.config import AppConfig, LLMConfig, load_config
from axiomant.llm import LLMError
from axiomant.mcp_manager import MCPManager
from axiomant.reminders import (
    STATUS_CLAIMED, STATUS_FIRED, STATUS_PENDING, STATUS_RUNNING,
    ReminderStore, reminder_trigger_message,
)
from axiomant.shell_tool import run_shell, tool_name
from axiomant.storage import ChatStore, messages_for_api


class Renderer:
    def __init__(self):
        self.stats = {}
        self.notices = []
    def __getattr__(self, name):
        if name == "notice":
            return self.notices.append
        if name == "set_stats":
            return lambda value: self.stats.update(value)
        return lambda *args, **kwargs: None


class TextClient:
    def __init__(self, finish="stop"):
        self.finish = finish
    def stream_chat(self, messages, tools=None, **kwargs):
        yield ("content", "saved answer")
        yield ("done", self.finish)


def config(tmp_path: Path) -> AppConfig:
    cfg = AppConfig()
    cfg.chat_dir = tmp_path / "chats"
    cfg.reminders_dir = tmp_path / "reminders"
    cfg.compaction.enabled = False
    cfg.shell.confirm = False
    cfg.reminders.enabled = False
    cfg.llm.model = "test"
    return cfg


def test_final_answer_is_reloaded_from_disk(tmp_path):
    cfg = config(tmp_path)
    store = ChatStore(cfg.chat_dir)
    chat = store.draft("test")
    agent = Agent(cfg, store, TextClient("length"))
    agent.chat = chat
    agent.run("question", Renderer())
    saved = store.get(chat.id)
    assert saved.messages[-1]["content"] == "saved answer"
    assert saved.messages[-1]["finish_reason"] == "length"


def test_partial_and_orphaned_tool_sequences_are_api_valid():
    call = lambda cid: {"id": cid, "function": {"name": "x", "arguments": "{}"}}
    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": None, "tool_calls": [call("a"), call("b")]},
        {"role": "tool", "tool_call_id": "a", "content": "done"},
        {"role": "user", "content": "next"},
        {"role": "tool", "tool_call_id": "orphan", "content": "drop"},
    ]
    api = messages_for_api(messages)
    assert [m["role"] for m in api] == ["user", "assistant", "tool", "tool", "user"]
    assert api[3]["tool_call_id"] == "b"
    assert "interrupted" in api[3]["content"]
    assert all(m.get("tool_call_id") != "orphan" for m in api)


def test_tool_exception_becomes_result_and_turn_continues(tmp_path):
    class ToolClient:
        def __init__(self): self.calls = 0
        def stream_chat(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield ("tool_calls", [{"id": "c", "function": {
                    "name": "powershell", "arguments": "{\"command\":\"x\"}"}}])
            else:
                yield ("content", "recovered")
    cfg = config(tmp_path)
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, ToolClient())
    agent.chat = store.draft("test")
    def boom(name, raw): raise RuntimeError("boom")
    agent._execute_tool = boom
    agent.run("go", Renderer())
    saved = store.get(agent.chat.id)
    assert saved.messages[-2]["role"] == "tool"
    assert "boom" in saved.messages[-2]["content"]
    assert saved.messages[-1]["content"] == "recovered"


def test_reminder_completion_recovery_and_recurrence_time(tmp_path):
    store = ReminderStore(tmp_path)
    store.lease_seconds = 30.0
    due = store.add("once", time.time() - 1)
    claimed = store.claim_due()[0]
    assert store.get(due.id).status == STATUS_CLAIMED
    assert store.claim_due() == []
    running = store.mark_running(claimed)
    assert running.status == STATUS_RUNNING
    assert store.renew(running)  # productive long turns renew before completion
    store.complete(running)
    assert store.get(due.id).status == STATUS_FIRED

    recurring = store.add("repeat", 1_000_000, recurrence="1d")
    store._clock = lambda: 1_000_000 + 3 * 86400
    occurrence = store.claim_due(now=1_000_000 + 3 * 86400)[0]
    assert occurrence.occurrence_epoch() == 1_000_000
    message = reminder_trigger_message(occurrence, now=1_000_000 + 3 * 86400)
    assert "Scheduled time:" in message and "3d late" in message
    assert str(occurrence.occurrence_epoch()) == "1000000.0"
    store.complete(occurrence)
    assert store.get(recurring.id).status == STATUS_PENDING

    # Isolate crash recovery from the already completed recurring occurrence.
    store = ReminderStore(tmp_path / "recovery")
    store.lease_seconds = 0.01
    interrupted = store.add("interrupted", time.time() - 1)
    claim = store.claim_due()[0]
    store.mark_running(claim)
    time.sleep(0.02)
    assert len(store.recover_interrupted()) == 1
    assert store.get(interrupted.id).status == STATUS_PENDING


def test_independent_stores_cannot_claim_same_reminder(tmp_path):
    first, second = ReminderStore(tmp_path), ReminderStore(tmp_path)
    first.add("once", time.time() - 1)
    assert len(first.claim_due()) == 1
    assert second.claim_due() == []


def test_posix_default_tool_name_and_exe_normalization(monkeypatch):
    import axiomant.shell_tool as shell
    monkeypatch.setattr(shell, "is_windows", lambda: False)
    assert tool_name("") == "bash"
    assert tool_name(r"C:\PowerShell\pwsh.exe") == "powershell"


@pytest.mark.skipif(not Path("powershell").exists() and __import__("os").name != "nt", reason="Windows only")
def test_stderr_warning_is_not_failure_and_output_is_bounded():
    result = run_shell("[Console]::Error.WriteLine('warning'); exit 0", shell="powershell")
    assert result["ok"] and result["returncode"] == 0
    result = run_shell("1..1000 | ForEach-Object { 'x' * 100 }", shell="powershell", max_output_chars=500)
    assert result["truncated"] and len(result["stdout"]) <= 500


def test_mcp_schema_validation():
    manager = MCPManager([])
    manager._schemas["tool"] = {
        "type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]
    }
    assert "required" in manager.validate_arguments("tool", {})
    assert manager.validate_arguments("tool", {"x": "wrong"})
    assert manager.validate_arguments("tool", {"x": 1}) == ""


def test_axiomant_config_env_and_cli_precedence(tmp_path, monkeypatch):
    env_file = tmp_path / "env.toml"
    cli_file = tmp_path / "cli.toml"
    env_file.write_text('[llm]\nmodel = "env"\n', encoding="utf-8")
    cli_file.write_text('[llm]\nmodel = "cli"\n', encoding="utf-8")
    monkeypatch.setenv("AXIOMANT_CONFIG", str(env_file))
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "home"))
    cfg = load_config(SimpleNamespace(config=None))
    assert cfg.llm.model == "env"
    cfg = load_config(SimpleNamespace(config=str(cli_file)))
    assert cfg.llm.model == "cli"


def test_model_switch_clears_optional_old_values():
    from axiomant.catalog import ModelSpec, apply_spec
    llm = LLMConfig(base_url="http://old", temperature=0.9, max_tokens=99,
                    extra_body={"old": True})
    apply_spec(llm, ModelSpec(id="new", base_url="http://new"))
    assert llm.base_url == "http://new"
    assert llm.temperature is None and llm.max_tokens is None and llm.extra_body == {}


def test_compaction_writes_archive(tmp_path):
    from axiomant.compaction import compact_history
    from axiomant.storage import Chat
    cfg = config(tmp_path)
    cfg.compaction.enabled = True
    cfg.compaction.keep_recent = 1
    cfg.compaction.min_messages = 2
    chat = Chat(id="c", title="c", created_at=0, updated_at=0)
    chat.messages = [{"role": "user", "content": "old"},
                     {"role": "assistant", "content": "answer"},
                     {"role": "user", "content": "new"}]
    class Summary:
        def stream_chat(self, *args, **kwargs):
            yield ("content", "summary")
    assert compact_history(cfg, chat, Summary())
    archives = list((tmp_path / "compaction-archive").glob("*.json"))
    assert len(archives) == 1
    assert json.loads(archives[0].read_text(encoding="utf-8"))["messages"][0]["content"] == "old"



def test_llm_usage_fallback_is_selective(monkeypatch):
    from axiomant.llm import LLMClient

    class Completions:
        def __init__(self, error): self.error, self.calls = error, []
        def create(self, **kwargs):
            self.calls.append(kwargs)
            if self.error is not None:
                error, self.error = self.error, None
                raise error
            return iter(())

    client = LLMClient.__new__(LLMClient)
    client.cfg = LLMConfig(model="m")
    client._openai = SimpleNamespace(
        APIConnectionError=type("APIConnectionError", (Exception,), {}),
        AuthenticationError=type("AuthenticationError", (Exception,), {}),
        NotFoundError=type("NotFoundError", (Exception,), {}),
        APIStatusError=type("APIStatusError", (Exception,), {}),
    )
    completions = Completions(RuntimeError("authentication failed"))
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    with pytest.raises(LLMError):
        list(client.stream_chat([{"role": "user", "content": "x"}]))
    assert len(completions.calls) == 1

    completions = Completions(RuntimeError("API error 400: unknown parameter stream_options"))
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    assert list(client.stream_chat([{"role": "user", "content": "x"}])) == [("done", None)]
    assert len(completions.calls) == 2
    assert "stream_options" not in completions.calls[1]


def test_mcp_timeout_cancels_future(monkeypatch):
    manager = MCPManager([], call_timeout=0.01)
    loop = asyncio.new_event_loop()
    thread = __import__("threading").Thread(target=loop.run_forever, daemon=True)
    thread.start()
    cancelled = []
    class Client:
        async def call_tool(self, name, arguments, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
    async def setup():
        manager._loop = loop
        manager._tool_map["tool"] = ("server", "tool")
        manager._states["server"] = SimpleNamespace(client=Client())
    asyncio.run_coroutine_threadsafe(setup(), loop).result()
    try:
        result = manager.call("tool", {})
        assert "cancelled" in result and "outcome is unknown" in result
        deadline = time.time() + 1
        while not cancelled and time.time() < deadline:
            time.sleep(0.01)
        assert cancelled
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def test_idle_prompt_wakes_for_reminder():
    from axiomant.ui import InteractiveApp, _ReminderWakeup

    app = InteractiveApp.__new__(InteractiveApp)
    app._input_loop = None
    app._reminder_wakeup = None
    app._reminder_queue = __import__("queue").Queue()
    class Session:
        async def prompt_async(self, message):
            await asyncio.sleep(10)
    app.session = Session()
    async def scenario():
        task = asyncio.create_task(app._read_line_async())
        await asyncio.sleep(0.02)
        app._on_reminder_fire(SimpleNamespace(id="r"))
        with pytest.raises(_ReminderWakeup):
            await asyncio.wait_for(task, timeout=1)
    asyncio.run(scenario())



def test_live_tool_round_has_no_synthetic_interrupt_result(tmp_path):
    class Client:
        def __init__(self): self.requests = []
        def stream_chat(self, messages, tools=None, **kwargs):
            self.requests.append(messages)
            if len(self.requests) == 1:
                yield ("tool_calls", [{"id": "c", "function": {
                    "name": "powershell", "arguments": "{\"command\":\"x\"}"}}])
            else:
                yield ("content", "done")
    cfg = config(tmp_path)
    store = ChatStore(cfg.chat_dir)
    client = Client()
    agent = Agent(cfg, store, client)
    agent.chat = store.draft("test")
    agent._execute_tool = lambda name, raw: ("result", None, True)
    agent.run("go", Renderer())
    second = client.requests[1]
    assert second[-2]["role"] == "assistant"
    assert second[-1] == {"role": "tool", "tool_call_id": "c", "content": "result"}
    assert all("interrupted" not in (m.get("content") or "") for m in second)


def test_transcript_long_thinking_uses_renderer_cap(tmp_path):
    import io
    from rich.console import Console
    from axiomant.ui import print_chat_transcript
    from axiomant.storage import Chat
    chat = Chat(id="c", title="c", created_at=0, updated_at=0)
    chat.messages = [{"role": "assistant", "content": "answer", "thinking": "x" * 9000}]
    output = io.StringIO()
    cfg = AppConfig()
    cfg.ui.fold_thinking = False
    print_chat_transcript(Console(file=output, width=100), chat, cfg)
    assert output.getvalue().count("x") == 8000
    assert "answer" in output.getvalue()



@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows job objects")
def test_windows_timeout_kills_child_process(tmp_path, monkeypatch):
    import ctypes
    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("AXIOMANT_TEST_CHILD_PID", str(pid_file))
    script = (
        "Start-Process -FilePath powershell -ArgumentList "
        "'-NoProfile','-Command','Start-Sleep -Seconds 60' -PassThru | "
        "ForEach-Object { $_.Id | Set-Content -Path $env:AXIOMANT_TEST_CHILD_PID }; "
        "Start-Sleep -Seconds 60"
    )
    result = run_shell(script, shell="powershell", timeout=1)
    assert result["timed_out"] and result["returncode"] == -1
    pid = int(pid_file.read_text().strip())
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel.GetExitCodeProcess.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x1000, False, pid)
    alive = False
    if handle:
        code = ctypes.c_ulong()
        alive = bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
        kernel.CloseHandle(handle)
    if alive:
        __import__("subprocess").run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    assert not alive


def test_expired_recurrence_retries_without_losing_next_occurrence(tmp_path):
    store = ReminderStore(tmp_path)
    store.lease_seconds = 30.0
    base = time.time() - 10
    store.add("daily", base - 1, recurrence="1d")
    claim = store.claim_due(now=base)[0]
    store.mark_running(claim)
    following = store.get(claim.id).trigger_epoch()
    store._clock = lambda: time.time() + 3600
    recovered = store.recover_interrupted()
    assert len(recovered) == 1
    retry = store.get(claim.id)
    assert retry.status == STATUS_PENDING
    assert retry.occurrence_epoch() == claim.occurrence_epoch()
    assert retry.next_trigger_at
    store._clock = time.time
    reclaimed = store.claim_due(now=base + 1)[0]
    assert store.get(claim.id).trigger_epoch() == following
    assert store.get(claim.id).next_trigger_at
    store.complete(reclaimed)
    completed = store.get(claim.id)
    assert completed.status == STATUS_PENDING
    assert completed.trigger_epoch() == following
    assert not completed.next_trigger_at


def test_stale_chat_and_corrupt_json_are_not_overwritten(tmp_path):
    store = ChatStore(tmp_path)
    chat = store.create(title="original")
    stale = store.get(chat.id)
    fresh = store.get(chat.id)
    fresh.title = "newer"
    store.save(fresh)
    stale.title = "stale"
    with pytest.raises(RuntimeError, match="changed on disk"):
        store.save(stale)
    assert store.get(chat.id).title == "newer"
    path = store._path(chat.id)
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable"):
        store.save(fresh)
    assert path.read_text(encoding="utf-8") == "not json"


def test_expired_claim_cannot_complete_or_cancel(tmp_path):
    store = ReminderStore(tmp_path)
    store.lease_seconds = 30.0
    now = time.time()
    store._clock = lambda: now
    store.add("once", now - 1)
    claim = store.claim_due(now=now)[0]
    running = store.mark_running(claim)
    assert running is not None
    store._clock = lambda: now + 3600
    assert store.complete(running) is None
    assert store.get(claim.id).status == STATUS_RUNNING
    assert store.cancel(claim.id).status == STATUS_RUNNING
    assert store.mark_running(claim) is None


def test_terminal_llm_error_preserves_partial_answer(tmp_path):
    from axiomant.llm import LLMError
    class Failing:
        def stream_chat(self, messages, tools=None, **kwargs):
            yield ("content", "partial")
            raise LLMError("terminal failure")
    cfg = config(tmp_path)
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, Failing())
    agent.chat = store.draft("test")
    with pytest.raises(LLMError):
        agent.run("question", Renderer())
    saved = store.get(agent.chat.id)
    assert saved.messages[-1]["content"] == "partial"
    assert saved.messages[-1]["interrupted"] is True


def test_empty_catalog_url_uses_builtin_default():
    from axiomant.catalog import ModelSpec, apply_spec
    llm = LLMConfig(base_url="http://old")
    apply_spec(llm, ModelSpec(id="new", base_url=""))
    assert llm.base_url == LLMConfig.base_url


def test_client_reload_failure_keeps_existing_client(monkeypatch):
    from axiomant.config_ui import ConfigUI
    from rich.console import Console
    import io
    app = ConfigUI()
    app.cfg = AppConfig()
    app.console = Console(file=io.StringIO())
    old = SimpleNamespace(closed=False, close=lambda: setattr(old, "closed", True))
    app.client = old
    app.agent = None
    monkeypatch.setattr("axiomant.config_ui.LLMClient", lambda cfg: (_ for _ in ()).throw(RuntimeError("no client")))
    app._reload_llm_client()
    assert app.client is old and not old.closed


def test_mcp_stop_cleans_up_client_once(monkeypatch):
    from axiomant.config import MCPServerConfig
    from axiomant.mcp_manager import MCPManager

    manager = MCPManager([MCPServerConfig(name="s", url="http://example/mcp")])
    exits = []
    entered = threading.Event()

    class Client:
        async def __aenter__(self):
            entered.set()
            return self
        async def __aexit__(self, *args):
            exits.append(args)
        async def list_tools(self):
            return SimpleNamespace(tools=[])
        @property
        def session(self):
            return SimpleNamespace(send_ping=self._ping)
        async def _ping(self):
            await asyncio.sleep(60)

    monkeypatch.setattr(manager, "_make_client", lambda cfg: Client())
    manager.start(connect_timeout=0.2)
    assert entered.wait(1)
    manager.stop()
    assert len(exits) == 1
    assert manager._supervisor_tasks == set()


def test_truncation_is_explicit_for_model():
    from axiomant.shell_tool import format_for_model
    result = {"command": "x", "returncode": 0, "duration": 0.1,
              "stdout": "tail", "stderr": "", "truncated": True}
    assert "truncated" in format_for_model(result)


def test_mcp_restart_clears_stale_ready_state(monkeypatch):
    manager = MCPManager([])
    state = SimpleNamespace(ready=True, ready_event=__import__("threading").Event(),
                            error="old", tools=[1], client=None)
    state.ready_event.set()
    manager._states["s"] = state
    manager._servers = [SimpleNamespace(name="s", enabled=True)]
    manager._loop = asyncio.new_event_loop()
    loop = manager._loop
    thread = __import__("threading").Thread(target=loop.run_forever, daemon=True)
    thread.start()
    async def fake_connect(state):
        state.ready = True
        state.ready_event.set()
    monkeypatch.setattr(manager, "_connect", fake_connect)
    try:
        manager.start(connect_timeout=0.1)
        assert state.ready and state.error is None and state.tools == []
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def test_direct_openai_uses_max_completion_tokens():
    from axiomant.llm import LLMClient

    class Completions:
        def __init__(self):
            self.calls = []
        def create(self, **kwargs):
            self.calls.append(kwargs)
            return iter(())

    client = LLMClient.__new__(LLMClient)
    client.cfg = LLMConfig(
        base_url="https://api.openai.com/v1", model="gpt-5.5", max_tokens=123
    )
    client._openai = SimpleNamespace(
        APIConnectionError=type("APIConnectionError", (Exception,), {}),
        AuthenticationError=type("AuthenticationError", (Exception,), {}),
        NotFoundError=type("NotFoundError", (Exception,), {}),
        APIStatusError=type("APIStatusError", (Exception,), {}),
    )
    completions = Completions()
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    assert list(client.stream_chat([{"role": "user", "content": "x"}])) == [("done", None)]
    assert completions.calls[0]["max_completion_tokens"] == 123
    assert "max_tokens" not in completions.calls[0]

    client.cfg.base_url = "https://openrouter.ai/api/v1"
    assert list(client.stream_chat([{"role": "user", "content": "x"}])) == [("done", None)]
    assert completions.calls[1]["max_tokens"] == 123
    assert "max_completion_tokens" not in completions.calls[1]


# ------------------------------------------------- request compatibility retries


REASONING_TEMPERATURE_ERROR = (
    "API error 400: This reasoning model conflicts with temperature when "
    "function tools are present. To use its sampling defaults, omit "
    "'temperature'."
)

RESPONSES_API_CONFLICT_ERROR = (
    "API error 400: On this model, function tools conflict with the default "
    "'reasoning_effort' in Chat Completions. For reasoning across tool turns, "
    "check whether /v1/responses supports your model and settings. To use its "
    "sampling defaults, omit 'temperature'."
)


def _llm_client_with_completions(completions):
    from axiomant.llm import LLMClient

    client = LLMClient.__new__(LLMClient)
    client.cfg = LLMConfig(
        model="reasoning-model", temperature=0.7,
        extra_body={"reasoning_effort": "high"},
    )
    client._omit_temperature = False
    client._compatibility_key = None
    client._use_responses_api = False
    client._openai = SimpleNamespace(
        APIConnectionError=type("APIConnectionError", (Exception,), {}),
        AuthenticationError=type("AuthenticationError", (Exception,), {}),
        NotFoundError=type("NotFoundError", (Exception,), {}),
        APIStatusError=type("APIStatusError", (Exception,), {}),
    )
    client._client = SimpleNamespace(
        chat=SimpleNamespace(completions=completions)
    )
    return client


def test_structured_content_blocks_keep_answer_and_reasoning_separate():
    from axiomant.llm import _content_parts

    reasoning, answer = _content_parts([
        {"type": "thinking", "thinking": [{"type": "text", "text": "first thought"}]},
        {"type": "text", "text": "Hello "},
        {"type": "thinking", "thinking": [{"type": "text", "text": "second thought"}]},
        {"type": "text", "text": "world"},
    ])
    assert reasoning == "first thought\nsecond thought"
    assert answer == "Hello world"
    assert _content_parts("plain text") == ("", "plain text")
    assert _content_parts(None) == ("", "")


def test_streaming_structured_content_is_not_dropped_by_openai_model():
    class Delta:
        def __init__(self, content):
            self.content = content
        def model_dump(self, exclude_none=True):
            # The OpenAI model declares string content, but Mistral's typed
            # blocks can survive deserialization as a list.
            return {"content": self.content}

    class Chunk:
        usage = None
        timings = None
        model_extra = None
        def __init__(self, content, finish_reason=None):
            self.choices = [SimpleNamespace(
                finish_reason=finish_reason, delta=Delta(content),
            )]

    class Completions:
        def create(self, **kwargs):
            return iter([
                Chunk([{"type": "thinking", "thinking": [
                    {"type": "text", "text": "private thought"},
                ]}]),
                Chunk([
                    {"type": "thinking", "thinking": [{"type": "text", "text": "more"}]},
                    {"type": "text", "text": "Hello "},
                ]),
                Chunk("world", "stop"),
            ])

    client = _llm_client_with_completions(Completions())
    events = list(client._stream_chat_once([{"role": "user", "content": "x"}]))
    assert [event for event in events if event[0] == "thinking"] == [
        ("thinking", "private thought"), ("thinking", "more"),
    ]
    assert [event for event in events if event[0] == "content"] == [
        ("content", "Hello "), ("content", "world"),
    ]
    assert events[-1] == ("done", "stop")


def test_reasoning_temperature_conflict_retries_without_temperature_but_with_tools():
    class Completions:
        def __init__(self):
            self.calls = []
            self.fail = True

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if self.fail:
                self.fail = False
                raise RuntimeError(REASONING_TEMPERATURE_ERROR)
            return iter(())

    completions = Completions()
    client = _llm_client_with_completions(completions)
    tools = [{"type": "function", "function": {"name": "shell"}}]
    events = list(client.stream_chat(
        [{"role": "user", "content": "x"}], tools=tools,
    ))

    assert len(completions.calls) == 2
    first, second = completions.calls
    assert first["temperature"] == 0.7
    assert "temperature" not in second
    for request in (first, second):
        assert request["tools"] == tools
        assert request["extra_body"] == {"reasoning_effort": "high"}
    assert events[0][0] == "notice"
    assert "tools kept" in events[0][1]
    assert events[-1] == ("done", None)

    # The compatible shape is reused, avoiding the same failure next turn.
    completions.calls.clear()
    assert list(client.stream_chat([{"role": "user", "content": "next"}], tools)) == [
        ("done", None)
    ]
    assert len(completions.calls) == 1
    assert "temperature" not in completions.calls[0]
    assert completions.calls[0]["tools"] == tools


def test_reasoning_conflict_after_output_is_not_retried():
    class Stream:
        def __iter__(self):
            yield ("content", "partial")
            raise LLMError(REASONING_TEMPERATURE_ERROR)

    client = _llm_client_with_completions(SimpleNamespace(create=lambda **kw: None))
    attempts = []

    def once(*args, **kwargs):
        attempts.append(kwargs)
        yield from Stream()

    client._stream_chat_once = once
    with pytest.raises(LLMError):
        list(client.stream_chat([{"role": "user", "content": "x"}]))
    assert len(attempts) == 1


def test_tool_rejection_classifier_does_not_treat_every_400_as_tools():
    from axiomant.llm import is_tool_calling_rejection

    assert is_tool_calling_rejection(
        "API error 400: tools are not supported by this endpoint"
    )
    assert is_tool_calling_rejection(
        "API error 400: unknown parameter 'tools'"
    )
    assert not is_tool_calling_rejection(REASONING_TEMPERATURE_ERROR)
    assert not is_tool_calling_rejection(RESPONSES_API_CONFLICT_ERROR)
    assert not is_tool_calling_rejection("API error 400: invalid api key")
    assert not is_tool_calling_rejection("API error 400: bad request")



def test_api_error_preserves_provider_message_and_param():
    class APIStatusError(Exception):
        def __init__(self):
            self.status_code = 400
            self.body = {
                "message": REASONING_TEMPERATURE_ERROR.removeprefix("API error 400: "),
                "type": "invalid_request_error",
                "param": "temperature",
            }

    client = _llm_client_with_completions(SimpleNamespace())
    client._openai.APIStatusError = APIStatusError
    message = str(client._wrap(APIStatusError()))
    assert "sampling defaults, omit 'temperature'" in message
    assert "(param: temperature)" in message
    assert "invalid_request_error" not in message  # concise, but not truncated


def test_incomplete_tool_call_is_not_executed_and_correction_is_sent(tmp_path):
    class Client:
        def __init__(self):
            self.requests = []
            self.executed = []

        def stream_chat(self, messages, tools=None, **kwargs):
            self.requests.append(messages)
            if len(self.requests) == 1:
                yield ("tool_calls", [{"id": "cut", "function": {
                    "name": "powershell", "arguments": '{"command":"echo '}}])
                yield ("done", "length")
            else:
                yield ("content", "recovered")
                yield ("done", "stop")

    cfg = config(tmp_path)
    store = ChatStore(cfg.chat_dir)
    client = Client()
    agent = Agent(cfg, store, client)
    agent.chat = store.draft("test")
    agent._execute_tool = lambda name, raw: client.executed.append((name, raw)) or ("bad", None, True)
    agent.run("go", Renderer())

    assert client.executed == []
    assert len(client.requests) == 2
    correction = next(message for message in reversed(client.requests[1])
                      if message["role"] == "system" and "NOT executed" in message["content"])
    assert "complete, valid JSON" in correction["content"]
    assert all("tool_calls" not in message for message in client.requests[1][-3:])
    saved = store.get(agent.chat.id)
    incomplete = next(message for message in saved.messages if message.get("incomplete_tool_call"))
    assert incomplete["finish_reason"] == "length"
    assert saved.messages[-1]["content"] == "recovered"


def test_incomplete_finish_reason_is_not_hidden_by_normal_tool_call(tmp_path):
    class Client:
        def stream_chat(self, messages, tools=None, **kwargs):
            yield ("tool_calls", [{"id": "cut", "function": {
                "name": "powershell", "arguments": '{"command":"x"}'}}])
            yield ("done", "incomplete")

    cfg = config(tmp_path)
    store = ChatStore(cfg.chat_dir)
    agent = Agent(cfg, store, Client())
    agent.chat = store.draft("test")
    agent._execute_tool = lambda name, raw: pytest.fail("incomplete call must not execute")
    cfg.llm.max_tool_rounds = 1
    agent.run("go", Renderer())
    messages = store.get(agent.chat.id).messages
    assert any(message.get("incomplete_tool_call") for message in messages)
    assert not any(message.get("role") == "tool" for message in messages)
