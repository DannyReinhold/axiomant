"""Supervised MCP connections with health checks and reconnect backoff.

One asyncio supervisor per server owns its client lifecycle. Generations prevent
an old connection from closing or publishing over a newer one. Tool calls are
never retried automatically: a failed call may already have caused side effects.
"""

from __future__ import annotations

from . import cancellation

import asyncio
import contextlib
import inspect
import json
import random
import re
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any

from .config import MCPServerConfig

_MAX_NAME_LEN = 64
_MAX_RESULT_CHARS = 30000


def _sanitize(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")
    return cleaned or "x"


class _HeadersTransport:
    """Streamable-HTTP transport with caller-supplied authentication headers."""

    def __init__(self, url: str, headers: dict[str, str]):
        self._url = url
        self._headers = dict(headers)
        self._stack: contextlib.AsyncExitStack | None = None

    async def __aenter__(self):
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        self._stack = contextlib.AsyncExitStack()
        client = create_mcp_http_client(headers=self._headers)
        await self._stack.enter_async_context(client)
        cm = streamable_http_client(self._url, http_client=client)
        return await self._stack.enter_async_context(cm)

    async def __aexit__(self, exc_type, exc, tb):
        assert self._stack is not None
        return await self._stack.__aexit__(exc_type, exc, tb)


@dataclass
class ServerState:
    config: MCPServerConfig
    client: Any = None
    tools: list = field(default_factory=list)
    error: str | None = None
    ready: bool = False
    ready_event: threading.Event = field(default_factory=threading.Event)
    status: str = "not started"
    generation: int = 0
    attempt: int = 0
    next_reconnect_at: float = 0.0
    connected_at: float = 0.0
    wake_event: asyncio.Event | None = None
    supervisor: Future | None = None


@dataclass(frozen=True)
class _Lease:
    state: ServerState
    client: Any
    generation: int
    loop: asyncio.AbstractEventLoop
    tool_name: str


class MCPManager:
    def __init__(
        self,
        servers: list[MCPServerConfig],
        call_timeout: float = 120.0,
        *,
        reconnect: bool | None = None,
        reconnect_initial: float | None = None,
        reconnect_max: float | None = None,
        reconnect_max_attempts: int | None = None,
        health_interval: float | None = None,
        health_timeout: float | None = None,
        stable_seconds: float | None = None,
        random_fn=random.Random,
    ):
        self._servers = [s for s in servers if s.enabled]
        self._call_timeout = call_timeout
        self._states: dict[str, ServerState] = {}
        self._tool_map: dict[str, tuple[str, str]] = {}
        self._openai_tools: list[dict] = []
        self._schemas: dict[str, dict] = {}
        self._tool_metadata: list[dict] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._thread_stop = threading.Event()
        self._async_stop: asyncio.Event | None = None
        self._started = False
        self._state_lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._call_accepts_timeout: dict[int, bool] = {}
        self._active_calls: dict[int, set[asyncio.Task]] = {}
        self._supervisor_tasks: set[asyncio.Task] = set()
        self._connect_timeout = 45.0
        self._reconnect_override = reconnect
        self._reconnect_initial = reconnect_initial
        self._reconnect_max = reconnect_max
        self._reconnect_max_attempts = reconnect_max_attempts
        self._health_interval = health_interval
        self._health_timeout = health_timeout
        self._stable_seconds = stable_seconds
        self._random = random_fn()
        self._clock = time.monotonic

    # -------------------------------------------------------------- lifecycle

    def start(self, connect_timeout: float = 45.0, *, wait: bool = True) -> dict[str, ServerState]:
        """Start one supervisor per server and wait for its first attempt."""
        with self._lifecycle_lock:
            with self._state_lock:
                if self._started:
                    return self._states
                thread = self._thread
                if thread is not None and thread.is_alive():
                    raise RuntimeError("previous MCP event loop is still stopping")
                # A dead loop can be replaced; a live one must never overlap.
                self._thread = None
                self._loop = None
                self._async_stop = None
                self._started = True
                self._connect_timeout = connect_timeout
                if not self._servers:
                    return self._states
                deadline = self._clock() + connect_timeout
                self._loop = asyncio.new_event_loop()
                self._async_stop = asyncio.Event()
                self._thread_stop.clear()
                self._active_calls.clear()
                self._call_accepts_timeout.clear()
                self._supervisor_tasks.clear()
                self._thread = threading.Thread(
                    target=self._run_loop, name="axiomant-mcp", daemon=True
                )
                self._thread.start()
                for cfg in self._servers:
                    state = self._states.get(cfg.name)
                    if state is None:
                        state = ServerState(config=cfg)
                        self._states[cfg.name] = state
                    state.client = None
                    state.ready = False
                    state.ready_event.clear()
                    state.error = None
                    state.tools = []
                    state.status = "connecting"
                    state.generation = getattr(state, "generation", 0) + 1
                    state.attempt = 0
                    state.next_reconnect_at = 0.0
                    state.connected_at = 0.0
                    state.wake_event = asyncio.Event()
                    self._start_supervisor_locked(state, state.generation)
        if not wait:
            return self._states
        for cfg in self._servers:
            state = self._states[cfg.name]
            state.ready_event.wait(timeout=max(0.0, deadline - self._clock()))
        self.refresh_tools()
        return self._states

    def update_server(self, cfg: MCPServerConfig) -> None:
        """Replace one supervisor without restarting other local programs.

        The caller serializes changes with turn admission. Removing the state
        first makes late results from the old supervisor unpublishable.
        """
        with self._lifecycle_lock, self._state_lock:
            if self._loop is None or not self._started:
                raise RuntimeError("MCP manager is not running")
            old = self._states.pop(cfg.name, None)
            self._servers = [s for s in self._servers if s.name != cfg.name]
            if old and old.supervisor:
                old.supervisor.cancel()
            self._rebuild_tools_locked()
            if cfg.enabled:
                self._servers.append(cfg)
                state = ServerState(config=cfg, status="connecting", generation=1,
                                    wake_event=asyncio.Event())
                self._states[cfg.name] = state
                self._start_supervisor_locked(state, state.generation)

    def public_status(self) -> dict[str, str]:
        """Never expose connection exceptions (may contain URLs or credentials)."""
        with self._state_lock:
            return {name: state.status for name, state in self._states.items()}

    def unavailable(self, name):
        with self._state_lock:
            for server, state in self._states.items():
                if name.startswith('mcp_' + _sanitize(server) + '_'):
                    status = state.status if not self._connected(state) else 'tool not advertised'
                    return f'ERROR: MCP tool unavailable on {server}: {status}. Check /mcp.'
        return None

    def _start_supervisor_locked(self, state: ServerState, generation: int) -> None:
        connect = self._connect
        try:
            accepts_generation = "generation" in inspect.signature(connect).parameters
        except (TypeError, ValueError):
            accepts_generation = False
        coro = connect(state, generation) if accepts_generation else connect(state)
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        state.supervisor = future
        self._supervisor_tasks.add(future)
        future.add_done_callback(self._supervisor_tasks.discard)

    def _run_loop(self) -> None:
        loop = self._loop
        assert loop is not None
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
            loop.run_until_complete(asyncio.sleep(0))
        finally:
            try:
                loop.run_until_complete(self._shutdown_async())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    async def _shutdown_async(self) -> None:
        current = asyncio.current_task()
        tasks = [t for t in asyncio.all_tasks() if t is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        with self._state_lock:
            for state in self._states.values():
                state.client = None
                state.tools = []
                state.ready = False
                state.status = "stopped"
                state.ready_event.set()
                if state.wake_event is not None:
                    state.wake_event.set()
            self._rebuild_tools_locked()

    def _reconnect_enabled(self, cfg: MCPServerConfig) -> bool:
        if self._reconnect_override is not None:
            return self._reconnect_override
        if cfg.reconnect is not None:
            return cfg.reconnect
        return bool(cfg.url)  # HTTP: on; stdio: off unless explicitly enabled

    def _setting(self, cfg: MCPServerConfig, override, name: str, default: float) -> float:
        if override is not None:
            return float(override)
        return max(0.0, float(getattr(cfg, name, default)))

    async def _list_all_tools(self, client: Any) -> list[Any]:
        """Fetch every tools/list page, following opaque MCP cursors safely."""
        tools: list[Any] = []
        cursor = None
        seen: set[str] = set()
        for _ in range(100):
            page = await client.list_tools(cursor=cursor) if cursor is not None else await client.list_tools()
            tools.extend(page.tools)
            next_cursor = getattr(page, "next_cursor", None)
            if next_cursor is None:
                return tools
            cursor = str(next_cursor)
            if cursor in seen:
                raise ValueError("MCP server repeated a tools/list pagination cursor")
            seen.add(cursor)
        raise ValueError("MCP tools/list exceeded 100 pages")

    async def _supervise(self, state: ServerState, generation: int) -> None:
        """Own this server until stopped, exhausted, or superseded."""
        cfg = state.config
        failures = 0
        connected_since: float | None = None
        try:
            while not self._async_stop.is_set() and self._is_current(state, generation):
                with self._state_lock:
                    if self._async_stop.is_set() or not self._is_current(state, generation):
                        break
                    state.attempt += 1
                    state.status = "connecting" if failures == 0 else "reconnecting"
                    state.error = None
                client = None
                entered = False
                try:
                    client = self._make_client(cfg)

                    async def enter_and_list():
                        nonlocal entered
                        await client.__aenter__()
                        entered = True
                        return await self._list_all_tools(client)

                    listed = await asyncio.wait_for(
                        enter_and_list(), self._connect_timeout
                    )
                    tools = list(listed)
                    if not self._is_current(state, generation):
                        return
                    now = self._clock()
                    with self._state_lock:
                        if not self._is_current(state, generation):
                            return
                        state.client = client
                        state.tools = tools
                        state.error = None
                        state.status = "connected"
                        state.connected_at = now
                        state.next_reconnect_at = 0.0
                        state.ready = True
                        state.ready_event.set()
                        self._rebuild_tools_locked()
                    if connected_since is None:
                        connected_since = now
                    await self._monitor(state, generation, client)
                    with self._state_lock:
                        invalidated = (
                            self._is_current(state, generation)
                            and not self._async_stop.is_set()
                            and state.client is not client
                        )
                        error = state.error
                    if invalidated:
                        raise ConnectionError(error or "connection invalidated")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not self._is_current(state, generation):
                        return
                    failures += 1
                    with self._state_lock:
                        if state.client is client:
                            state.client = None
                            state.tools = []
                            self._rebuild_tools_locked()
                        state.error = f"{type(exc).__name__}: {exc}"
                        state.status = "disconnected"
                        state.ready = False
                finally:
                    if entered and client is not None:
                        await self._close_client(client)
                    with self._state_lock:
                        if self._is_current(state, generation) and state.client is client:
                            state.client = None
                            state.tools = []
                            self._rebuild_tools_locked()

                if not self._is_current(state, generation) or self._async_stop.is_set():
                    return
                if connected_since is not None:
                    stable_for = self._setting(cfg, self._stable_seconds, "stable_seconds", 60.0)
                    if self._clock() - connected_since >= stable_for:
                        failures = 0
                    connected_since = None
                if not self._reconnect_enabled(cfg):
                    with self._state_lock:
                        state.status = "disconnected"
                    return
                max_attempts = (
                    self._reconnect_max_attempts
                    if self._reconnect_max_attempts is not None
                    else cfg.reconnect_max_attempts
                )
                if max_attempts and failures >= max_attempts:
                    with self._state_lock:
                        state.status = "failed"
                        state.error = state.error or f"reconnect failed after {failures} attempts"
                    return
                initial = self._setting(cfg, self._reconnect_initial, "reconnect_initial", 1.0)
                maximum = max(initial, self._setting(cfg, self._reconnect_max, "reconnect_max", 60.0))
                delay = min(maximum, initial * (2 ** max(0, failures - 1)))
                delay = self._random.uniform(delay / 2, delay)
                with self._state_lock:
                    state.next_reconnect_at = self._clock() + delay
                    state.status = f"reconnecting in {delay:.1f}s"
                await self._wait_for_reconnect(state, delay)
                with self._state_lock:
                    state.next_reconnect_at = 0.0
        finally:
            with self._state_lock:
                current = self._is_current(state, generation)
                if current:
                    state.ready = False
                    state.ready_event.set()
                    if state.client is not None:
                        state.client = None
                        state.tools = []
                        self._rebuild_tools_locked()

    async def _wait_for_reconnect(self, state: ServerState, delay: float) -> None:
        """Sleep with jitter, but wake immediately for stop or invalidation."""
        try:
            await asyncio.wait_for(state.wake_event.wait(), delay)
        except asyncio.TimeoutError:
            pass
        finally:
            state.wake_event.clear()

    def _make_client(self, cfg: MCPServerConfig):
        try:
            from mcp import Client
        except ImportError:
            from mcp.client import Client
        from mcp.client.stdio import StdioServerParameters

        if cfg.url:
            target: Any = _HeadersTransport(cfg.url, cfg.headers) if cfg.headers else cfg.url
        elif cfg.command:
            target = StdioServerParameters(
                command=cfg.command, args=list(cfg.args), env=dict(cfg.env) if cfg.env else None
            )
        else:
            raise ValueError("MCP server needs either 'command' (stdio) or 'url' (http)")
        return Client(target)

    def _invalidated(self, state: ServerState, generation: int, client: Any) -> bool:
        with self._state_lock:
            return self._is_current(state, generation) and state.client is not client

    async def _monitor(self, state: ServerState, generation: int, client: Any) -> None:
        """Wait for invalidation/stop or probe the productive client."""
        cfg = state.config
        interval = self._setting(cfg, self._health_interval, "health_interval", 30.0)
        timeout = self._setting(cfg, self._health_timeout, "health_timeout", 10.0)
        wake_event = state.wake_event
        if interval <= 0:
            wake_event.clear()
            if not self._invalidated(state, generation, client):
                await wake_event.wait()
            wake_event.clear()
            return
        refreshed = self._clock()
        while not self._async_stop.is_set() and self._is_current(state, generation):
            # Clear first, then inspect state: an invalidation either remains
            # visible in state or leaves the event set for the wait below.
            wake_event.clear()
            if self._invalidated(state, generation, client):
                return
            try:
                await asyncio.wait_for(wake_event.wait(), interval)
            except asyncio.TimeoutError:
                pass
            else:
                wake_event.clear()
                return
            if (
                self._async_stop.is_set()
                or not self._is_current(state, generation)
                or self._invalidated(state, generation, client)
            ):
                return

            # Some MCP servers (including GitHub's hosted server) do not
            # implement JSON-RPC ping. Use tools/list as the health check;
            # it also keeps the advertised tool registry current.
            probe = asyncio.create_task(self._list_all_tools(client))
            wake = asyncio.create_task(wake_event.wait())
            try:
                done, _ = await asyncio.wait(
                    (probe, wake),
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if wake in done:
                    wake_event.clear()
                    return
                if not done:
                    raise asyncio.TimeoutError
                tools = probe.result()
                with self._state_lock:
                    if self._invalidated(state, generation, client) or not self._is_current(state, generation):
                        return
                    state.tools = list(tools)
                    self._rebuild_tools_locked()
                    refreshed = self._clock()
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError as exc:
                raise ConnectionError("health check timed out") from exc
            except Exception as exc:
                raise ConnectionError(
                    f"health check failed: {type(exc).__name__}: {exc}"
                ) from exc
            finally:
                for task in (probe, wake):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(probe, wake, return_exceptions=True)

    def _is_current(self, state: ServerState, generation: int) -> bool:
        with self._state_lock:
            name = getattr(getattr(state, "config", None), "name", None)
            if name is None:
                name = next((key for key, value in self._states.items() if value is state), None)
            return (
                self._states.get(name) is state
                and getattr(state, "generation", 0) == generation
            )

    async def _close_client(self, client: Any) -> None:
        # Calls run in separate tasks. Cancel and join them before unwinding
        # the client context; otherwise close can overtake call cancellation.
        current = asyncio.current_task()
        key = id(client)
        with self._state_lock:
            calls = [
                task for task in self._active_calls.get(key, set())
                if task is not current and not task.done()
            ]
        for task in calls:
            task.cancel()
        if calls:
            await asyncio.gather(*calls, return_exceptions=True)
        with self._state_lock:
            self._active_calls.pop(key, None)
        try:
            await client.__aexit__(None, None, None)
        except Exception:
            pass

    async def _connect(self, state: ServerState, generation: int | None = None) -> None:
        """Compatibility wrapper for the former private connection method."""
        await self._supervise(state, state.generation if generation is None else generation)

    def stop(self) -> None:
        """Signal stop and retain loop references until its thread has exited."""
        with self._lifecycle_lock:
            with self._state_lock:
                thread, loop, async_stop = self._thread, self._loop, self._async_stop
                self._started = False
                if thread is None:
                    self._loop = None
                    self._async_stop = None
                    self._thread_stop.clear()
                    return
            self._thread_stop.set()
            if loop is not None and async_stop is not None:
                try:
                    loop.call_soon_threadsafe(async_stop.set)
                except RuntimeError:
                    pass
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    pass
            if thread is not threading.current_thread():
                thread.join(timeout=5)
            with self._state_lock:
                if thread.is_alive():
                    # A subsequent stop can retry; start refuses to overlap it.
                    return
                if self._thread is thread:
                    self._thread = None
                    self._loop = None
                    self._async_stop = None
                self._thread_stop.clear()
                self._supervisor_tasks.clear()
                self._active_calls.clear()
                for state in self._states.values():
                    state.client = None
                    state.tools = []
                    state.ready = False
                    state.status = "stopped"
                    state.ready_event.set()
                self._rebuild_tools_locked()

    # ------------------------------------------------------------------- tools

    def refresh_tools(self) -> None:
        with self._state_lock:
            self._rebuild_tools_locked()

    def _rebuild_tools_locked(self) -> None:
        tool_map: dict[str, tuple[str, str]] = {}
        schemas: dict[str, dict] = {}
        openai_tools: list[dict] = []
        metadata: list[dict] = []
        used: set[str] = set()
        for state in self._states.values():
            if not self._connected(state):
                continue
            for tool in state.tools:
                base = f"mcp_{_sanitize(state.config.name)}_{_sanitize(tool.name)}"
                name = base[:_MAX_NAME_LEN]
                counter = 1
                while name in used:
                    suffix = f"_{counter}"
                    name = base[: _MAX_NAME_LEN - len(suffix)] + suffix
                    counter += 1
                used.add(name)
                schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
                schema = dict(schema)
                schema.setdefault("type", "object")
                schema.setdefault("properties", {})
                description = (tool.description or "").strip()[:1024]
                openai_schema = {"type": "function", "function": {
                    "name": name, "description": description, "parameters": schema,
                }}
                annotations = getattr(tool, "annotations", None)
                if annotations is not None and not isinstance(annotations, dict):
                    if hasattr(annotations, "model_dump"):
                        annotations = annotations.model_dump(exclude_none=True)
                    elif hasattr(annotations, "__dict__"):
                        annotations = vars(annotations)
                    else:
                        annotations = {}
                openai_tools.append(openai_schema)
                metadata.append({
                    "name": name,
                    "server": state.config.name,
                    "description": description,
                    "title": getattr(tool, "title", None) or "",
                    "parameters": schema.get("properties") or {},
                    "required": schema.get("required") or [],
                    "annotations": dict(annotations or {}),
                })
                tool_map[name] = (state.config.name, tool.name)
                schemas[name] = schema
        # Publish one consistent generation of all three registries.
        self._tool_map = tool_map
        self._schemas = schemas
        self._openai_tools = openai_tools
        self._tool_metadata = metadata

    def _rebuild_tools(self) -> None:
        self.refresh_tools()

    @property
    def openai_tools(self) -> list[dict]:
        with self._state_lock:
            return list(self._openai_tools)

    @property
    def tool_metadata(self) -> list[dict]:
        """Compact MCP metadata for discovery, including annotations and titles."""
        with self._state_lock:
            return [dict(item) for item in self._tool_metadata]

    @property
    def tool_map(self) -> dict[str, tuple[str, str]]:
        with self._state_lock:
            return dict(self._tool_map)

    def summary(self) -> list[tuple[str, str, int]]:
        with self._state_lock:
            rows = []
            for cfg in self._servers:
                state = self._states.get(cfg.name)
                if state is None:
                    rows.append((cfg.name, "not started", 0))
                else:
                    status = state.status
                    if status != "connected":
                        status = state.error or status
                    rows.append((cfg.name, status, len(state.tools)))
            return rows

    # ----------------------------------------------------------------- calling

    @staticmethod
    def _connected(state: ServerState) -> bool:
        return bool(
            state.client is not None
            and getattr(state, "status", "connected") == "connected"
        )

    def _lease(self, exposed_name: str) -> _Lease | str:
        with self._state_lock:
            key = self._tool_map.get(exposed_name)
            if key is None:
                return f"ERROR: unknown or unavailable tool {exposed_name!r}"
            server_name, tool_name = key
            state = self._states.get(server_name)
            if (
                state is None
                or not self._connected(state)
                or self._loop is None
                or self._thread_stop.is_set()
            ):
                return f"ERROR: MCP server {server_name!r} is not connected"
            return _Lease(
                state, state.client, getattr(state, "generation", 0),
                self._loop, tool_name,
            )

    def validate_arguments(self, exposed_name: str, arguments: dict) -> str:
        with self._state_lock:
            schema = self._schemas.get(exposed_name)
        if schema is None:
            return f"unknown or unavailable tool {exposed_name!r}"
        try:
            import jsonschema
            jsonschema.validate(arguments, schema)
            return ""
        except ImportError:
            required = schema.get("required") or []
            missing = [key for key in required if key not in arguments]
            return f"missing required properties: {', '.join(missing)}" if missing else ""
        except Exception as exc:
            return str(exc).splitlines()[0]

    def github_publisher(self):
        """Bind local uploads to one verified hosted GitHub connection, even across reconnects."""
        required = {'get_commit', 'push_files', 'get_file_contents'}
        with self._state_lock:
            for state in self._states.values():
                cfg = state.config
                if cfg.command or cfg.url.rstrip('/') != 'https://api.githubcopilot.com/mcp':
                    continue
                leases = {tool: self._lease(key) for key, (server, tool) in self._tool_map.items()
                          if server == cfg.name and tool in required}
                if leases.keys() == required and all(isinstance(v, _Lease) for v in leases.values()):
                    return lambda tool, args: self._call_lease(leases[tool], args)
        return None

    def call(self, exposed_name: str, arguments: dict) -> str:
        return self._call_lease(self._lease(exposed_name), arguments)

    def _call_lease(self, lease: _Lease | str, arguments: dict) -> str:
        if isinstance(lease, str):
            return lease
        state, client, generation, loop = lease.state, lease.client, lease.generation, lease.loop
        tool_name = lease.tool_name

        async def _run():
            task = asyncio.current_task()
            assert task is not None
            key = id(client)
            with self._state_lock:
                if (
                    self._thread_stop.is_set()
                    or not self._is_current(state, generation)
                    or state.client is not client
                ):
                    raise ConnectionError("MCP connection changed before the tool call started")
                self._active_calls.setdefault(key, set()).add(task)
            try:
                with self._state_lock:
                    supports_timeout = self._call_accepts_timeout.get(key)
                    if supports_timeout is None:
                        try:
                            supports_timeout = (
                                "read_timeout_seconds"
                                in inspect.signature(client.call_tool).parameters
                            )
                        except (TypeError, ValueError):
                            supports_timeout = False
                        self._call_accepts_timeout[key] = supports_timeout
                kwargs = {"read_timeout_seconds": self._call_timeout} if supports_timeout else {}
                return await client.call_tool(tool_name, arguments, **kwargs)
            finally:
                with self._state_lock:
                    tasks = self._active_calls.get(key)
                    if tasks is not None:
                        tasks.discard(task)
                        if not tasks:
                            self._active_calls.pop(key, None)

        future = None
        try:
            cancellation.check()
            future = asyncio.run_coroutine_threadsafe(_run(), loop)
            deadline = time.monotonic() + self._call_timeout + 1
            while True:
                cancellation.check()
                remaining = max(0, deadline - time.monotonic())
                try:
                    result = future.result(timeout=min(0.2, remaining) if cancellation.current.get() else remaining)
                    break
                except FutureTimeout:
                    if future.done() or time.monotonic() >= deadline:
                        raise
        except cancellation.Stopped:
            if future is not None:
                future.cancel()
            raise
        except FutureTimeout:
            if future is not None:
                future.cancel()
            self._invalidate_call(state, generation, client, "tool call timed out; outcome is unknown")
            return f"ERROR: MCP tool call timed out after {self._call_timeout:.0f}s and was cancelled; outcome is unknown"
        except asyncio.CancelledError:
            return "ERROR: MCP tool call was cancelled; outcome is unknown"
        except Exception as exc:
            if self._is_application_error(exc):
                return f"ERROR: {type(exc).__name__}: {exc}"
            self._invalidate_call(state, generation, client, f"{type(exc).__name__}: {exc}")
            return f"ERROR: {type(exc).__name__}: {exc}; outcome is unknown, not retried"
        return self._result_text(result)

    @staticmethod
    def _is_application_error(exc: Exception) -> bool:
        """True for server/application responses that do not justify reconnect."""
        try:
            from mcp.shared.exceptions import MCPError
        except ImportError:
            return False
        return isinstance(exc, MCPError)

    def _invalidate_call(self, state: ServerState, generation: int, client: Any, error: str) -> None:
        """Invalidate a failed call's connection and wake its supervisor."""
        with self._state_lock:
            if not self._is_current(state, generation) or state.client is not client:
                return
            state.error = error
            state.status = "disconnected"
            state.client = None
            state.tools = []
            self._rebuild_tools_locked()
            # Only the supervisor closes its client. Waking it also cancels an
            # in-flight health probe, so a failed call cannot leave it stuck.
            wake_event = getattr(state, "wake_event", None)
            loop = self._loop
            if wake_event is not None and loop is not None:
                try:
                    loop.call_soon_threadsafe(wake_event.set)
                except RuntimeError:
                    pass

    @staticmethod
    def _result_text(result: Any) -> str:
        parts: list[str] = []
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if isinstance(text, str):
                parts.append(text)
            else:
                kind = getattr(block, "type", None) or type(block).__name__
                parts.append(f"[{kind} content]")
        structured = getattr(result, "structured_content", None)
        if structured and not parts:
            parts.append(json.dumps(structured, ensure_ascii=False)[:_MAX_RESULT_CHARS])
        text = "\n".join(parts) if parts else "(empty result)"
        if getattr(result, "is_error", False):
            text = "ERROR: " + text
        if len(text) > _MAX_RESULT_CHARS:
            text = text[:_MAX_RESULT_CHARS] + "\n... [truncated]"
        return text
