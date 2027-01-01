"""Tests for automatic context compaction. No LLM or network required."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from axiomant import compaction
from axiomant.config import AppConfig, load_config
from axiomant.llm import LLMError
from axiomant.storage import Chat, ChatStore, messages_for_api


class FakeClient:
    """Minimal stand-in for LLMClient: returns a canned summary."""

    def __init__(self, summary: str = "SUMMARY", fail: bool = False):
        self.summary = summary
        self.fail = fail
        self.calls: list[list[dict]] = []

    def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
        self.calls.append(messages)
        if self.fail:
            raise LLMError("endpoint exploded")
        yield ("content", self.summary)


class StubRenderer:
    def __init__(self):
        self.notices: list[str] = []

    def notice(self, text):
        self.notices.append(text)

    def set_stats(self, stats):
        pass

    def content(self, chunk):
        pass

    def thinking(self, full_text):
        pass

    def tool_start(self, label):
        pass

    def tool_done(self, panel, ok=True):
        pass

    def checkpoint(self, restart=True):
        pass

    def commit(self):
        pass


def make_chat(n_turns: int = 6, pad: int = 200) -> Chat:
    """n user/assistant pairs, each with a tool round for realism."""
    chat = Chat(id="t", title="t", created_at=0.0, updated_at=0.0)
    for i in range(n_turns):
        chat.messages.append({"role": "user", "content": f"question {i} " + "x" * pad})
        chat.messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": f"c{i}", "type": "function",
                "function": {"name": "powershell", "arguments": '{"command": "echo hi"}'},
            }],
        })
        chat.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": "hi"})
        chat.messages.append({"role": "assistant", "content": f"answer {i}"})
    return chat


def cfg_with(**kw) -> AppConfig:
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    for k, v in kw.items():
        setattr(cfg.compaction, k, v)
    return cfg


# ---------------------------------------------------------------- estimation


def test_estimate_tokens():
    msgs = [{"role": "user", "content": "a" * 400}]
    assert compaction.estimate_tokens(msgs, 4.0) == 100 + 4


def test_estimate_tool_tokens_counts_serialized_schemas():
    tools = [{"type": "function", "function": {"name": "x", "description": "y" * 400,
                                               "parameters": {"type": "object"}}}]
    assert compaction.estimate_tool_tokens(tools) > 100
    assert compaction.estimate_tool_tokens([]) == 0
    assert compaction.estimate_tool_tokens(None) == 0


def test_should_compact_threshold_includes_tool_schemas():
    msgs = make_chat(4).messages
    base = compaction.estimate_tokens(msgs)
    tools = [{"type": "function", "function": {"name": "x", "description": "z" * 4000,
                                               "parameters": {"type": "object"}}}]
    cfg = cfg_with(context_tokens=base * 2 + 1000, reserve_tokens=1000, threshold=0.75)
    assert not compaction.should_compact(cfg, msgs)
    assert compaction.should_compact(cfg, msgs, tools=tools)
    assert compaction.should_compact(cfg, msgs, last_prompt_tokens=base * 2)


def test_is_context_overflow():
    assert compaction.is_context_overflow("400: context length exceeded")
    assert compaction.is_context_overflow("prompt is too long: 12000 tokens")
    assert not compaction.is_context_overflow("invalid tool call")


def test_is_context_overflow_llama_cpp_wording():
    # llama-server rejects oversized prompts with this exact wording; without
    # a match the agent surfaces the error instead of compacting and retrying.
    msg = ("request (32935 tokens) exceeds the available context size "
           "(32768 tokens), try increasing it")
    assert compaction.is_context_overflow(msg)
    assert compaction.is_context_overflow(
        "request (40000 tokens) exceeds the context size (32768 tokens)")


# ---------------------------------------------------------------- decision


def test_should_compact_disabled():
    cfg = cfg_with(enabled=False, context_tokens=1000, threshold=0.5)
    assert not compaction.should_compact(cfg, make_chat(10).messages)


def test_should_compact_min_messages():
    cfg = cfg_with(context_tokens=100, reserve_tokens=0, threshold=0.1, min_messages=20)
    assert not compaction.should_compact(cfg, make_chat(2).messages)


def test_should_compact_threshold():
    msgs = make_chat(4).messages
    est = compaction.estimate_tokens(msgs)
    cfg = cfg_with(context_tokens=est * 2 + 1000, reserve_tokens=1000, threshold=0.4)
    # usable = est*2, trigger = 0.8*est -> compaction needed
    assert compaction.should_compact(cfg, msgs)
    cfg.compaction.threshold = 0.9  # trigger = 1.8*est -> not yet
    assert not compaction.should_compact(cfg, msgs)
    # reported prompt tokens beat the heuristic
    assert compaction.should_compact(cfg, msgs, last_prompt_tokens=est * 2)


def test_context_resolution_from_catalog():
    from axiomant.catalog import ModelSpec
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.llm.model = "cat-model"
    cfg.catalog = [ModelSpec(id="cat-model", context=8192)]
    assert compaction.resolve_context_tokens(cfg) == 8192
    cfg.compaction.context_tokens = 4096
    assert compaction.resolve_context_tokens(cfg) == 4096
    cfg2 = AppConfig()
    cfg2.llm.model = "unknown-model"
    assert compaction.resolve_context_tokens(cfg2) == cfg2.compaction.fallback_context_tokens


def test_reserve_auto_from_max_tokens():
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    assert compaction.resolve_reserve_tokens(cfg) == 1024
    cfg.llm.max_tokens = 2048
    assert compaction.resolve_reserve_tokens(cfg) == 2048
    cfg.compaction.reserve_tokens = 100
    assert compaction.resolve_reserve_tokens(cfg) == 100


# ---------------------------------------------------------------- cutting


def test_find_cut_lands_on_user_message():
    msgs = make_chat(4).messages
    # keep_recent=5 starts mid tool-round; cut must move to the next user msg
    cut = compaction.find_cut_index(msgs, 5)
    assert msgs[cut]["role"] == "user"
    # nothing orphaned: every kept tool message has its assistant call before it
    for i in range(cut, len(msgs)):
        if msgs[i]["role"] == "tool":
            assert any(
                m.get("role") == "assistant" and m.get("tool_calls")
                and any(c["id"] == msgs[i]["tool_call_id"] for c in m["tool_calls"])
                for m in msgs[cut:i]
            )


def test_find_cut_no_user_returns_zero():
    assert compaction.find_cut_index([{"role": "assistant", "content": "x"}], 5) == 0


# ---------------------------------------------------------------- compaction


def test_compact_history_replaces_old_with_summary():
    cfg = cfg_with(keep_recent=4, min_messages=2)
    chat = make_chat(4)
    client = FakeClient(summary="GOALS: user asked about X.")
    assert compaction.compact_history(cfg, chat, client)
    assert chat.messages[0]["role"] == "system"
    assert chat.messages[0]["compacted"]
    assert chat.messages[0]["content"] == "GOALS: user asked about X."
    kept = chat.messages[1:]
    assert kept[0]["role"] == "user"
    assert len(kept) <= 5
    # the summarization request actually contained the old transcript
    assert client.calls and "Transcript to summarize" in str(client.calls[0][-1]["content"])


def test_compact_history_keeps_api_messages_valid():
    cfg = cfg_with(keep_recent=6, min_messages=2)
    chat = make_chat(4)
    client = FakeClient()
    compaction.compact_history(cfg, chat, client)
    api = messages_for_api(chat.messages)
    # no dangling tool results / tool calls
    pending: set = set()
    for m in api:
        if m["role"] == "assistant":
            pending = {c["id"] for c in m.get("tool_calls") or []}
        elif m["role"] == "tool":
            assert m["tool_call_id"] in pending


def test_compact_history_llm_failure_falls_back():
    cfg = cfg_with(keep_recent=4, min_messages=2)
    chat = make_chat(4)
    client = FakeClient(fail=True)
    assert compaction.compact_history(cfg, chat, client)
    assert chat.messages[0]["compacted"]
    assert "compaction" in chat.messages[0]["content"]
    assert chat.messages[1]["role"] == "user"


def test_compact_history_failure_keeps_previous_summary():
    cfg = cfg_with(keep_recent=4, min_messages=2)
    chat = make_chat(4)
    chat.messages.insert(0, {"role": "system", "content": "OLD SUMMARY", "compacted": True})
    client = FakeClient(fail=True)
    compaction.compact_history(cfg, chat, client)
    assert "OLD SUMMARY" in chat.messages[0]["content"]


def test_compact_history_nothing_to_do():
    cfg = cfg_with(keep_recent=12, min_messages=0)
    chat = make_chat(2)  # 8 messages fit inside the keep window -> cut 0
    client = FakeClient()
    assert not compaction.compact_history(cfg, chat, client)
    assert not client.calls


def test_compact_history_only_previous_summary_left():
    cfg = cfg_with(keep_recent=12, min_messages=0)
    chat = make_chat(2)
    chat.messages.insert(0, {"role": "system", "content": "OLD", "compacted": True})
    client = FakeClient()
    # cut lands on index 1: the only "old" message is the summary itself
    assert not compaction.compact_history(cfg, chat, client)
    assert not client.calls


def test_render_messages_for_summary_includes_previous_summary():
    msgs = [
        {"role": "system", "content": "OLD SUM", "compacted": True},
        {"role": "user", "content": "hello"},
        {"role": "tool", "tool_call_id": "x", "content": "y" * 5000},
    ]
    text = compaction.render_messages_for_summary(msgs, tool_result_cap=100)
    assert "PREVIOUS SUMMARY: OLD SUM" in text
    assert "USER: hello" in text
    assert len(text) < 5000

# ---------------------------------------------------------------- agent hook


def test_agent_compact_if_needed(tmp_path):
    from axiomant.agent import Agent
    cfg = AppConfig()
    cfg.tool_discovery.mode = "full"
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.compaction.context_tokens = 2000
    cfg.compaction.reserve_tokens = 500
    cfg.compaction.threshold = 0.3  # trigger 450 tok; chat below is ~620
    store = ChatStore(tmp_path / "chats")
    chat = store.draft("m")
    chat.messages = make_chat(4, pad=500).messages
    agent = Agent(cfg, store, FakeClient(summary="S"))
    agent.chat = chat
    r = StubRenderer()
    assert agent._compact_if_needed(chat, r, system_prompt="sys")
    assert chat.messages[0]["compacted"]
    assert any("compact" in n.lower() for n in r.notices)
    # not needed anymore
    assert not agent._compact_if_needed(chat, r, system_prompt="sys")


# ---------------------------------------------------------------- config


def test_config_defaults():
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    assert cfg.compaction.enabled is True
    assert cfg.compaction.threshold == 0.8
    assert cfg.compaction.keep_recent == 12
    assert cfg.compaction.min_messages == 8


def test_config_parses_compaction_section(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "home"))
    f = tmp_path / "c.toml"
    f.write_text(
        '[compaction]\nenabled = false\nthreshold = 0.5\nkeep_recent = 20\n', encoding="utf-8")
    args = type("A", (), {"config": str(f)})()
    cfg = load_config(args)
    assert cfg.compaction.enabled is False
    assert cfg.compaction.threshold == 0.5
    assert cfg.compaction.keep_recent == 20
    assert cfg.compaction.min_messages == 8  # default


def test_config_io_compaction_settings():
    from axiomant.config_io import apply_setting, find_setting
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    assert find_setting("compaction.threshold") is not None
    apply_setting(cfg, "compaction.threshold", "0.6")
    assert cfg.compaction.threshold == 0.6
    apply_setting(cfg, "compaction.enabled", "false")
    assert cfg.compaction.enabled is False
    with pytest.raises(ValueError):
        apply_setting(cfg, "compaction.threshold", "1.5")
    with pytest.raises(ValueError):
        apply_setting(cfg, "compaction.keep_recent", "0")

class OverflowThenOkClient:
    """Raises a context-overflow error on the first call, succeeds after."""

    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
        self.calls += 1
        if self.calls == 1:
            raise LLMError("400: context length exceeded")
        yield ("content", "ok")


def test_agent_overflow_compacts_and_retries(tmp_path):
    from axiomant.agent import Agent
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.compaction.context_tokens = 100000  # trigger far away: no pre-turn compaction
    cfg.compaction.reserve_tokens = 0
    cfg.compaction.keep_recent = 2
    cfg.compaction.min_messages = 4
    store = ChatStore(tmp_path / "chats")
    chat = store.draft("m")
    for i in range(4):
        chat.messages.append({"role": "user", "content": f"q{i} " + "x" * 100})
        chat.messages.append({"role": "assistant", "content": f"a{i}"})
    agent = Agent(cfg, store, OverflowThenOkClient())
    agent.chat = chat
    r = StubRenderer()
    agent.run("final question", r)
    # the overflow error triggered a compaction, then the retry succeeded
    assert chat.messages[0].get("compacted")
    assert chat.messages[0]["content"] == "ok"  # the summarization result
    assert any("retrying" in n for n in r.notices)
    # the turn completed with the final answer
    assert chat.messages[-1]["role"] == "assistant"
    assert chat.messages[-1]["content"] == "ok"
    # only 3 API calls: overflow, summarize, retry
    assert agent.client.calls == 3


# ------------------------------------------------- regression: chat-switch state leak


def test_reset_chat_state_clears_per_chat_flags():
    from axiomant.agent import Agent
    agent = Agent(AppConfig(), None, None)
    agent._last_prompt_tokens = 123456
    agent._tools_unavailable = True
    agent._overflow_handled = True
    agent.reset_chat_state()
    assert agent._last_prompt_tokens is None
    assert agent._tools_unavailable is False
    assert agent._overflow_handled is False


def test_can_compact():
    assert compaction.can_compact(make_chat(4).messages, 12)
    # no user message -> nothing safe to cut
    assert not compaction.can_compact([{"role": "assistant", "content": "x"}], 5)
    # only a previous summary would be left to re-summarize -> refuse
    only_summary = [
        {"role": "system", "content": "OLD", "compacted": True},
        {"role": "user", "content": "q"},
    ]
    assert not compaction.can_compact(only_summary, 12)


def test_should_compact_quiet_when_nothing_to_compact():
    # past min_messages and over the trigger, but the only cut point would
    # leave just the previous summary -> no compaction, and no announcement
    cfg = cfg_with(context_tokens=1000, reserve_tokens=0, threshold=0.5, min_messages=2)
    msgs = [
        {"role": "system", "content": "OLD SUMMARY", "compacted": True},
        {"role": "user", "content": "q" * 4000},
        {"role": "assistant", "content": "a"},
    ]
    assert compaction.estimate_tokens(msgs) > 500  # over the trigger...
    assert not compaction.should_compact(cfg, msgs)  # ...but nothing compactable


class AlwaysOverflowClient:
    """Raises a context-overflow (HTTP 400) error on every call."""

    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
        self.calls += 1
        raise LLMError("400: context length exceeded")


class ToolRejectThenOkClient:
    """Rejects tool calls on the first call, succeeds on the retry."""

    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
        self.calls += 1
        if self.calls == 1 and tools:
            raise LLMError("400: tools are not supported by this endpoint")
        yield ("content", "ok")


def test_agent_overflow_not_mistaken_for_tool_rejection(tmp_path):
    from axiomant.agent import Agent
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.compaction.context_tokens = 100000  # trigger far away: no pre-turn compaction
    cfg.compaction.min_messages = 2
    store = ChatStore(tmp_path / "chats")
    chat = store.draft("m")
    chat.messages.append({"role": "user", "content": "q"})
    agent = Agent(cfg, store, AlwaysOverflowClient())
    agent.chat = chat
    r = StubRenderer()
    with pytest.raises(LLMError):
        agent.run("final question", r)
    assert any("endpoint reports the context is full" in n for n in r.notices)
    assert any("could not shrink" in n for n in r.notices)
    # the overflow error must NOT be reported as a tool-call rejection
    assert not any("tool" in n.lower() for n in r.notices)
    # one call only: retrying without tools cannot fix a full context
    assert agent.client.calls == 1


def test_agent_tool_rejection_still_retries_without_tools(tmp_path):
    from axiomant.agent import Agent
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.compaction.context_tokens = 100000
    cfg.compaction.min_messages = 2
    store = ChatStore(tmp_path / "chats")
    chat = store.draft("m")
    agent = Agent(cfg, store, ToolRejectThenOkClient())
    agent.chat = chat
    r = StubRenderer()
    agent.run("q", r)
    assert any("retrying without tools" in n for n in r.notices)
    assert agent.client.calls == 2
    assert chat.messages[-1]["role"] == "assistant"


# ------------------------------------- regression: tool-only history (one
# prompt + many tool rounds inside a single turn). The keep window then
# contains no user message; compaction must still find a tool-safe cut point.


def make_tool_rounds_chat(n_rounds: int = 12, pad: int = 200) -> Chat:
    """One user prompt followed by n tool rounds - no second user message."""
    chat = Chat(id="tr", title="tr", created_at=0.0, updated_at=0.0)
    chat.messages.append({"role": "user", "content": "task " + "x" * pad})
    for i in range(n_rounds):
        chat.messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": f"c{i}", "type": "function",
                "function": {"name": "powershell", "arguments": '{"command": "ls"}'},
            }],
        })
        chat.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": "out " * pad})
    return chat


def test_find_cut_index_falls_back_inside_tool_rounds():
    msgs = make_tool_rounds_chat(12).messages
    cut = compaction.find_cut_index(msgs, 12)
    assert cut > 0  # used to be 0: no user message inside the keep window
    # never cuts at a tool message (its assistant parent would be orphaned)
    assert msgs[cut].get("role") != "tool"
    # every kept tool message still has its assistant call inside the window
    for i in range(cut, len(msgs)):
        if msgs[i]["role"] == "tool":
            assert any(
                m.get("role") == "assistant" and m.get("tool_calls")
                and any(c["id"] == msgs[i]["tool_call_id"] for c in m["tool_calls"])
                for m in msgs[cut:i]
            )


def test_find_cut_index_skips_interrupted_tool_batch():
    # an assistant tool-call message whose results never all arrived must not
    # become the start of the kept window
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "t", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "t", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "a", "content": "partial"},
    ]
    cut = compaction.find_cut_index(msgs, 2)
    assert cut == 0  # only the user message could start the window -> nothing to cut


def test_compact_history_works_within_tool_rounds():
    cfg = cfg_with(keep_recent=4, min_messages=2)
    chat = make_tool_rounds_chat(10)
    client = FakeClient(summary="GOALS: investigate the repo.")
    assert compaction.compact_history(cfg, chat, client)
    assert chat.messages[0]["role"] == "system"
    assert chat.messages[0]["compacted"]
    # the kept window stays API-valid: no orphaned tool results
    api = messages_for_api(chat.messages)
    pending: set = set()
    for m in api:
        if m["role"] == "assistant":
            pending = {c["id"] for c in m.get("tool_calls") or []}
        elif m["role"] == "tool":
            assert m["tool_call_id"] in pending


def test_should_compact_fires_within_tool_rounds():
    # over the trigger with a tool-only history: compaction must be possible
    # (this used to be silently skipped because no user message could be cut at)
    msgs = make_tool_rounds_chat(12).messages
    est = compaction.estimate_tokens(msgs)
    cfg = cfg_with(context_tokens=est * 2 + 1000, reserve_tokens=1000,
                   threshold=0.4, min_messages=2)
    assert compaction.should_compact(cfg, msgs)


class OverflowMidTurnClient:
    """First request succeeds with a tool call; the request after that tool
    round overflows (the tool output filled the context); the retry succeeds."""

    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
        self.calls += 1
        if self.calls == 1:
            yield ("usage", {"prompt_tokens": 500})
            yield ("tool_calls", [{
                "id": "c0", "type": "function",
                "function": {"name": "powershell", "arguments": '{"command": "echo hi"}'},
            }])
        elif self.calls == 2:
            raise LLMError(
                "400: request exceeds the context window: prompt (131364 tokens) "
                "leaves no room to answer in the context (131072); "
                "requests are never truncated")
        else:
            yield ("content", "ok")


def test_agent_overflow_recovers_mid_tool_round(tmp_path):
    """Regression for the reported failure: a long single-prompt session with
    many tool rounds overflowed; compaction used to refuse with "could not
    shrink the history" (no user message inside the keep window) and the turn
    died with API error 400."""
    from axiomant.agent import Agent
    from rich.panel import Panel
    from rich.text import Text
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.compaction.context_tokens = 100000  # trigger far away: no proactive compaction
    cfg.compaction.reserve_tokens = 1000
    cfg.compaction.keep_recent = 2
    cfg.compaction.min_messages = 2
    store = ChatStore(tmp_path / "chats")
    chat = store.draft("m")
    # earlier history from the same session: prompt + tool rounds, and the
    # keep window will hold no user message once this turn's round is appended
    chat.messages = make_tool_rounds_chat(4).messages
    agent = Agent(cfg, store, OverflowMidTurnClient())
    agent.chat = chat
    agent._execute_tool = lambda name, raw: ("out " * 20, Panel(Text("t")), True)
    r = StubRenderer()
    agent.run("continue", r)
    # the overflow triggered a compaction that found a tool-safe cut point
    assert chat.messages[0].get("compacted")
    assert chat.messages[1].get("tool_calls")  # cut landed mid tool-rounds
    assert not any("could not shrink" in n for n in r.notices)
    # the retry succeeded and the turn completed
    assert chat.messages[-1]["role"] == "assistant"
    assert chat.messages[-1]["content"] == "ok"
    assert agent.client.calls == 4  # tool round, overflow, summarize, retry


class RoundThenTextClient:
    """Round 1: usage below the trigger + a tool call. Round 2: plain text."""

    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
        self.calls += 1
        if self.calls == 1:
            yield ("usage", {"prompt_tokens": 7000})
            yield ("tool_calls", [{
                "id": "c0", "type": "function",
                "function": {"name": "powershell", "arguments": '{"command": "echo hi"}'},
            }])
        else:
            yield ("usage", {"prompt_tokens": 300})
            yield ("content", "done")


def test_agent_compacts_within_tool_round_when_output_fills_context(tmp_path):
    """The between-rounds check must count the tool output that was just
    appended: the reported prompt tokens predate it, so a round of large tool
    output would otherwise slip past the threshold and overflow the next
    request."""
    from axiomant.agent import Agent
    from rich.panel import Panel
    from rich.text import Text
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.compaction.context_tokens = 10000
    cfg.compaction.reserve_tokens = 1000  # usable 9000 -> trigger 7200
    cfg.compaction.threshold = 0.8
    cfg.compaction.keep_recent = 2
    cfg.compaction.min_messages = 2
    store = ChatStore(tmp_path / "chats")
    chat = store.draft("m")
    agent = Agent(cfg, store, RoundThenTextClient())
    agent.chat = chat
    big = "y" * 40000  # ~10k tokens at 4 chars/token

    def fake_exec(name, raw):
        return big, Panel(Text("big output")), True
    agent._execute_tool = fake_exec
    r = StubRenderer()
    agent.run("go", r)
    # 7000 reported tokens were below the trigger, but the tool output pushed
    # the context past it: compaction ran between the rounds
    assert chat.messages[0].get("compacted")
    assert any("nearly full" in n for n in r.notices)
    assert agent.client.calls == 3  # tool round, summarize, final round
    assert chat.messages[-1]["role"] == "assistant"
    assert chat.messages[-1]["content"] == "done"



def test_reasoning_temperature_error_is_not_mistaken_for_tool_rejection(tmp_path):
    """The provider's sampling conflict must not disable the agent's tools."""
    from axiomant.agent import Agent

    class ReasoningConflictClient:
        def __init__(self):
            self.calls = 0

        def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
            self.calls += 1
            raise LLMError(
                "API error 400: On this model, function tools conflict with the "
                "default 'reasoning_effort' in Chat Completions. To use its "
                "sampling defaults, omit 'temperature'."
            )
            yield  # pragma: no cover

    cfg = AppConfig()
    cfg.compaction.context_tokens = 100000
    store = ChatStore(tmp_path / "chats")
    agent = Agent(cfg, store, ReasoningConflictClient())
    agent.chat = store.draft("m")
    renderer = StubRenderer()

    with pytest.raises(LLMError, match="omit 'temperature'"):
        agent.run("q", renderer)

    assert agent.client.calls == 1
    assert not agent._tools_unavailable
    assert not any("retrying without tools" in n for n in renderer.notices)



def test_fixed_overhead_check_detects_schema_only_overflow():
    cfg = cfg_with(context_tokens=1000, reserve_tokens=100)
    tools = [{"type": "function", "function": {"name": "x", "description": "z" * 5000,
                                               "parameters": {"type": "object"}}}]
    assert compaction.fixed_overhead_exceeds_context(cfg, extra_text="system", tools=tools)
    assert not compaction.fixed_overhead_exceeds_context(cfg, extra_text="system", tools=[])


def test_short_but_cut_history_can_compact_when_tools_are_present():
    msgs = make_chat(2).messages
    cfg = cfg_with(context_tokens=1000, reserve_tokens=100, min_messages=20,
                   keep_recent=2, threshold=0.1)
    tools = [{"type": "function", "function": {"name": "x", "parameters": {"type": "object"}}}]
    assert compaction.should_compact(cfg, msgs, tools=tools, allow_short=True)
    assert not compaction.should_compact(cfg, msgs, tools=tools)
    assert not compaction.should_compact(cfg, msgs)


def test_short_uncompactable_chat_reports_fixed_overhead_not_false_compaction(tmp_path):
    from axiomant.agent import Agent

    cfg = AppConfig()
    cfg.tool_discovery.mode = "full"
    cfg.compaction.context_tokens = 1000
    cfg.compaction.reserve_tokens = 100
    cfg.compaction.min_messages = 20
    store = ChatStore(tmp_path / "chats")
    chat = store.draft("m")
    chat.messages = [{"role": "user", "content": "hello"}]
    agent = Agent(cfg, store, FakeClient())
    agent.chat = chat
    agent._request_tools = [{"type": "function", "function": {
        "name": "large", "description": "z" * 5000, "parameters": {"type": "object"}}}]
    renderer = StubRenderer()
    assert not agent._compact_if_needed(chat, renderer, system_prompt="system")
    assert any("exceeds the context" in notice for notice in renderer.notices)
    assert chat.messages == [{"role": "user", "content": "hello"}]
