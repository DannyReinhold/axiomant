"""Tests for the in-session configuration feature: the comment-preserving
TOML editor and the settings schema/persistence layer.

Run with:  python -m pytest   (no LLM or network required)
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from axiomant import config_io  # noqa: E402
from axiomant.config import AppConfig, MCPServerConfig, load_config  # noqa: E402
from axiomant.toml_edit import TomlEditor, _extract_scalar  # noqa: E402

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


# ---------------------------------------------------------------- toml_edit


SAMPLE = """\
# Axiomant configuration
# ----------------------

[llm]
# Any OpenAI-compatible endpoint:
base_url = "http://localhost:12345/v1"
model = ""                  # empty = first model reported
temperature = 0.7

[powershell]
enabled = true
shell = "powershell"        # or "pwsh" (PowerShell 7+)

[ui]
markdown = true
"""


def test_set_key_replaces_existing_and_preserves_comments():
    ed = TomlEditor(SAMPLE)
    ed.set_key("llm", "base_url", '"http://new/v1"')
    ed.set_key("llm", "temperature", "0.9")
    out = ed.text()
    assert 'base_url = "http://new/v1"' in out
    assert "temperature = 0.9" in out
    # everything else untouched
    assert "# Any OpenAI-compatible endpoint:" in out
    assert '# empty = first model reported' in out
    assert 'shell = "powershell"' in out
    assert out.count("base_url") == 1


def test_set_key_inserts_missing_key_below_section_header():
    ed = TomlEditor(SAMPLE)
    ed.set_key("powershell", "timeout", "60.0")
    out = ed.text()
    assert "timeout = 60.0" in out
    idx = out.index("[powershell]")
    assert out.index("timeout = 60.0") > idx
    assert "enabled = true" in out


def test_set_key_creates_missing_section():
    ed = TomlEditor(SAMPLE)
    ed.set_key("options", "store_thinking", "false")
    out = ed.text()
    assert "[options]" in out
    assert "store_thinking = false" in out
    data = tomllib.loads(out)
    assert data["options"]["store_thinking"] is False
    assert data["llm"]["base_url"] == "http://localhost:12345/v1"


def test_unset_key_removes_only_that_line():
    ed = TomlEditor(SAMPLE)
    assert ed.unset_key("llm", "model") is True
    out = ed.text()
    assert "model" not in out
    assert 'base_url = "http://localhost:12345/v1"' in out
    assert ed.unset_key("llm", "nope") is False
    assert ed.unset_key("nosuch", "model") is False


def test_set_key_replaces_multiline_string_value():
    text = (
        '[llm]\nsystem_prompt = """line one\nline two"""\ntemperature = 0.5\n'
    )
    ed = TomlEditor(text)
    ed.set_key("llm", "system_prompt", '"replaced"')
    out = ed.text()
    assert "line one" not in out and "line two" not in out
    assert 'system_prompt = "replaced"' in out
    assert "temperature = 0.5" in out


def test_multiline_value_of_other_key_is_skipped_not_confused():
    text = (
        '[llm]\nsystem_prompt = """\nkey = "decoy"\n"""\nmodel = "real"\n'
    )
    ed = TomlEditor(text)
    ed.set_key("llm", "model", '"changed"')
    out = ed.text()
    assert 'model = "changed"' in out
    assert 'key = "decoy"' in out  # inside the string, untouched
    data = tomllib.loads(out)
    assert data["llm"]["model"] == "changed"
    # TOML trims the newline directly after the opening delimiter\n    assert data["llm"]["system_prompt"] == 'key = "decoy"\n'


def test_append_and_remove_array_table():
    text = (
        '[[mcp.servers]]\nname = "a"\ncommand = "npx"\n\n'
        '[[mcp.servers]]\nname = "b"\nurl = "http://x/mcp"\n'
    )
    ed = TomlEditor(text)
    ed.append_array_table("mcp.servers", [("name", '"c"'), ("url", '"http://y/mcp"')])
    ed.append_array_table("mcp.servers", [("name", '"d"'), ("command", '"node"')])
    out = ed.text()
    assert 'name = "c"' in out and 'name = "d"' in out
    assert ed.remove_array_table("mcp.servers", "name", "b") is True
    out = ed.text()
    assert 'url = "http://x/mcp"' not in out
    assert 'name = "a"' in out and 'name = "c"' in out and 'name = "d"' in out
    assert ed.remove_array_table("mcp.servers", "name", "zzz") is False
    data = tomllib.loads(out)
    assert [s["name"] for s in data["mcp"]["servers"]] == ["a", "c", "d"]


def test_set_in_array_table():
    text = '[[mcp.servers]]\nname = "gh"\nurl = "http://x"\nenabled = true\n'
    ed = TomlEditor(text)
    assert ed.set_in_array_table("mcp.servers", "enabled", "false", "name", "gh") is True
    out = ed.text()
    assert "enabled = false" in out
    data = tomllib.loads(out)
    assert data["mcp"]["servers"][0]["enabled"] is False
    # missing block -> False
    assert ed.set_in_array_table("mcp.servers", "enabled", "true", "name", "nope") is False


def test_extract_scalar():
    assert _extract_scalar('"hello"') == "hello"
    assert _extract_scalar('"a\\"b"') == 'a"b'
    assert _extract_scalar("true  # comment") == "true"
    assert _extract_scalar("0.7") == "0.7"


# ---------------------------------------------------------------- config_io


def _isolated_load(monkeypatch, tmp_path, args_config: Path):
    for var in ("AXIOMANT_BASE_URL", "OPENAI_BASE_URL", "AXIOMANT_MODEL",
                "AXIOMANT_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "home"))
    args = type("A", (), {"config": str(args_config)})()
    return load_config(args)


def test_find_setting_and_keys():
    assert config_io.find_setting("llm.temperature") is not None
    assert config_io.find_setting("LLM.TEMPERATURE") is not None  # case-insensitive
    assert config_io.find_setting("llm.nope") is None
    assert "llm.base_url" in config_io.setting_keys()
    # every key maps to a real attribute on its target
    cfg = AppConfig()
    for spec in config_io.SETTINGS:
        assert hasattr(config_io._target(cfg, spec.section), spec.attr)


def test_coerce_types():
    spec = config_io.find_setting("llm.temperature")
    assert config_io.coerce(spec, " 0.9 ") == 0.9
    spec = config_io.find_setting("shell.confirm")
    assert config_io.find_setting("powershell.confirm") is spec  # legacy alias
    assert config_io.coerce(spec, "yes") is True
    assert config_io.coerce(spec, "OFF") is False
    spec = config_io.find_setting("llm.max_tokens")
    assert config_io.coerce(spec, "4096") == 4096
    with pytest.raises(ValueError):
        config_io.coerce(config_io.find_setting("llm.max_tokens"), "abc")
    with pytest.raises(ValueError):
        config_io.coerce(config_io.find_setting("shell.confirm"), "maybe")


def test_apply_setting_live_and_validation():
    cfg = AppConfig()
    assert config_io.apply_setting(cfg, "llm.temperature", "0.9") == 0.9
    assert cfg.llm.temperature == 0.9
    assert config_io.apply_setting(cfg, "options.store_thinking", "false") is False
    assert cfg.store_thinking is False
    assert config_io.apply_setting(cfg, "mcp.connect_timeout", "10") == 10.0
    assert cfg.mcp_connect_timeout == 10.0
    with pytest.raises(ValueError):
        config_io.apply_setting(cfg, "llm.base_url", "not-a-url")
    assert config_io.apply_setting(cfg, "shell.command", "zsh") == "zsh"
    assert cfg.shell.shell == "zsh"
    with pytest.raises(ValueError):
        config_io.apply_setting(cfg, "shell.command", "not-a-shell")
    with pytest.raises(ValueError):
        config_io.apply_setting(cfg, "llm.max_tool_rounds", "0")
    with pytest.raises(ValueError):
        config_io.apply_setting(cfg, "llm.nope", "1")
    # the live config was not modified by the rejected calls
    assert cfg.llm.temperature == 0.9


def test_get_setting():
    cfg = AppConfig()
    assert config_io.get_setting(cfg, "ui.markdown") is True
    with pytest.raises(ValueError):
        config_io.get_setting(cfg, "nope.nope")


def test_save_setting_roundtrip_preserves_comments(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(SAMPLE, encoding="utf-8")
    spec = config_io.find_setting("llm.temperature")
    config_io.save_setting(cfg_file, spec, 0.9)
    out = cfg_file.read_text(encoding="utf-8")
    assert "temperature = 0.9" in out
    assert "# Any OpenAI-compatible endpoint:" in out  # comment preserved
    cfg = _isolated_load(monkeypatch, tmp_path, cfg_file)
    assert cfg.llm.temperature == 0.9
    assert cfg.llm.base_url == "http://localhost:12345/v1"


def test_save_setting_to_missing_file_creates_it(tmp_path, monkeypatch):
    cfg_file = tmp_path / "sub" / "config.toml"
    spec = config_io.find_setting("ui.markdown")
    config_io.save_setting(cfg_file, spec, False)
    assert cfg_file.is_file()
    cfg = _isolated_load(monkeypatch, tmp_path, cfg_file)
    assert cfg.ui.markdown is False


def test_save_setting_string_escaping(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("", encoding="utf-8")
    spec = config_io.find_setting("llm.system_prompt")
    tricky = 'say "hi" and \\ bye\nnext line'
    config_io.save_setting(cfg_file, spec, tricky)
    data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
    assert data["llm"]["system_prompt"] == tricky


def test_mcp_server_file_roundtrip(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("[llm]\nbase_url = \"http://x/v1\"\n", encoding="utf-8")
    server = MCPServerConfig(
        name="gh", command="npx", args=["-y", "server-gh"], env={"TOKEN": "t"},
    )
    config_io.add_mcp_server_to_file(cfg_file, server)
    cfg = _isolated_load(monkeypatch, tmp_path, cfg_file)
    assert len(cfg.mcp_servers) == 1
    s = cfg.mcp_servers[0]
    assert (s.name, s.command, s.args, s.env, s.enabled) == ("gh", "npx", ["-y", "server-gh"], {"TOKEN": "t"}, True)

    # toggle + remove
    assert config_io.set_mcp_server_enabled(cfg_file, "gh", False) is True
    cfg = _isolated_load(monkeypatch, tmp_path, cfg_file)
    assert cfg.mcp_servers[0].enabled is False
    assert config_io.remove_mcp_server_from_file(cfg_file, "gh") is True
    cfg = _isolated_load(monkeypatch, tmp_path, cfg_file)
    assert cfg.mcp_servers == []
    assert config_io.remove_mcp_server_from_file(cfg_file, "gh") is False


def test_mcp_env_var_expansion_survives(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("", encoding="utf-8")
    server = MCPServerConfig(
        name="remote", url="http://x/mcp",
        headers={"Authorization": "Bearer ${MY_TOKEN}"},
    )
    config_io.add_mcp_server_to_file(cfg_file, server)
    # the raw ${VAR} reference is written to the file ...
    assert "${MY_TOKEN}" in cfg_file.read_text(encoding="utf-8")
    # ... and expanded when the config is loaded
    monkeypatch.setenv("MY_TOKEN", "secret123")
    cfg = _isolated_load(monkeypatch, tmp_path, cfg_file)
    assert cfg.mcp_servers[0].headers["Authorization"] == "Bearer secret123"


def test_serialize_value():
    assert config_io.serialize_value(True) == "true"
    assert config_io.serialize_value(3) == "3"
    assert config_io.serialize_value(0.9) == "0.9"
    assert config_io.serialize_value("a\"b") == '"a\\"b"'
    assert config_io.toml_list(["x", "y"]) == '["x", "y"]'
    assert config_io.toml_inline_table({"K": "v"}) == '{K = "v"}'




def test_readable_output_settings_apply_validate_and_save(tmp_path):
    cfg = AppConfig()
    assert config_io.apply_setting(cfg, "ui.fold_thinking", "true") is True
    assert cfg.ui.fold_thinking is True
    assert config_io.apply_setting(cfg, "ui.live_answer_lines", "20") == 20
    assert cfg.ui.live_answer_lines == 20
    assert config_io.apply_setting(cfg, "ui.live_answer_lines", "0") == 0
    with pytest.raises(ValueError, match="live_answer_lines"):
        config_io.apply_setting(cfg, "ui.live_answer_lines", "2")

    path = tmp_path / "config.toml"
    path.write_text("[ui]\nshow_thinking = true\n", encoding="utf-8")
    config_io.save_setting(path, config_io.find_setting("ui.fold_thinking"), True)
    config_io.save_setting(path, config_io.find_setting("ui.live_answer_lines"), 12)
    text = path.read_text(encoding="utf-8")
    assert "fold_thinking = true" in text
    assert "live_answer_lines = 12" in text
    assert "show_thinking = true" in text
