"""Unit tests for storage, config, shell tool and mcp helpers.

Run with:  python -m pytest   (or .venv/Scripts/python -m pytest)
No LLM or network required.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from axiomant.config import load_config  # noqa: E402
from axiomant.mcp_manager import _sanitize  # noqa: E402
from axiomant.powershell_tool import run_powershell  # noqa: E402
from axiomant.storage import ChatStore, messages_for_api  # noqa: E402


# ---------------------------------------------------------------- config


def test_config_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("AXIOMANT_BASE_URL", raising=False)
    monkeypatch.delenv("AXIOMANT_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("AXIOMANT_API_KEY", "")
    cfg = load_config(type("A", (), {})())
    assert cfg.llm.base_url.startswith("http")
    assert isinstance(cfg.shell.confirm, bool)


def test_config_file_precedence(tmp_path, monkeypatch):
    # Env vars beat the config file (and this machine exports them), so isolate.
    for _v in ("AXIOMANT_BASE_URL", "OPENAI_BASE_URL", "AXIOMANT_MODEL"):
        monkeypatch.delenv(_v, raising=False)
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "home"))
    cfg_file = tmp_path / "custom.toml"
    cfg_file.write_text(
        '[llm]\nbase_url = "http://from-file/v1"\nmodel = "file-model"\n', encoding="utf-8"
    )
    args = type("A", (), {"config": str(cfg_file), "base_url": None, "model": None})()
    cfg = load_config(args)
    assert cfg.llm.base_url == "http://from-file/v1"
    assert cfg.llm.model == "file-model"


def test_config_cli_overrides_file(tmp_path, monkeypatch):
    cfg_file = tmp_path / "custom.toml"
    cfg_file.write_text('[llm]\nbase_url = "http://from-file/v1"\n', encoding="utf-8")
    monkeypatch.setenv("AXIOMANT_BASE_URL", "http://from-env/v1")
    args = type(
        "A", (), {"config": str(cfg_file), "base_url": "http://from-cli/v1", "model": None}
    )()
    cfg = load_config(args)
    assert cfg.llm.base_url == "http://from-cli/v1"


def test_config_invalid_base_url(tmp_path, monkeypatch):
    for _v in ("AXIOMANT_BASE_URL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(_v, raising=False)
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "home"))
    cfg_file = tmp_path / "custom.toml"
    cfg_file.write_text('[llm]\nbase_url = "not-a-url"\n', encoding="utf-8")
    args = type("A", (), {"config": str(cfg_file), "base_url": None, "model": None})()
    with pytest.raises(ValueError):
        load_config(args)


# ---------------------------------------------------------------- storage


def _store(tmp_path) -> ChatStore:
    return ChatStore(tmp_path / "chats")


def test_chat_crud(tmp_path):
    store = _store(tmp_path)
    chat = store.create(title="hello", model="m1")
    assert chat.id and chat.messages == []
    chat.messages.append({"role": "user", "content": "hi"})
    store.save(chat)

    assert [c.id for c in store.list()] == [chat.id]
    fetched = store.get(chat.id)
    assert fetched is not None and fetched.title == "hello"

    store.rename(chat.id, "renamed")
    assert store.get(chat.id).title == "renamed"
    assert store.get("renamed").id == chat.id

    store.delete(chat.id)
    assert store.get(chat.id) is None


def test_chat_prefix_and_title_resolution(tmp_path):
    store = _store(tmp_path)
    a = store.create(title="Alpha Chat")
    b = store.create(title="Beta")
    assert store.get(a.id[:3]).id == a.id  # id prefix
    assert store.get("alpha").id == a.id  # unique title prefix
    assert store.get("Alpha Chat").id == a.id  # exact title
    assert store.get("zzz") is None  # no match -> None
    assert store.get("Beta").id == b.id  # exact title still wins
    store.create(title="Gamma")
    store.create(title="Gamma Ray")
    with pytest.raises(ValueError):
        store.get("gamm")  # ambiguous prefix: both "Gamma" and "Gamma Ray" match
    assert store.get("gamma ray").title == "Gamma Ray"  # exact wins over prefix


def test_latest(tmp_path):
    store = _store(tmp_path)
    assert store.latest() is None
    store.create(title="first")
    time.sleep(0.01)
    second = store.create(title="second")
    time.sleep(0.01)
    store.save(second)  # bump updated_at
    assert store.latest().id == second.id


def test_messages_for_api_strips_display_fields_and_dangling_calls():
    msgs = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": None, "thinking": "secret", "interrupted": True,
         "tool_calls": [{"id": "c1", "function": {"name": "x", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "done"},
        {"role": "assistant", "content": "answer"},
    ]
    api = messages_for_api(msgs)
    assert all("thinking" not in m and "interrupted" not in m for m in api)
    assert api[1]["tool_calls"][0]["id"] == "c1"
    # a trailing assistant message whose tool calls never executed gets an explicit error result
    msgs.append({"role": "assistant", "content": None,
                 "tool_calls": [{"id": "c2", "function": {"name": "y", "arguments": "{}"}}]})
    api = messages_for_api(msgs)
    assert api[-1]["role"] == "tool" and api[-1]["tool_call_id"] == "c2"
    assert "interrupted" in api[-1]["content"]


def test_markdown_export(tmp_path):
    from axiomant.storage import chat_to_markdown

    store = _store(tmp_path)
    chat = store.create(title="Export Test", model="m")
    chat.messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello", "thinking": "hm"},
        {"role": "user", "content": "bye"},
    ]
    md = chat_to_markdown(chat)
    assert "# Export Test" in md
    assert "## \U0001f9d1 User" in md and "## \U0001f916 Assistant" in md
    assert "hello" in md and "hm" in md
    assert md.count("## \U0001f9d1 User") == 2


# ---------------------------------------------------------------- powershell


def test_powershell_echo():
    if sys.platform != "win32":
        pytest.skip("powershell tests require Windows")
    res = run_powershell("Write-Output 'hello axiomant'")
    assert res["ok"], res
    assert "hello axiomant" in res["stdout"]
    assert res["returncode"] == 0


def test_powershell_exit_code_and_stderr():
    if sys.platform != "win32":
        pytest.skip("powershell tests require Windows")
    res = run_powershell("Write-Error 'boom'; exit 3")
    assert not res["ok"]
    assert res["returncode"] == 3
    assert "boom" in res["stderr"]


def test_powershell_timeout():
    if sys.platform != "win32":
        pytest.skip("powershell tests require Windows")
    res = run_powershell("Start-Sleep -Seconds 10", timeout=1)
    assert res["timed_out"]
    assert res["returncode"] == -1


def test_powershell_truncation():
    if sys.platform != "win32":
        pytest.skip("powershell tests require Windows")
    res = run_powershell("'x' * 50000", max_output_chars=100)
    assert res["truncated"]
    assert len(res["stdout"]) < 1000


# ---------------------------------------------------------------- shell tool


def test_shell_tool_name_and_schema():
    from axiomant.shell_tool import build_tool_schema, default_shell, tool_name

    expected = "powershell" if sys.platform == "win32" else "bash"
    assert default_shell() == expected
    assert tool_name("") == expected
    assert tool_name("pwsh") == "powershell"
    assert tool_name("zsh") == "zsh"
    schema = build_tool_schema("")
    assert schema["function"]["name"] == expected
    assert "command" in schema["function"]["parameters"]["properties"]


def test_run_shell_argv_dispatch(monkeypatch):
    import axiomant.shell_tool as st

    captured: list[list[str]] = []

    class FakePipe:
        def read(self, size):
            return b""
        def close(self):
            pass

    class FakeProc:
        returncode = 0
        stdout = FakePipe()
        stderr = FakePipe()
        pid = 123
        _handle = 123
        def wait(self, timeout=None):
            return 0

    def fake_popen(argv, **kwargs):
        captured.append(list(argv))
        return FakeProc()

    monkeypatch.setattr(st.subprocess, "Popen", fake_popen)
    class FakeJob:
        def assign(self, handle): pass
        def close(self): pass
    monkeypatch.setattr(st, "_WindowsJob", FakeJob)
    res = st.run_shell("echo hi", shell="bash")
    assert captured[-1][:2] == ["bash", "-lc"]
    assert res["ok"]
    res = st.run_shell("Get-Date", shell="powershell")
    assert captured[-1][0] in ("powershell", "pwsh")
    assert "-Command" in captured[-1]
    st.run_shell("x")
    assert captured[-1][0] == st.default_shell()


def test_run_shell_missing_binary(monkeypatch):
    import axiomant.shell_tool as st

    def boom(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(st.subprocess, "Popen", boom)
    res = st.run_shell("x", shell="definitely-not-a-shell")
    assert not res["ok"]
    assert "shell not found" in res["error"]


def test_config_shell_section_and_legacy_alias(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOMANT_HOME", str(tmp_path / "home"))
    args = type("A", (), {"config": None})()
    f = tmp_path / "c.toml"
    f.write_text('[shell]\ncommand = "zsh"\ntimeout = 30\n', encoding="utf-8")
    args.config = str(f)
    cfg = load_config(args)
    assert cfg.shell.shell == "zsh"
    assert cfg.shell.timeout == 30.0
    # legacy [powershell] section is still accepted; [shell] wins per key
    f.write_text(
        '[powershell]\nshell = "pwsh"\nenabled = false\ntimeout = 5\n'
        '[shell]\ntimeout = 99\n',
        encoding="utf-8",
    )
    cfg = load_config(args)
    assert cfg.shell.shell == "pwsh"
    assert cfg.shell.enabled is False
    assert cfg.shell.timeout == 99.0


# ---------------------------------------------------------------- mcp helpers


def test_sanitize_names():
    assert _sanitize("My Server!") == "My_Server"
    assert _sanitize("///") == "x"
    assert _sanitize("a-b_c") == "a-b_c"


def test_empty_chat_store_lists(tmp_path):
    store = ChatStore(tmp_path / "definitely-not-created" / "chats")
    assert store.list() == []

# ---------------------------------------------------------------- mcp headers / env


def test_mcp_headers_parsed(tmp_path):
    cfg_file = tmp_path / "mcp.toml"
    cfg_file.write_text(
        '[llm]\nbase_url = "http://x/v1"\n'
        '[[mcp.servers]]\nname = "gh"\nurl = "https://api.githubcopilot.com/mcp/"\n'
        'headers = { Authorization = "Bearer tok123" }\n',
        encoding="utf-8",
    )
    args = type("A", (), {"config": str(cfg_file)})()
    cfg = load_config(args)
    assert len(cfg.mcp_servers) == 1
    assert cfg.mcp_servers[0].headers == {"Authorization": "Bearer tok123"}


def test_mcp_env_expansion(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "secret-pat")
    cfg_file = tmp_path / "mcp.toml"
    cfg_file.write_text(
        '[llm]\nbase_url = "http://x/v1"\n'
        '[[mcp.servers]]\nname = "gh"\n'
        'headers = { Authorization = "Bearer ${GH_TOKEN}" }\n'
        'url = "https://api.githubcopilot.com/mcp/"\n',
        encoding="utf-8",
    )
    args = type("A", (), {"config": str(cfg_file)})()
    cfg = load_config(args)
    assert cfg.mcp_servers[0].headers["Authorization"] == "Bearer secret-pat"


def test_mcp_env_expansion_unset_left_alone(tmp_path):
    cfg_file = tmp_path / "mcp.toml"
    cfg_file.write_text(
        '[llm]\nbase_url = "http://x/v1"\n'
        '[[mcp.servers]]\nname = "gh"\n'
        'headers = { Authorization = "Bearer ${DEFINITELY_NOT_SET_XYZ}" }\n',
        encoding="utf-8",
    )
    args = type("A", (), {"config": str(cfg_file)})()
    cfg = load_config(args)
    assert (
        cfg.mcp_servers[0].headers["Authorization"]
        == "Bearer ${DEFINITELY_NOT_SET_XYZ}"
    )


def test_mcp_legacy_mcp_servers_key(tmp_path):
    cfg_file = tmp_path / "mcp.toml"
    cfg_file.write_text(
        '[llm]\nbase_url = "http://x/v1"\n'
        '[[mcp_servers]]\nname = "old"\nurl = "http://old/mcp"\n',
        encoding="utf-8",
    )
    args = type("A", (), {"config": str(cfg_file)})()
    cfg = load_config(args)
    assert [s.name for s in cfg.mcp_servers] == ["old"]


def test_headers_transport_injects_headers_and_orders_cleanup(monkeypatch):
    import asyncio
    import contextlib

    from axiomant import mcp_manager

    captured = {}
    order = []

    class FakeClient:
        async def __aenter__(self):
            order.append("client_enter")
            return self

        async def __aexit__(self, *exc):
            order.append("client_exit")
            return False

    def fake_create(headers=None, timeout=None, auth=None):
        captured["headers"] = headers
        return FakeClient()

    @contextlib.asynccontextmanager
    async def fake_stream(url, *, http_client=None, **kw):
        captured["url"] = url
        captured["client"] = http_client
        order.append("transport_enter")
        try:
            yield ("read", "write")
        finally:
            order.append("transport_exit")

    monkeypatch.setattr(
        "mcp.client.streamable_http.create_mcp_http_client", fake_create
    )
    monkeypatch.setattr(
        "mcp.client.streamable_http.streamable_http_client", fake_stream
    )

    async def run():
        t = mcp_manager._HeadersTransport(
            "http://x/mcp", {"Authorization": "Bearer t"}
        )
        async with t as streams:
            assert streams == ("read", "write")
        return order

    result = asyncio.run(run())
    assert captured["headers"] == {"Authorization": "Bearer t"}
    assert captured["url"] == "http://x/mcp"
    assert captured["client"] is not None
    # The transport must be closed before the client: it may still need the
    # client to send the session-termination DELETE.
    assert result == [
        "client_enter",
        "transport_enter",
        "transport_exit",
        "client_exit",
    ]


# ---------------------------------------------------------------- wizard key parsing


def test_wizard_key_bare_paste_becomes_bearer_header():
    from axiomant.ui import _headers_from_key_input

    assert _headers_from_key_input("sk-abc123") == {
        "Authorization": "Bearer sk-abc123"
    }


def test_wizard_key_empty_means_no_auth():
    from axiomant.ui import _headers_from_key_input

    assert _headers_from_key_input("   ") == {}


def test_wizard_key_custom_header_name():
    from axiomant.ui import _headers_from_key_input

    assert _headers_from_key_input("X-Api-Key=abc123") == {"X-Api-Key": "abc123"}


def test_wizard_key_multiple_pairs():
    from axiomant.ui import _headers_from_key_input

    assert _headers_from_key_input("A=1, B=2") == {"A": "1", "B": "2"}


def test_wizard_key_pasted_bearer_prefix_not_doubled():
    from axiomant.ui import _headers_from_key_input

    assert _headers_from_key_input("Bearer tok123") == {
        "Authorization": "Bearer tok123"
    }


def test_wizard_key_malformed_pair_returns_none():
    from axiomant.ui import _headers_from_key_input

    assert _headers_from_key_input("=oops") is None
    assert _headers_from_key_input("abc, =def") is None
