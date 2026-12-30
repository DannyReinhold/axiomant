"""The CI suite must fail fast if a test uses a real HTTP transport."""

import httpx
import pytest


def test_real_http_transport_is_blocked_by_default():
    with httpx.Client(base_url="http://127.0.0.1:12345") as client:
        with pytest.raises(AssertionError, match="Network access is forbidden"):
            client.get("/v1/chat/completions")


def test_mock_transport_remains_available():
    def handler(request):
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert client.get("http://provider.invalid/v1/models").json() == {"ok": True}


@pytest.mark.allow_network
def test_loopback_remains_available_for_local_test_servers():
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
