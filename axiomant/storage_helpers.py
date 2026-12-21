"""API and Markdown helpers kept separate from SQLite storage."""
from __future__ import annotations

import time

from .database import Chat
from .screenshot_tool import content_to_text


def messages_for_api(messages: list[dict]) -> list[dict]:
    """Project stored history into a valid OpenAI tool-call sequence."""
    out: list[dict] = []
    pending: list[str] = []

    def finish_batch() -> None:
        for call_id in pending:
            out.append({"role": "tool", "tool_call_id": call_id,
                        "content": "ERROR: tool call was interrupted before a result was saved."})
        pending.clear()

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "")
            if call_id not in pending:
                continue
            pending.remove(call_id)
            out.append({"role": "tool", "tool_call_id": call_id,
                        "content": str(msg.get("content") or "")})
            continue
        finish_batch()
        if role in ("user", "system"):
            content = msg.get("content")
            if not isinstance(content, list):
                content = str(content or "")
            out.append({"role": role, "content": content})
        elif role == "assistant":
            content = msg.get("content")
            calls = []
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                call_id, name = str(tc.get("id") or ""), str(fn.get("name") or "")
                if not call_id or not name:
                    continue
                calls.append({"id": call_id, "type": "function", "function": {
                    "name": name, "arguments": str(fn.get("arguments") or "")}})
                pending.append(call_id)
            if content or calls:
                if content is not None and not isinstance(content, (str, list)):
                    content = str(content)
                entry = {"role": "assistant", "content": content or None}
                if calls:
                    entry["tool_calls"] = calls
                out.append(entry)
    finish_batch()
    return out


def chat_to_markdown(chat: Chat) -> str:
    """Render a chat as Markdown (used by `axiomant export --md`)."""
    lines = [
        f"# {chat.title}", "",
        f"*chat `{chat.id}` — created "
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(chat.created_at))}, "
        f"model: {chat.model or '?'}*", "",
    ]
    if chat.topic:
        lines += [f"Topic: {chat.topic} ({chat.topic_source})", ""]
    for msg in chat.messages:
        role = msg.get("role")
        if role == "user":
            lines += ["## 🧑 User", "", content_to_text(msg.get("content")), ""]
        elif role == "assistant":
            if msg.get("thinking"):
                lines += ["<details><summary>🧠 Thinking</summary>", "", str(msg["thinking"]), "", "</details>", ""]
            content = msg.get("content")
            if content:
                content = content_to_text(content)
                suffix = " *(interrupted)*" if msg.get("interrupted") else ""
                lines += [f"## 🤖 Assistant{suffix}", "", str(content), ""]
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                lines += ["**🔧 tool call:** `" + str(fn.get("name", "?")) + "`", "",
                          "```json", str(fn.get("arguments", "")), "```", ""]
        elif role == "system":
            if msg.get("compacted"):
                lines += ["## [compaction] Context summary", "", content_to_text(msg.get("content")), ""]
        elif role == "tool":
            lines += ["**↩ tool result**", "", "```", content_to_text(msg.get("content")), "```", ""]
    return "\n".join(lines)