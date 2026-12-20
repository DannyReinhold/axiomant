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
"""

from __future__ import annotations

import json
import os
import secrets
import time
from typing import Any, Iterator

from .config import LLMConfig


class LLMError(Exception):
    """Friendly error communicating with the LLM endpoint."""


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


class LLMClient:
    def __init__(self, cfg: LLMConfig):
        try:
            import openai
        except ImportError as exc:  # pragma: no cover
            raise LLMError("the 'openai' package is required (pip install openai)") from exc
        self._openai = openai
        self.cfg = cfg
        api_key = cfg.api_key or os.environ.get("OPENAI_API_KEY") or "axiomant"
        kwargs: dict[str, Any] = {
            "base_url": cfg.base_url,
            "api_key": api_key,
            "timeout": cfg.request_timeout,
        }
        self._client = openai.OpenAI(**kwargs)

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
            return LLMError("authentication failed — check the api_key configuration")
        if isinstance(exc, o.NotFoundError):
            return LLMError(
                f"404 from {self.cfg.base_url} — check --base-url (should end in /v1) "
                f"and the model name (`axiomant models` lists what the endpoint offers)"
            )
        if isinstance(exc, o.APIStatusError):
            body = ""
            try:
                body = str(exc.body)[:300]
            except Exception:
                pass
            return LLMError(f"API error {exc.status_code}: {body or exc}")
        return LLMError(f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------- models

    def models(self) -> list[str]:
        try:
            return [m.id for m in self._client.models.list().data]
        except Exception as exc:
            raise self._wrap(exc) from exc

    # ---------------------------------------------------------------- streaming

    def stream_chat(
        self, messages: list[dict], tools: list[dict] | None = None,
        model: str | None = None, max_tokens: int | None = None,
    ) -> Iterator[tuple[str, Any]]:
        use_model = (model or self.cfg.model or "").strip()
        if not use_model:
            raise LLMError("no model configured — set [llm].model, --model, or AXIOMANT_MODEL")
        kwargs: dict[str, Any] = {
            "model": use_model,
            "messages": messages,
            "stream": True,
        }
        if self.cfg.temperature is not None:
            kwargs["temperature"] = self.cfg.temperature
        eff_max = max_tokens if max_tokens is not None else self.cfg.max_tokens
        if eff_max:
            kwargs["max_tokens"] = eff_max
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

                content = d.get("content")
                if isinstance(content, str) and content:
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
        except KeyboardInterrupt:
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
    key = api_key or os.environ.get("OPENAI_API_KEY") or "axiomant"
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
