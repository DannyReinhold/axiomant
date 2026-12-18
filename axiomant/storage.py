"""Chat persistence: every chat is a JSON file in the chats directory."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Chat:
    id: str
    title: str
    created_at: float
    updated_at: float
    model: str = ""
    messages: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "model": self.model,
            "messages": self.messages,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Chat":
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            title=str(data.get("title") or "untitled"),
            created_at=float(data.get("created_at") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
            model=str(data.get("model") or ""),
            messages=list(data.get("messages") or []),
        )


class ChatStore:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, chat_id: str) -> Path:
        return self.dir / f"{chat_id}.json"

    def list(self) -> list[Chat]:
        """All chats, most recently updated first."""
        chats: list[Chat] = []
        for path in self.dir.glob("*.json"):
            try:
                chats.append(Chat.from_dict(json.loads(path.read_text(encoding="utf-8"))))
            except Exception:
                continue
        chats.sort(key=lambda c: c.updated_at, reverse=True)
        return chats

    def latest(self) -> Chat | None:
        chats = self.list()
        return chats[0] if chats else None

    def get(self, ref: str) -> Chat | None:
        """Resolve a chat by exact id, unique id prefix, or unique (case-insensitive) title."""
        ref = (ref or "").strip()
        if not ref:
            return None
        direct = self._path(ref)
        if direct.is_file():
            try:
                return Chat.from_dict(json.loads(direct.read_text(encoding="utf-8")))
            except Exception:
                return None
        chats = self.list()
        by_id = [c for c in chats if c.id.startswith(ref)]
        if len(by_id) == 1:
            return by_id[0]
        by_title = [c for c in chats if c.title.lower() == ref.lower()]
        if len(by_title) == 1:
            return by_title[0]
        if len(by_title) > 1:
            raise ValueError("multiple chats with that title: " + ", ".join(c.id for c in by_title))
        by_prefix = [c for c in chats if c.title.lower().startswith(ref.lower())]
        if len(by_prefix) == 1:
            return by_prefix[0]
        if len(by_prefix) > 1:
            raise ValueError(
                "multiple chats match that title prefix: " + ", ".join(c.id for c in by_prefix)
            )
        if len(by_id) > 1:
            raise ValueError("ambiguous chat id: " + ", ".join(c.id for c in by_id))
        return None

    def draft(self, model: str = "") -> Chat:
        """An in-memory chat that is not written to disk until it is saved."""
        now = time.time()
        return Chat(id=uuid.uuid4().hex[:12], title="untitled", created_at=now, updated_at=now, model=model)

    def create(self, title: str = "untitled", model: str = "") -> Chat:
        chat = self.draft(model)
        chat.title = title
        self.save(chat)
        return chat

    def save(self, chat: Chat) -> None:
        chat.updated_at = time.time()
        path = self._path(chat.id)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(chat.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def delete(self, chat_id: str) -> bool:
        path = self._path(chat_id)
        if path.is_file():
            path.unlink()
            return True
        return False

    def rename(self, chat_id: str, title: str) -> Chat | None:
        chat = self.get(chat_id)
        if chat is None:
            return None
        chat.title = title
        self.save(chat)
        return chat


def messages_for_api(messages: list[dict]) -> list[dict]:
    """Convert stored messages into OpenAI API format.

    - drops display-only fields (``thinking``, ``interrupted``) so they are never
      sent back to the API (keeps the conversation portable between providers)
    - drops trailing assistant messages that announced tool calls which never got
      results (e.g. after an interrupted turn), so the conversation stays valid
    """
    out: list[dict] = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            out.append({"role": "user", "content": msg.get("content", "")})
        elif role == "assistant":
            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            if not content and not tool_calls:
                continue
            entry: dict = {"role": "assistant", "content": content or None}
            if tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": (tc.get("function") or {}).get("name", ""),
                            "arguments": (tc.get("function") or {}).get("arguments", ""),
                        },
                    }
                    for tc in tool_calls
                ]
            out.append(entry)
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": msg.get("tool_call_id", ""), "content": msg.get("content", "")})
        elif role == "system":
            out.append({"role": "system", "content": msg.get("content", "")})
    # Drop a trailing assistant message whose tool calls were never executed.
    while out and out[-1]["role"] == "assistant" and out[-1].get("tool_calls"):
        out.pop()
    return out


def chat_to_markdown(chat: Chat) -> str:
    """Render a chat as a Markdown document (used by `axiomant export --md`)."""
    lines = [
        f"# {chat.title}",
        "",
        f"*chat `{chat.id}` — created "
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(chat.created_at))}, "
        f"model: {chat.model or '?'}*",
        "",
    ]
    for msg in chat.messages:
        role = msg.get("role")
        if role == "user":
            lines += ["## 🧑 User", "", str(msg.get("content", "")), ""]
        elif role == "assistant":
            if msg.get("thinking"):
                lines += ["<details><summary>🧠 Thinking</summary>", "", str(msg["thinking"]), "", "</details>", ""]
            content = msg.get("content")
            if content:
                suffix = " *(interrupted)*" if msg.get("interrupted") else ""
                lines += [f"## 🤖 Assistant{suffix}", "", str(content), ""]
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                lines += [
                    f"**🔧 tool call:** `{fn.get('name', '?')}`",
                    "",
                    "```json",
                    str(fn.get("arguments", "")),
                    "```",
                    "",
                ]
        elif role == "system":
            if msg.get("compacted"):
                lines += ["## [compaction] Context summary", "", str(msg.get("content", "")), ""]
        elif role == "tool":
            lines += ["**↩ tool result**", "", "```", str(msg.get("content", "")), "```", ""]
    return "\n".join(lines)