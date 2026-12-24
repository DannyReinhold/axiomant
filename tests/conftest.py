"""Global test isolation: never write into the developer's real Axiomant home."""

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
