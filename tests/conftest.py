"""Global test isolation: no real home, credentials, or external network.

The normal CI suite is intentionally offline. Provider smoke tests are a
separate opt-in suite and must be invoked explicitly, not as part of `pytest`.
"""

from __future__ import annotations

import os
import socket

import pytest


@pytest.fixture(autouse=True)
def isolated_axiomant_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "axiomant-home"))
    monkeypatch.delenv("AXIOMANT_CONFIG", raising=False)
    monkeypatch.delenv("AXIOMANT_MODELS", raising=False)
    for name in list(os.environ):
        if name.endswith('_API_KEY') or name.startswith('AXIOMANT_MCP_') or name in ('AXIOMANT_WEB_TOKEN','AXIOMANT_BACKUPS'):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def block_external_network(request, monkeypatch):
    """Block all network access unless a test explicitly opts in.

    In particular, loopback is not implicitly trusted: a test must not be able
    to call a real model at ``localhost:12345`` by accident. Local test servers
    use ``@pytest.mark.allow_network``; real-provider smoke tests use the
    separate ``AXIOMANT_RUN_LIVE_TESTS=1`` opt-in.
    """
    if (request.node.get_closest_marker("allow_network")
            or os.environ.get("AXIOMANT_RUN_LIVE_TESTS") == "1"):
        yield
        return

    def blocked_getaddrinfo(host, port, *args, **kwargs):
        raise AssertionError(
            f"Network access is forbidden in offline tests: {host!r}:{port!r}. "
            "Use a fake client or httpx.MockTransport."
        )

    def blocked_connect(self, address):
        raise AssertionError(
            f"Network access is forbidden in offline tests: {address!r}. "
            "Use a fake client or httpx.MockTransport."
        )

    def blocked_connect_ex(self, address):
        return 111  # ECONNREFUSED; callers still receive a connection error.

    # ``httpx`` may use its own async socket implementation. Patch the common
    # asyncio primitives too so an accidental provider call cannot bypass the
    # synchronous guard through ``anyio``/``httpx2``.
    import asyncio

    async def blocked_open_connection(host, port, *args, **kwargs):
        raise AssertionError(
            f"Network access is forbidden in offline tests: {host!r}:{port!r}. "
            "Use a fake client or httpx.MockTransport."
        )

    monkeypatch.setattr(socket, "getaddrinfo", blocked_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", blocked_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked_connect_ex)
    monkeypatch.setattr(asyncio, "open_connection", blocked_open_connection)
    yield
