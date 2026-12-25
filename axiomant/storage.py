"""SQLite-backed ChatStore with legacy JSON migration support."""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path

from .database import Chat, Database
from .fileutil import file_lock

__all__ = ["Chat", "ChatStore", "messages_for_api", "chat_to_markdown"]


class ChatStore:
    _VALID_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

    def __init__(self, directory: Path, database: Database | None = None):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = database or Database(self.dir)
        self._lock = self.db._lock
        self.last_error: str | None = None
        self._loaded = {}

    @property
    def db_path(self) -> Path:
        return self.db.db_path

    def _path(self, chat_id: str) -> Path:
        """Legacy path retained for compatibility and corruption checks."""
        if not self._VALID_ID.fullmatch(chat_id or ""):
            raise ValueError("invalid chat id")
        return self.dir / f"{chat_id}.json"

    def _guard_legacy_file(self, chat_id: str) -> None:
        path = self._path(chat_id)
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("messages", []), list):
                raise ValueError("invalid chat structure")
        except Exception as exc:
            raise ValueError(f"refusing to overwrite unreadable chat {path}") from exc

    def list(self) -> list[Chat]:
        try:
            return self.db.list_chats()
        except Exception as exc:
            self.last_error = str(exc)
            return []

    def latest(self) -> Chat | None:
        chats = self.list()
        return chats[0] if chats else None

    def get(self, ref: str) -> Chat | None:
        ref = (ref or "").strip()
        if not ref:
            return None
        direct = self.db.get_chat(ref) if self._VALID_ID.fullmatch(ref) else None
        if direct is not None:
            return direct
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
            raise ValueError("multiple chats match that title prefix: " + ", ".join(c.id for c in by_prefix))
        if len(by_id) > 1:
            raise ValueError("ambiguous chat id: " + ", ".join(c.id for c in by_id))
        return None

    def draft(self, model: str = "") -> Chat:
        now = time.time()
        return Chat(id=uuid.uuid4().hex[:12], title="untitled", created_at=now,
                    updated_at=now, model=model)

    def create(self, title: str = "untitled", model: str = "") -> Chat:
        chat = self.draft(model)
        chat.title = title
        self.save(chat)
        return chat

    def save(self, chat: Chat, *, expected_revision: int | None = None) -> None:
        self._guard_legacy_file(chat.id)
        self.db.save_chat(chat, expected_revision=expected_revision)

    def delete(self, chat_id: str) -> bool:
        return self.db.delete_chat(chat_id)

    def rename(self, chat_id: str, title: str) -> Chat | None:
        if not self.db.set_title(chat_id, title):
            return None
        # Keep a running copy consistent; the agent saves whole chats again later.
        current = self._loaded.get(chat_id)
        if current is not None:
            current.title, current.title_auto = title, ''
        return self.get(chat_id)

    def load(self, chat_id: str) -> Chat | None:
        """Cache the running object so renames during a turn stay visible to the agent."""
        chat = self.get(chat_id)
        if chat is not None:
            self._loaded[chat.id] = chat
        return chat

    def drop(self, *chat_ids):
        self._loaded = {k: c for k, c in self._loaded.items() if k not in chat_ids}

    def turn_lock(self, chat_id: str):
        if not self._VALID_ID.fullmatch(chat_id or ""):
            raise ValueError("invalid chat id")
        return file_lock(self.dir / "locks" / f"{chat_id}.turn.lock")


# Keep the original API-compatible helpers in this module.
from .storage_helpers import messages_for_api, chat_to_markdown  # noqa: E402