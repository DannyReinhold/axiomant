"""OpenAI-compatible streaming client.

Works with any endpoint that implements ``/v1/chat/completions`` (OpenAI,
llama.cpp, vLLM, Ollama, LM Studio, OpenRouter, …). Streaming deltas are
translated into a small event stream:

    ("thinking", str)     reasoning / chain-of-thought text
    ("content", str)      answer text
    ("tool_delta", str)   tool-call name/argument fragment, as it arrives
                          (feeds the live token-rate estimate; the assembled
                          calls still come once, at the end)
    ("tool_calls", list)  assembled tool calls (emitted once, at the end)
    ("ttft", float)       seconds from request start to first token (prefill)
    ("gen_span", float)   seconds from the first generated token to the last:
                          the window generation actually occupied
    ("timings", dict)     llama.cpp-style `timings` from the final chunk, when
                          the endpoint sends them (polystrata, llama.cpp)
    ("usage", dict)       token usage, when the endpoint reports it
    ("done", str)         finish reason
    ("notice", str)       transparent request-compatibility retry
"""

from __future__ import annotations
from . import cancellation

import json
import os
import secrets
import time
from typing import Any, Iterator

from .config import LLMConfig, describe_secret


class LLMError(Exception):
    """Friendly error communicating with the LLM endpoint."""


def is_reasoning_temperature_conflict(message: str) -> bool:
    """Whether an endpoint asks us to omit temperature for reasoning/tools."""
    text = message.lower()
    return (
        "temperature" in text
        and "reasoning" in text
        and any(marker in text for marker in (
            "conflict", "omit 'temperature'", 'omit "temperature"',
            "sampling default", "sampling defaults",
            "controlled by reasoning_effort", "controlled by reasoning",
        ))
    )


def is_tool_calling_rejection(message: str) -> bool:
    """Conservatively recognize errors that justify retrying without tools.

    An arbitrary HTTP 400 is not enough: sampling, context and authentication
    errors must remain visible instead of silently disabling the agent tools.
    """
    text = message.lower()
    if not ("tool" in text or "function" in text):
        return False
    if is_reasoning_temperature_conflict(text):
        return False
    markers = (
        "tools are not supported", "tools not supported",
        "tool calling is not supported", "tool calling not supported",
        "tool calls are not supported", "does not support tools",
        "doesn't support tools", "does not support function calling",
        "function calling is not supported", "function calling not supported",
        "functions are not supported", "tool support is disabled",
        "tools are disabled",
    )
    if any(marker in text for marker in markers):
        return True
    bad_parameter = any(marker in text for marker in (
        "unknown", "unsupported", "unrecognized", "invalid", "unexpected", "extra",
    ))
    names_parameter = (
        ("tools" in text or "tool_calls" in text or "functions" in text)
        and ("param" in text or "argument" in text)
    )
    return bad_parameter and names_parameter


def _as_text(value: Any) -> str:
    """Best-effort conversion of a reasoning field into text.

    Different providers express reasoning differently:
    - DeepSeek / llama.cpp: ``reasoning_content`` as a plain string
    - OpenRouter: ``reasoning`` (string or ``{"summary": ...}``)
    - Some gateways: ``thinking`` or ``reasoning_details`` (list of blocks)
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "summary", "content", "thinking"):
            inner = value.get(key)
            if isinstance(inner, str):
                return inner
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("summary") or ""
                if text:
                    parts.append(str(text))
        return "\n".join(parts)
    return str(value)


def _extract_reasoning(delta: dict) -> str:
    for key in ("reasoning_content", "reasoning", "thinking", "reasoning_details"):
        if key in delta:
            text = _as_text(delta[key])
            if text:
                return text
    return ""


def _content_parts(value: Any) -> tuple[str, str]:
    """Split provider content deltas into reasoning and visible answer text.

    Most Chat Completions endpoints use a string for ``delta.content``. Mistral
    can instead send a list of typed blocks, including ``thinking`` blocks with
    nested text and ordinary ``text`` blocks. The OpenAI Python model only
    declares ``content: str | None``, so a non-conforming provider can survive
    deserialization as a list and must not be silently discarded here.
    """
    if value is None:
        return "", ""
    if isinstance(value, str):
        return "", value
    if not isinstance(value, list):
        return "", str(value)
    reasoning: list[str] = []
    answer: list[str] = []
    for part in value:
        if isinstance(part, str):
            answer.append(part)
            continue
        if not isinstance(part, dict):
            continue
        kind = str(part.get("type") or "")
        text = part.get("text") or part.get("content") or part.get("summary")
        if kind in ("thinking", "reasoning", "reasoning_content"):
            nested = part.get("thinking")
            reasoning.append(_as_text(nested if nested is not None else text))
        elif kind in ("text", "output_text", "input_text"):
            answer.append(text if isinstance(text, str) else _as_text(text))
        elif not kind and text:
            # Gateways that omit ``type`` use the same plain-text block shape.
            answer.append(text if isinstance(text, str) else _as_text(text))
    return "\n".join(part for part in reasoning if part), "".join(answer)


# Provider-typical key env vars, matched against the endpoint host.
_PROVIDER_KEY_VARS = [
    ("openrouter.ai", "OPENROUTER_API_KEY"),
    ("api.openai.com", "OPENAI_API_KEY"),
    ("api.elevenlabs.io", "ELEVENLABS_API_KEY"),
    ("api.grok.com", "XAI_API_KEY"),
    ("api.x.ai", "XAI_API_KEY"),
    ("mistral.ai", "MISTRAL_API_KEY"),
]


def _provider_key_var(base_url: str) -> str | None:
    host = (base_url or "").lower()
    return next((var for fragment, var in _PROVIDER_KEY_VARS if fragment in host), None)


def resolve_api_key(cfg: LLMConfig) -> str:
    """Resolve a key without sending another provider's key to this endpoint.

    An explicit configured key wins. For known hosted providers, only that
    provider's environment variable is used as a fallback; local/custom
    endpoints retain the generic OpenAI-compatible fallback.
    """
    if cfg.api_key:
        return cfg.api_key
    provider_var = _provider_key_var(cfg.base_url)
    if provider_var:
        return os.environ.get(provider_var, "")
    return os.environ.get("OPENAI_API_KEY", "") or "axiomant"


def render_auth_diagnostics(cfg: LLMConfig) -> str:
    """Masked diagnostics for a 401/403: how key and endpoint were derived.

    Never prints a full secret - only masked prefix/suffix and lengths.
    """
    lines: list[str] = []
    lines.append("Diagnostics (evaluation order - later stages override earlier ones):")
    trace = getattr(cfg, "auth_trace", None) or []
    if trace:
        for i, entry in enumerate(trace, 1):
            mark = "   <-- used" if entry.get("used") else ""
            lines.append(f"  {i}. {entry['stage']}: {entry['info']}{mark}")
    else:
        lines.append("  (no trace recorded - config was not built by load_config)")
    source = getattr(cfg, "base_url_source", "") or "unknown"
    lines.append(f"  endpoint: {cfg.base_url}  (source: {source})")

    host = cfg.base_url.lower()
    provider_var = _provider_key_var(cfg.base_url)
    lines.append("Relevant environment variables right now:")
    seen: set[str] = set()
    for var in (provider_var, "AXIOMANT_API_KEY", "OPENAI_API_KEY"):
        if not var or var in seen:
            continue
        seen.add(var)
        lines.append(f"  {var}: {describe_secret(os.environ.get(var, ''))}")

    lines.append("What could be wrong:")
    winner = next((e for e in trace if e.get("used")), None)
    if winner is not None:
        lines.append(f"  - the key being sent comes from: {winner['stage']}")
        if provider_var and provider_var not in winner["stage"]:
            lines.append(
                f"  - mismatch: this endpoint expects a {provider_var} key, but the"
                " key comes from a different source - it is probably a key for"
                " another provider"
            )
    elif provider_var and not os.environ.get(provider_var, ""):
        lines.append(
            f"  - no api key was resolved: {provider_var} is not set for this endpoint"
        )
    else:
        lines.append("  - no api key was resolved from any source")
    if "localhost" in host or "127.0.0.1" in host:
        lines.append(
            "  - this is a local endpoint: most local servers ignore the key;"
            " a 401 here usually means an auth proxy in between"
        )
    else:
        lines.append(
            "  - keys are provider-specific: a key for provider A is rejected"
            " by provider B"
        )
    lines.append(
        "  - env vars must be set in the same terminal Axiomant was started"
        " from (on Windows, after 'setx' open a NEW terminal)"
    )
    lines.append("  - check in the provider console whether the key is still active")
    return "\n".join(lines)


class LLMClient:
    def __init__(self, cfg: LLMConfig):
        try:
            import openai
        except ImportError as exc:  # pragma: no cover
            raise LLMError("the 'openai' package is required (pip install openai)") from exc
        self._openai = openai
        self.cfg = cfg
        api_key = resolve_api_key(cfg)
        # Build default headers for providers like OpenRouter that identify the app
        default_headers = {}
        if cfg.app_title:
            default_headers["X-Title"] = cfg.app_title
        if cfg.app_referer:
            default_headers["HTTP-Referer"] = cfg.app_referer
        kwargs: dict[str, Any] = {
            "base_url": cfg.base_url,
            "api_key": api_key,
            "timeout": cfg.request_timeout,
        }
        if default_headers:
            kwargs["default_headers"] = default_headers
        self._client = openai.OpenAI(**kwargs)
        self._omit_temperature = False
        self._compatibility_key: tuple[str, str] | None = None
        self._use_responses_api = False

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ errors

    def _wrap(self, exc: Exception) -> LLMError:
        o = self._openai
        if isinstance(exc, o.APIConnectionError):
            return LLMError(f"could not reach endpoint {self.cfg.base_url!r} — is the server running?")
        if isinstance(exc, o.AuthenticationError):
            return LLMError(
                "authentication failed — check the api_key configuration\n\n"
                + render_auth_diagnostics(self.cfg)
            )
        if isinstance(exc, o.NotFoundError):
            return LLMError(
                f"404 from {self.cfg.base_url} — check --base-url (should end in /v1) "
                f"and the model name (`axiomant models` lists what the endpoint offers)"
            )
        if isinstance(exc, o.APIStatusError):
            body = getattr(exc, "body", None)
            detail = ""
            if isinstance(body, dict):
                error = body.get("error", body)
                if isinstance(error, dict):
                    # Keep the provider's complete remediation message. The old
                    # 300-character repr truncated exactly the useful part.
                    detail = str(error.get("message") or "")
                    param = error.get("param")
                    if param:
                        detail += f" (param: {param})"
            if not detail:
                detail = str(body or exc)[:2000]
            return LLMError(f"API error {exc.status_code}: {detail}")
        return LLMError(f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------- models

    def models(self) -> list[str]:
        try:
            return [m.id for m in self._client.models.list().data]
        except Exception as exc:
            raise self._wrap(exc) from exc

    # ---------------------------------------------------------------- streaming

    def _stream_chat_once(
        self, messages: list[dict], tools: list[dict] | None = None,
        model: str | None = None, max_tokens: int | None = None,
        *, omit_temperature: bool = False,
    ) -> Iterator[tuple[str, Any]]:
        use_model = (model or self.cfg.model or "").strip()
        if not use_model:
            raise LLMError("no model configured — set [llm].model, --model, or AXIOMANT_MODEL")
        kwargs: dict[str, Any] = {
            "model": use_model,
            "messages": messages,
            "stream": True,
        }
        if self.cfg.temperature is not None and not omit_temperature:
            kwargs["temperature"] = self.cfg.temperature
        eff_max = max_tokens if max_tokens is not None else self.cfg.max_tokens
        if eff_max:
            max_param = (
                "max_completion_tokens"
                if _provider_key_var(self.cfg.base_url) == "OPENAI_API_KEY"
                else "max_tokens"
            )
            kwargs[max_param] = eff_max
        if tools:
            kwargs["tools"] = tools
        if self.cfg.extra_body:
            kwargs["extra_body"] = dict(self.cfg.extra_body)

        # Ask for token-usage stats; endpoints that reject the parameter
        # get a transparent retry without it.
        try:
            stream = self._client.chat.completions.create(
                stream_options={"include_usage": True}, **kwargs
            )
        except Exception as exc:
            wrapped = self._wrap(exc)
            text = str(wrapped).lower()
            unsupported = (
                "stream_options" in text or "include_usage" in text
            ) and ("unknown" in text or "unsupported" in text or "invalid" in text
                   or "unrecognized" in text or "extra" in text)
            if not unsupported:
                raise wrapped from exc
            try:
                stream = self._client.chat.completions.create(**kwargs)
            except Exception as retry_exc:
                raise self._wrap(retry_exc) from retry_exc

        tool_acc: dict[int, dict] = {}
        finish: str | None = None
        usage: dict | None = None
        timings: dict | None = None
        t_start = time.monotonic()
        t_first_at: float | None = None   # first generated token, absolute clock
        t_last: float | None = None       # last chunk that carried generated text
        first_token = False
        try:
            for chunk in stream:
                cancellation.check()
                u = getattr(chunk, "usage", None)
                if u is not None:
                    usage = {
                        "prompt_tokens": getattr(u, "prompt_tokens", None),
                        "completion_tokens": getattr(u, "completion_tokens", None),
                        "total_tokens": getattr(u, "total_tokens", None),
                    }
                tim = getattr(chunk, "timings", None)   # extra field, llama.cpp-style
                if tim is None:
                    me = getattr(chunk, "model_extra", None)
                    if isinstance(me, dict):
                        tim = me.get("timings")
                if tim:
                    timings = tim
                choices = getattr(chunk, "choices", None)
                if not choices:  # e.g. the trailing usage-only chunk
                    continue
                if not first_token:
                    first_token = True
                    t_first_at = time.monotonic()
                    yield ("ttft", t_first_at - t_start)
                choice = choices[0]
                if choice.finish_reason:
                    finish = choice.finish_reason
                delta = choice.delta
                if delta is None:
                    continue
                try:
                    d = delta.model_dump(exclude_none=True)
                except Exception:
                    d = dict(delta)

                reasoning = _extract_reasoning(d)
                if reasoning:
                    t_last = time.monotonic()
                    yield ("thinking", reasoning)

                reasoning_from_content, content = _content_parts(d.get("content"))
                if reasoning_from_content:
                    t_last = time.monotonic()
                    yield ("thinking", reasoning_from_content)
                if content:
                    t_last = time.monotonic()
                    yield ("content", content)

                for tc in d.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = int(tc.get("index", 0))
                    acc = tool_acc.setdefault(
                        idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                    )
                    if tc.get("id"):
                        acc["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    name = fn.get("name")
                    if name:
                        current = acc["function"]["name"]
                        if not current:
                            acc["function"]["name"] = name
                        elif not name.startswith(current) and not current.startswith(name):
                            acc["function"]["name"] += name
                        t_last = time.monotonic()
                        yield ("tool_delta", name)
                    arguments = fn.get("arguments")
                    if arguments:
                        acc["function"]["arguments"] += arguments
                        t_last = time.monotonic()
                        yield ("tool_delta", arguments)
        except (KeyboardInterrupt, GeneratorExit):
            try:
                stream.close()
            except Exception:
                pass
            raise
        except Exception as exc:
            raise self._wrap(exc) from exc

        calls = []
        for idx in sorted(tool_acc):
            acc = tool_acc[idx]
            if not acc["function"]["name"]:
                continue
            if not acc["id"]:
                acc["id"] = f"call_{idx}_{secrets.token_hex(4)}"
            calls.append(acc)
        if calls:
            yield ("tool_calls", calls)
        if t_first_at is not None and t_last is not None and t_last >= t_first_at:
            yield ("gen_span", t_last - t_first_at)
        if timings:
            yield ("timings", timings)
        if usage and any(usage.values()):
            yield ("usage", usage)
        yield ("done", finish)

    def _stream_responses_once(
        self, messages: list[dict], tools: list[dict] | None = None,
        model: str | None = None, max_tokens: int | None = None,
        *, omit_temperature: bool = False,
    ) -> Iterator[tuple[str, Any]]:
        """Request compatibility path for providers that recommend Responses."""
        from .responses import responses_kwargs, stream_responses

        kwargs = responses_kwargs(
            self.cfg, messages, tools, model, max_tokens,
            omit_temperature=omit_temperature,
        )
        try:
            responses = getattr(self._client, "responses", None)
            if responses is None:
                raise LLMError(
                    "this endpoint requires /v1/responses, but the installed "
                    "openai package does not provide it - upgrade openai"
                )
            stream = responses.create(**kwargs)
            yield from stream_responses(stream)
        except LLMError:
            raise
        except Exception as exc:
            raise self._wrap(exc) from exc

    def stream_chat(
        self, messages: list[dict], tools: list[dict] | None = None,
        model: str | None = None, max_tokens: int | None = None,
    ) -> Iterator[tuple[str, Any]]:
        """Stream with narrow retries for explicit provider compatibility errors.

        Chat Completions remains the default. A provider that explicitly says
        its reasoning/tools conflict requires /v1/responses is retried there,
        with tools preserved. Other errors are never hidden by changing APIs.
        """
        from .responses import is_responses_api_conflict

        request_key = (
            self.cfg.base_url, (model or self.cfg.model or "").strip(),
        )
        # Compaction may override the model on the same client. Never leak a
        # compatibility choice from one endpoint/model to another.
        same_request_shape = getattr(self, "_compatibility_key", None) == request_key
        omit_temperature = (
            getattr(self, "_omit_temperature", False) and same_request_shape
        )
        use_responses = (
            getattr(self, "_use_responses_api", False) and same_request_shape
        )
        while True:
            emitted = False
            try:
                once = (
                    self._stream_responses_once
                    if use_responses else self._stream_chat_once
                )
                for event in once(
                    messages, tools, model, max_tokens,
                    omit_temperature=omit_temperature,
                ):
                    emitted = True
                    yield event
                return
            except LLMError as exc:
                # Never repeat a request after output: doing so could duplicate
                # answer text or tool calls in the conversation.
                if emitted:
                    raise
                message = str(exc)
                if (
                    not use_responses
                    and tools
                    and is_responses_api_conflict(message)
                ):
                    use_responses = True
                    self._use_responses_api = True
                    self._compatibility_key = request_key
                    self._omit_temperature = False
                    omit_temperature = False
                    yield ("notice", (
                        "[llm] Chat Completions rejected reasoning/tools - "
                        "retrying with /v1/responses (tools kept)"
                    ))
                    continue
                if (
                    use_responses
                    or omit_temperature
                    or self.cfg.temperature is None
                    or not is_reasoning_temperature_conflict(message)
                ):
                    raise
                omit_temperature = True
                self._omit_temperature = True
                self._compatibility_key = request_key
                self._use_responses_api = False
                yield ("notice", (
                    "[llm] endpoint rejected temperature with reasoning/tools - "
                    "retrying with endpoint sampling defaults (tools kept)"
                ))


def probe_endpoint(base_url: str, api_key: str = "", timeout: float = 8.0) -> bool:
    """Cheap reachability check for an OpenAI-compatible endpoint.

    Lists models (no completion is generated) with a short timeout and
    returns True when the endpoint answers. Used to decide whether a
    catalog model should become the persistent default.
    """
    try:
        import openai
    except ImportError:
        return False
    key = api_key or resolve_api_key(LLMConfig(base_url=base_url))
    client = None
    try:
        client = openai.OpenAI(base_url=base_url, api_key=key, timeout=timeout, max_retries=0)
        client.models.list()
        return True
    except Exception:
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
