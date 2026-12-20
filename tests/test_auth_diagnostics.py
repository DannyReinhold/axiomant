"""Tests for auth-error diagnostics: trace recording, masking, rendering.

Run with:  python -m pytest   (no LLM or network required)
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from axiomant import catalog  # noqa: E402
from axiomant.config import LLMConfig, load_config  # noqa: E402
from axiomant.llm import LLMClient, render_auth_diagnostics  # noqa: E402

# Fake keys - long enough to exercise the masking logic.
KEY_OR = "sk-or-v1-" + "a1b2c3d4" * 8          # 73 chars, OpenRouter style
KEY_OAI = "sk-proj-" + "e5f6a7b8" * 16         # 135 chars, generic style


@pytest.fixture
def clean_env(monkeypatch):
    for var in ("AXIOMANT_API_KEY", "AXIOMANT_BASE_URL", "AXIOMANT_MODEL",
                "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENROUTER_API_KEY",
                "MISTRAL_API_KEY", "AXIOMANT_CONFIG", "AXIOMANT_MODELS"):
        monkeypatch.delenv(var, raising=False)


def test_trace_records_evaluation_order_and_winner(clean_env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY_OAI)
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY_OR)
    catalog.save_selected_id("mistralai/mistral-5-nano")

    cfg = load_config(None).llm
    stages = [e["stage"] for e in cfg.auth_trace]
    assert stages[0] == "config.toml [llm] api_key"
    assert any("OPENAI_API_KEY" in s for s in stages)
    assert any("OPENROUTER_API_KEY" in s for s in stages)
    used = [e for e in cfg.auth_trace if e["used"]]
    assert len(used) == 1
    assert "OPENROUTER_API_KEY" in used[0]["stage"]
    assert cfg.api_key == KEY_OR
    assert cfg.base_url_source == "catalog model 'mistralai/mistral-5-nano'"


def test_trace_never_contains_full_secret(clean_env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY_OAI)
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY_OR)
    catalog.save_selected_id("mistralai/mistral-5-nano")

    cfg = load_config(None).llm
    blob = " ".join(e["info"] for e in cfg.auth_trace)
    assert KEY_OR not in blob
    assert KEY_OAI not in blob


def test_renderer_shows_masked_trace_and_mismatch_hint(clean_env, monkeypatch):
    """The old broken scenario: generic key wins over the provider key."""
    monkeypatch.setenv("OPENAI_API_KEY", KEY_OAI)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    catalog.save_selected_id("mistralai/mistral-5-nano")

    cfg = load_config(None).llm
    out = render_auth_diagnostics(cfg)
    assert "OPENROUTER_API_KEY" in out       # provider-typical var listed
    assert "mismatch" in out                 # wrong key source flagged
    assert KEY_OAI not in out                # never the full secret
    assert "openrouter.ai" in out
    assert "<-- used" in out


def test_renderer_local_endpoint_hint(clean_env):
    cfg = LLMConfig(base_url="http://localhost:8081/v1", api_key="")
    out = render_auth_diagnostics(cfg)
    assert "local endpoint" in out


def test_apply_spec_appends_trace(clean_env, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY_OR)
    spec = catalog.resolve_model(catalog.load_catalog(), "mistralai/mistral-5-flash")
    llm = LLMConfig()
    catalog.apply_spec(llm, spec)
    assert llm.auth_trace and llm.auth_trace[-1]["used"] is True
    assert "mistral-5-flash" in llm.auth_trace[-1]["stage"]
    assert KEY_OR not in llm.auth_trace[-1]["info"]


def test_wrap_authentication_error_includes_diagnostics(clean_env, monkeypatch):
    openai = pytest.importorskip("openai")
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY_OR)
    catalog.save_selected_id("mistralai/mistral-5-nano")
    cfg = load_config(None).llm
    client = LLMClient(cfg)
    try:
        resp = MagicMock()
        resp.status_code = 401
        err = openai.AuthenticationError(
            "invalid api key", response=resp,
            body={"error": {"message": "invalid api key"}},
        )
        msg = str(client._wrap(err))
    finally:
        client.close()
    assert "authentication failed" in msg
    assert "Diagnostics" in msg
    assert "OPENROUTER_API_KEY" in msg
    assert KEY_OR not in msg
