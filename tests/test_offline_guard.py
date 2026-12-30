"""The CI suite must fail fast if a test accidentally uses the real network."""

import socket

import pytest


def test_external_network_is_blocked_by_default():
    with pytest.raises(AssertionError, match="Network access is forbidden"):
        socket.create_connection(("example.com", 443), timeout=0.01)


def test_loopback_is_blocked_by_default():
    # In particular, do not accidentally call a model on localhost:12345.
    with pytest.raises(AssertionError, match="Network access is forbidden"):
        socket.create_connection(("127.0.0.1", 12345), timeout=0.01)


@pytest.mark.allow_network
def test_loopback_remains_available_for_local_test_servers():
    # Only an explicitly marked local test server may use loopback.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
