"""Persistent MCP server connections.

MCP clients are kept alive on a dedicated background thread running its own
asyncio loop, so the (synchronous) UI thread can call tools without blocking.
Supports both stdio servers (launched as subprocesses) and streamable-HTTP
servers (``url``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import time
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any

from .config import MCPServerConfig

_MAX_NAME_LEN = 64
_MAX_RESULT_CHARS = 30000


def _sanitize(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")
    return cleaned or "x"


class _HeadersTransport:
    """Streamable-HTTP MCP transport that sends custom request headers.

    ``mcp.Client`` accepts a bare URL string but offers no hook for headers, so
    authenticated remote servers - e.g. GitHub's hosted MCP endpoint, which
    requires ``Authorization: Bearer <token>`` - need this. It satisfies the
    SDK's ``Transport`` protocol: an async context manager yielding
    ``(read_stream, write_stream)``.

    The ``httpx2.AsyncClient`` is created and owned here, because the SDK only
    closes a client it created itself; a caller-supplied one is left open. The
    ``AsyncExitStack`` unwinds in reverse order, so the transport is closed
    first (it may still need the client to send the session-termination DELETE)
    and the client second.
    """

    def __init__(self, url: str, headers: dict[str, str]) -> None:
        self._url = url
        self._headers = dict(headers)
        self._stack: contextlib.AsyncExitStack | None = None

    async def __aenter__(self):
        from mcp.client.streamable_http import (
            create_mcp_http_client,
            streamable_http_client,
        )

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
    client: Any = None  # mcp Client (entered context manager)
    tools: list = field(default_factory=list)
    error: str | None = None
    ready: bool = False
    ready_event: threading.Event = field(default_factory=threading.Event)


class MCPManager:
    def __init__(self, servers: list[MCPServerConfig], call_timeout: float = 120.0):
        self._servers = [s for s in servers if s.enabled]
        self._call_timeout = call_timeout
        self._states: dict[str, ServerState] = {}
        self._tool_map: dict[str, tuple[str, str]] = {}  # exposed name -> (server, tool)
        self._openai_tools: list[dict] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._thread_stop = threading.Event()
        self._started = False

    # -------------------------------------------------------------- lifecycle

    def start(self, connect_timeout: float = 45.0) -> dict[str, ServerState]:
        """Connect all configured servers (in parallel) and wait for readiness."""
        if self._started:
            return self._states
        self._started = True
        if not self._servers:
            return self._states
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="axiomant-mcp", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + connect_timeout
        for cfg in self._servers:
            state = self._states.setdefault(cfg.name, ServerState(config=cfg))
            asyncio.run_coroutine_threadsafe(self._connect(state), self._loop)
        for cfg in self._servers:
            state = self._states[cfg.name]
            remaining = max(0.1, deadline - time.monotonic())
            state.ready_event.wait(timeout=remaining)
            if not state.ready_event.is_set():
                state.error = state.error or f"connection timed out after {connect_timeout:.0f}s"
        self._rebuild_tools()
        return self._states

    def _run_loop(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    async def _connect(self, state: ServerState) -> None:
        cfg = state.config
        client = None
        try:
            try:
                from mcp import Client
            except ImportError:  # older mcp layouts
                from mcp.client import Client
            from mcp.client.stdio import StdioServerParameters

            if cfg.url:
                target: Any = (
                    _HeadersTransport(cfg.url, cfg.headers)
                    if cfg.headers
                    else cfg.url
                )
            elif cfg.command:
                target = StdioServerParameters(
                    command=cfg.command,
                    args=list(cfg.args),
                    env=dict(cfg.env) if cfg.env else None,
                )
            else:
                raise ValueError("MCP server needs either 'command' (stdio) or 'url' (http)")
            client = Client(target)
            await client.__aenter__()
            state.client = client
            listed = await client.list_tools()
            state.tools = list(listed.tools)
            state.error = None
        except Exception as exc:
            state.error = f"{type(exc).__name__}: {exc}"
            if client is not None:
                try:
                    await client.__aexit__(exc, exc, None)
                except Exception:
                    pass
                state.client = None
        finally:
            state.ready = True
            state.ready_event.set()
        if state.client is not None:
            # Keep the connection open until the manager is stopped.
            try:
                while not self._thread_stop.is_set():
                    await asyncio.sleep(0.1)
            finally:
                try:
                    await state.client.__aexit__(None, None, None)
                except Exception:
                    pass
                state.client = None

    def stop(self) -> None:
        self._thread_stop.set()
        thread, loop = self._thread, self._loop
        if thread is None or loop is None:
            return
        time.sleep(0.3)  # let keep-alive coroutines unwind their contexts
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception:
            pass
        thread.join(timeout=2.0)

    # ------------------------------------------------------------------- tools

    def _rebuild_tools(self) -> None:
        self._tool_map = {}
        self._openai_tools = []
        used: set[str] = set()
        for state in self._states.values():
            if state.error or state.client is None:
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
                schema = tool.input_schema
                if not isinstance(schema, dict):
                    schema = {}
                schema = dict(schema)
                schema.setdefault("type", "object")
                schema.setdefault("properties", {})
                description = (tool.description or "").strip()
                if len(description) > 1024:
                    description = description[:1024]
                self._openai_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": name,
                            "description": description,
                            "parameters": schema,
                        },
                    }
                )
                self._tool_map[name] = (state.config.name, tool.name)

    @property
    def openai_tools(self) -> list[dict]:
        return list(self._openai_tools)

    @property
    def tool_map(self) -> dict[str, tuple[str, str]]:
        return dict(self._tool_map)

    def summary(self) -> list[tuple[str, str, int]]:
        """(name, status, tool_count) rows for display."""
        rows = []
        for cfg in self._servers:
            state = self._states.get(cfg.name)
            if state is None:
                rows.append((cfg.name, "not started", 0))
            elif state.error:
                rows.append((cfg.name, state.error, 0))
            else:
                rows.append((cfg.name, "connected", len(state.tools)))
        return rows

    # ----------------------------------------------------------------- calling

    def call(self, exposed_name: str, arguments: dict) -> str:
        key = self._tool_map.get(exposed_name)
        if key is None:
            return f"ERROR: unknown tool {exposed_name!r}"
        server_name, tool_name = key
        state = self._states.get(server_name)
        if state is None or state.client is None or self._loop is None:
            return f"ERROR: MCP server {server_name!r} is not connected"

        async def _run():
            return await state.client.call_tool(tool_name, arguments)

        try:
            future = asyncio.run_coroutine_threadsafe(_run(), self._loop)
            result = future.result(timeout=self._call_timeout)
        except FutureTimeout:
            return f"ERROR: MCP tool call timed out after {self._call_timeout:.0f}s"
        except Exception as exc:
            return f"ERROR: {type(exc).__name__}: {exc}"
        return self._result_text(result)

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
            text = text[:_MAX_RESULT_CHARS] + "\n… [truncated]"
        return text