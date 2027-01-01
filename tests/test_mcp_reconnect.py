"""Tests for supervised MCP reconnect, health checks and ownership handoff."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from axiomant.config import MCPServerConfig
from axiomant.mcp_manager import MCPManager, ServerState


class FakeRandom:
    def uniform(self, low, high):
        return high


class FakeSession:
    def __init__(self, client):
        self.client = client



class FakeClient:
    def __init__(self, manager, name, *, fail_connect=False, fail_health=False, tool_name="tool"):
        self.manager = manager
        self.name = name
        self.fail_connect = fail_connect
        self.fail_health = fail_health
        self.tool_name = tool_name
        self.health_checks = 0
        self.list_calls = 0
        self.enters = 0
        self.exits = 0
        self.calls = 0
        self.session = FakeSession(self)
        manager.created.append(self)

    async def __aenter__(self):
        self.enters += 1
        if self.fail_connect:
            raise ConnectionError(f"{self.name} connect failed")
        return self

    async def __aexit__(self, *args):
        self.exits += 1

    async def list_tools(self, *, cursor=None):
        self.list_calls += 1
        if self.fail_health:
            raise ConnectionError("health failed")
        if cursor is None:
            return SimpleNamespace(
                tools=[SimpleNamespace(
                    name=self.tool_name, description=self.name,
                    input_schema={"type": "object", "properties": {}},
                )],
                next_cursor="page-2",
            )
        assert cursor == "page-2"
        return SimpleNamespace(
            tools=[SimpleNamespace(
                name=self.tool_name + "_second", description=self.name,
                input_schema={"type": "object", "properties": {}},
            )],
            next_cursor=None,
        )

    async def call_tool(self, name, arguments, **kwargs):
        self.calls += 1
        return SimpleNamespace(content=[], structured_content={"client": self.name}, is_error=False)


def config(**kw):
    values = dict(
        name="server", url="http://example/mcp", reconnect=True,
        reconnect_initial=0.01, reconnect_max=0.04,
        reconnect_max_attempts=0, health_interval=0.01,
        health_timeout=0.01, stable_seconds=60.0,
    )
    values.update(kw)
    return MCPServerConfig(**values)


def manager_for(monkeypatch, cfg, **kw):
    manager = MCPManager([cfg], random_fn=FakeRandom, **kw)
    manager.created = []
    monkeypatch.setattr(manager, "_make_client", lambda config: FakeClient(manager, f"client-{len(manager.created) + 1}"))
    return manager


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_initial_failure_reconnects_and_publishes_tools(monkeypatch):
    cfg = config()
    manager = manager_for(monkeypatch, cfg)
    original = manager._make_client
    def flaky(config):
        if not manager.created:
            return FakeClient(manager, "broken", fail_connect=True)
        return original(config)
    monkeypatch.setattr(manager, "_make_client", flaky)
    try:
        manager.start(connect_timeout=0.2)
        assert wait_for(lambda: manager._states["server"].status == "connected")
        assert len(manager.created) >= 2
        assert manager.created[0].exits == 0
        assert manager.created[-1].enters == 1
        assert "mcp_server_tool" in manager.tool_map
        assert manager.summary()[0][1] == "connected"
    finally:
        manager.stop()
    assert all(client.exits <= 1 for client in manager.created if client.enters)


def test_health_failure_reconnects_and_replaces_registry(monkeypatch):
    cfg = config()
    manager = manager_for(monkeypatch, cfg)
    original = manager._make_client
    def unhealthy_then_healthy(config):
        client = original(config)
        if len(manager.created) == 1:
            client.fail_health = True
            client.tool_name = "old_tool"
        else:
            client.tool_name = "new_tool"
        return client
    monkeypatch.setattr(manager, "_make_client", unhealthy_then_healthy)
    try:
        manager.start(connect_timeout=0.2)
        assert wait_for(lambda: "mcp_server_new_tool" in manager.tool_map)
        assert "mcp_server_old_tool" not in manager.tool_map
        assert len(manager.created) >= 2
        first, second = manager.created[0], manager.created[-1]
        assert first is not second
        assert first.exits == 1
        assert second.exits == 0
        assert manager._states["server"].generation >= 1
    finally:
        manager.stop()
    assert all(client.exits <= 1 for client in manager.created)


def test_stale_error_does_not_hide_connected_status_or_tools():
    manager = MCPManager([config()])
    state = ServerState(
        config=config(), client=object(), status="connected",
        error="old failure", tools=[SimpleNamespace(
            name="tool", description="", input_schema={"type": "object"}
        )],
    )
    manager._states["server"] = state
    assert manager.summary()[0][1] == "connected"
    manager.refresh_tools()
    assert "mcp_server_tool" in manager.tool_map


def test_invalidation_interrupts_blocked_health_check_and_reconnects_once(monkeypatch):
    cfg = config(health_interval=0.01, health_timeout=30.0, reconnect_initial=0.01)
    manager = manager_for(monkeypatch, cfg)
    original = manager._make_client
    probe_started = threading.Event()

    def clients(config):
        client = original(config)
        if len(manager.created) == 1:
            async def blocked_probe():
                client.health_checks += 1
                probe_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    client.probe_cancelled = True
                    raise
            client.list_tools = blocked_probe
        return client

    monkeypatch.setattr(manager, "_make_client", clients)
    try:
        manager.start(connect_timeout=0.2)
        first = manager.created[0]
        assert probe_started.wait(1.0)
        manager._invalidate_call(
            manager._states["server"], 1, first, "call lost"
        )
        assert wait_for(lambda: len(manager.created) >= 2)
        assert wait_for(lambda: manager._states["server"].status == "connected")
        assert first.probe_cancelled
        assert first.exits == 1
        assert manager.created[-1].exits == 0
        assert len([task for task in manager._supervisor_tasks if not task.done()]) == 1
    finally:
        manager.stop()
    assert all(client.exits <= 1 for client in manager.created if client.enters)


def test_close_waits_for_blocked_tool_call_cancellation(monkeypatch):
    cfg = config(health_interval=60.0, reconnect_initial=0.01)
    manager = manager_for(monkeypatch, cfg, call_timeout=5.0)
    original = manager._make_client
    call_started = threading.Event()
    events = []

    def clients(config):
        client = original(config)
        if len(manager.created) == 1:
            async def blocked_call(name, arguments, **kwargs):
                client.calls += 1
                call_started.set()
                events.append("call-started")
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    events.append("call-cancelled")
                    raise
            async def close(*args):
                client.exits += 1
                events.append("client-closed")
            client.call_tool = blocked_call
            client.__aexit__ = close
        return client

    monkeypatch.setattr(manager, "_make_client", clients)
    result = []
    try:
        manager.start(connect_timeout=0.2)
        first = manager.created[0]
        thread = threading.Thread(
            target=lambda: result.append(manager.call("mcp_server_tool", {})),
            daemon=True,
        )
        thread.start()
        assert call_started.wait(1.0)
        manager._invalidate_call(manager._states["server"], 1, first, "call lost")
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert wait_for(lambda: len(manager.created) >= 2)
        assert events[:2] == ["call-started", "call-cancelled"]
        assert events.index("call-cancelled") < events.index("client-closed")
        assert first.exits == 1
        assert "not retried" in result[0] or "cancelled" in result[0]
        assert first.calls == 1
    finally:
        manager.stop()
    assert not manager._active_calls
    assert all(client.exits <= 1 for client in manager.created if client.enters)


def test_zero_health_interval_disables_health_checks_but_not_invalidation(monkeypatch):
    cfg = config(health_interval=0.0, health_timeout=30.0, reconnect_initial=0.01)
    manager = manager_for(monkeypatch, cfg)
    try:
        manager.start(connect_timeout=0.2)
        first = manager.created[0]
        time.sleep(0.05)
        assert first.list_calls == 2
        assert first.health_checks == 0
        manager._invalidate_call(manager._states["server"], 1, first, "call lost")
        assert wait_for(lambda: len(manager.created) >= 2)
        assert first.exits == 1
    finally:
        manager.stop()


def test_backoff_is_capped_and_stop_interrupts_wait(monkeypatch):
    cfg = config(reconnect_initial=10.0, reconnect_max=10.0)
    manager = manager_for(monkeypatch, cfg)
    monkeypatch.setattr(manager, "_make_client", lambda config: FakeClient(manager, "broken", fail_connect=True))
    started = time.monotonic()
    manager.start(connect_timeout=0.05)
    assert wait_for(lambda: manager._states["server"].next_reconnect_at > 0)
    manager.stop()
    assert time.monotonic() - started < 2.0
    assert manager._states["server"].status == "stopped"


def test_max_attempts_stops_reconnect_loop(monkeypatch):
    cfg = config(reconnect_max_attempts=2)
    manager = manager_for(monkeypatch, cfg)
    monkeypatch.setattr(manager, "_make_client", lambda config: FakeClient(manager, "broken", fail_connect=True))
    try:
        manager.start(connect_timeout=0.05)
        assert wait_for(lambda: manager._states["server"].status == "failed")
        assert manager._states["server"].attempt == 2
        assert len(manager.created) == 2
    finally:
        manager.stop()


def test_stdio_reconnect_defaults_off_and_http_defaults_on():
    stdio = MCPManager([MCPServerConfig(name="s", command="server")])
    http = MCPManager([MCPServerConfig(name="h", url="http://localhost/mcp")])
    assert not stdio._reconnect_enabled(stdio._servers[0])
    assert http._reconnect_enabled(http._servers[0])
    cfg = MCPServerConfig(name="s", command="server", reconnect=True)
    assert MCPManager([cfg])._reconnect_enabled(cfg)


def test_old_generation_cannot_close_or_publish_new_client():
    manager = MCPManager([])
    manager.created = []
    manager._async_stop = asyncio.Event()
    cfg = config()
    state = ServerState(config=cfg, generation=2)
    manager._states["server"] = state
    old = FakeClient(manager, "old")
    new = FakeClient(manager, "new")
    state.client = new
    state.status = "connected"
    state.error = None
    manager._tool_map["mcp_server_tool"] = ("server", "tool")
    manager._invalidate_call(state, 1, old, "stale failure")
    assert state.client is new
    assert state.generation == 2
    assert old.exits == 0
    assert new.exits == 0


def test_call_is_never_retried_after_failure():
    manager = MCPManager([], call_timeout=0.01)
    loop = asyncio.new_event_loop()
    manager._loop = loop
    manager._async_stop = asyncio.Event()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    calls = []
    class Client:
        async def call_tool(self, name, arguments, **kwargs):
            calls.append(1)
            raise ConnectionError("lost")
    state = ServerState(config=config(), client=Client(), status="connected", generation=1)
    state.wake_event = None
    manager._states["server"] = state
    manager._tool_map["tool"] = ("server", "tool")
    try:
        result = manager.call("tool", {})
        assert "not retried" in result
        assert len(calls) == 1
    finally:
        manager._thread = thread
        manager._started = True
        manager.stop()
        loop.close()



def test_failed_call_hands_off_to_exactly_one_new_owner(monkeypatch):
    cfg = config(health_interval=60.0)
    manager = manager_for(monkeypatch, cfg)
    original = manager._make_client
    def clients(config):
        client = original(config)
        if len(manager.created) == 1:
            async def fail_once(name, arguments, **kwargs):
                client.calls += 1
                raise ConnectionError("call lost")
            client.call_tool = fail_once
        return client
    monkeypatch.setattr(manager, "_make_client", clients)
    try:
        manager.start(connect_timeout=0.2)
        assert wait_for(lambda: manager._states["server"].status == "connected")
        first = manager.created[0]
        result = manager.call("mcp_server_tool", {})
        assert "not retried" in result
        assert first.calls == 1
        assert wait_for(lambda: len(manager.created) >= 2)
        assert wait_for(lambda: manager._states["server"].status == "connected")
        second = manager.created[-1]
        assert first is not second
        assert first.exits == 1
        assert second.exits == 0
        manager._invalidate_call(manager._states["server"], 1, first, "late stale error")
        assert manager._states["server"].client is second
        assert second.exits == 0
        assert manager._states["server"].generation == 1
        assert len([task for task in manager._supervisor_tasks if not task.done()]) == 1
    finally:
        manager.stop()
    assert all(client.exits <= 1 for client in manager.created)



def test_backoff_grows_and_resets_only_after_stable_connection(monkeypatch):
    cfg = config(stable_seconds=60.0, reconnect_initial=0.01, reconnect_max=0.04)
    manager = manager_for(monkeypatch, cfg)
    delays = []
    async def record(state, delay):
        delays.append(delay)
        state.wake_event.set()
    monkeypatch.setattr(manager, "_wait_for_reconnect", record)
    monkeypatch.setattr(manager, "_make_client", lambda config: FakeClient(manager, "broken", fail_connect=True))
    try:
        manager.start(connect_timeout=0.05)
        assert wait_for(lambda: len(delays) >= 3, timeout=2.0)
        assert delays[0] == pytest.approx(0.01)
        assert delays[1] == pytest.approx(0.02)
        assert delays[2] == pytest.approx(0.04)
        assert manager._states["server"].generation == 1
    finally:
        manager.stop()


def test_stable_connection_resets_failure_series(monkeypatch):
    cfg = config(stable_seconds=0.0, reconnect_initial=0.01, reconnect_max=0.04)
    manager = manager_for(monkeypatch, cfg)
    delays = []
    async def record(state, delay):
        delays.append(delay)
        state.wake_event.set()
    monkeypatch.setattr(manager, "_wait_for_reconnect", record)
    original = manager._make_client
    def unhealthy_then_healthy(config):
        client = original(config)
        if len(manager.created) <= 2:
            client.fail_health = True
        return client
    monkeypatch.setattr(manager, "_make_client", unhealthy_then_healthy)
    original_monitor = manager._monitor
    async def fail_once_then_wait(state, generation, client):
        if len(manager.created) == 3:
            raise ConnectionError("one more failure")
        await original_monitor(state, generation, client)
    monkeypatch.setattr(manager, "_monitor", fail_once_then_wait)
    try:
        manager.start(connect_timeout=0.2)
        assert wait_for(lambda: len(delays) >= 3, timeout=2.0)
        assert delays[-1] == pytest.approx(0.01)
    finally:
        manager.stop()



def test_reconnect_config_is_loaded_and_validated(tmp_path, monkeypatch):
    from axiomant.config import load_config
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    path.write_text(
        "[mcp]\ncall_timeout = 12.5\n"
        "[[mcp.servers]]\nname = 's'\nurl = 'http://localhost/mcp'\n"
        "reconnect_initial = 2.0\nreconnect_max = 8.0\n"
        "reconnect_max_attempts = 3\nhealth_interval = 4.0\n"
        "health_timeout = 1.5\nstable_seconds = 9.0\n",
        encoding="utf-8",
    )
    cfg = load_config(SimpleNamespace(config=str(path)))
    server = cfg.mcp_servers[0]
    assert cfg.mcp_call_timeout == 12.5
    assert server.reconnect_initial == 2.0
    assert server.reconnect_max == 8.0
    assert server.reconnect_max_attempts == 3
    assert server.health_interval == 4.0
    assert server.health_timeout == 1.5
    assert server.stable_seconds == 9.0

    path.write_text(
        "[[mcp.servers]]\nname = 'bad'\nurl = 'http://localhost/mcp'\n"
        "reconnect_initial = 5.0\nreconnect_max = 1.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="reconnect_max"):
        load_config(SimpleNamespace(config=str(path)))


def test_tools_are_unavailable_during_reconnect(monkeypatch):
    cfg = config(health_interval=0.01, reconnect_initial=10.0)
    manager = manager_for(monkeypatch, cfg)
    original = manager._make_client
    def unhealthy(config):
        client = original(config)
        client.fail_health = True
        return client
    monkeypatch.setattr(manager, "_make_client", unhealthy)
    try:
        manager.start(connect_timeout=0.2)
        assert wait_for(lambda: manager._states["server"].status.startswith("reconnecting"))
        assert manager.tool_map == {}
        assert manager.openai_tools == []
        result = manager.call("mcp_server_tool", {})
        assert "not connected" in result or "unavailable" in result
        assert "unavailable" in manager.validate_arguments("mcp_server_tool", {})
    finally:
        manager.stop()



def test_manager_can_stop_and_start_again(monkeypatch):
    cfg = config(health_interval=60.0)
    manager = manager_for(monkeypatch, cfg)
    manager.start(connect_timeout=0.2)
    assert wait_for(lambda: manager._states["server"].status == "connected")
    first_generation = manager._states["server"].generation
    manager.stop()
    assert manager._states["server"].status == "stopped"
    manager.start(connect_timeout=0.2)
    try:
        assert wait_for(lambda: manager._states["server"].status == "connected")
        assert manager._states["server"].generation == first_generation + 1
        assert len([task for task in manager._supervisor_tasks if not task.done()]) == 1
    finally:
        manager.stop()


def test_application_mcp_error_does_not_trigger_reconnect():
    from mcp.shared.exceptions import MCPError
    manager = MCPManager([], call_timeout=0.1)
    loop = asyncio.new_event_loop()
    manager._loop = loop
    manager._async_stop = asyncio.Event()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    calls = []
    class Client:
        async def call_tool(self, name, arguments, **kwargs):
            calls.append(1)
            raise MCPError(-32000, "application failed")
    state = ServerState(config=config(), client=Client(), status="connected", generation=1)
    manager._states["server"] = state
    manager._tool_map["tool"] = ("server", "tool")
    try:
        result = manager.call("tool", {})
        assert "application failed" in result
        assert "not retried" not in result
        assert len(calls) == 1
        assert state.client is not None
        assert state.status == "connected"
        assert manager._supervisor_tasks == set()
    finally:
        manager._thread = thread
        manager._started = True
        manager.stop()
        loop.close()


def test_health_check_does_not_require_json_rpc_ping(monkeypatch):
    """GitHub MCP rejects ping; tools/list must keep the connection alive."""
    cfg = config(health_interval=0.01, health_timeout=0.2)
    manager = manager_for(monkeypatch, cfg)
    try:
        manager.start(connect_timeout=0.2)
        assert wait_for(lambda: manager._states['server'].status == 'connected')
        first = manager.created[0]
        assert wait_for(lambda: first.list_calls >= 3)
        assert first.exits == 0
        assert first.fail_health is False
        assert len(manager.created) == 1
        assert 'mcp_server_tool' in manager.tool_map
    finally:
        manager.stop()



def test_paginated_tool_listing_rejects_repeated_cursor():
    manager = MCPManager([])

    class Client:
        async def list_tools(self, *, cursor=None):
            return SimpleNamespace(tools=[], next_cursor="same")

    with pytest.raises(ValueError, match="repeated"):
        asyncio.run(manager._list_all_tools(Client()))



def test_paginated_listing_collects_all_pages():
    manager = MCPManager([])

    class Client:
        def __init__(self):
            self.cursors = []

        async def list_tools(self, *, cursor=None):
            self.cursors.append(cursor)
            if cursor is None:
                return SimpleNamespace(tools=[1], next_cursor="next")
            assert cursor == "next"
            return SimpleNamespace(tools=[2], next_cursor=None)

    client = Client()
    assert asyncio.run(manager._list_all_tools(client)) == [1, 2]
    assert client.cursors == [None, "next"]


def test_mcp_metadata_includes_title_annotations_and_output_schema():
    manager = MCPManager([])
    state = ServerState(
        config=config(), status="connected", client=object(),
        tools=[SimpleNamespace(
            name="tool", title="A useful tool", description="description",
            input_schema={"type": "object", "properties": {"x": {"type": "string"}}},
            output_schema={"type": "object"},
            annotations=SimpleNamespace(readOnlyHint=True, destructiveHint=False),
        )],
    )
    manager._states["server"] = state
    manager.refresh_tools()
    metadata = manager.tool_metadata[0]
    assert metadata["title"] == "A useful tool"
    assert metadata["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    assert "annotations" not in manager.openai_tools[0]
    assert "output_schema" not in manager.openai_tools[0]
    manager._states.clear()
    manager.refresh_tools()
