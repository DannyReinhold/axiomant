"""Global test isolation: no real home, credentials, or provider network.

The normal CI suite is intentionally offline. Provider smoke tests are a
separate opt-in suite and must be invoked explicitly, not as part of `pytest`.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def isolated_axiomant_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "axiomant-home"))
    monkeypatch.delenv("AXIOMANT_CONFIG", raising=False)
    monkeypatch.delenv("AXIOMANT_MODELS", raising=False)
    for name in list(os.environ):
        if name.endswith('_API_KEY') or name.startswith('AXIOMANT_MCP_') or name in ('AXIOMANT_WEB_TOKEN','AXIOMANT_BACKUPS'):
            monkeypatch.delenv(name)


def _blocked_transport_error(request):
    return AssertionError(
        f"Network access is forbidden in offline tests: {request.method} {request.url}. "
        "Use a fake model client or httpx.MockTransport."
    )


@pytest.fixture(autouse=True)
def block_provider_network(request, monkeypatch):
    """Block real HTTP transports without breaking in-process test clients.

    ``TestClient`` uses a custom ASGI transport and ``socketpair`` on Windows;
    patching sockets or asyncio would break the tests themselves. Instead we
    reject only real HTTP transports. ``MockTransport`` and Starlette's custom
    transport remain available, which is exactly the intended test boundary.
    """
    if (request.node.get_closest_marker("allow_network")
            or os.environ.get("AXIOMANT_RUN_LIVE_TESTS") == "1"):
        yield
        return

    import httpx
    import httpx2

    for module in {httpx, httpx2}:
        real_sync = module.HTTPTransport.handle_request
        real_async = module.AsyncHTTPTransport.handle_async_request

        def blocked_sync(self, req, _real=real_sync):
            raise _blocked_transport_error(req)

        async def blocked_async(self, req, _real=real_async):
            raise _blocked_transport_error(req)

        monkeypatch.setattr(module.HTTPTransport, "handle_request", blocked_sync)
        monkeypatch.setattr(
            module.AsyncHTTPTransport, "handle_async_request", blocked_async
        )
    yield
