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
from axiomant.config import AppConfig, LLMConfig, load_config  # noqa: E402


@pytest.fixture
def clean_home(monkeypatch, tmp_path):
    """Isolated AXIOMANT_HOME with all model-related env vars removed."""
    for var in (
        "AXIOMANT_HOME", "AXIOMANT_MODELS", "AXIOMANT_BASE_URL", "AXIOMANT_MODEL",
        "AXIOMANT_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL",
        "OPENROUTER_API_KEY",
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
    # the part after the provider slash works too: "qwen4-max" -> "qwen/qwen4-max"
    assert resolve_model(cat, "qwen4-max").id == "qwen/qwen4-max"


def test_resolve_prefix_name_and_errors():
    cat = load_catalog()
    assert resolve_model(cat, "claude-sonnet").id == "anthropic/claude-sonnet-5.6"
    with pytest.raises(ValueError):
        resolve_model(cat, "no-such-model-xyz")
    with pytest.raises(ValueError):
        resolve_model(cat, "99")          # index out of range
    with pytest.raises(ValueError):
        resolve_model(cat, "")            # empty selector


# ------------------------------------------------------------ selection state


def test_state_roundtrip(clean_home):
    assert catalog.load_selected_id() == ""
    catalog.save_selected_id("qwen/qwen4-max")
    assert catalog.load_selected_id() == "qwen/qwen4-max"


def test_selected_becomes_default(clean_home):
    catalog.save_selected_id("google/gemini-4-neon")
    cfg = load_config(type("A", (), {"config": None})())
    assert cfg.selected is not None
    assert cfg.selected.id == "google/gemini-4-neon"
    assert cfg.llm.model == "google/gemini-4-neon"
    assert cfg.llm.base_url == "https://openrouter.ai/api/v1"


def test_cli_flag_wins_over_selection(clean_home):
    catalog.save_selected_id("google/gemini-4-neon")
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
        'id = "qwen/qwen4-max"\n'
        'provider = "openrouter"\n'
        'name = "Qwen4 (custom)"\n'
        'context = 999\n'
        'base_url = "https://openrouter.ai/api/v1"\n',
        encoding="utf-8",
    )
    cat = load_catalog(user=user)
    gpt = next(m for m in cat if m.id == "qwen/qwen4-max")
    assert gpt.name == "Qwen4 (custom)"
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


def test_apply_spec_honours_max_output_budget():
    """max_output must reach llm.max_tokens: requests otherwise carry no
    output limit and compaction reserves only the 1024-token fallback."""
    llm = LLMConfig()
    spec = ModelSpec(id="local/test", max_output=4096)
    apply_spec(llm, spec)
    assert llm.max_tokens == 4096

    # explicit max_tokens wins over max_output
    llm2 = LLMConfig()
    apply_spec(llm2, ModelSpec(id="local/test", max_tokens=2048, max_output=4096))
    assert llm2.max_tokens == 2048

    # neither set -> no limit, as before
    llm3 = LLMConfig()
    apply_spec(llm3, ModelSpec(id="local/test"))
    assert llm3.max_tokens is None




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


def test_missing_hosted_provider_key_does_not_use_generic_key(clean_home, monkeypatch):
    """A missing hosted-provider key must not fall back to another provider's key."""
    monkeypatch.setenv("OPENAI_API_KEY", "generic-openai-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    catalog.save_selected_id("mistralai/mistral-5-nano")

    cfg = load_config(None)
    assert cfg.llm.api_key == ""
    assert cfg.llm.base_url == "https://openrouter.ai/api/v1"


def test_direct_openai_and_openrouter_use_their_own_keys(clean_home, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "direct-openai-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")

    direct = resolve_model(load_catalog(), "gpt-6.3-astra")
    assert direct.id == "gpt-6.3-astra"
    assert direct.provider == "openai"
    assert direct.base_url == "https://api.openai.com/v1"
    assert direct.api_key_env == "OPENAI_API_KEY"
    assert direct.resolve_api_key() == "direct-openai-key"

    catalog.save_selected_id(direct.id)
    cfg = load_config(None)
    assert cfg.llm.model == "gpt-6.3-astra"
    assert cfg.llm.base_url == "https://api.openai.com/v1"
    assert cfg.llm.api_key == "direct-openai-key"

    openrouter = resolve_model(load_catalog(), "mistralai/mistral-5-nano")
    assert openrouter.api_key_env == "OPENROUTER_API_KEY"
    assert openrouter.resolve_api_key() == "openrouter-key"
    apply_spec(cfg.llm, openrouter)
    assert cfg.llm.base_url == "https://openrouter.ai/api/v1"
    assert cfg.llm.api_key == "openrouter-key"

    apply_spec(cfg.llm, direct)
    assert cfg.llm.base_url == "https://api.openai.com/v1"
    assert cfg.llm.api_key == "direct-openai-key"


def test_direct_openai_entries_have_no_id_collisions():
    models = load_catalog()
    direct = [m for m in models if m.provider == "openai"]
    chat = [m for m in direct if m.output == "text"]
    assert {m.id for m in chat} >= {"gpt-6-luna", "gpt-6.3-astra"}
    assert {m.output for m in direct} == {"text", "image", "speech"}
    assert len({m.id for m in models}) == len(models)
    assert all(m.base_url == "https://api.openai.com/v1" for m in direct)
    assert all(m.api_key_env == "OPENAI_API_KEY" for m in direct)
    assert all(m.supports_tools and m.supports_vision for m in chat)
    assert all(m.context > 0 and m.max_output > 0 for m in chat)
    assert resolve_model(models, "qwen4-max").provider == "openrouter"


def test_hosted_provider_fallback_does_not_use_other_providers_key(monkeypatch):
    from axiomant.llm import resolve_api_key
    monkeypatch.setenv("OPENAI_API_KEY", "direct-openai-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    assert resolve_api_key(LLMConfig(base_url="https://api.openai.com/v1")) == "direct-openai-key"
    assert resolve_api_key(LLMConfig(base_url="https://openrouter.ai/api/v1")) == "openrouter-key"
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert resolve_api_key(LLMConfig(base_url="https://openrouter.ai/api/v1")) == ""
    assert resolve_api_key(LLMConfig(base_url="http://localhost:8081/v1")) == "direct-openai-key"
    assert resolve_api_key(LLMConfig(base_url="https://api.openai.com/v1", api_key="explicit")) == "explicit"


def test_explicit_vision_setting_survives_model_switch():
    llm = LLMConfig()
    llm.supports_vision = False
    llm.supports_vision_explicit = True
    apply_spec(llm, ModelSpec(id="vision-test", tags=["vision"]))
    assert llm.supports_vision is False
    assert llm.supports_vision_explicit is True


def test_openrouter_selection_and_retired_defaults(clean_home, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv('OPENAI_API_KEY', 'direct')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'router')
    catalog.save_selected_id('openai/gpt-4o')
    assert load_config().selected is None
    for key in ('qwen/qwen4-max', 'qwen/qwen4-35b-a3b', 'meta/muse-glimmer-1.5',
                'meta/muse-glimmer-30b', 'deepseek/deepseek-v4.1-flash-1214'):
        cfg = load_config(SimpleNamespace(model=key))
        assert cfg.selected.id == key and cfg.selected.supports_tools and cfg.selected.supports_vision
        assert cfg.llm.api_key == 'router' and cfg.llm.base_url == 'https://openrouter.ai/api/v1'
    for key in ('gpt-6.3-astra', 'gpt-image-2'):
        catalog.save_selected_id('openai/' + key)
        assert load_config().llm.api_key == 'router'
        assert load_config(SimpleNamespace(model=key)).llm.api_key == 'direct'


# ------------------------------------------------------------- tool profiles


def test_tool_profile_defaults_to_auto_and_parses_compact():
    assert ModelSpec(id="large").tool_profile == "auto"
    assert ModelSpec.from_dict({"id": "small", "tool_profile": " COMPACT "}).tool_profile == "compact"


def test_active_tool_profile_requires_matching_selected_catalog_model():
    from axiomant.catalog import active_tool_profile

    cfg = AppConfig()
    cfg.llm.model = "small"
    cfg.selected = ModelSpec(id="small", tool_profile="compact")
    assert active_tool_profile(cfg) == "compact"
    cfg.selected = None
    assert active_tool_profile(cfg) == "auto"
    cfg.selected = ModelSpec(id="small", tool_profile="full")
    assert active_tool_profile(cfg) == "full"
    cfg.selected = ModelSpec(id="other", tool_profile="compact")
    assert active_tool_profile(cfg) == "auto"
    cfg.selected = ModelSpec(id="small", tool_profile="auto")
    assert active_tool_profile(cfg) == "auto"
