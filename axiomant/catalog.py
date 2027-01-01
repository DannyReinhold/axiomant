"""Model catalog for axiomant.

A *catalog* is a static, human-editable list of models you can switch between
with ``/model`` (in chat) or ``axiomant model <id>`` (on the command line).
Each entry records:

* where the model lives  - ``provider``, ``base_url``, ``api_key``/``api_key_env``
* the ``id`` sent to the API
* metadata for current and (planned) features:
    - ``context``          context window in tokens (for future autocompaction)
    - ``supports_tools`` / ``supports_thinking``
    - ``cost_in`` / ``cost_out``   USD per 1M tokens (informational)
    - ``tags``, ``notes``

Loading order (later wins per ``id``):
    1. the catalog shipped with the package  (``axiomant/models.toml``)
    2. a user catalog, if present:
         * ``$AXIOMANT_MODELS`` when set, else
         * ``~/.axiomant/models.toml``
User entries replace shipped entries with the same ``id``; new ids are added.

The selected model is stored separately in ``~/.axiomant/state.toml`` so that
choosing a model makes it the default for future sessions.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib  # type: ignore


@dataclass
class ModelSpec:
    id: str
    provider: str = ""
    name: str = ""
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    api_key_env: str = ""
    context: int = 0
    max_output: int = 0
    supports_tools: bool = True
    # New catalog entries default to deferred discovery. An explicit full
    # profile remains the opt-out for existing integrations.
    tool_profile: str = "auto"
    supports_thinking: bool = False
    supports_vision: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    extra_body: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    cost_in: float | None = None
    cost_out: float | None = None
    notes: str = ""
    enabled: bool = True
    output: str = "text"
    media_inputs: dict[str, int] = field(default_factory=dict)
    exclusive: bool = False

    @property
    def inputs(self) -> list[str]:
        # Modalities exposed by this adapter, not every native provider feature.
        inputs = ["text", "image"] if self.supports_vision else ["text"]
        if "edit" in self.media_inputs:
            inputs.append("video")
        if "voice_reference" in self.media_inputs:
            inputs.append("audio")
        return inputs

    @property
    def capabilities(self) -> str:
        flags = ["+".join(self.inputs) + " -> " + self.output]
        if self.supports_tools:
            flags.append("tools")
        if self.supports_thinking:
            flags.append("reasoning")
        return ", ".join(flags)

    @property
    def label(self) -> str:
        return self.name or self.id

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        return ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ModelSpec":
        return cls(
            id=str(data.get("id", "")).strip(),
            provider=str(data.get("provider", "")),
            name=str(data.get("name", "")),
            base_url=str(data.get("base_url", "")),
            api_key=str(data.get("api_key", "")),
            api_key_env=str(data.get("api_key_env", "")),
            context=int(data.get("context") or 0),
            max_output=int(data.get("max_output") or 0),
            supports_tools=bool(data.get("supports_tools", data.get("output", "text") == "text")),
            tool_profile=str(data.get("tool_profile", "auto")).strip().lower(),
            supports_thinking=bool(data.get("supports_thinking", False)),
            supports_vision=bool(data.get("supports_vision", any(
                str(tag).lower() == "vision" for tag in (data.get("tags") or [])
            ))),
            temperature=data.get("temperature"),
            max_tokens=data.get("max_tokens"),
            extra_body=dict(data.get("extra_body") or {}),
            tags=[str(t) for t in (data.get("tags") or [])],
            cost_in=data.get("cost_in"),
            cost_out=data.get("cost_out"),
            notes=str(data.get("notes", "")),
            enabled=bool(data.get("enabled", True)),
            media_inputs=dict(data.get("media_inputs") or {}),
            output=str(data.get("output", "text")).strip().lower(),
            exclusive=bool(data.get("exclusive", False)),
        )


def _home() -> Path:
    env = os.environ.get("AXIOMANT_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".axiomant"


def shipped_catalog_path() -> Path:
    return Path(__file__).resolve().parent / "models.toml"


def user_catalog_path() -> Path | None:
    env = os.environ.get("AXIOMANT_MODELS")
    if env:
        return Path(env).expanduser()
    p = _home() / "models.toml"
    return p if p.is_file() else None


def state_path() -> Path:
    return _home() / "state.toml"


def _read_models(path: Path) -> list[ModelSpec]:
    try:
        raw = Path(path).read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):  # strip UTF-8 BOM (Windows editors)
            raw = raw[3:]
        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:
        return []
    out: list[ModelSpec] = []
    for entry in data.get("models") or []:
        if not isinstance(entry, dict):
            continue
        spec = ModelSpec.from_dict(entry)
        if spec.id:
            out.append(spec)
    return out


def load_catalog(shipped: Path | None = None, user: Path | None = None) -> list[ModelSpec]:
    """Merge the shipped catalog with the user catalog (user wins per id)."""
    shipped = shipped or shipped_catalog_path()
    base = _read_models(shipped) if shipped.is_file() else []
    user_path = user if user is not None else user_catalog_path()
    if user_path is None or not Path(user_path).is_file():
        return base
    extra = _read_models(Path(user_path))
    if not extra:
        return base
    index = {m.id: i for i, m in enumerate(base)}
    for spec in extra:
        if spec.id in index:
            base[index[spec.id]] = spec
        else:
            index[spec.id] = len(base)
            base.append(spec)
    return base


def load_selected_id() -> str:
    path = state_path()
    if not path.is_file():
        return ""
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except Exception:
        return ""
    sel = data.get("selected") or {}
    return str(sel.get("model") or "")


def save_selected_id(model_id: str) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    from .config_io import toml_str
    from .fileutil import atomic_write_text
    atomic_write_text(path, f'[selected]\nmodel = {toml_str(model_id)}\n')


def resolve_model(catalog: list[ModelSpec], term: str) -> ModelSpec:
    """Resolve a user-supplied selector to a catalog entry.

    Accepts: 1-based index (``3``), exact id (``qwen/qwen4-max``), the part
    after the provider slash (``qwen4-max``), a unique id prefix, a unique name
    substring, or a tag. Raises ``ValueError`` with a helpful message.
    """
    term = (term or "").strip()
    if not term:
        raise ValueError("empty model selector - try /models")
    if term.isdigit():
        i = int(term)
        if 1 <= i <= len(catalog):
            return catalog[i - 1]
        raise ValueError(f"no model #{i} - the catalog has {len(catalog)} entries")
    low = term.lower()

    def _short(m: ModelSpec) -> str:
        return m.id.rsplit("/", 1)[-1].lower()

    exact = [m for m in catalog if m.id.lower() == low]
    if not exact:
        exact = [m for m in catalog if _short(m) == low]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError("ambiguous model id: " + ", ".join(m.id for m in exact))

    prefix = [m for m in catalog if m.id.lower().startswith(low) or _short(m).startswith(low)]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        raise ValueError("ambiguous model id prefix: " + ", ".join(m.id for m in prefix))

    by_name = [m for m in catalog if low in m.name.lower()]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise ValueError("ambiguous model name: " + ", ".join(m.id for m in by_name))

    by_tag = [m for m in catalog if any(low in t.lower() for t in m.tags)]
    if len(by_tag) == 1:
        return by_tag[0]
    if len(by_tag) > 1:
        raise ValueError("ambiguous tag: " + ", ".join(m.id for m in by_tag))

    raise ValueError(f"no catalog model matching {term!r} - see /models")


def format_context(tokens: int) -> str:
    """Human-friendly context size: 1000000 -> '1M', 32768 -> '32k'."""
    if not tokens:
        return "?"
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:g}M"
    if tokens >= 1_000:
        return f"{tokens // 1_000}k"
    return str(tokens)


def apply_spec(llm: Any, spec: ModelSpec) -> None:
    """Apply a catalog entry to an LLMConfig, mutating it in place.

    Used when switching models mid-session (/model) or from the CLI
    (`axiomant model`). The API key always comes from the spec (possibly
    empty); LLMClient uses provider-aware environment fallbacks.
    """
    from .config import describe_secret  # function-level: config imports catalog

    llm.base_url = spec.base_url or type(llm).base_url
    llm.base_url_source = (
        f"catalog model '{spec.id}'" if spec.base_url else "built-in default"
    )
    if spec.id:
        llm.model = spec.id
    _key = spec.resolve_api_key()
    llm.api_key = _key
    trace = getattr(llm, "auth_trace", None)
    if trace is not None:
        if spec.api_key_env:
            stage = f"model switch: catalog '{spec.id}' via env {spec.api_key_env}"
        elif spec.api_key:
            stage = f"model switch: catalog '{spec.id}' (api_key in catalog entry)"
        else:
            stage = f"model switch: catalog '{spec.id}' (no key declared)"
        for entry in trace:
            entry["used"] = False
        trace.append({"stage": stage, "info": describe_secret(_key), "used": bool(_key)})
    llm.temperature = spec.temperature
    # Honour the catalog's documented output budget: without it requests go
    # out with no max_tokens at all and compaction falls back to a 1024-token
    # reserve, so prompts routinely overflow small local context windows.
    llm.max_tokens = spec.max_tokens or (spec.max_output or None)
    llm.extra_body = dict(spec.extra_body)
    if not getattr(llm, "supports_vision_explicit", False):
        llm.supports_vision = bool(spec.supports_vision or any(
            str(tag).lower() == "vision" for tag in spec.tags
        ))


def active_tool_profile(cfg: Any) -> str:
    """Resolve the selected model's legacy tool profile.

    ``compact`` remains a small-model alias for deferred discovery and reduced
    context previews. ``full`` explicitly requests the complete registry.
    Unknown or mismatched models use ``auto`` so custom endpoints also get
    deferred discovery unless the global policy explicitly says otherwise.
    """
    spec = getattr(cfg, "selected", None)
    model = (getattr(getattr(cfg, "llm", None), "model", "") or "").strip().lower()
    if spec is not None and spec.id.strip().lower() == model:
        profile = spec.tool_profile.strip().lower() or "full"
        if profile in {"auto", "compact", "full"}:
            return profile
    settings = getattr(cfg, "tool_discovery", None)
    mode = getattr(settings, "mode", "auto") if settings is not None else "auto"
    return mode if mode in {"auto", "compact", "full"} else "auto"


def missing_key_warning(spec: ModelSpec) -> str:
    """Short warning when the spec declares a key but none could be resolved."""
    if spec.resolve_api_key():
        return ""
    if spec.api_key or spec.api_key_env:
        env = spec.api_key_env or "api_key"
        return (
            f"no API key for {spec.provider or spec.id} - set {env} "
            "(requests may be rejected)"
        )
    return ""
