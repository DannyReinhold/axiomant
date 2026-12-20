"""Chat persistence: every chat is a JSON file in the chats directory."""

from __future__ import annotations

import json
import time
import uuid
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .fileutil import atomic_write_text, file_lock


@dataclass
class Chat:
    id: str
    title: str
    created_at: float
    updated_at: float
    model: str = ""
    messages: list[dict] = field(default_factory=list)
    revision: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "model": self.model,
            "messages": self.messages,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Chat":
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            revision=int(data.get("revision") or 0),
            title=str(data.get("title") or "untitled"),
            created_at=float(data.get("created_at") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
            model=str(data.get("model") or ""),
            messages=list(data.get("messages") or []),
        )


class ChatStore:
    _VALID_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.last_error: str | None = None

    def _path(self, chat_id: str) -> Path:
        if not self._VALID_ID.fullmatch(chat_id or ""):
            raise ValueError("invalid chat id")
        return self.dir / f"{chat_id}.json"

    def _read(self, path: Path) -> Chat | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("messages", []), list):
                raise ValueError("invalid chat structure")
            return Chat.from_dict(data)
        except Exception as exc:
            self.last_error = f"{path.name}: {type(exc).__name__}: {exc}"
            return None

    def list(self) -> list[Chat]:
        """All chats, most recently updated first."""
        chats: list[Chat] = []
        for path in self.dir.glob("*.json"):
            try:
                chat = self._read(path)
                if chat is not None:
                    chats.append(chat)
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
        direct = self._path(ref) if self._VALID_ID.fullmatch(ref) else None
        if direct is not None and direct.is_file():
            try:
                return self._read(direct)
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

    def save(self, chat: Chat, *, expected_revision: int | None = None) -> None:
        """Atomically save; optionally reject a stale concurrent writer."""
        path = self._path(chat.id)
        with self._lock, file_lock(path.with_name(path.name + ".lock")):
            current = self._read(path)
            if path.exists() and current is None:
                raise ValueError(f"refusing to overwrite unreadable chat {path}")
            actual = current.revision if current is not None else 0
            expected = chat.revision if expected_revision is None else expected_revision
            if actual != expected:
                raise RuntimeError(f"chat {chat.id} changed on disk")
            chat.revision = actual + 1
            chat.updated_at = time.time()
            atomic_write_text(path, json.dumps(chat.to_dict(), ensure_ascii=False, indent=2), locked=True)

    def delete(self, chat_id: str) -> bool:
        path = self._path(chat_id)
        with self._lock, file_lock(path.with_name(path.name + ".lock")):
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
    """Project stored history into a valid OpenAI tool-call sequence.

    Orphaned results are dropped. Missing results are represented explicitly so
    interrupted batches remain valid instead of causing a provider HTTP 400.
    """
    out: list[dict] = []
    pending: list[str] = []

    def finish_batch() -> None:
        nonlocal pending
        for call_id in pending:
            out.append({
                "role": "tool", "tool_call_id": call_id,
                "content": "ERROR: tool call was interrupted before a result was saved.",
            })
        pending = []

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
            out.append({"role": role, "content": str(msg.get("content") or "")})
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
                entry = {"role": "assistant", "content": content or None}
                if calls:
                    entry["tool_calls"] = calls
                out.append(entry)
    finish_batch()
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