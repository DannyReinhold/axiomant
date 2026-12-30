"""OpenAI Responses API compatibility for reasoning models with function tools.

The transport is opt-in through LLMClient's narrow compatibility fallback. It
keeps Axiomant's internal Chat Completions message/tool format at the agent
boundary and translates requests and streaming events only at the API edge.
"""
from __future__ import annotations
from . import cancellation

from copy import deepcopy
import secrets
import time
from typing import Any, Iterator

from .config import LLMConfig
from .llm import LLMError


def is_responses_api_conflict(message: str) -> bool:
    """Recognize an explicit Chat Completions -> Responses API recommendation."""
    text = message.lower()
    return (
        "chat completions" in text
        and ("/v1/responses" in text or "responses api" in text)
        and ("conflict" in text or "not supported" in text or "unsupported" in text)
    )


def _dump(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        return value.model_dump(exclude_none=True)
    except Exception:
        return dict(value)


def _content_parts(content: Any, *, output: bool) -> list[dict[str, Any]]:
    """Convert Chat Completions content parts to Responses message parts."""
    if content is None:
        return []
    if not isinstance(content, list):
        text = str(content)
        kind = "output_text" if output else "input_text"
        return [{"type": kind, "text": text}] if text else []

    parts: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            kind = "output_text" if output else "input_text"
            parts.append({"type": kind, "text": str(part)})
            continue
        kind = part.get("type")
        if kind in ("text", "input_text", "output_text"):
            text = str(part.get("text") or "")
            if text:
                kind = "output_text" if output else "input_text"
                parts.append({"type": kind, "text": text})
        elif kind in ("image_url", "input_image"):
            if output:
                raise LLMError("Responses API fallback cannot replay an assistant image message")
            image = part.get("image_url") or {}
            if isinstance(image, str):
                image = {"url": image}
            url = part.get("image_url") if kind == "input_image" else image.get("url")
            if isinstance(url, dict):
                url = url.get("url")
            url = url or part.get("url")
            if not url:
                raise LLMError("Responses API fallback received an image without a URL")
            converted = {"type": "input_image", "image_url": url}
            detail = part.get("detail") or image.get("detail")
            if detail:
                converted["detail"] = detail
            parts.append(converted)
        elif not output and kind in ("input_file", "input_audio", "input_video"):
            parts.append(deepcopy(part))
        else:
            raise LLMError(f"Responses API fallback cannot convert content part {kind!r}")
    return parts


def responses_input(messages: list[dict]) -> tuple[str | None, list[dict]]:
    """Translate stored/API messages into instructions plus Responses input items."""
    instructions: list[str] = []
    items: list[dict] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            parts = _content_parts(content, output=False)
            text = "\n".join(str(p.get("text") or "") for p in parts if p.get("type") == "input_text")
            if text:
                instructions.append(text)
        elif role == "user":
            items.append({"role": "user", "content": _content_parts(content, output=False)})
        elif role == "assistant":
            content_parts = _content_parts(content, output=True)
            if content_parts:
                items.append({"role": "assistant", "content": content_parts})
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                call_id = str(call.get("call_id") or call.get("id") or "")
                name = str(function.get("name") or call.get("name") or "")
                if not call_id or not name:
                    continue
                item = {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": str(function.get("arguments") or call.get("arguments") or "{}"),
                }
                # Plain Chat Completions history works without Responses item IDs.
                if call.get("response_id"):
                    item["id"] = str(call["response_id"])
                items.append(item)
        elif role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            if not call_id:
                continue
            raw_output = content if isinstance(content, (str, list)) else str(content or "")
            output = (
                _content_parts(raw_output, output=False)
                if isinstance(raw_output, list) else raw_output
            )
            items.append({"type": "function_call_output", "call_id": call_id, "output": output})
    return ("\n\n".join(instructions) or None), items


def responses_tools(tools: list[dict] | None) -> list[dict]:
    """Flatten Chat Completions function schemas for the Responses API."""
    converted: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            raise LLMError("Responses API fallback received an invalid tool schema")
        function = tool.get("function")
        if tool.get("type") == "function" and isinstance(function, dict):
            item = deepcopy(function)
            item["type"] = "function"
        elif tool.get("type") == "function" and tool.get("name"):
            item = deepcopy(tool)
        else:
            raise LLMError("Responses API fallback supports function tools only")
        converted.append(item)
    return converted


def responses_kwargs(
    cfg: LLMConfig,
    messages: list[dict],
    tools: list[dict] | None,
    model: str | None,
    max_tokens: int | None,
    *,
    omit_temperature: bool = False,
) -> dict[str, Any]:
    use_model = (model or cfg.model or "").strip()
    if not use_model:
        raise LLMError("no model configured - set [llm].model, --model, or AXIOMANT_MODEL")
    instructions, input_items = responses_input(messages)
    kwargs: dict[str, Any] = {
        "model": use_model,
        "input": input_items,
        "stream": True,
        "store": False,  # saved chat history remains the source of truth
    }
    if instructions:
        kwargs["instructions"] = instructions
    if cfg.temperature is not None and not omit_temperature:
        kwargs["temperature"] = cfg.temperature
    effective_max = max_tokens if max_tokens is not None else cfg.max_tokens
    if effective_max:
        kwargs["max_output_tokens"] = effective_max
    if tools:
        kwargs["tools"] = responses_tools(tools)

    extra = deepcopy(cfg.extra_body or {})
    effort = extra.pop("reasoning_effort", None)
    reasoning = extra.pop("reasoning", None)
    if effort is not None or reasoning is not None:
        converted_reasoning = dict(reasoning or {})
        if effort is not None:
            converted_reasoning["effort"] = effort
        kwargs["reasoning"] = converted_reasoning
    if "store" in extra:
        kwargs["store"] = extra.pop("store")
    if extra:
        kwargs["extra_body"] = extra
    return kwargs


def stream_responses(stream: Any) -> Iterator[tuple[str, Any]]:
    """Translate Responses streaming events into Axiomant's normal event stream."""
    tool_acc: dict[int, dict] = {}
    finish: str | None = None
    usage: dict | None = None
    t_start = time.monotonic()
    t_first_at: float | None = None
    t_last: float | None = None

    def generated() -> float | None:
        nonlocal t_first_at, t_last
        now = time.monotonic()
        t_last = now
        if t_first_at is None:
            t_first_at = now
            return now - t_start
        return None

    def tool_at(index: int) -> dict:
        return tool_acc.setdefault(index, {
            "id": "", "type": "function",
            "function": {"name": "", "arguments": ""},
        })

    try:
        for event in stream:
            cancellation.check()
            data = _dump(event)
            kind = str(data.get("type") or "")
            if kind in ("response.output_text.delta", "response.refusal.delta"):
                delta = str(data.get("delta") or "")
                if delta:
                    ttft = generated()
                    if ttft is not None:
                        yield ("ttft", ttft)
                    yield ("content", delta)
            elif kind.startswith("response.reasoning_") and kind.endswith(".delta"):
                delta = str(data.get("delta") or "")
                if delta:
                    ttft = generated()
                    if ttft is not None:
                        yield ("ttft", ttft)
                    yield ("thinking", delta)
            elif kind == "response.output_item.added":
                item = data.get("item") or {}
                if item.get("type") == "function_call":
                    index = int(data.get("output_index") or 0)
                    acc = tool_at(index)
                    acc["id"] = str(item.get("call_id") or item.get("id") or "")
                    acc["function"]["name"] = str(item.get("name") or "")
                    name = acc["function"]["name"]
                    if name:
                        ttft = generated()
                        if ttft is not None:
                            yield ("ttft", ttft)
                        yield ("tool_delta", name)
            elif kind == "response.function_call_arguments.delta":
                index = int(data.get("output_index") or 0)
                delta = str(data.get("delta") or "")
                if delta:
                    tool_at(index)["function"]["arguments"] += delta
                    ttft = generated()
                    if ttft is not None:
                        yield ("ttft", ttft)
                    yield ("tool_delta", delta)
            elif kind == "response.output_item.done":
                item = data.get("item") or {}
                if item.get("type") == "function_call":
                    index = int(data.get("output_index") or 0)
                    acc = tool_at(index)
                    acc["id"] = str(item.get("call_id") or item.get("id") or acc["id"])
                    acc["function"]["name"] = str(item.get("name") or acc["function"]["name"])
                    # Complete arguments replace deltas, avoiding duplication.
                    acc["function"]["arguments"] = str(item.get("arguments") or "{}")
            elif kind == "response.error":
                error = data.get("error") or data
                raise LLMError(f"Responses API error: {error.get('message') or error}")
            elif kind in ("response.completed", "response.incomplete", "response.failed"):
                response = data.get("response") or {}
                status = str(response.get("status") or kind.removeprefix("response."))
                if status == "failed":
                    error = response.get("error") or {}
                    raise LLMError(f"Responses API failed: {error.get('message') or error}")
                finish = status
                raw_usage = response.get("usage") or {}
                if raw_usage:
                    usage = {
                        "prompt_tokens": raw_usage.get("input_tokens"),
                        "completion_tokens": raw_usage.get("output_tokens"),
                        "total_tokens": raw_usage.get("total_tokens"),
                    }
    except (KeyboardInterrupt, GeneratorExit):
        try:
            stream.close()
        except Exception:
            pass
        raise

    calls = []
    for index in sorted(tool_acc):
        acc = tool_acc[index]
        if not acc["function"]["name"]:
            continue
        if not acc["id"]:
            acc["id"] = f"call_{index}_{secrets.token_hex(4)}"
        calls.append(acc)
    if calls:
        # ``incomplete``/``max_output_tokens`` may contain a partially streamed
        # function call.  Keep that finish reason visible to the agent instead
        # of disguising truncated JSON as a normal, executable tool call.
        if finish not in {"incomplete", "max_output_tokens", "length"}:
            finish = "tool_calls"
        yield ("tool_calls", calls)
    if t_first_at is not None and t_last is not None and t_last >= t_first_at:
        yield ("gen_span", t_last - t_first_at)
    if usage and any(value is not None for value in usage.values()):
        yield ("usage", usage)
    yield ("done", "stop" if finish == "completed" else finish)
