"""Configuration loading for axiomant.

Config is TOML. Precedence (highest first): CLI flags > environment variables >
config file > built-in defaults.

The config file lives at ``~/.axiomant/config.toml`` (override the directory
with the ``AXIOMANT_HOME`` environment variable, or pass ``--config``).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .catalog import ModelSpec, load_catalog, load_selected_id

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib  # type: ignore

APP_NAME = "axiomant"
DEFAULT_TOOL_ROUNDS = 200
CONFIG_VERSION = 1


def config_dir() -> Path:
    """Directory for config, chats and history. Override with AXIOMANT_HOME."""
    env = os.environ.get("AXIOMANT_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".axiomant"


def mask_secret(value: str) -> str:
    """Mask a secret for display: small prefix/suffix only, never the whole value."""
    if not value:
        return ""
    if len(value) <= 8:
        return "******"
    return f"{value[:4]}...{value[-3:]}"


def describe_secret(value: str) -> str:
    """'not set' or the masked value with its length - safe for error messages."""
    if not value:
        return "not set"
    return f"{mask_secret(value)} ({len(value)} chars)"


@dataclass
class LLMConfig:
    base_url: str = "http://localhost:12345/v1"
    api_key: str = field(default="", repr=False)
    model: str = ""
    temperature: float | None = 0.7
    max_tokens: int | None = None
    system_prompt: str = ""
    extra_body: dict[str, Any] = field(default_factory=dict)
    request_timeout: float = 600.0
    max_tool_rounds: int = DEFAULT_TOOL_ROUNDS
    supports_vision: bool | None = None
    supports_vision_explicit: bool = False
    app_title: str = "Axiomant"
    app_referer: str = "axiomant.local"
    # Diagnostics for auth errors: how the effective api_key was derived.
    # Entries: {"stage": str, "info": str (masked), "used": bool}.
    auth_trace: list[dict] = field(default_factory=list)
    # Human-readable origin of the effective base_url.
    base_url_source: str = ""


@dataclass
class ShellConfig:
    """Built-in shell tool settings (``[shell]`` in the config file).

    ``shell`` empty = platform default: PowerShell on Windows, bash on
    macOS/Linux. Set it explicitly (e.g. ``pwsh``, ``zsh``, ``sh``) to
    override. The old ``[powershell]`` config section is still accepted.
    """

    enabled: bool = True
    shell: str = ""
    confirm: bool = True
    timeout: float = 120.0
    working_dir: str = ""
    max_output_chars: int = 8000


# Backwards-compatible alias (renamed for multi-platform use).
PowerShellConfig = ShellConfig


@dataclass
class UIConfig:
    show_thinking: bool = True
    markdown: bool = True
    fold_thinking: bool = True  # compact reasoning instead of full panels
    fullscreen: bool = False
    fold_tools: bool = True
    live_answer_lines: int = 10   # live preview height; 0 = unbounded


@dataclass
class CompactionConfig:
    """Automatic context compaction: when a conversation approaches the
    model's context window, older history is summarized into a single system
    message so long chats keep working instead of hitting an overflow error."""

    enabled: bool = True
    threshold: float = 0.8               # trigger at this fraction of usable context
    context_tokens: int = 0             # 0 = auto: catalog `context`, else fallback
    fallback_context_tokens: int = 16384
    reserve_tokens: int = 0             # 0 = auto: llm.max_tokens, else 1024
    keep_recent: int = 12               # recent messages kept verbatim
    min_messages: int = 8               # never compact shorter chats
    chars_per_token: float = 4.0        # history size estimate
    max_summary_chars: int = 4800       # cap for the generated summary
    summarize_model: str = ""           # empty = current model


@dataclass
class TitlesConfig:
    """Automatic chat titles. Every turn counts as one message exchange.

    model is the catalog id of the title model; empty means the chat's own
    model. mode is "never", "first" (after the first message) or any number
    N >= 2: then a generated title also appears every N turns.
    """
    model: str = ""
    mode: str = "first"


@dataclass
class ProjectAutoConfig:
    """Automatic project assignment for chats.

    mode is "never", "suggest" or "auto". auto assigns with high confidence,
    suggest shows a proposal. create_new allows creation of new projects.
    """
    enabled: bool = True
    mode: str = "suggest"
    create_new: bool = True
    confidence_auto: float = 0.90
    confidence_suggest: float = 0.60


@dataclass
class QueueConfig:
    """Processing window for queued project tickets. It defaults to the time
    *outside* working hours (17:00-09:00, wraps midnight); automatic claims only
    happen inside this window unless manually force-started from the UI."""
    enabled: bool = False
    start_hour: int = 17
    end_hour: int = 9
    poll_interval: float = 60.0
    # Running tickets that do not finish within this window are returned to
    # 'ready' (crash recovery); 0 disables the reclaim.
    claim_timeout: float = 3600.0


@dataclass
class RemindersConfig:
    """Self-scheduled reminders: the model can ask Axiomant to wake itself
    up at a given time and run an instruction as a chat turn. Reminders only
    fire while a session is running; overdue ones fire on the next start.
    """

    enabled: bool = True
    poll_interval: float = 20.0     # seconds between scheduler ticks
    bell: bool = False              # ring the terminal bell when one fires


@dataclass
class MCPServerConfig:
    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    enabled: bool = True
    reconnect: bool | None = None  # None: HTTP on, stdio off
    reconnect_initial: float = 1.0
    reconnect_max: float = 60.0
    reconnect_max_attempts: int = 0  # 0 = unlimited
    health_interval: float = 30.0
    health_timeout: float = 10.0
    stable_seconds: float = 60.0


@dataclass
class ToolDiscoveryConfig:
    """Deferred tool loading and optional small-model retrieval routing."""

    mode: str = "auto"          # auto, compact, full
    enabled: bool = True
    max_loaded_tools: int = 12
    max_schema_tokens: int = 4096
    search_limit: int = 8
    max_search_results: int = 50
    server_filter: str = ""
    router_enabled: bool = False
    router_model: str = ""
    router_base_url: str = ""
    router_api_key_env: str = ""
    router_timeout: float = 30.0
    router_max_tokens: int = 256


@dataclass
class AppConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    shell: ShellConfig = field(default_factory=ShellConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    mcp_servers: list[MCPServerConfig] = field(default_factory=list)
    catalog: list[ModelSpec] = field(default_factory=list)
    selected: ModelSpec | None = None
    mcp_connect_timeout: float = 45.0
    mcp_call_timeout: float = 120.0
    compaction: CompactionConfig = field(default_factory=CompactionConfig)
    reminders: RemindersConfig = field(default_factory=RemindersConfig)
    queue: QueueConfig = field(default_factory=QueueConfig)
    titles: TitlesConfig = field(default_factory=TitlesConfig)
    project_auto: ProjectAutoConfig = field(default_factory=ProjectAutoConfig)
    tool_discovery: ToolDiscoveryConfig = field(default_factory=ToolDiscoveryConfig)
    store_thinking: bool = True
    chat_dir: Path = field(default_factory=lambda: config_dir() / "chats")
    reminders_dir: Path = field(default_factory=lambda: config_dir() / "reminders")
    history_file: Path = field(default_factory=lambda: config_dir() / "history")
    config_path: Path = field(default_factory=lambda: config_dir() / "config.toml")
    global_context: str = ""
    topics_enabled: bool = True
    memory_enabled: bool = True
    mcp_disabled: bool = False
    uploads_dir: Path = field(default_factory=lambda: Path.home() / "axiomant" / "tmp" / "uploads")
    files_dir: Path = field(default_factory=lambda: Path.home() / "axiomant" / "files")
    projects_dir: Path = field(default_factory=lambda: Path.home() / "axiomant" / "projects")


_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(value: str) -> str:
    """Expand ``${VAR}`` references against the environment.

    Applied to MCP server string fields (command / args / env / url / headers)
    so secrets stay out of the config file, e.g.::

        headers = { Authorization = "Bearer ${GITHUB_TOKEN}" }

    Unset variables are left untouched (envsubst behaviour), so a missing token
    stays visible instead of silently becoming an empty string.
    """
    return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), m.group(0)), value)


def load_config(args: Any = None) -> AppConfig:
    """Build the effective configuration from file + environment + CLI flags."""
    cfg_path: Path
    cli_config = getattr(args, "config", None)
    env_config = os.environ.get("AXIOMANT_CONFIG")
    if cli_config or env_config:
        cfg_path = Path(cli_config or env_config).expanduser()
    else:
        cfg_path = config_dir() / "config.toml"

    data: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            raw = cfg_path.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):  # strip UTF-8 BOM (Windows editors)
                raw = raw[3:]
            data = tomllib.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"could not parse config {cfg_path}: {exc}") from exc

    schema = data.get('axiomant_schema', 0)
    if type(schema) is not int or not 0 <= schema <= CONFIG_VERSION:
        raise ValueError('Unsupported config schema; refusing downgrade')

    def directory(section, key, default):
        table = data.get(section, {})
        if not isinstance(table, dict):
            raise ValueError(f"[{section}] must be a table")
        raw = table.get(key, default)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"{section}.{key} must be a non-empty path")
        path = Path(raw).expanduser()
        return path if path.is_absolute() else (cfg_path.parent / path).absolute()

    projects_dir = directory("projects", "base_dir", "~/axiomant/projects")
    files_dir = directory("media", "files_dir", "~/axiomant/files")

    # --- model catalog + selected default ----------------------------------
    catalog = load_catalog()
    # Saved IDs are not search terms. A retired ID must never silently
    # select a different provider or a billable media model by prefix.
    _sel_id = load_selected_id()
    selected = next((m for m in catalog if m.id == _sel_id and m.enabled), None)

    # --- LLM -----------------------------------------------------------------
    llm_d = data.get("llm") or {}
    llm = LLMConfig(
        base_url=str(llm_d.get("base_url", LLMConfig.base_url)),
        api_key=str(llm_d.get("api_key", "")),
        model=str(llm_d.get("model", "")),
        temperature=llm_d.get("temperature", 0.7),
        max_tokens=llm_d.get("max_tokens"),
        system_prompt=str(llm_d.get("system_prompt", "")),
        extra_body=dict(llm_d.get("extra_body") or {}),
        request_timeout=float(llm_d.get("request_timeout", 600.0)),
        max_tool_rounds=int(llm_d.get("max_tool_rounds", DEFAULT_TOOL_ROUNDS)),
        supports_vision=(bool(llm_d["supports_vision"]) if "supports_vision" in llm_d else None),
        supports_vision_explicit="supports_vision" in llm_d,
        app_title=str(llm_d.get("app_title", LLMConfig.app_title)),
        app_referer=str(llm_d.get("app_referer", LLMConfig.app_referer)),
    )
    # Route exact catalog IDs supplied on the command line. Preserve custom
    # endpoint overrides, but never inherit a media adapter for text chat.
    override = getattr(args, "model", None) or os.environ.get("AXIOMANT_MODEL")
    if override or not selected:
        requested = override or llm.model
        route = next((m for m in catalog if m.id == requested and m.enabled), None)
        custom_url = getattr(args, "base_url", None) or os.environ.get("AXIOMANT_BASE_URL")
        if route and (route.output != "text" or (override and not custom_url)):
            selected = route
        elif selected and selected.output != "text":
            selected = None
    # --- auth diagnostics trace (masked; rendered on authentication errors) ---
    llm.auth_trace = [{
        "stage": "config.toml [llm] api_key",
        "info": describe_secret(llm.api_key),
        "used": False,
    }]
    llm.base_url_source = (
        "config.toml [llm] base_url" if llm_d.get("base_url") else "built-in default"
    )
    _key_winner = 0 if llm.api_key else -1

    def _trace_key(stage: str, value: str) -> None:
        nonlocal _key_winner
        llm.auth_trace.append(
            {"stage": stage, "info": describe_secret(value), "used": False}
        )
        if value:
            llm.api_key = value
            _key_winner = len(llm.auth_trace) - 1

    # Generic OpenAI-convention env vars are fallbacks only: a catalog model
    # chosen via /model declares its own endpoint and key source (e.g.
    # OPENROUTER_API_KEY) and wins over them. AXIOMANT_* (below) and CLI
    # flags remain the explicit overrides.
    if os.environ.get("OPENAI_BASE_URL"):
        llm.base_url = os.environ["OPENAI_BASE_URL"]
        llm.base_url_source = "env OPENAI_BASE_URL"
    _trace_key("env OPENAI_API_KEY (generic fallback)",
               os.environ.get("OPENAI_API_KEY", ""))

    # A model chosen via /model (state.toml) becomes the default, overriding the
    # [llm] section and the generic OPENAI_* fallbacks. AXIOMANT_* environment
    # variables and CLI flags still win (below).
    if selected is not None:
        if selected.base_url:
            llm.base_url = selected.base_url
            llm.base_url_source = f"catalog model '{selected.id}'"
        if selected.id:
            llm.model = selected.id
        if not llm.supports_vision_explicit:
            llm.supports_vision = bool(selected.supports_vision)
        _key = selected.resolve_api_key()
        if selected.api_key_env and not _key:
            # Do not leave a generic key from another provider active when the
            # selected catalog entry's declared key environment variable is unset.
            llm.api_key = ""
            _key_winner = -1
        if selected.api_key_env:
            _stage = f"catalog model '{selected.id}' via env {selected.api_key_env}"
        elif selected.api_key:
            _stage = f"catalog model '{selected.id}' (api_key in catalog entry)"
        else:
            _stage = f"catalog model '{selected.id}' (no key declared)"
        _trace_key(_stage, _key)
        if selected.temperature is not None:
            llm.temperature = selected.temperature
        if selected.max_tokens or selected.max_output:
            llm.max_tokens = selected.max_tokens or selected.max_output
        if selected.extra_body:
            llm.extra_body = dict(selected.extra_body)

    env_base = os.environ.get("AXIOMANT_BASE_URL")
    if env_base:
        llm.base_url = env_base
        llm.base_url_source = "env AXIOMANT_BASE_URL"
    _trace_key("env AXIOMANT_API_KEY", os.environ.get("AXIOMANT_API_KEY", ""))
    if os.environ.get("AXIOMANT_MODEL"):
        llm.model = os.environ["AXIOMANT_MODEL"]
    if args is not None:
        if getattr(args, "base_url", None):
            llm.base_url = args.base_url
            llm.base_url_source = "CLI --base-url"
        if getattr(args, "api_key", None):
            _trace_key("CLI --api-key", args.api_key)
        if getattr(args, "model", None):
            llm.model = args.model
        if getattr(args, "system", None):
            llm.system_prompt = args.system

    for _i, _entry in enumerate(llm.auth_trace):
        _entry["used"] = _i == _key_winner
    if not llm.base_url.startswith(("http://", "https://")):
        raise ValueError(
            f"invalid llm.base_url {llm.base_url!r} â must start with http:// or https:// "
            "(include /v1 for OpenAI-compatible servers)"
        )

    if selected and selected.output != "text":
        # Dedicated adapters always use the catalog endpoint and credential.
        llm.base_url = selected.base_url
        llm.api_key = selected.resolve_api_key()
        llm.supports_vision = False
    if llm.supports_vision is None:
        llm.supports_vision = False

    # --- Shell (built-in tool) -------------------------------------------------
    # Canonical section is [shell]; the older [powershell] section is still
    # accepted as an alias. Both are merged per key, with [shell] winning.
    sh_d = dict(data.get("powershell") or {})
    sh_d.update(data.get("shell") or {})
    shell_cfg = ShellConfig(
        enabled=bool(sh_d.get("enabled", True)),
        shell=str(sh_d.get("command", sh_d.get("shell", ""))),
        confirm=bool(sh_d.get("confirm", True)),
        timeout=float(sh_d.get("timeout", 120.0)),
        working_dir=str(sh_d.get("working_dir", "")),
        max_output_chars=int(sh_d.get("max_output_chars", 8000)),
    )
    if args is not None:
        if getattr(args, "yes", False):
            shell_cfg.confirm = False
        if getattr(args, "confirm", False):
            shell_cfg.confirm = True
        if getattr(args, "no_shell", False) or getattr(args, "no_powershell", False):
            shell_cfg.enabled = False
        _shell_timeout = getattr(args, "shell_timeout", None) or getattr(args, "ps_timeout", None)
        if _shell_timeout:
            shell_cfg.timeout = float(_shell_timeout)

    # --- UI ---------------------------------------------------------------------
    ui_d = data.get("ui") or {}
    ui = UIConfig(
        show_thinking=bool(ui_d.get("show_thinking", True)),
        fold_thinking=bool(ui_d.get("fold_thinking", True)),
        fullscreen=bool(ui_d.get("fullscreen", False)),
        fold_tools=bool(ui_d.get("fold_tools", True)),
        live_answer_lines=int(ui_d.get("live_answer_lines", 10)),
        markdown=bool(ui_d.get("markdown", True)),
    )

    # --- compaction ----------------------------------------------------------------
    comp_d = data.get("compaction") or {}
    comp = CompactionConfig(
        enabled=bool(comp_d.get("enabled", True)),
        threshold=float(comp_d.get("threshold", 0.8)),
        context_tokens=int(comp_d.get("context_tokens", 0)),
        fallback_context_tokens=int(comp_d.get("fallback_context_tokens", 16384)),
        reserve_tokens=int(comp_d.get("reserve_tokens", 0)),
        keep_recent=int(comp_d.get("keep_recent", 12)),
        min_messages=int(comp_d.get("min_messages", 8)),
        chars_per_token=float(comp_d.get("chars_per_token", 4.0)),
        max_summary_chars=int(comp_d.get("max_summary_chars", 4800)),
        summarize_model=str(comp_d.get("summarize_model", "")),
    )

    # The mode decides when titling runs; an empty model uses each chat's own.
    titles_d = data.get("titles") or {}
    titles_mode = str(titles_d.get("mode", "first")).strip().lower()
    titles_model = str(titles_d.get("model", "")).strip()
    if titles_mode not in ("never", "first") and (not titles_mode.isdigit() or not 2 <= int(titles_mode) <= 999):
        raise ValueError("titles.mode must be never, first or a whole number from 2 to 999")
    if titles_mode == "never" and titles_model:
        raise ValueError("Remove titles.model when titles are off")
    titles = TitlesConfig(model=titles_model, mode=titles_mode)

    # --- project auto -------------------------------------------------------------
    pa_d = data.get("project_auto") or {}
    project_auto = ProjectAutoConfig(
        enabled=bool(pa_d.get("enabled", True)),
        mode=str(pa_d.get("mode", "suggest")).strip().lower(),
        create_new=bool(pa_d.get("create_new", True)),
        confidence_auto=float(pa_d.get("confidence_auto", 0.90)),
        confidence_suggest=float(pa_d.get("confidence_suggest", 0.60)),
    )
    if project_auto.mode not in ("never", "suggest", "auto"):
        raise ValueError("project_auto.mode must be never, suggest or auto")

    # --- reminders ------------------------------------------------------------------
    rem_d = data.get("reminders") or {}
    reminders = RemindersConfig(
        enabled=bool(rem_d.get("enabled", True)),
        poll_interval=float(rem_d.get("poll_interval", 20.0)),
        bell=bool(rem_d.get("bell", False)),
    )
    if args is not None and getattr(args, "no_reminders", False):
        reminders.enabled = False

    # --- ticket queue --------------------------------------------------------------
    q_d = data.get("queue") or {}
    queue = QueueConfig(
        enabled=bool(q_d.get("enabled", False)),
        start_hour=int(q_d.get("start_hour", 17)),
        end_hour=int(q_d.get("end_hour", 9)),
        poll_interval=float(q_d.get("poll_interval", 60.0)),
        claim_timeout=float(q_d.get("claim_timeout", 3600.0)),
    )
    if not 0 <= queue.start_hour <= 23 or not 0 <= queue.end_hour <= 23:
        raise ValueError("queue.start_hour and queue.end_hour must be hours from 0 to 23")
    if queue.poll_interval < 1.0:
        raise ValueError("queue.poll_interval must be at least 1 second")
    if queue.claim_timeout < 0:
        raise ValueError("queue.claim_timeout must not be negative")

    # --- options ------------------------------------------------------------------
    opts = data.get("options") or {}
    store_thinking = bool(opts.get("store_thinking", True))

    # --- deferred tool discovery ----------------------------------------------------
    discovery_raw = data.get("tool_discovery") or {}
    if not isinstance(discovery_raw, dict):
        raise ValueError("tool_discovery must be a table")
    mode = str(discovery_raw.get("mode", "auto")).strip().lower()
    if mode not in {"auto", "compact", "full"}:
        raise ValueError("tool_discovery.mode must be auto, compact or full")
    tool_discovery = ToolDiscoveryConfig(
        mode=mode,
        enabled=bool(discovery_raw.get("enabled", True)),
        max_loaded_tools=int(discovery_raw.get("max_loaded_tools", 12)),
        max_schema_tokens=int(discovery_raw.get("max_schema_tokens", 4096)),
        search_limit=int(discovery_raw.get("search_limit", 8)),
        max_search_results=int(discovery_raw.get("max_search_results", 50)),
        server_filter=str(discovery_raw.get("server_filter", "")).strip(),
        router_enabled=bool(discovery_raw.get("router_enabled", False)),
        router_model=str(discovery_raw.get("router_model", "")).strip(),
        router_base_url=str(discovery_raw.get("router_base_url", "")).strip(),
        router_api_key_env=str(discovery_raw.get("router_api_key_env", "")).strip(),
        router_timeout=float(discovery_raw.get("router_timeout", 30.0)),
        router_max_tokens=int(discovery_raw.get("router_max_tokens", 256)),
    )
    if tool_discovery.max_loaded_tools < 1:
        raise ValueError("tool_discovery.max_loaded_tools must be >= 1")
    if tool_discovery.max_schema_tokens < 1:
        raise ValueError("tool_discovery.max_schema_tokens must be >= 1")
    if not 1 <= tool_discovery.search_limit <= tool_discovery.max_search_results <= 50:
        raise ValueError("tool_discovery search limits must be between 1 and 50")
    if tool_discovery.router_timeout <= 0 or tool_discovery.router_max_tokens < 1:
        raise ValueError("tool_discovery.router_timeout and router_max_tokens must be positive")
    if tool_discovery.router_base_url and not tool_discovery.router_base_url.startswith(("http://", "https://")):
        raise ValueError("tool_discovery.router_base_url must start with http:// or https://")
    if tool_discovery.router_enabled and not tool_discovery.router_model:
        raise ValueError("tool_discovery.router_model is required when router_enabled=true")

    # --- MCP ------------------------------------------------------------------------
    servers: list[MCPServerConfig] = []
    mcp_connect_timeout = 45.0
    mcp_call_timeout = 120.0
    mcp_raw = data.get("mcp", {})
    entries: list[Any] = []
    if isinstance(mcp_raw, dict):
        entries = list(mcp_raw.get("servers") or [])
        if mcp_raw.get("connect_timeout") is not None:
            mcp_connect_timeout = float(mcp_raw["connect_timeout"])
        if mcp_raw.get("call_timeout") is not None:
            mcp_call_timeout = float(mcp_raw["call_timeout"])
            if mcp_call_timeout <= 0:
                raise ValueError("mcp.call_timeout must be > 0")
    elif isinstance(mcp_raw, list):
        entries = list(mcp_raw)
    # Back-compat: older configs (and the shipped example) used a top-level
    # [[mcp_servers]] array-of-tables, which the [mcp] table above ignores.
    if not entries:
        legacy = data.get("mcp_servers")
        if isinstance(legacy, list):
            entries = legacy
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or f"server{i + 1}")
        try:
            reconnect_initial = float(entry.get("reconnect_initial", 1.0))
            reconnect_max = float(entry.get("reconnect_max", 60.0))
            reconnect_max_attempts = int(entry.get("reconnect_max_attempts", 0))
            health_interval = float(entry.get("health_interval", 30.0))
            health_timeout = float(entry.get("health_timeout", 10.0))
            stable_seconds = float(entry.get("stable_seconds", 60.0))
            if reconnect_initial <= 0 or reconnect_max <= 0 or health_timeout <= 0:
                raise ValueError("reconnect_initial/max and health_timeout must be > 0")
            if health_interval < 0 or stable_seconds < 0 or reconnect_max_attempts < 0:
                raise ValueError("health_interval/stable_seconds/max_attempts must be >= 0")
            if reconnect_max < reconnect_initial:
                raise ValueError("reconnect_max must be >= reconnect_initial")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid MCP reconnect settings for {name!r}: {exc}") from exc
        servers.append(
            MCPServerConfig(
                name=name,
                command=_expand_env(str(entry.get("command", ""))),
                args=[_expand_env(str(a)) for a in (entry.get("args") or [])],
                env={
                    str(k): _expand_env(str(v))
                    for k, v in (entry.get("env") or {}).items()
                },
                url=_expand_env(str(entry.get("url", ""))),
                headers={
                    str(k): _expand_env(str(v))
                    for k, v in (entry.get("headers") or {}).items()
                },
                enabled=bool(entry.get("enabled", True)),
                reconnect=(bool(entry["reconnect"]) if "reconnect" in entry else None),
                reconnect_initial=reconnect_initial,
                reconnect_max=reconnect_max,
                reconnect_max_attempts=reconnect_max_attempts,
                health_interval=health_interval,
                health_timeout=health_timeout,
                stable_seconds=stable_seconds,
            )
        )
    if args is not None and getattr(args, "no_mcp", False):
        servers = []

    return AppConfig(
        project_auto=project_auto,
        tool_discovery=tool_discovery,
        llm=llm,
        catalog=catalog,
        selected=selected,
        shell=shell_cfg,
        ui=ui,
        mcp_servers=servers,
        mcp_disabled=bool(getattr(args, "no_mcp", False)),
        mcp_connect_timeout=mcp_connect_timeout,
        mcp_call_timeout=mcp_call_timeout,
        compaction=comp,
        reminders=reminders,
        queue=queue,
        titles=titles,
        global_context=str((data.get("context", {}) or {}).get("global", "")),
        topics_enabled=bool((data.get("context", {}) or {}).get("topics_enabled", True)),
        memory_enabled=bool((data.get("context", {}) or {}).get("memory_enabled", True)),
        store_thinking=store_thinking,
        chat_dir=config_dir() / "chats",
        history_file=config_dir() / "history",
        config_path=cfg_path,
        projects_dir=projects_dir,
        files_dir=files_dir,
        reminders_dir=config_dir() / "reminders",
    )


SAMPLE_CONFIG = """\
# axiomant configuration
# Location: ~/.axiomant/config.toml  (or pass --config path/to/file.toml)
# Precedence: CLI flags > environment variables > this file > defaults.
# Most settings can also be changed inside a session with /config (no restart).
#
# Models live in a catalog, not here: see the bundled axiomant/models.toml.
# Copy it to ~/.axiomant/models.toml to customize, then pick one with
# /model <id> in chat or `axiomant model <id>`. The choice is saved as default.

[llm]
# Any OpenAI-compatible endpoint. For most servers include /v1 in the URL.
base_url = "http://localhost:12345/v1"
# api_key = "sk-..."              # or set AXIOMANT_API_KEY / OPENAI_API_KEY
model = ""                        # empty = first model reported by the endpoint
temperature = 0.7
# app_title = "Axiomant"          # X-Title header sent to OpenRouter and similar
# app_referer = "axiomant.local"  # HTTP-Referer header sent to OpenRouter
# max_tokens = 4096
# system_prompt = "You are a helpful assistant."
# request_timeout = 600           # seconds
# max_tool_rounds = 200            # tool-call rounds per user message
# Provider-specific parameters merged into every request:
# extra_body = { reasoning_effort = "high" }

[media]
# files_dir = "~/axiomant/files"  # generated images, videos and audio

[projects]
# base_dir = "~/axiomant/projects"  # new project folders; relative paths start at this config file

[shell]
enabled = true
# command = ""                    # empty = platform default: PowerShell on
                                  # Windows, bash on macOS/Linux. Override with
                                  # e.g. "pwsh", "zsh" or "sh".
confirm = true                    # ask before running LLM-proposed commands
timeout = 120                     # seconds per command
# working_dir = "C:/src/myproject"
max_output_chars = 8000           # per-stream cap for command output

[ui]
show_thinking = true              # display the model's thinking/reasoning
# fullscreen = false         # true: full screen (restart to switch)
# fold_tools = true              # one line per successful tool
# fold_thinking = true           # true = compact reasoning panels
# live_answer_lines = 10         # bounded live answer preview; 0 = unbounded
markdown = true                   # render assistant answers as Markdown

[options]
store_thinking = true             # keep thinking text in chat history (display only,
                                  #  never sent back to the API)

[compaction]
# Automatic context compaction: when a conversation approaches the model's
# context window, older history is summarized so long chats keep working.
# All keys are optional; the defaults shown here are the built-in ones.
enabled = true
threshold = 0.8                  # trigger at this fraction of the usable context
# context_tokens = 0             # 0 = auto: the model catalog's `context` field,
                                 #   else fallback_context_tokens below
# fallback_context_tokens = 16384
# reserve_tokens = 0             # tokens reserved for the reply: 0 = auto
                                 #   (llm.max_tokens, else 1024)
keep_recent = 12                 # recent messages kept verbatim after compaction
min_messages = 8                 # never compact shorter chats than this
# chars_per_token = 4.0          # history size estimate (characters per token)
# max_summary_chars = 4800       # cap for the generated summary
# summarize_model = ""           # model used for summarization (empty = current)

[tool_discovery]
# Deferred tool loading keeps full schemas out of most model requests.
# auto follows the model's tool_profile; compact always uses discovery;
# full is the explicit escape hatch for all schemas.
mode = "auto"                    # auto | compact | full
enabled = true
max_loaded_tools = 12            # optional schemas per request; 0 is invalid
max_schema_tokens = 4096         # estimated budget for optional schemas
search_limit = 8                 # compact metadata results by default
max_search_results = 50
# server_filter = "github"       # optional MCP server allowlist, comma-separated

# Optional small-model reranking. It receives compact metadata only and returns
# tool IDs; it never executes tools or grants permissions.
# router_enabled = false
# router_model = ""
# router_base_url = ""            # empty = current LLM endpoint
# router_api_key_env = ""         # empty = current endpoint key resolution
# router_timeout = 30
# router_max_tokens = 256

[reminders]
# Self-scheduled reminders: the model can ask Axiomant to wake itself up at
# a given time and run an instruction as a chat turn. They only fire while a
# session is running; overdue ones fire on the next start.
enabled = true
poll_interval = 20                 # seconds between scheduler checks
# bell = false                     # ring the terminal bell when one fires

# MCP servers. Repeat [[mcp.servers]] for each server.
#
# Stdio server (launched as a subprocess):
# [[mcp.servers]]
# name = "filesystem"
# command = "npx"
# args = ["-y", "@modelcontextprotocol/server-filesystem", "C:/Users/me/Documents"]
# env = {}
#
# Streamable-HTTP server:
# [[mcp.servers]]
# name = "remote"
# url = "http://localhost:3000/mcp"
#
# Remote servers that require authentication: add a headers table. ${VAR} is
# expanded from the environment, so the token itself stays out of this file:
# [[mcp.servers]]
# name = "github"
# url = "https://api.githubcopilot.com/mcp/"
# headers = { Authorization = "Bearer ${GITHUB_TOKEN}" }
#
# connect_timeout = 45            # seconds to wait for each server at startup
# call_timeout = 120              # seconds to wait for an MCP tool call
"""