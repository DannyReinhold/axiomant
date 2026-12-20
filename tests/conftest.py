"""Global test isolation: never write into the developer's real Axiomant home."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_axiomant_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "axiomant-home"))
    monkeypatch.delenv("AXIOMANT_CONFIG", raising=False)
    monkeypatch.delenv("AXIOMANT_MODELS", raising=False)
