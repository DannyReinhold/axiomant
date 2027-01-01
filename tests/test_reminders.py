"""Tests for the reminders feature: time parsing, the reminder store, the
in-process scheduler, the LLM tool interface, and the config / agent / UI wiring.

Run with:  python -m pytest   (no LLM or network required)
"""

from __future__ import annotations

import io
from contextlib import contextmanager
import json
import sys
import time
from pathlib import Path

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from axiomant import config_io  # noqa: E402
from axiomant.config import (  # noqa: E402
    AppConfig,
    RemindersConfig,
    load_config,
)
from axiomant.reminders import (  # noqa: E402
    CANCEL_REMINDER,
    LIST_REMINDERS,
    REMINDER_TOOL_NAMES,
    SCHEDULE_REMINDER,
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_FAILED,
    STATUS_FIRED,
    STATUS_PENDING,
    VALID_STATUSES,
    Reminder,
    ReminderScheduler,
    ReminderStore,
    build_reminder_tool_schemas,
    execute_reminder_tool,
    format_duration,
    format_local,
    iso_utc,
    next_occurrence,
    parse_recurrence,
    parse_trigger_at,
    reminder_trigger_message,
)


# --------------------------------------------------------------- time parsing


def test_parse_trigger_at_iso_with_offset():
    # 2026-12-22T15:00:00+01:00 == 14:00 UTC
    epoch = parse_trigger_at("2026-12-22T15:00:00+01:00")
    assert iso_utc(epoch) == "2026-12-22T14:00:00+00:00"


def test_parse_trigger_at_z_suffix():
    epoch = parse_trigger_at("2026-12-22T14:00:00Z")
    assert iso_utc(epoch) == "2026-12-22T14:00:00+00:00"


def test_parse_trigger_at_epoch_seconds_and_millis():
    assert parse_trigger_at(1_000_000) == 1_000_000.0
    assert parse_trigger_at("1000000") == 1_000_000.0
    # >= 1e11 is treated as epoch millis
    assert parse_trigger_at(1_000_000_000_000) == 1_000_000_000.0


def test_parse_trigger_at_naive_iso_is_local():
    # naive timestamps are interpreted as local time, same as datetime.astimezone
    from datetime import datetime

    expected = datetime.fromisoformat("2026-12-22T14:00:00").astimezone().timestamp()
    assert parse_trigger_at("2026-12-22T14:00:00") == pytest.approx(expected)


def test_parse_trigger_at_rejects_bad_values():
    with pytest.raises(ValueError):
        parse_trigger_at("")
    with pytest.raises(ValueError):
        parse_trigger_at("not-a-time")
    with pytest.raises(ValueError):
        parse_trigger_at(True)  # bool is not a valid trigger
    with pytest.raises(ValueError):
        parse_trigger_at(float("inf"))


def test_iso_utc_roundtrip():
    epoch = 1_700_000_000.0
    assert parse_trigger_at(iso_utc(epoch)) == epoch


def test_format_local_has_offset_and_tzname():
    out = format_local(1_700_000_000.0)
    assert "+" in out or "-" in out  # UTC offset present
    assert out.split()[-1]           # timezone name present


def test_format_duration():
    assert format_duration(0) == "0m"          # at least one unit is shown
    assert format_duration(90) == "1m"
    assert format_duration(3600) == "1h"
    assert format_duration(86400) == "1d"
    assert format_duration(86400 + 3600) == "1d 1h"
    assert format_duration(2 * 86400 + 3 * 3600 + 4 * 60) == "2d 3h 4m"


# --------------------------------------------------------------- recurrence


def test_parse_recurrence_units():
    assert parse_recurrence("15m") == 900
    assert parse_recurrence("30 mins") == 1800
    assert parse_recurrence("2h") == 7200
    assert parse_recurrence("1d") == 86400
    assert parse_recurrence("1w") == 604800
    assert parse_recurrence("1W") == 604800  # case-insensitive


def test_parse_recurrence_rejects_bad():
    with pytest.raises(ValueError):
        parse_recurrence("cron-ish * * * *")
    with pytest.raises(ValueError):
        parse_recurrence("0d")     # must be positive
    with pytest.raises(ValueError):
        parse_recurrence("")


def test_next_occurrence_anchored_and_strictly_future():
    # daily cadence anchored at base=1000
    assert next_occurrence("1d", 1000.0, 1000.0) == 1000.0 + 86400
    # now exactly on a slot -> moves to the next slot (strictly after)
    assert next_occurrence("1d", 1000.0, 1000.0 + 86400) == 1000.0 + 2 * 86400
    # hourly, far overdue -> catches up to the next future slot
    assert next_occurrence("1h", 0.0, 10 * 3600) == 11 * 3600

# --------------------------------------------------------------- data model


def test_reminder_dict_roundtrip():
    r = Reminder(
        id="abc123", trigger_at="2026-12-22T14:00:00+00:00",
        prompt="stretch", status=STATUS_PENDING,
        target_session_id="chat1", recurrence="1d", created_at=42.0,
    )
    r2 = Reminder.from_dict(r.to_dict())
    assert r2 == r
    assert r2.trigger_epoch() == parse_trigger_at("2026-12-22T14:00:00+00:00")


def test_reminder_from_dict_defaults():
    r = Reminder.from_dict({"prompt": "x"})
    assert r.id                       # generated
    assert r.status == STATUS_PENDING
    assert r.target_session_id == ""
    assert r.recurrence == ""


# --------------------------------------------------------------- store


def _store(tmp_path) -> ReminderStore:
    return ReminderStore(tmp_path / "reminders")


def test_store_add_list_sorted_soonest_first(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    far = st.add("far", now + 10_000)
    near = st.add("near", now + 100)
    listed = st.list()
    assert [r.id for r in listed] == [near.id, far.id]


def test_store_get_by_id_and_unique_prefix(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    r = st.add("a", now + 100)
    assert st.get(r.id).id == r.id
    assert st.get(r.id[:6]).id == r.id      # unique prefix
    assert st.get("nope") is None
    assert st.get("") is None


def test_store_get_ambiguous_prefix_raises(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    st.save(Reminder(id="aaa111", trigger_at=iso_utc(now + 100), prompt="x",
                     status=STATUS_PENDING))
    st.save(Reminder(id="aaa222", trigger_at=iso_utc(now + 200), prompt="y",
                     status=STATUS_PENDING))
    with pytest.raises(ValueError):
        st.get("aaa")
    # a prefix that matches only one still resolves
    assert st.get("aaa2").id == "aaa222"


def test_store_list_invalid_trigger_sorts_last(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    good = st.add("good", now + 100)
    bad = Reminder(id="badzz", trigger_at="not-a-time", prompt="x",
                   status=STATUS_PENDING)
    st.save(bad)
    listed = st.list()
    assert listed[0].id == good.id         # valid triggers sort first
    assert listed[-1].id == "badzz"        # unparseable ones go last


def test_store_cancel(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    r = st.add("a", now + 100)
    out = st.cancel(r.id)
    assert out is not None and out.status == STATUS_CANCELLED
    assert st.get(r.id).status == STATUS_CANCELLED
    # cancelling again is a no-op (already cancelled), still returns it
    st.cancel(r.id)
    assert st.get(r.id).status == STATUS_CANCELLED
    # unknown -> None
    assert st.cancel("nope") is None


def test_store_save_leaves_no_tmp(tmp_path):
    st = _store(tmp_path)
    r = st.add("a", time.time() + 100)
    assert [p for p in st.dir.glob("*.tmp")] == []
    assert st._path(r.id).is_file()


def test_claim_due_one_shot_claims_and_no_double_fire(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    r = st.add("a", now - 10)  # already due
    due = st.claim_due(now=now)
    assert [x.id for x in due] == [r.id]
    assert st.get(r.id).status == STATUS_CLAIMED
    st.complete(due[0])
    assert st.get(r.id).status == STATUS_FIRED
    # second claim: nothing due (status no longer PENDING)
    assert st.claim_due(now=now) == []


def test_claim_due_future_not_claimed(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    r = st.add("a", now + 1000)
    assert st.claim_due(now=now) == []
    assert st.get(r.id).status == STATUS_PENDING


def test_claim_due_recurring_is_claimed_and_reschedules(tmp_path):
    st = _store(tmp_path)
    base = 1_000_000.0
    now = base + 3 * 86400
    r = Reminder(id="rec1", trigger_at=iso_utc(base), prompt="ping",
                 status=STATUS_PENDING, recurrence="1d")
    st.save(r)
    st._clock = lambda: now
    due = st.claim_due(now=now)
    assert [x.id for x in due] == ["rec1"]
    r2 = st.get("rec1")
    assert r2.status == STATUS_CLAIMED          # completion returns it to PENDING
    # rescheduled to the next occurrence strictly after now (base + 4d)
    assert r2.trigger_epoch() == base + 4 * 86400
    assert due[0].occurrence_epoch() == base
    st.complete(due[0])
    assert st.get("rec1").status == STATUS_PENDING


def test_claim_due_invalid_trigger_marked_failed(tmp_path):
    st = _store(tmp_path)
    bad = Reminder(id="bad1", trigger_at="not-a-time", prompt="x",
                   status=STATUS_PENDING)
    st.save(bad)
    assert st.claim_due(now=time.time()) == []
    assert st.get("bad1").status == STATUS_FAILED


def test_claim_due_invalid_recurrence_marked_failed(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    bad = Reminder(id="badrec", trigger_at=iso_utc(now - 10), prompt="x",
                   status=STATUS_PENDING, recurrence="nope")
    st.save(bad)
    assert st.claim_due(now=now) == []
    assert st.get("badrec").status == STATUS_FAILED

# --------------------------------------------------------------- scheduler


def test_scheduler_tick_claims_and_calls_callback(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    r = st.add("a", now - 5)
    fired = []
    sched = ReminderScheduler(st, interval=1.0, on_fire=fired.append)
    due = sched.tick(now=now)
    assert [x.id for x in due] == [r.id]
    assert fired and fired[0].id == r.id
    assert st.get(r.id).status == STATUS_CLAIMED


def test_scheduler_tick_callback_exception_is_swallowed(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    st.add("a", now - 5)

    def boom(r):
        raise RuntimeError("boom")

    sched = ReminderScheduler(st, interval=1.0, on_fire=boom)
    due = sched.tick(now=now)   # must not raise
    assert len(due) == 1


def test_scheduler_bell_writes_alarm(tmp_path, monkeypatch):
    st = _store(tmp_path)
    now = time.time()
    st.add("a", now - 5)
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    sched = ReminderScheduler(st, interval=1.0, bell=True)
    sched.tick(now=now)
    assert "\a" in buf.getvalue()


def test_scheduler_no_bell_by_default(tmp_path, monkeypatch):
    st = _store(tmp_path)
    now = time.time()
    st.add("a", now - 5)
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    sched = ReminderScheduler(st, interval=1.0)
    sched.tick(now=now)
    assert "\a" not in buf.getvalue()


def test_scheduler_start_stop_lifecycle(tmp_path):
    st = _store(tmp_path)
    st.add("future", time.time() + 10_000)  # nothing due -> no side effects
    sched = ReminderScheduler(st, interval=1.0)
    sched.start()
    assert sched._thread is not None and sched._thread.is_alive()
    first = sched._thread
    sched.start()                     # second start is a no-op while alive
    assert sched._thread is first
    sched.stop()
    assert sched._thread is None or not sched._thread.is_alive()


def test_scheduler_fires_overdue_on_start(tmp_path):
    """The 'overdue ones fire on the next start' promise: _run ticks
    immediately on start, so a reminder that came due while nothing was
    running fires at once."""
    st = _store(tmp_path)
    st.add("overdue", time.time() - 5)
    fired: list[Reminder] = []
    sched = ReminderScheduler(st, interval=0.2, on_fire=fired.append)
    sched.start()
    deadline = time.time() + 5
    while not fired and time.time() < deadline:
        time.sleep(0.05)
    sched.stop()
    assert len(fired) == 1
    assert st.list()[0].status == STATUS_CLAIMED


# --------------------------------------------------------------- trigger message


def test_trigger_message_contains_id_instruction_and_prompt():
    r = Reminder(id="abc123", trigger_at=iso_utc(1_000_000.0), prompt="stretch now")
    msg = reminder_trigger_message(r, now=1_000_000.0)
    assert "abc123" in msg
    assert "Instruction:" in msg
    assert "stretch now" in msg
    assert "late" not in msg          # on time -> no late note


def test_trigger_message_notes_when_late():
    r = Reminder(id="abc123", trigger_at=iso_utc(1_000_000.0), prompt="x")
    msg = reminder_trigger_message(r, now=1_000_000.0 + 3600)
    assert "late" in msg
    assert "1h" in msg                # format_duration(3600) == "1h"


def test_trigger_message_invalid_trigger_falls_back_to_now():
    r = Reminder(id="bad1", trigger_at="not-a-time", prompt="x")
    msg = reminder_trigger_message(r, now=1_000_000.0)   # must not raise
    assert "bad1" in msg


# --------------------------------------------------------------- tool schemas


def test_tool_schemas_names_and_structure():
    schemas = build_reminder_tool_schemas()
    assert len(schemas) == 3
    names = [s["function"]["name"] for s in schemas]
    assert names == list(REMINDER_TOOL_NAMES)
    for s in schemas:
        assert s["type"] == "function"
        assert s["function"]["description"]
        assert s["function"]["parameters"]["type"] == "object"


def test_tool_schema_required_fields():
    by_name = {s["function"]["name"]: s for s in build_reminder_tool_schemas()}
    params = by_name[SCHEDULE_REMINDER]["function"]["parameters"]
    assert set(params["required"]) == {"trigger_at", "prompt"}
    assert by_name[CANCEL_REMINDER]["function"]["parameters"]["required"] == ["id"]
    assert by_name[LIST_REMINDERS]["function"]["parameters"]["required"] == []
    enum = by_name[LIST_REMINDERS]["function"]["parameters"]["properties"]["status"]["enum"]
    assert enum == list(VALID_STATUSES)


# --------------------------------------------------------------- tool execution


def test_tool_schedule_success(tmp_path):
    st = _store(tmp_path)
    future = time.time() + 3600
    text, ok = execute_reminder_tool(SCHEDULE_REMINDER, {
        "trigger_at": iso_utc(future), "prompt": "stretch now",
    }, st)
    assert ok
    assert "Scheduled reminder" in text
    rs = st.list()
    assert len(rs) == 1
    assert rs[0].prompt == "stretch now"
    assert rs[0].status == STATUS_PENDING
    assert rs[0].id in text


def test_tool_schedule_past_trigger_notes_it(tmp_path):
    st = _store(tmp_path)
    text, ok = execute_reminder_tool(SCHEDULE_REMINDER, {
        "trigger_at": iso_utc(time.time() - 100), "prompt": "x",
    }, st)
    assert ok
    assert "already past" in text


def test_tool_schedule_validation_errors(tmp_path):
    st = _store(tmp_path)
    text, ok = execute_reminder_tool(SCHEDULE_REMINDER, {"prompt": "x"}, st)
    assert not ok and "trigger_at" in text
    text, ok = execute_reminder_tool(
        SCHEDULE_REMINDER, {"trigger_at": iso_utc(time.time() + 60)}, st)
    assert not ok and "prompt" in text
    text, ok = execute_reminder_tool(
        SCHEDULE_REMINDER, {"trigger_at": "garbage", "prompt": "x"}, st)
    assert not ok and "ERROR" in text
    text, ok = execute_reminder_tool(SCHEDULE_REMINDER, {
        "trigger_at": iso_utc(time.time() + 60), "prompt": "x",
        "recurrence": "nope"}, st)
    assert not ok and "recurrence" in text
    assert st.list() == []            # nothing was created on any error


def test_tool_schedule_with_recurrence_and_target(tmp_path):
    st = _store(tmp_path)
    text, ok = execute_reminder_tool(SCHEDULE_REMINDER, {
        "trigger_at": iso_utc(time.time() + 3600), "prompt": "stand up",
        "recurrence": "1h", "target_session_id": "chat9",
    }, st)
    assert ok
    r = st.list()[0]
    assert r.recurrence == "1h"
    assert r.target_session_id == "chat9"
    assert "chat9" in text


def test_tool_list_empty_and_populated(tmp_path):
    st = _store(tmp_path)
    text, ok = execute_reminder_tool(LIST_REMINDERS, {}, st)
    assert ok and "No reminders" in text
    r = st.add("stretch", time.time() + 3600)
    text, ok = execute_reminder_tool(LIST_REMINDERS, {}, st)
    assert ok
    assert r.id in text and "PENDING" in text and "stretch" in text


def test_tool_list_status_filter(tmp_path):
    st = _store(tmp_path)
    now = time.time()
    st.add("pending one", now + 3600)
    f = st.add("fired one", now - 10)
    claimed = st.claim_due(now=now)
    st.complete(claimed[0])
    assert st.get(f.id).status == STATUS_FIRED
    text, ok = execute_reminder_tool(LIST_REMINDERS, {"status": "FIRED"}, st)
    assert ok and "fired one" in text and "pending one" not in text
    text, ok = execute_reminder_tool(LIST_REMINDERS, {"status": "PENDING"}, st)
    assert ok and "pending one" in text and "fired one" not in text
    text, ok = execute_reminder_tool(LIST_REMINDERS, {"status": "BOGUS"}, st)
    assert not ok and "unknown status" in text


def test_tool_cancel_success(tmp_path):
    st = _store(tmp_path)
    r = st.add("a", time.time() + 3600)
    text, ok = execute_reminder_tool(CANCEL_REMINDER, {"id": r.id}, st)
    assert ok and "Cancelled" in text
    assert st.get(r.id).status == STATUS_CANCELLED


def test_tool_cancel_errors(tmp_path):
    st = _store(tmp_path)
    text, ok = execute_reminder_tool(CANCEL_REMINDER, {}, st)
    assert not ok and "id" in text
    text, ok = execute_reminder_tool(CANCEL_REMINDER, {"id": "nope"}, st)
    assert not ok and "no reminder" in text
    # already fired -> cannot cancel
    f = st.add("x", time.time() - 10)
    claimed = st.claim_due(now=time.time())
    st.complete(claimed[0])
    text, ok = execute_reminder_tool(CANCEL_REMINDER, {"id": f.id}, st)
    assert not ok and "FIRED" in text


def test_tool_unknown_name(tmp_path):
    st = _store(tmp_path)
    text, ok = execute_reminder_tool("bogus_tool", {}, st)
    assert not ok and "unknown reminder tool" in text

# --------------------------------------------------------------- config wiring

from rich.console import Console  # noqa: E402  (UI tests only)


def test_reminders_config_defaults():
    rc = RemindersConfig()
    assert rc.enabled is True
    assert rc.poll_interval == 20.0
    assert rc.bell is False


def test_app_config_has_reminders_fields():
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    assert isinstance(cfg.reminders, RemindersConfig)
    assert cfg.reminders_dir.name == "reminders"


def _load_args(**kw):
    return type("A", (), kw)()


def _isolate_env(monkeypatch):
    monkeypatch.delenv("AXIOMANT_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("AXIOMANT_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AXIOMANT_API_KEY", raising=False)


def test_load_config_reads_reminders_section(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path))
    _isolate_env(monkeypatch)
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[reminders]\nenabled = false\npoll_interval = 5\nbell = true\n',
        encoding="utf-8",
    )
    cfg = load_config(_load_args(config=str(cfg_file), no_reminders=False))
    assert cfg.reminders.enabled is False
    assert cfg.reminders.poll_interval == 5.0
    assert cfg.reminders.bell is True
    assert cfg.reminders_dir == tmp_path / "reminders"


def test_load_config_no_reminders_flag_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path))
    _isolate_env(monkeypatch)
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[reminders]\nenabled = true\n', encoding="utf-8")
    cfg = load_config(_load_args(config=str(cfg_file), no_reminders=True))
    assert cfg.reminders.enabled is False


def test_reminder_settings_registered():
    keys = set(config_io.setting_keys())
    assert {"reminders.enabled", "reminders.poll_interval",
            "reminders.bell"} <= keys


def test_apply_reminder_settings():
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    assert config_io.apply_setting(cfg, "reminders.enabled", "false") is False
    assert cfg.reminders.enabled is False
    assert config_io.apply_setting(cfg, "reminders.poll_interval", "5") == 5.0
    assert cfg.reminders.poll_interval == 5.0
    assert config_io.apply_setting(cfg, "reminders.bell", "yes") is True
    assert cfg.reminders.bell is True


def test_poll_interval_must_be_positive():
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    with pytest.raises(ValueError):
        config_io.apply_setting(cfg, "reminders.poll_interval", "0")
    with pytest.raises(ValueError):
        config_io.apply_setting(cfg, "reminders.poll_interval", "-1")


# --------------------------------------------------------------- agent wiring


class StubRenderer:
    """Minimal renderer stand-in (same surface test_compaction uses)."""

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


class ScheduleReminderClient:
    """Emits one schedule_reminder tool call, then plain text."""

    def __init__(self, args: dict):
        self.args = args
        self.calls = 0

    def stream_chat(self, messages, tools=None, model=None, max_tokens=None):
        self.calls += 1
        if self.calls == 1:
            yield ("tool_calls", [{
                "id": "c0", "type": "function",
                "function": {
                    "name": SCHEDULE_REMINDER,
                    "arguments": json.dumps(self.args),
                },
            }])
        else:
            yield ("content", "scheduled, will fire later")


def _agent_cfg(tmp_path):
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.compaction.context_tokens = 100000   # keep compaction out of the way
    cfg.compaction.min_messages = 2
    cfg.chat_dir = tmp_path / "chats"
    cfg.reminders_dir = tmp_path / "reminders"
    return cfg


def test_agent_tools_include_reminders_when_enabled(tmp_path):
    from axiomant.agent import Agent

    cfg = _agent_cfg(tmp_path)
    rstore = ReminderStore(cfg.reminders_dir)
    agent = Agent(cfg, None, None, reminder_store=rstore)
    names = [t["function"]["name"] for t in agent.tools(include_hidden=True)]
    for n in REMINDER_TOOL_NAMES:
        assert n in names


def test_agent_tools_exclude_reminders_when_disabled(tmp_path):
    from axiomant.agent import Agent

    cfg = _agent_cfg(tmp_path)
    cfg.reminders.enabled = False
    rstore = ReminderStore(cfg.reminders_dir)
    agent = Agent(cfg, None, None, reminder_store=rstore)
    names = [t["function"]["name"] for t in agent.tools(include_hidden=True)]
    for n in REMINDER_TOOL_NAMES:
        assert n not in names


def test_agent_tools_exclude_reminders_without_store(tmp_path):
    from axiomant.agent import Agent

    cfg = _agent_cfg(tmp_path)
    agent = Agent(cfg, None, None)          # reminder_store defaults to None
    names = [t["function"]["name"] for t in agent.tools(include_hidden=True)]
    for n in REMINDER_TOOL_NAMES:
        assert n not in names


def test_agent_runs_schedule_reminder_tool(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore

    cfg = _agent_cfg(tmp_path)
    store = ChatStore(cfg.chat_dir)
    rstore = ReminderStore(cfg.reminders_dir)
    future = time.time() + 3600
    client = ScheduleReminderClient(
        {"trigger_at": iso_utc(future), "prompt": "stretch now"})
    agent = Agent(cfg, store, client, reminder_store=rstore)
    chat = store.draft("m")
    agent.chat = chat
    agent.run("remind me to stretch", StubRenderer())

    rs = rstore.list()
    assert len(rs) == 1
    assert rs[0].prompt == "stretch now"
    assert rs[0].status == STATUS_PENDING
    tool_msgs = [m for m in chat.messages if m["role"] == "tool"]
    assert tool_msgs and "Scheduled reminder" in tool_msgs[0]["content"]
    assert chat.messages[-1]["role"] == "assistant"


def test_agent_future_permissions_require_confirmation(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore

    cfg = _agent_cfg(tmp_path)
    store = ChatStore(cfg.chat_dir)
    rstore = ReminderStore(cfg.reminders_dir)
    client = ScheduleReminderClient({
        'trigger_at': iso_utc(time.time() + 60), 'prompt': 'check',
        'future_permissions': ['shell']})
    decisions = []
    agent = Agent(cfg, store, client, reminder_store=rstore,
                  confirm_fn=lambda label: decisions.append(label) or 'no')
    chat = store.create('creator')
    agent.chat = chat
    agent.run('remind me', StubRenderer())
    assert len(decisions) == 1 and 'Future permissions: shell' in decisions[0]
    assert rstore.list() == []


def test_agent_future_permissions_confirm_then_schedule(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore

    cfg = _agent_cfg(tmp_path)
    store = ChatStore(cfg.chat_dir)
    rstore = ReminderStore(cfg.reminders_dir)
    client = ScheduleReminderClient({
        'trigger_at': iso_utc(time.time() + 60), 'prompt': 'check',
        'future_permissions': ['shell']})
    agent = Agent(cfg, store, client, reminder_store=rstore, confirm_fn=lambda label: 'yes')
    chat = store.create('creator')
    agent.chat = chat
    agent.run('remind me', StubRenderer())
    reminder = rstore.list()[0]
    assert reminder.source_session_id == chat.id
    assert reminder.future_permissions == ['shell']
    assert reminder.approved_permissions == ['shell']


def test_agent_reminder_tool_disabled_returns_error(tmp_path):
    from axiomant.agent import Agent

    cfg = _agent_cfg(tmp_path)
    cfg.reminders.enabled = False
    rstore = ReminderStore(cfg.reminders_dir)
    agent = Agent(cfg, None, None, reminder_store=rstore)
    agent._renderer = StubRenderer()
    text, panel, ok = agent._execute_tool(SCHEDULE_REMINDER, '{"prompt": "x"}')
    assert not ok
    assert "disabled" in text


# --------------------------------------------------------------- UI wiring


class DummyLLMClient:
    def __init__(self, cfg):
        pass

    def close(self):
        pass


class DummyAgent:
    def reset_chat_state(self):
        pass


def _make_app(tmp_path, monkeypatch, enabled=True):
    from axiomant.ui import InteractiveApp

    monkeypatch.setattr("axiomant.ui.LLMClient", DummyLLMClient)
    cfg = AppConfig()
    cfg.shell.confirm = False  # unit tests execute fake tools without prompts
    cfg.chat_dir = tmp_path / "chats"
    cfg.reminders_dir = tmp_path / "reminders"
    cfg.reminders.enabled = enabled
    cfg.reminders.poll_interval = 1.0
    return InteractiveApp(cfg, None)


def test_slash_completer_lists_reminders():
    from axiomant.ui import SlashCompleter

    assert "/reminders" in SlashCompleter.COMMANDS


def test_app_scheduler_lifecycle(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    assert app._reminder_scheduler is None      # not started until run()
    app._start_reminders()
    sched = app._reminder_scheduler
    assert sched is not None
    app._start_reminders()                      # second start is a no-op
    assert app._reminder_scheduler is sched
    app._stop_reminders()
    assert app._reminder_scheduler is None
    assert sched._thread is None or not sched._thread.is_alive()


def test_app_disabled_starts_no_scheduler(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch, enabled=False)
    app._start_reminders()
    assert app._reminder_scheduler is None


def test_reminders_command_lists_and_cancels(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    buf = io.StringIO()
    app.console = Console(file=buf, width=120)
    r = app.reminder_store.add("stretch now", time.time() + 3600)
    app._reminders_command("")
    out = buf.getvalue()
    assert r.id in out
    assert "PENDING" in out
    assert "stretch" in out
    assert "1 pending" in out

    buf2 = io.StringIO()
    app.console = Console(file=buf2, width=120)
    app._reminders_command(f"cancel {r.id}")
    assert app.reminder_store.get(r.id).status == STATUS_CANCELLED
    assert "cancelled" in buf2.getvalue().lower()


def test_reminders_command_empty(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    app.console = Console(file=io.StringIO(), width=120)
    app._reminders_command("")
    assert "no reminders scheduled" in app.console.file.getvalue()


def test_reminders_command_cancel_unknown(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    app.console = Console(file=io.StringIO(), width=120)
    app._reminders_command("cancel zzz999")
    assert "no reminder matching" in app.console.file.getvalue()


def test_drain_reminders_runs_claimed_turn_and_restores_chat(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    app.console = Console(file=io.StringIO(), width=120)
    previous = app.store.draft("m")
    app.store.save(previous)
    app.chat = previous
    claimed = app.reminder_store.claim_due(now=time.time() + 7200)
    # Create a due reminder, then claim it through the real store boundary.
    due = app.reminder_store.add("stretch now", time.time() - 1)
    claimed = app.reminder_store.claim_due(now=time.time())
    app._reminder_queue.put(claimed[0])
    captured: list[str] = []
    monkeypatch.setattr(app, "_run_turn", lambda msg: captured.append(msg))
    app.agent = DummyAgent()
    app._drain_reminders()
    assert len(captured) == 1
    assert due.id in captured[0]
    assert app.chat.id == previous.id
    assert app.reminder_store.get(due.id).status == STATUS_FIRED


def test_drain_reminder_targets_existing_chat(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    app.console = Console(file=io.StringIO(), width=120)
    previous = app.store.draft("m")
    app.store.save(previous)
    app.chat = previous
    target = app.store.draft("m")
    app.store.save(target)
    app.reminder_store.add("ping", time.time() - 1,
                           target_session_id=target.id)
    claimed = app.reminder_store.claim_due(now=time.time())
    app._reminder_queue.put(claimed[0])
    captured: list[str] = []
    seen = []
    monkeypatch.setattr(app, "_run_turn", lambda msg: (captured.append(msg), seen.append(app.chat.id)))
    app.agent = DummyAgent()
    app._drain_reminders()
    assert seen == [target.id]
    assert app.chat.id == previous.id
    assert len(captured) == 1


def test_config_set_reminders_enabled_live_applies(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    app.console = Console(file=io.StringIO(), width=120)
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("[reminders]\nenabled = true\n", encoding="utf-8")
    app.cfg.config_path = cfg_file
    app._start_reminders()
    assert app._reminder_scheduler is not None
    app._config_set("reminders.enabled false")
    assert app.cfg.reminders.enabled is False
    assert app._reminder_scheduler is None      # scheduler stopped live

# --------------------------------------------------------------- system prompt


def test_system_prompt_carries_date_weekday_timezone():
    """The model needs current date/weekday/timezone to resolve relative
    expressions like 'Tuesday at 15:00' into an exact timestamp."""
    from datetime import datetime

    from axiomant.agent import build_system_prompt

    prompt = build_system_prompt(AppConfig())
    now = datetime.now().astimezone()
    assert now.strftime("%Y-%m-%d") in prompt          # current date
    assert now.strftime("%A") in prompt                # weekday
    assert now.strftime("%z") in prompt                # UTC offset
    assert (now.tzname() or "") in prompt              # timezone name
    assert "timezone" in prompt


def test_config_example_toml_parses_with_reminders_section():
    """config.example.toml must stay loadable and document [reminders]."""

    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    data = tomllib.loads(example.read_text(encoding="utf-8"))
    assert "reminders" in data
    assert data["reminders"]["enabled"] is True
    assert data["reminders"]["poll_interval"] > 0

def test_reads_and_writes_share_the_reminder_lock(tmp_path, monkeypatch):
    from axiomant import reminders

    store = ReminderStore(tmp_path)
    reminder = store.add('locked read', time.time() + 100)
    calls = []
    original = reminders.file_lock

    @contextmanager
    def recording_lock(path, timeout=10.0):
        calls.append(path)
        with original(path, timeout):
            yield

    monkeypatch.setattr(reminders, 'file_lock', recording_lock)
    assert store.get(reminder.id).id == reminder.id
    store.save(reminder)
    assert store.list()[0].id == reminder.id
    lock = store._lock_path(reminder.id)
    assert calls.count(lock) == 3


def test_reminder_permission_metadata_roundtrip(tmp_path):
    st = _store(tmp_path)
    r = st.add('check', time.time() + 60, source_session_id='source-chat',
               future_permissions=['shell', 'mcp'], approved_permissions=['shell'])
    restored = st.get(r.id)
    assert restored.source_session_id == 'source-chat'
    assert restored.future_permissions == ['mcp', 'shell']
    assert restored.approved_permissions == ['shell']
    assert restored.to_dict()['source_session_id'] == 'source-chat'


def test_future_permissions_reject_unsupported_categories(tmp_path):
    st = _store(tmp_path)
    text, ok = execute_reminder_tool(SCHEDULE_REMINDER, {
        'trigger_at': iso_utc(time.time() + 60), 'prompt': 'check',
        'future_permissions': ['cancel_reminder'],
    }, st, source_session_id='source-chat')
    assert not ok and 'unsupported' in text
    assert st.list() == []


def test_agent_schedule_reminder_records_creating_chat(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore

    cfg = _agent_cfg(tmp_path)
    store = ChatStore(cfg.chat_dir)
    rstore = ReminderStore(cfg.reminders_dir)
    client = ScheduleReminderClient({'trigger_at': iso_utc(time.time() + 60), 'prompt': 'check'})
    agent = Agent(cfg, store, client, reminder_store=rstore)
    chat = store.create('creator')
    agent.chat = chat
    agent.run('remind me', StubRenderer())
    reminder = rstore.list()[0]
    assert reminder.source_session_id == chat.id
    assert reminder.target_session_id == chat.id


def test_reminder_approved_permissions_must_be_requested(tmp_path):
    st = _store(tmp_path)
    text, ok = execute_reminder_tool(SCHEDULE_REMINDER, {
        'trigger_at': iso_utc(time.time() + 60), 'prompt': 'check',
        'future_permissions': ['shell'],
    }, st, source_session_id='source-chat', approved_permissions=['mcp'])
    assert not ok and 'subset' in text
    assert st.list() == []


def test_agent_ignores_model_supplied_approved_permissions(tmp_path):
    from axiomant.agent import Agent
    from axiomant.storage import ChatStore

    cfg = _agent_cfg(tmp_path)
    store = ChatStore(cfg.chat_dir)
    rstore = ReminderStore(cfg.reminders_dir)
    client = ScheduleReminderClient({
        'trigger_at': iso_utc(time.time() + 60), 'prompt': 'check',
        'future_permissions': ['shell'],
        'approved_permissions': ['shell', 'mcp']})
    decisions = []
    agent = Agent(cfg, store, client, reminder_store=rstore,
                  confirm_fn=lambda label: decisions.append(label) or 'no')
    chat = store.create('creator')
    agent.chat = chat
    agent.run('remind me', StubRenderer())
    assert len(decisions) == 1
    assert rstore.list() == []
