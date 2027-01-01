"""In-session configuration for axiomant.

Most of the config file can be changed from inside an interactive session
with ``/config`` instead of hand-editing ``~/.axiomant/config.toml``.
Every change is

1. applied to the running ``AppConfig`` immediately (live activation), and
2. written back to the config file with a comment-preserving line editor
   (see :mod:`axiomant.toml_edit`).

This module holds the schema (``SETTINGS``), value coercion/validation and
the persistence helpers for both plain settings and ``[[mcp.servers]]``
entries.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig, MCPServerConfig, tomllib
from .toml_edit import TomlEditor
from .fileutil import atomic_write_text, file_lock


@dataclass(frozen=True)
class SettingSpec:
    key: str        # canonical /config name, e.g. "llm.temperature"
    section: str    # TOML table, e.g. "llm"
    toml_key: str   # key inside that table, e.g. "temperature"
    attr: str       # attribute on the target object, e.g. "temperature"
    kind: str       # "str" | "bool" | "int" | "float"
    help: str


SETTINGS: tuple[SettingSpec, ...] = (
    SettingSpec("llm.base_url", "llm", "base_url", "base_url", "str",
                "OpenAI-compatible endpoint URL (include /v1)"),
    SettingSpec("llm.model", "llm", "model", "model", "str",
                "model id sent to the API (empty = endpoint default)"),
    SettingSpec("llm.api_key", "llm", "api_key", "api_key", "str",
                "API key (environment variables are safer for secrets)"),
    SettingSpec("llm.temperature", "llm", "temperature", "temperature", "float",
                "sampling temperature"),
    SettingSpec("llm.max_tokens", "llm", "max_tokens", "max_tokens", "int",
                "max response tokens (0 = server default)"),
    SettingSpec("llm.request_timeout", "llm", "request_timeout", "request_timeout", "float",
                "seconds for a whole streaming request"),
    SettingSpec("llm.max_tool_rounds", "llm", "max_tool_rounds", "max_tool_rounds", "int",
                "tool-call rounds per user message"),
    SettingSpec("llm.supports_vision", "llm", "supports_vision", "supports_vision", "bool",
                "enable image input and the read_screenshot tool"),
    SettingSpec("llm.system_prompt", "llm", "system_prompt", "system_prompt", "str",
                "system prompt"),
    SettingSpec("shell.enabled", "shell", "enabled", "enabled", "bool",
                "enable the built-in shell tool"),
    SettingSpec("shell.command", "shell", "command", "shell", "str",
                "shell binary (empty = platform default: powershell on Windows, bash on macOS/Linux)"),
    SettingSpec("shell.confirm", "shell", "confirm", "confirm", "bool",
                "ask before running model-proposed commands"),
    SettingSpec("shell.timeout", "shell", "timeout", "timeout", "float",
                "seconds per command"),
    SettingSpec("shell.working_dir", "shell", "working_dir", "working_dir", "str",
                "working directory for commands (empty = cwd)"),
    SettingSpec("shell.max_output_chars", "shell", "max_output_chars",
                "max_output_chars", "int", "output cap per command"),
    SettingSpec("ui.show_thinking", "ui", "show_thinking", "show_thinking", "bool",
                "display thinking panels"),
    SettingSpec("ui.fold_thinking", "ui", "fold_thinking", "fold_thinking", "bool",
                "show compact reasoning summaries instead of full panels"),
    SettingSpec("ui.fullscreen", "ui", "fullscreen", "fullscreen", "bool",
                "interactive fullscreen interface (restart to switch)"),
    SettingSpec("ui.fold_tools", "ui", "fold_tools", "fold_tools", "bool",
                "summarize successful tools in one line"),
    SettingSpec("ui.live_answer_lines", "ui", "live_answer_lines", "live_answer_lines", "int",
                "streaming answer preview height (0 = unbounded)"),
    SettingSpec("ui.markdown", "ui", "markdown", "markdown", "bool",
                "render answers as Markdown"),
    SettingSpec("compaction.enabled", "compaction", "enabled", "enabled", "bool",
                "auto-compact history when the context fills up"),
    SettingSpec("compaction.threshold", "compaction", "threshold", "threshold", "float",
                "fraction of the usable context that triggers compaction (0-1)"),
    SettingSpec("compaction.context_tokens", "compaction", "context_tokens", "context_tokens", "int",
                "context window in tokens (0 = auto from the model catalog)"),
    SettingSpec("compaction.fallback_context_tokens", "compaction", "fallback_context_tokens",
                "fallback_context_tokens", "int",
                "context window assumed when the model's size is unknown"),
    SettingSpec("compaction.reserve_tokens", "compaction", "reserve_tokens", "reserve_tokens", "int",
                "tokens reserved for the reply (0 = auto: llm.max_tokens, else 1024)"),
    SettingSpec("compaction.keep_recent", "compaction", "keep_recent", "keep_recent", "int",
                "recent messages kept verbatim after compaction"),
    SettingSpec("compaction.min_messages", "compaction", "min_messages", "min_messages", "int",
                "never compact chats with fewer messages than this"),
    SettingSpec("compaction.chars_per_token", "compaction", "chars_per_token", "chars_per_token",
                "float", "characters per token for the history size estimate"),
    SettingSpec("compaction.max_summary_chars", "compaction", "max_summary_chars",
                "max_summary_chars", "int", "cap for the generated summary (characters)"),
    SettingSpec("compaction.summarize_model", "compaction", "summarize_model", "summarize_model",
                "str", "model used for summarization (empty = current model)"),
    SettingSpec("titles.model", "titles", "model", "model", "str",
                "model that writes chat titles (empty = each chat's own model)"),
    SettingSpec("titles.mode", "titles", "mode", "mode", "str",
                "when titles change: never, after the first message, or every N messages"),
    SettingSpec("options.store_thinking", "options", "store_thinking", "store_thinking",
                "bool", "keep thinking text in chat history"),
    SettingSpec("reminders.enabled", "reminders", "enabled", "enabled", "bool",
                "enable self-scheduled reminders"),
    SettingSpec("reminders.poll_interval", "reminders", "poll_interval", "poll_interval", "float",
                "seconds between scheduler checks"),
    SettingSpec("reminders.bell", "reminders", "bell", "bell", "bool",
                "ring the terminal bell when a reminder fires"),
    SettingSpec("context.topics_enabled", "context", "topics_enabled", "topics_enabled", "bool",
                "allow automatic chat topic classification"),
    SettingSpec("context.memory_enabled", "context", "memory_enabled", "memory_enabled", "bool",
                "enable durable memory tools"),
    SettingSpec("mcp.connect_timeout", "mcp", "connect_timeout", "mcp_connect_timeout",
                "float", "seconds to wait for each MCP server at startup"),
    
    SettingSpec("project_auto.enabled", "project_auto", "enabled", "enabled", "bool",
                "enable automatic project assignment"),
    SettingSpec("project_auto.mode", "project_auto", "mode", "mode", "str",
                "project auto mode: never, suggest, auto"),
    SettingSpec("project_auto.create_new", "project_auto", "create_new", "create_new", "bool",
                "allow creation of new projects on auto assign"),
    SettingSpec("queue.enabled", "queue", "enabled", "enabled", "bool",
                "process queued project tickets automatically"),
    SettingSpec("queue.start_hour", "queue", "start_hour", "start_hour", "int",
                "start hour of the ticket processing window (0-23); the queue runs INSIDE this window (default 17: outside work hours until 9)"),
    SettingSpec("queue.end_hour", "queue", "end_hour", "end_hour", "int",
                "end hour of the ticket processing window (0-23, exclusive; start>end wraps midnight)"),
    SettingSpec("queue.poll_interval", "queue", "poll_interval", "poll_interval", "float",
                "seconds between queue scheduler checks"),
    SettingSpec("queue.claim_timeout", "queue", "claim_timeout", "claim_timeout", "float",
                "seconds after which a stuck 'running' ticket returns to 'ready' (0 disables recovery)"),
    SettingSpec("mcp.call_timeout", "mcp", "call_timeout", "mcp_call_timeout",
                "float", "seconds to wait for an MCP tool call"),
    SettingSpec("tool_discovery.mode", "tool_discovery", "mode", "mode", "str",
                "deferred tools: auto, compact or full"),
    SettingSpec("tool_discovery.enabled", "tool_discovery", "enabled", "enabled", "bool",
                "enable on-demand tool discovery"),
    SettingSpec("tool_discovery.max_loaded_tools", "tool_discovery", "max_loaded_tools",
                "max_loaded_tools", "int", "maximum optional schemas per request"),
    SettingSpec("tool_discovery.max_schema_tokens", "tool_discovery", "max_schema_tokens",
                "max_schema_tokens", "int", "estimated total schema token budget"),
    SettingSpec("tool_discovery.search_limit", "tool_discovery", "search_limit",
                "search_limit", "int", "default compact search result count"),
    SettingSpec("tool_discovery.max_search_results", "tool_discovery", "max_search_results",
                "max_search_results", "int", "maximum compact search candidates"),
    SettingSpec("tool_discovery.server_filter", "tool_discovery", "server_filter",
                "server_filter", "str", "comma-separated MCP server allowlist"),
    SettingSpec("tool_discovery.router_enabled", "tool_discovery", "router_enabled",
                "router_enabled", "bool", "enable optional small-model tool reranking"),
    SettingSpec("tool_discovery.router_model", "tool_discovery", "router_model",
                "router_model", "str", "small model used for tool reranking"),
    SettingSpec("tool_discovery.router_base_url", "tool_discovery", "router_base_url",
                "router_base_url", "str", "router endpoint (empty = current LLM endpoint)"),
    SettingSpec("tool_discovery.router_api_key_env", "tool_discovery", "router_api_key_env",
                "router_api_key_env", "str", "environment variable for router credentials"),
    SettingSpec("tool_discovery.router_timeout", "tool_discovery", "router_timeout",
                "router_timeout", "float", "seconds for the optional router request"),
    SettingSpec("tool_discovery.router_max_tokens", "tool_discovery", "router_max_tokens",
                "router_max_tokens", "int", "maximum router output tokens"),
)

_BY_KEY = {s.key: s for s in SETTINGS}

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


# Older configs used the [powershell] section; keep those /config keys working
# by mapping them onto the canonical shell.* settings.
_LEGACY_ALIASES = {
    "powershell.enabled": "shell.enabled",
    "powershell.shell": "shell.command",
    "powershell.confirm": "shell.confirm",
    "powershell.timeout": "shell.timeout",
    "powershell.working_dir": "shell.working_dir",
    "powershell.max_output_chars": "shell.max_output_chars",
}


def find_setting(key: str) -> SettingSpec | None:
    k = key.strip().lower()
    return _BY_KEY.get(_LEGACY_ALIASES.get(k, k))


def setting_keys() -> list[str]:
    return [s.key for s in SETTINGS]


def coerce(spec: SettingSpec, raw: str) -> Any:
    """Convert user input to the setting's type; ValueError on bad input."""
    raw = raw.strip()
    if spec.kind == "bool":
        low = raw.lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise ValueError(f"{spec.key} expects true/false (got {raw!r})")
    if spec.kind == "int":
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{spec.key} expects a whole number (got {raw!r})") from None
    if spec.kind == "float":
        try:
            return float(raw)
        except ValueError:
            raise ValueError(f"{spec.key} expects a number (got {raw!r})") from None
    return raw


def _validate(spec: SettingSpec, value: Any, cfg: AppConfig | None = None) -> None:
    if spec.key in ("queue.start_hour", "queue.end_hour") and not 0 <= int(value) <= 23:
        raise ValueError(f"{spec.key} must be an hour from 0 to 23")
    if spec.key == "queue.poll_interval" and float(value) < 1.0:
        raise ValueError("queue.poll_interval must be at least 1 second")
    if spec.key == "queue.claim_timeout" and float(value) < 0:
        raise ValueError("queue.claim_timeout must not be negative")
    if spec.key == "llm.base_url" and not str(value).startswith(("http://", "https://")):
        raise ValueError(
            "llm.base_url must start with http:// or https:// "
            "(include /v1 for OpenAI-compatible servers)"
        )
    if spec.key == "shell.command":
        v = str(value).strip()
        known = {"", "powershell", "pwsh", "bash", "zsh", "sh", "dash", "fish"}
        if v.lower() not in known and "/" not in v and "\\" not in v:
            raise ValueError(
                "shell.command must be one of powershell, pwsh, bash, zsh, sh, "
                "dash, fish, empty (platform default) or a path to a shell"
            )
    if spec.key == "llm.temperature" and float(value) < 0:
        raise ValueError("llm.temperature must be >= 0")
    if spec.key == "llm.max_tokens" and int(value) < 0:
        raise ValueError("llm.max_tokens must be >= 0 (0 = server default)")
    if spec.key == "llm.max_tool_rounds" and int(value) < 1:
        raise ValueError("llm.max_tool_rounds must be >= 1")
    if spec.key in ("llm.request_timeout", "shell.timeout", "mcp.connect_timeout",
                    "mcp.call_timeout", "reminders.poll_interval") \
            and float(value) <= 0:
        raise ValueError(f"{spec.key} must be > 0")
    if spec.key == "shell.max_output_chars" and int(value) <= 0:
        raise ValueError("shell.max_output_chars must be > 0")
    if spec.key == "ui.live_answer_lines" and (int(value) < 0 or 0 < int(value) < 3):
        raise ValueError("ui.live_answer_lines must be 0 (unbounded) or >= 3")
    if spec.key == "compaction.threshold" and not 0 < float(value) <= 1:
        raise ValueError("compaction.threshold must be in (0, 1]")
    if spec.key == "compaction.keep_recent" and int(value) < 1:
        raise ValueError("compaction.keep_recent must be >= 1")
    if spec.key == "compaction.min_messages" and int(value) < 0:
        raise ValueError("compaction.min_messages must be >= 0")
    if spec.key == "compaction.context_tokens" and int(value) < 0:
        raise ValueError("compaction.context_tokens must be >= 0 (0 = auto)")
    if spec.key == "compaction.fallback_context_tokens" and int(value) <= 0:
        raise ValueError("compaction.fallback_context_tokens must be > 0")
    if spec.key == "compaction.reserve_tokens" and int(value) < 0:
        raise ValueError("compaction.reserve_tokens must be >= 0 (0 = auto)")
    if spec.key == "compaction.chars_per_token" and float(value) <= 0:
        raise ValueError("compaction.chars_per_token must be > 0")
    if spec.key == "compaction.max_summary_chars" and int(value) <= 0:
        raise ValueError("compaction.max_summary_chars must be > 0")
    if spec.key == "titles.mode":
        v = str(value).strip().lower()
        if v not in ("never", "first") and (not v.isdigit() or not 2 <= int(v) <= 999):
            raise ValueError("titles.mode must be never, first or a number >= 2")
    if spec.key == "project_auto.mode":
        v = str(value).strip().lower()
        if v not in ("never", "suggest", "auto"):
            raise ValueError("project_auto.mode must be never, suggest or auto")
    if spec.key == "tool_discovery.mode" and str(value).strip().lower() not in {"auto", "compact", "full"}:
        raise ValueError("tool_discovery.mode must be auto, compact or full")
    if spec.key == "tool_discovery.max_loaded_tools" and int(value) < 1:
        raise ValueError("tool_discovery.max_loaded_tools must be >= 1")
    if spec.key == "tool_discovery.max_schema_tokens" and int(value) < 1:
        raise ValueError("tool_discovery.max_schema_tokens must be >= 1")
    if spec.key in {"tool_discovery.search_limit", "tool_discovery.max_search_results"} and not 1 <= int(value) <= 50:
        raise ValueError(f"{spec.key} must be between 1 and 50")
    if spec.key in {"tool_discovery.router_timeout"} and float(value) <= 0:
        raise ValueError(f"{spec.key} must be > 0")
    if spec.key == "tool_discovery.router_max_tokens" and int(value) < 1:
        raise ValueError("tool_discovery.router_max_tokens must be >= 1")
    if spec.key == "tool_discovery.router_base_url" and str(value).strip() and not str(value).strip().startswith(("http://", "https://")):
        raise ValueError("tool_discovery.router_base_url must start with http:// or https://")


def _target(cfg: AppConfig, section: str) -> Any:
    if section == "project_auto":
        return cfg.project_auto
    if section == "queue":
        return cfg.queue
    if section == "llm":
        return cfg.llm
    if section == "shell":
        return cfg.shell
    if section == "ui":
        return cfg.ui
    if section == "compaction":
        return cfg.compaction
    if section == "reminders":
        return cfg.reminders
    if section == "titles":
        return cfg.titles
    if section == "tool_discovery":
        return cfg.tool_discovery
    return cfg  # options.* and mcp.* live directly on AppConfig


def get_setting(cfg: AppConfig, key: str) -> Any:
    spec = find_setting(key)
    if spec is None:
        raise ValueError(f"unknown setting {key!r} - see /config list")
    return getattr(_target(cfg, spec.section), spec.attr)


def apply_setting(cfg: AppConfig, key: str, raw: str) -> Any:
    """Validate, coerce and apply one setting to the live config. Returns value."""
    if key == "titles":
        return apply_title_settings(cfg, raw)
    spec = find_setting(key)
    if spec is None:
        raise ValueError(f"unknown setting {key!r} - see /config list")
    value = coerce(spec, raw)
    _validate(spec, value, cfg)
    setattr(_target(cfg, spec.section), spec.attr, value)
    if key == "llm.supports_vision":
        cfg.llm.supports_vision_explicit = True
    return value


def apply_title_settings(cfg: AppConfig, raw: Any) -> None:
    """Apply title model and cadence together, validating their combination."""
    if not isinstance(raw, dict) or set(raw) != {"model", "mode"}:
        raise ValueError("titles requires model and mode")
    model = str(raw.get("model") or "").strip()
    mode = str(raw.get("mode") or "").strip().lower()
    if mode not in ("never", "first") and (not mode.isdigit() or not 2 <= int(mode) <= 999):
        raise ValueError("titles.mode must be never, first or a whole number from 2 to 999")
    if mode == "never":
        model = ""
    cfg.titles.model = model
    cfg.titles.mode = mode


# -- persistence --------------------------------------------------------------------


def save_setting(path: Path, spec: SettingSpec, value: Any) -> None:
    """Write one setting while preserving comments and concurrent edits."""
    with file_lock(path.with_name(path.name + ".lock")):
        editor = TomlEditor(_read_text(path))
        editor.set_key(spec.section, spec.toml_key, serialize_value(value))
        _write(path, editor.text(), locked=True)


def save_queue_settings(path: Path, queue) -> None:
    """Write the [queue] table together, preserving comments."""
    with file_lock(path.with_name(path.name + ".lock")):
        editor = TomlEditor(_read_text(path))
        editor.set_key("queue", "enabled", serialize_value(bool(queue.enabled)))
        editor.set_key("queue", "start_hour", serialize_value(int(queue.start_hour)))
        editor.set_key("queue", "end_hour", serialize_value(int(queue.end_hour)))
        editor.set_key("queue", "poll_interval", serialize_value(float(queue.poll_interval)))
        editor.set_key("queue", "claim_timeout", serialize_value(float(queue.claim_timeout)))
        _write(path, editor.text(), locked=True)


def save_title_settings(path: Path, value: dict) -> None:
    """Write title model and cadence together, preserving comments."""
    with file_lock(path.with_name(path.name + ".lock")):
        editor = TomlEditor(_read_text(path))
        editor.set_key("titles", "model", serialize_value(value["model"]))
        editor.set_key("titles", "mode", serialize_value(value["mode"]))
        _write(path, editor.text(), locked=True)


def serialize_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    return toml_str(str(value))


def toml_str(s: str) -> str:
    """A TOML basic string literal with proper escaping."""
    out = ['"']
    for ch in s:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def toml_list(items: list[str]) -> str:
    return "[" + ", ".join(toml_str(i) for i in items) + "]"


def _bare_key(key: str) -> str:
    if key and all(c.isalnum() or c in "_-" for c in key):
        return key
    return toml_str(key)


def toml_inline_table(d: dict[str, str]) -> str:
    return "{" + ", ".join(f"{_bare_key(k)} = {toml_str(str(v))}" for k, v in d.items()) + "}"


# -- MCP servers ----------------------------------------------------------------------


def _mcp_entries(data, header):
    if header == "mcp.servers":
        return data.get("mcp", {}).get("servers", [])
    return data.get(header, [])


def _mcp_editor(path):
    text = _read_text(path)
    data = tomllib.loads(text)
    mcp = data.get("mcp", {})
    header = "mcp.servers"
    if isinstance(mcp, list):
        header = "mcp"
    elif not mcp.get("servers") and data.get("mcp_servers"):
        header = "mcp_servers"
    return TomlEditor(text), header


def _save_mcp_editor(path, editor):
    text = editor.text()
    tomllib.loads(text)  # never replace a valid config with invalid TOML
    _write(path, text, locked=True)


def add_mcp_server_to_file(path: Path, server: MCPServerConfig) -> None:
    fields = [("name", toml_str(server.name))]
    if server.command:
        fields.append(("command", toml_str(server.command)))
    if server.args:
        fields.append(("args", toml_list(server.args)))
    if server.env:
        fields.append(("env", toml_inline_table(server.env)))
    if server.url:
        fields.append(("url", toml_str(server.url)))
    if server.headers:
        fields.append(("headers", toml_inline_table(server.headers)))
    fields.append(("enabled", "true" if server.enabled else "false"))
    with file_lock(path.with_name(path.name + ".lock")):
        editor, header = _mcp_editor(path)
        if any(str(row.get("name", "")).casefold() == server.name.casefold()
               for row in _mcp_entries(tomllib.loads(editor.text()), header)):
            raise ValueError("MCP server name already exists")
        editor.append_array_table(header, fields)
        _save_mcp_editor(path, editor)


def remove_mcp_server_from_file(path: Path, name: str) -> bool:
    with file_lock(path.with_name(path.name + ".lock")):
        editor, header = _mcp_editor(path)
        removed = editor.remove_array_table(header, "name", name)
        if removed:
            _save_mcp_editor(path, editor)
        return removed


def set_mcp_server_enabled(path: Path, name: str, enabled: bool) -> bool:
    with file_lock(path.with_name(path.name + ".lock")):
        editor, header = _mcp_editor(path)
        changed = editor.set_in_array_table(
            header, "enabled", "true" if enabled else "false", "name", name
        )
        if changed:
            _save_mcp_editor(path, editor)
        return changed


def _read_text(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):  # strip UTF-8 BOM (Windows editors)
        raw = raw[3:]
    return raw.decode("utf-8")


def _write(path: Path, text: str, *, locked: bool = False) -> None:
    from .config import CONFIG_VERSION
    for document in (text, _read_text(path)):
        schema = tomllib.loads(document).get('axiomant_schema', 0)
        if type(schema) is not int or not 0 <= schema <= CONFIG_VERSION:
            raise ValueError('Unsupported config schema')
    if path.exists():
        atomic_write_text(path.with_name(path.name + '.previous'), _read_text(path), locked=True)
    atomic_write_text(path, text, locked=locked)


def parse_header_pairs(text: str) -> dict[str, str] | None:
    """Parse a bearer token or comma-separated KEY=VAL header pairs."""
    text = text.strip()
    if not text:
        return {}
    if "=" not in text:
        if text.lower().startswith("bearer "):
            return {"Authorization": text}
        return {"Authorization": f"Bearer {text}"}
    out = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        key, sep, value = part.partition("=")
        if not sep or not key.strip():
            return None
        out[key.strip()] = value.strip()
    return out
