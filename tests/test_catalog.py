"""Tests for the model catalog: loading, resolution, selection persistence.

Run with:  python -m pytest   (or .venv/Scripts/python -m pytest)
No LLM or network required.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from axiomant import catalog  # noqa: E402
from axiomant.catalog import ModelSpec, apply_spec, load_catalog, resolve_model  # noqa: E402
from axiomant.config import LLMConfig, load_config  # noqa: E402


@pytest.fixture
def clean_home(monkeypatch, tmp_path):
    """Isolated AXIOMANT_HOME with all model-related env vars removed."""
    for var in (
        "AXIOMANT_HOME", "AXIOMANT_MODELS", "AXIOMANT_BASE_URL", "AXIOMANT_MODEL",
        "AXIOMANT_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path))
    return tmp_path


# ---------------------------------------------------------------- shipped catalog


def test_shipped_catalog_parses():
    cat = load_catalog()
    assert len(cat) >= 10
    assert any(m.provider == "local" for m in cat)
    assert all(m.id for m in cat)
    # the local entry points at a localhost endpoint and declares a context
    local = next(m for m in cat if m.provider == "local")
    assert local.base_url.startswith("http://localhost")
    assert local.context > 0


# ------------------------------------------------------------------- resolution


def test_resolve_by_index_id_and_short_id():
    cat = load_catalog()
    assert resolve_model(cat, "1").id == cat[0].id
    assert resolve_model(cat, cat[0].id).id == cat[0].id
    # the part after the provider slash works too: "gpt-4o" -> "openai/gpt-4o"
    assert resolve_model(cat, "gpt-4o").id == "openai/gpt-4o"


def test_resolve_prefix_name_and_errors():
    cat = load_catalog()
    assert resolve_model(cat, "claude-3.5").id == "anthropic/claude-3.5-sonnet"
    with pytest.raises(ValueError):
        resolve_model(cat, "no-such-model-xyz")
    with pytest.raises(ValueError):
        resolve_model(cat, "99")          # index out of range
    with pytest.raises(ValueError):
        resolve_model(cat, "")            # empty selector


# ------------------------------------------------------------ selection state


def test_state_roundtrip(clean_home):
    assert catalog.load_selected_id() == ""
    catalog.save_selected_id("openai/gpt-4o")
    assert catalog.load_selected_id() == "openai/gpt-4o"


def test_selected_becomes_default(clean_home):
    catalog.save_selected_id("google/gemini-2.0-flash-001")
    cfg = load_config(type("A", (), {"config": None})())
    assert cfg.selected is not None
    assert cfg.selected.id == "google/gemini-2.0-flash-001"
    assert cfg.llm.model == "google/gemini-2.0-flash-001"
    assert cfg.llm.base_url == "https://openrouter.ai/api/v1"


def test_cli_flag_wins_over_selection(clean_home):
    catalog.save_selected_id("google/gemini-2.0-flash-001")
    args = type("A", (), {
        "config": None, "base_url": "http://override/v1", "model": "override-model",
        "api_key": None, "system": None,
    })()
    cfg = load_config(args)
    assert cfg.llm.model == "override-model"
    assert cfg.llm.base_url == "http://override/v1"


def test_selection_id_unknown_falls_back(clean_home):
    catalog.save_selected_id("does/not-exist")
    cfg = load_config(type("A", (), {"config": None})())
    assert cfg.selected is None  # unresolvable id is ignored, not fatal


# ------------------------------------------------------------- user overlay


def test_user_catalog_overrides(clean_home, tmp_path):
    user = tmp_path / "models.toml"
    user.write_text(
        '[[models]]\n'
        'id = "openai/gpt-4o"\n'
        'provider = "openrouter"\n'
        'name = "GPT-4o (custom)"\n'
        'context = 999\n'
        'base_url = "https://openrouter.ai/api/v1"\n',
        encoding="utf-8",
    )
    cat = load_catalog(user=user)
    gpt = next(m for m in cat if m.id == "openai/gpt-4o")
    assert gpt.name == "GPT-4o (custom)"
    assert gpt.context == 999
    # shipped entries are still present
    assert len(cat) >= 12


# ------------------------------------------------------------------- BOM


def test_config_with_bom_parses(clean_home):
    """A config.toml written by a Windows editor (with BOM) must still load."""
    cfg_file = clean_home / "config.toml"
    cfg_file.write_bytes(
        b"\xef\xbb\xbf[llm]\nbase_url = \"http://bom/v1\"\nmodel = \"bom-model\"\n"
    )
    cfg = load_config(type("A", (), {"config": str(cfg_file), "base_url": None, "model": None})())
    assert cfg.llm.base_url == "http://bom/v1"
    assert cfg.llm.model == "bom-model"


def test_catalog_with_bom_parses(clean_home):
    user = clean_home / "models.toml"
    user.write_bytes(
        b"\xef\xbb\xbf[[models]]\nid = \"bom-model\"\nprovider = \"local\"\ncontext = 4096\n"
    )
    cat = load_catalog(user=user)
    assert any(m.id == "bom-model" for m in cat)


# ---------------------------------------------------------------- apply_spec


def test_apply_spec_mutates_llm_config():
    llm = LLMConfig(base_url="http://old/v1", model="old", api_key="keep")
    spec = ModelSpec(id="new-model", base_url="http://new/v1", provider="local")
    apply_spec(llm, spec)
    assert llm.model == "new-model"
    assert llm.base_url == "http://new/v1"
    assert llm.api_key == ""  # key comes from the spec, even if empty


def test_missing_key_warning():
    from axiomant.catalog import missing_key_warning

    spec = ModelSpec(id="x", provider="p")  # no key declared -> no warning
    assert missing_key_warning(spec) == ""
    spec2 = ModelSpec(id="x", provider="p", api_key_env="DEFINITELY_MISSING_KEY_XYZ")
    assert "DEFINITELY_MISSING_KEY_XYZ" in missing_key_warning(spec2)

# ------------------------------------------------- key precedence regressions


def test_generic_openai_key_does_not_override_catalog_spec_key(clean_home, monkeypatch):
    """Regression: OPENAI_API_KEY used to clobber the key a selected catalog
    model resolves from its own api_key_env (e.g. OPENROUTER_API_KEY),
    causing 401s against the model's actual provider."""
    monkeypatch.setenv("OPENAI_API_KEY", "generic-openai-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    catalog.save_selected_id("mistralai/mistral-5-nano")

    cfg = load_config(None)
    assert cfg.llm.base_url == "https://openrouter.ai/api/v1"
    assert cfg.llm.model == "mistralai/mistral-5-nano"
    assert cfg.llm.api_key == "openrouter-key"


def test_axiomant_api_key_still_overrides_catalog_spec(clean_home, monkeypatch):
    """The explicit AXIOMANT_* override keeps winning over the spec."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setenv("AXIOMANT_API_KEY", "explicit-axiomant-key")
    catalog.save_selected_id("mistralai/mistral-5-nano")

    cfg = load_config(None)
    assert cfg.llm.api_key == "explicit-axiomant-key"


def test_generic_openai_key_still_applies_without_selection(clean_home, monkeypatch):
    """Without a saved catalog selection the generic fallback still works."""
    monkeypatch.setenv("OPENAI_API_KEY", "generic-openai-key")

    cfg = load_config(None)
    assert cfg.llm.api_key == "generic-openai-key"


def test_generic_key_survives_spec_with_unresolvable_key_env(clean_home, monkeypatch):
    """A spec whose api_key_env is unset must not wipe the generic key."""
    monkeypatch.setenv("OPENAI_API_KEY", "generic-openai-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    catalog.save_selected_id("mistralai/mistral-5-nano")

    cfg = load_config(None)
    assert cfg.llm.api_key == "generic-openai-key"
    assert cfg.llm.base_url == "https://openrouter.ai/api/v1"
