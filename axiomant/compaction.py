"""Automatic context compaction for axiomant.

When a conversation approaches the model's context window, older history is
summarized into a single system message so the turn can continue instead of
failing with a context-overflow error.

How it works
------------
1.  The prompt size is estimated - either from the endpoint's reported
    ``prompt_tokens`` (most accurate) or from a characters-per-token heuristic
    over the stored messages (plus the system prompt).
2.  When the estimate reaches ``threshold`` of the *usable* context
    (``context_tokens - reserve_tokens``), compaction runs.
3.  The oldest messages are cut at a user-message boundary when one exists
    (so no tool result is ever orphaned); inside a long tool-only stretch -
    a single prompt with many tool rounds - the cut falls back to a
    tool-safe assistant boundary. The dropped history is summarized by the
    LLM and replaced by one ``{"role": "system", "compacted": true}``
    message; the most recent ``keep_recent`` messages are kept verbatim.
4.  If the summarization call fails, a short mechanical note replaces the
    dropped history instead, so the context still shrinks.

The context window comes from ``compaction.context_tokens`` when set, else the
current model's ``context`` field in the model catalog, else
``compaction.fallback_context_tokens``.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from .config import AppConfig
from .llm import LLMError
from .fileutil import atomic_write_text
from .storage import Chat
from .screenshot_tool import IMAGE_TOKENS_ESTIMATE, content_to_text, is_image_message

# Rough per-message framing overhead (role, separators) in tokens.
_PER_MESSAGE_OVERHEAD = 4

# The summarization transcript is capped so the summary request itself fits
# in the context window; the middle is dropped when it is too long.
_TRANSCRIPT_CAP = 24000
_TOOL_RESULT_CAP = 1500

SUMMARY_SYSTEM_PROMPT = (
    "You are a compaction assistant. You receive a transcript of an AI "
    "assistant conversation that must be summarized because its context "
    "window is full. Write a dense summary that lets the assistant continue "
    "seamlessly. Keep: the user's goals and requirements, decisions and "
    "agreements, important file paths, names, code and configuration, "
    "commands that were run and their key results, errors encountered and "
    "how they were resolved, and any open tasks. Omit: greetings, verbose or "
    "repetitive tool output, and details that can be re-derived from the "
    "machine. Be factual and third-person. Reply with the summary only."
)

# Error fragments that mean "the prompt no longer fits the context window".
_CONTEXT_OVERFLOW_RE = re.compile(
    r"context length|context window|maximum context|context_length_exceeded|"
    r"prompt is too long|input is too long|too many tokens|context overflow|"
    r"reduce the (?:prompt|length|context)|"
    r"exceeds the (?:available )?context(?: size)?"
)


def is_context_overflow(message: str) -> bool:
    """True when an LLM error says the context window was exceeded."""
    return bool(_CONTEXT_OVERFLOW_RE.search(message or ""))


def estimate_tokens(
    messages: list[dict], chars_per_token: float = 4.0, extra_text: str = ""
) -> int:
    """Heuristic token count for a message list (no tokenizer required)."""
    cpt = max(0.5, float(chars_per_token or 4.0))
    chars = len(extra_text or "")
    for m in messages:
        chars += len(content_to_text(m.get("content")))
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            chars += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    n_msgs = len(messages) + (1 if extra_text else 0)
    images = sum(1 for m in messages if is_image_message(m))
    return int(chars / cpt) + _PER_MESSAGE_OVERHEAD * n_msgs + IMAGE_TOKENS_ESTIMATE * images


def estimate_tool_tokens(tools: list[dict] | None, chars_per_token: float = 4.0) -> int:
    """Approximate the token cost of serialized function schemas."""
    if not tools:
        return 0
    cpt = max(0.5, float(chars_per_token or 4.0))
    chars = len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
    return int(chars / cpt) + 16 + 4 * len(tools)


def resolve_context_tokens(cfg: AppConfig) -> int:
    """The context window in tokens: explicit setting, else the model catalog."""
    c = cfg.compaction
    if c.context_tokens > 0:
        return c.context_tokens
    cur = (cfg.llm.model or "").strip().lower()
    if cur:
        candidates = []
        if cfg.selected is not None and cfg.selected.id.lower() == cur:
            candidates.append(cfg.selected)
        for m in cfg.catalog:
            if m.enabled and (
                m.id.lower() == cur or m.id.rsplit("/", 1)[-1].lower() == cur
            ):
                candidates.append(m)
        for m in candidates:
            if m.context > 0:
                return m.context
    return max(1, c.fallback_context_tokens)


def resolve_reserve_tokens(cfg: AppConfig) -> int:
    """Tokens to keep free for the model's reply."""
    r = cfg.compaction.reserve_tokens
    if r > 0:
        return r
    mt = cfg.llm.max_tokens
    return mt if mt and mt > 0 else 1024


def usable_context_tokens(cfg: AppConfig) -> int:
    return max(1, resolve_context_tokens(cfg) - resolve_reserve_tokens(cfg))


def fixed_overhead_exceeds_context(
    cfg: AppConfig, extra_text: str = "", tools: list[dict] | None = None
) -> bool:
    """Whether system prompt and tool schemas alone leave no response room."""
    tokens = estimate_tokens([], cfg.compaction.chars_per_token, extra_text)
    tokens += estimate_tool_tokens(tools, cfg.compaction.chars_per_token)
    return tokens + resolve_reserve_tokens(cfg) >= resolve_context_tokens(cfg)


def should_compact(
    cfg: AppConfig,
    messages: list[dict],
    last_prompt_tokens: int | None = None,
    extra_text: str = "",
    tools: list[dict] | None = None,
    allow_short: bool = False,
) -> bool:
    """True when compaction should run before the next API request.

    ``last_prompt_tokens`` is the endpoint's reported prompt size from the
    previous request; when present it is used instead of the heuristic.
    """
    c = cfg.compaction
    if not c.enabled:
        return False
    compactable = can_compact(messages, c.keep_recent)
    if not compactable:
        return False  # compact_history would refuse - do not announce it
    # Compact profiles may compact a short but safely cut history when
    # fixed overhead consumes most of the context. The default remains
    # the original minimum-message behavior for full-profile models.
    if len(messages) < max(2, c.min_messages) and not allow_short:
        return False
    trigger = usable_context_tokens(cfg) * max(0.0, min(1.0, c.threshold))
    if trigger <= 0:
        return False
    if last_prompt_tokens:
        tokens = int(last_prompt_tokens)
    else:
        tokens = estimate_tokens(messages, c.chars_per_token, extra_text)
        tokens += estimate_tool_tokens(tools, c.chars_per_token)
    return tokens >= trigger


def find_cut_index(messages: list[dict], keep_recent: int) -> int:
    """Index where the kept window starts - on a user message if possible.

    Keeps at most ``keep_recent`` recent messages. The start is first moved
    to the next user message so the kept window begins at a clean
    conversational boundary. When the keep window holds no user message -
    e.g. a single prompt followed by many tool rounds inside one turn - it
    falls back to the next tool-safe boundary instead of giving up: never a
    ``tool`` message (its assistant parent would be orphaned), and an
    assistant tool-call message only when every one of its results is
    present. Returns 0 when there is nothing safe to cut.
    """
    n = len(messages)
    keep_recent = max(1, keep_recent)
    start = max(0, n - keep_recent)

    # Preferred cut: the next user message inside the keep window.
    probe = start
    while probe < n and messages[probe].get("role") != "user":
        probe += 1
    if probe < n:
        return probe

    # Fallback: no user message in the keep window (a long tool-only
    # stretch). Cut at the next tool-safe boundary so compaction still
    # works mid-turn instead of ending in a context-overflow error.
    start = max(0, n - keep_recent)
    while start < n:
        msg = messages[start]
        role = msg.get("role")
        if role == "tool":
            start += 1  # orphaned tool result: never a valid cut point
            continue
        calls = msg.get("tool_calls") or []
        if role == "assistant" and calls:
            # keep the whole batch only when every tool result is present
            following = messages[start + 1:start + 1 + len(calls)]
            if len(following) == len(calls) and all(
                m.get("role") == "tool" for m in following
            ):
                return start
            start += 1  # batch was cut short (interrupted): skip past it
            continue
        return start  # plain assistant / system message: safe boundary
    return 0


def can_compact(messages: list[dict], keep_recent: int) -> bool:
    """True when ``compact_history`` would actually replace something.

    Mirrors the refusal conditions in ``compact_history``: there must be a
    safe cut point (a user message, or - inside a tool-only stretch - a
    tool-safe assistant boundary, so no tool result is orphaned), and the
    cut must not leave only a previous summary to re-summarize. Callers use
    this to avoid announcing compaction when there is nothing to compact.
    """
    cut = find_cut_index(messages, keep_recent)
    if cut <= 0:
        return False
    if cut == 1 and messages[0].get("role") == "system" and messages[0].get("compacted"):
        return False
    return True


def _clip(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[:cap] + " ...[truncated]"


def render_messages_for_summary(
    messages: list[dict],
    tool_result_cap: int = _TOOL_RESULT_CAP,
    transcript_cap: int = _TRANSCRIPT_CAP,
) -> str:
    """Flatten messages into a transcript for the summarization prompt."""
    lines: list[str] = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            if m.get("compacted"):
                lines.append(
                    "PREVIOUS SUMMARY: " + _clip(content_to_text(m.get("content")), tool_result_cap)
                )
            continue
        if role == "user":
            lines.append("USER: " + _clip(content_to_text(m.get("content")), tool_result_cap))
        elif role == "assistant":
            content = content_to_text(m.get("content")).strip()
            if content:
                lines.append("ASSISTANT: " + _clip(content, tool_result_cap))
            for call in m.get("tool_calls") or []:
                fn = call.get("function") or {}
                lines.append(
                    "TOOL CALL: " + str(fn.get("name", "?")) + " "
                    + _clip(str(fn.get("arguments") or ""), tool_result_cap)
                )
        elif role == "tool":
            lines.append("TOOL RESULT: " + _clip(content_to_text(m.get("content")), tool_result_cap))
    transcript = "\n".join(lines)
    if len(transcript) > transcript_cap:
        head = transcript_cap // 3
        tail = transcript_cap - head
        transcript = (
            transcript[:head]
            + "\n...[middle of the transcript omitted]...\n"
            + transcript[-tail:]
        )
    return transcript


def summarize_with_llm(cfg: AppConfig, client, old_messages: list[dict]) -> str | None:
    """Ask the model to summarize the old history. None when it fails."""
    c = cfg.compaction
    transcript = render_messages_for_summary(old_messages)
    if not transcript.strip():
        return None
    prompt = [
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": "Transcript to summarize:\n\n" + transcript},
    ]
    max_tokens = max(256, c.max_summary_chars // 4)
    parts: list[str] = []
    try:
        for kind, payload in client.stream_chat(
            prompt,
            None,
            model=(c.summarize_model or "").strip() or None,
            max_tokens=max_tokens,
        ):
            if kind == "content":
                parts.append(payload)
    except LLMError:
        return None
    text = "".join(parts).strip()
    if not text:
        return None
    if len(text) > c.max_summary_chars:
        text = text[: c.max_summary_chars].rstrip() + " ...[summary truncated]"
    return text


def mechanical_summary(old_messages: list[dict]) -> str:
    """Fallback when the LLM summarization fails: a short note + the first ask."""
    n = len(old_messages)
    first_user = ""
    for m in old_messages:
        if m.get("role") == "user":
            first_user = content_to_text(m.get("content")).strip()
            break
    note = (
        f"[compaction] The earlier part of this conversation ({n} messages) was "
        "replaced automatically because the context limit was reached; live "
        "summarization was unavailable."
    )
    if first_user:
        note += "\nOriginal first request: " + first_user.splitlines()[0][:200]
    return note


def compact_history(cfg: AppConfig, chat: Chat, client) -> bool:
    """Compact the chat in place. Returns True when something was replaced."""
    c = cfg.compaction
    messages = chat.messages
    cut = find_cut_index(messages, c.keep_recent)
    if cut <= 0:
        return False
    if cut == 1 and messages[0].get("role") == "system" and messages[0].get("compacted"):
        return False  # only a previous summary would be re-summarized
    old = messages[:cut]
    kept = messages[cut:]
    archive = {
        "chat_id": chat.id, "archived_at": time.time(),
        "revision": chat.revision, "messages": old,
    }
    atomic_write_text(
        cfg.chat_dir.parent / "compaction-archive" / f"{chat.id}-{uuid.uuid4().hex}.json",
        json.dumps(archive, ensure_ascii=False, indent=2),
    )
    summary = summarize_with_llm(cfg, client, old)
    if summary is None:
        summary = mechanical_summary(old)
        # keep any earlier summary so nothing is lost on repeated failures
        if messages[0].get("role") == "system" and messages[0].get("compacted"):
            summary = content_to_text(messages[0].get("content")) + "\n\n" + summary
    summary_msg: dict[str, Any] = {
        "role": "system",
        "content": summary,
        "compacted": True,
    }
    chat.messages = [summary_msg] + kept
    return True