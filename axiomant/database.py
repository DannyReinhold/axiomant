"""SQLite persistence for chats, topics, global context and durable memory."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from .fileutil import file_lock
from .migrations import upgrade, version


WEB_POLICIES = ('shell', 'mcp', 'test_screenshot', 'schedule_reminder', 'list_reminders',
                'cancel_reminder', 'remember', 'forget_memory', 'share_file', 'app_delete',
                'create_project', 'move_chat')
FUTURE_PERMISSIONS = ('shell', 'mcp', 'test_screenshot', 'remember', 'forget_memory', 'share_file',
                      'create_project', 'move_chat')


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass
class Chat:
    id: str
    title: str
    created_at: float
    updated_at: float
    model: str = ""
    messages: list[dict] = field(default_factory=list)
    revision: int = 0
    topic: str = ""
    topic_source: str = ""
    project: str = ""
    project_ignored: dict = field(default_factory=dict)
    title_auto: str = ""
    turns: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "created_at": self.created_at,
            "updated_at": self.updated_at, "model": self.model,
            "messages": self.messages, "revision": self.revision,
            "topic": self.topic, "topic_source": self.topic_source, "project": self.project,
            "project_ignored": self.project_ignored,
            "title_auto": self.title_auto, "turns": self.turns,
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
            topic=str(data.get("topic") or ""),
            topic_source=str(data.get("topic_source") or ""), project=str(data.get("project") or ""),
            project_ignored=dict(data.get("project_ignored") or {}),
            title_auto=str(data.get("title_auto") or ""), turns=int(data.get("turns") or 0),
        )


@dataclass
class Topic:
    name: str
    description: str = ""
    instructions: str = ""
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)

    def prompt(self) -> str:
        text = f"Topic: {self.name}"
        if self.description:
            text += f"\nPurpose: {self.description}"
        if self.instructions:
            text += f"\nInstructions: {self.instructions}"
        return text


@dataclass
class MemoryEntry:
    id: str
    key: str
    content: str
    source: str
    source_chat_id: str = ""
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    active: bool = True
    tags: list[str] = field(default_factory=list)
    project: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id, "key": self.key, "content": self.content,
            "source": self.source, "source_chat_id": self.source_chat_id,
            "created_at": self.created_at, "updated_at": self.updated_at,
            "active": self.active, "tags": self.tags, "project": self.project,
        }



@dataclass
class Ticket:
    id: str
    project: str
    title: str
    description: str = ''
    status: str = 'draft'
    priority: int = 0
    model_hint: str | None = None
    created_at: str = ''
    updated_at: str = ''
    created_by: str = 'model'
    assignee: str | None = None
    blocked_reason: str | None = None

    def to_dict(self) -> dict:
        return {
            'id': self.id, 'project': self.project, 'title': self.title,
            'description': self.description, 'status': self.status,
            'priority': self.priority, 'model_hint': self.model_hint,
            'created_at': self.created_at, 'updated_at': self.updated_at,
            'created_by': self.created_by, 'assignee': self.assignee,
            'blocked_reason': self.blocked_reason,
        }


SCHEMA = """
CREATE TABLE IF NOT EXISTS media_presets (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
 model TEXT NOT NULL, options TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS projects (name TEXT PRIMARY KEY, directory TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chats (
 id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at REAL NOT NULL,
 updated_at REAL NOT NULL, model TEXT NOT NULL DEFAULT '', messages TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 0, topic TEXT NOT NULL DEFAULT '',
 topic_source TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS web_unread (
 chat_id TEXT PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE, turn TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS web_alerts (
 turn TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
 preview TEXT NOT NULL, failed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS topics (
 name TEXT PRIMARY KEY, description TEXT NOT NULL DEFAULT '',
 instructions TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory (
 id TEXT PRIMARY KEY, key TEXT NOT NULL, content TEXT NOT NULL,
 source TEXT NOT NULL CHECK(source IN ('user','chat','tool')),
 source_chat_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 tags TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS idx_memory_key ON memory(key, active, updated_at);
CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Database:
    """Transactional SQLite storage; connections are short-lived and thread-safe."""

    _TICKET_TRANSITIONS = {
        "draft": {"ready","needs-human"},
        "ready": {"running","needs-human","blocked"},
        # Failed/cancelled queue turns must be able to return their claim.
        "running": {"review","ready","needs-human","blocked"},
        "review": {"done","running"},
        "needs-human": {"ready","draft"},
        "blocked": {"ready","needs-human"},
        "done": set(),
    }

    def _validate_ticket_transition(self, current: str, target: str) -> None:
        allowed = self._TICKET_TRANSITIONS.get(current, set())
        if target not in allowed:
            raise ValueError(f"Invalid ticket transition {current} -> {target}")

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "axiomant.sqlite3"
        self._lock = threading.RLock()
        self._schema_lock = threading.Lock()
        self.last_error: str | None = None
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=30000")
        try:
            version(db, "workspace")
            db.execute("PRAGMA journal_mode=WAL")
        except Exception:
            db.close()
            raise
        return db

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db:
            yield db

    def _initialize(self) -> None:
        with self._schema_lock, file_lock(self.dir / "database.setup.lock"):
            with self._connection() as db:
                upgrade(db, self.db_path, 'workspace')
            self._migrate_json()

    def _migration_marker(self, db: sqlite3.Connection):
        return db.execute("SELECT 1 FROM app_state WHERE key='json_migration'").fetchone()

    def _migrate_json(self) -> None:
        """Import valid legacy JSON once; retain originals under json-backup/."""
        with self._connection() as db:
            if self._migration_marker(db):
                return
        with file_lock(self.dir / "database.migration.lock"):
            with self._connection() as db:
                if self._migration_marker(db):
                    return
            backup = self.dir / "json-backup"
            imported = 0
            for path in sorted(self.dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or not isinstance(data.get("messages", []), list):
                        raise ValueError("invalid chat structure")
                    chat = Chat.from_dict(data)
                    with self.transaction() as tx:
                        tx.execute(
                            """INSERT OR IGNORE INTO chats
                               (id,title,created_at,updated_at,model,messages,revision,topic,topic_source)
                               VALUES (?,?,?,?,?,?,?,?,?)""",
                            (chat.id, chat.title, chat.created_at, chat.updated_at, chat.model,
                             json.dumps(chat.messages, ensure_ascii=False), chat.revision,
                             chat.topic, chat.topic_source),
                        )
                    backup.mkdir(exist_ok=True)
                    target = backup / path.name
                    if target.exists():
                        target = backup / f"{path.stem}-{uuid.uuid4().hex[:8]}{path.suffix}"
                    path.replace(target)
                    imported += 1
                except Exception as exc:
                    self.last_error = f"{path.name}: {type(exc).__name__}: {exc}"
            with self._connection() as db:
                db.execute("INSERT OR REPLACE INTO app_state VALUES ('json_migration', ?)",
                           (json.dumps({"imported": imported, "at": utc_now()}),))

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    def read(self, query: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock, self._connection() as db:
            return db.execute(query, args).fetchall()

    def add_project(self, name: str, directory: str | None = None, *, create_under: Path | None = None) -> str:
        """Link an existing directory or create exactly one new project in a trusted base."""
        name = name.strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", name) or name in {"add", "off", "list", "use"}:
            raise ValueError("Use a short project name with letters, digits, dots, underscores or hyphens.")
        if create_under is None:
            if not directory or not directory.strip():
                raise ValueError("Directory required")
            path = Path(directory).expanduser().resolve()
            if not path.is_dir():
                raise ValueError(f"Not a directory: {path}")
        else:
            if directory is not None or name.endswith("."):
                raise ValueError("Use a project name without a path or trailing dot.")
            # Resolve the trusted parent only. mkdir must reject existing leaves,
            # including symlinks, rather than following or adopting them.
            path = create_under.expanduser().resolve() / name
        with self.transaction() as db:
            if not db.execute("INSERT OR IGNORE INTO projects VALUES (?,?)", (name, str(path))).rowcount:
                raise ValueError(f"Project already exists: {name}")
            if create_under is not None:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    path.mkdir(mode=0o700)
                except FileExistsError as exc:
                    raise ValueError(f"Path already exists: {exc.filename}. Link an existing directory instead.") from exc
                except OSError as exc:
                    raise ValueError(f"Cannot create project directory {path}: {exc.strerror}") from exc
        return name

    def projects(self) -> dict[str, str]:
        return {row["name"]: row["directory"] for row in self.read("SELECT * FROM projects ORDER BY name")}

    def project_directory(self, name: str) -> str:
        rows = self.read("SELECT directory FROM projects WHERE name=?", (name,))
        if not rows:
            raise ValueError(f"Unknown project: {name}")
        directory = rows[0]["directory"]
        if not Path(directory).is_dir():
            raise ValueError(f"Project directory unavailable: {directory}")
        return directory

    def latest_in_project(self, name: str) -> Chat | None:
        rows = self.read("SELECT * FROM chats WHERE project=? ORDER BY updated_at DESC,id LIMIT 1", (name,))
        return self._chat_from_row(rows[0]) if rows else None

    def get_global_context(self) -> str:
        rows = self.read("SELECT value FROM app_state WHERE key='global_context'")
        return rows[0]["value"] if rows else ""

    def set_global_context(self, content: str) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO app_state VALUES ('global_context', ?)", (content,))

    def list_topics(self) -> list[Topic]:
        return [Topic(**dict(row)) for row in self.read("SELECT * FROM topics ORDER BY name")]

    def get_topic(self, name: str) -> Topic | None:
        rows = self.read("SELECT * FROM topics WHERE name=? COLLATE NOCASE", (name.strip(),))
        return Topic(**dict(rows[0])) if rows else None

    def save_topic(self, topic: Topic) -> Topic:
        name = topic.name.strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9 _.-]{0,63}", name):
            raise ValueError("invalid topic name")
        now = utc_now()
        topic.updated_at = now
        with self.transaction() as db:
            db.execute(
                """INSERT INTO topics(name,description,instructions,created_at,updated_at)
                   VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                   description=excluded.description,instructions=excluded.instructions,
                   updated_at=excluded.updated_at""",
                (name, topic.description, topic.instructions, topic.created_at, now),
            )
        return self.get_topic(name)  # type: ignore[return-value]

    def delete_topic(self, name: str) -> bool:
        with self.transaction() as db:
            db.execute("UPDATE chats SET topic='',topic_source='' WHERE topic=? COLLATE NOCASE", (name,))
            return db.execute("DELETE FROM topics WHERE name=? COLLATE NOCASE", (name,)).rowcount > 0

    @staticmethod
    def _chat_from_row(row: sqlite3.Row) -> Chat:
        return Chat(
            id=row["id"], title=row["title"], created_at=row["created_at"],
            updated_at=row["updated_at"], model=row["model"],
            messages=json.loads(row["messages"]), revision=row["revision"],
            topic=row["topic"], topic_source=row["topic_source"], project=row["project"],
            project_ignored=json.loads(row["project_ignored"] or "{}"),
            title_auto=row["title_auto"], turns=row["turns"],
        )

    def chat_row(self, chat_id: str) -> sqlite3.Row:
        row = self.read("SELECT title,title_auto,turns FROM chats WHERE id=?", (chat_id,))
        return row[0] if row else dict(title='', title_auto='', turns=0)

    def title_fallback(self, chat_id: str) -> bool:
        """True when the current title is a fallback that may be replaced automatically."""
        return not (self.chat_row(chat_id)['title_auto'] or '').strip()

    def record_turn(self, chat_id: str, title: str = '', auto: str = '') -> bool:
        """Count an exchange and conditionally adopt an automatic title.

        The title write is conditional on the metadata seen before the model
        request. A manual rename or newer generated title therefore wins.
        Turn counting still happens when no title update is allowed.
        """
        with self.transaction() as db:
            row = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if row is None:
                raise ValueError("Chat not found")
            now = time.time()
            can_adopt = not row['title_auto'].strip() and title.strip() and title != row['title']
            if auto.strip() and can_adopt:
                changed = db.execute(
                    """UPDATE chats SET title=?,title_auto=?,updated_at=?,revision=revision+1,
                       turns=turns+1 WHERE id=? AND revision=? AND title_auto=''""",
                    (title, auto, now, chat_id, row['revision']),
                ).rowcount
                return bool(changed)
            # A denied title update still counts the completed exchange exactly once.
            db.execute("UPDATE chats SET turns=turns+1 WHERE id=?", (chat_id,))
            return False

    def set_title(self, chat_id: str, title: str) -> bool:
        """Set a manual title and lock it against automatic replacement."""
        title = title.strip()
        if not title:
            raise ValueError('Enter a title')
        with self.transaction() as db:
            row = db.execute("SELECT revision FROM chats WHERE id=?", (chat_id,)).fetchone()
            if row is None:
                return False
            changed = db.execute(
                """UPDATE chats SET title=?,title_auto='manual',updated_at=?,revision=revision+1
                   WHERE id=? AND revision=?""",
                (title, time.time(), chat_id, row['revision']),
            ).rowcount
            return bool(changed)

    def get_chat(self, chat_id: str) -> Chat | None:
        rows = self.read("SELECT * FROM chats WHERE id=?", (chat_id,))
        return self._chat_from_row(rows[0]) if rows else None

    def list_chats(self) -> list[Chat]:
        return [self._chat_from_row(row) for row in self.read(
            "SELECT * FROM chats ORDER BY updated_at DESC, id")]

    def move_chat(self, chat_id: str, project: str, expected_revision: int | None = None) -> Chat | None:
        """Assign a saved chat to a registered project without replacing its messages."""
        project = project.strip().lower()
        if not project or project not in self.projects():
            raise ValueError(f"Unknown project: {project or '(empty)'}")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if row is None:
                return None
            if expected_revision is not None and row["revision"] != expected_revision:
                raise RuntimeError(f"chat {chat_id} changed on disk")
            chat = self._chat_from_row(row)
            chat.project = project
            chat.project_ignored = {}
            chat.revision += 1
            chat.updated_at = time.time()
            db.execute(
                """UPDATE chats SET project=?,project_ignored=?,revision=?,updated_at=?
                   WHERE id=? AND revision=?""",
                (project, json.dumps(chat.project_ignored), chat.revision, chat.updated_at,
                 chat_id, row["revision"]),
            )
            return chat

    def save_chat(self, chat: Chat, expected_revision: int | None = None) -> int:
        expected = chat.revision if expected_revision is None else expected_revision
        with self.transaction() as db:
            row = db.execute("SELECT revision FROM chats WHERE id=?", (chat.id,)).fetchone()
            actual = row["revision"] if row else 0
            if actual != expected:
                raise RuntimeError(f"chat {chat.id} changed on disk")
            chat.revision = actual + 1
            chat.updated_at = time.time()
            db.execute(
                """INSERT INTO chats
                   (id,title,created_at,updated_at,model,messages,revision,topic,topic_source,project,project_ignored,title_auto,turns)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   created_at=excluded.created_at,updated_at=excluded.updated_at,
                   model=excluded.model,messages=excluded.messages,revision=excluded.revision,
                   topic=excluded.topic,topic_source=excluded.topic_source,project=excluded.project,
                   project_ignored=excluded.project_ignored,
                   title=CASE WHEN chats.title_auto='manual' THEN chats.title ELSE excluded.title END,
                   title_auto=CASE WHEN chats.title_auto='manual' THEN 'manual' ELSE excluded.title_auto END,
                   turns=CASE WHEN chats.title_auto='manual' THEN chats.turns ELSE excluded.turns END""",
                (chat.id, chat.title, chat.created_at, chat.updated_at, chat.model,
                 json.dumps(chat.messages, ensure_ascii=False), chat.revision,
                 chat.topic, chat.topic_source, chat.project,
                 json.dumps(chat.project_ignored, ensure_ascii=False), chat.title_auto, chat.turns),
            )
            return chat.revision

    def web_tool_policy(self, kind: str, chat_id: str = "") -> dict:
        if kind not in WEB_POLICIES:
            raise ValueError("Invalid approval category")
        return self.web_policies(chat_id)[kind]

    def web_policies(self, chat_id=''):
        keys = [f'web.{k}.{suffix}' for k in WEB_POLICIES for suffix in ('default', 'chat:' + chat_id)]
        rows = self.read('SELECT key,value FROM app_state WHERE key IN (' + ','.join('?' for _ in keys) + ')', tuple(keys))
        values = {r['key']:r['value'] for r in rows}
        result = {}
        for kind in WEB_POLICIES:
            default = values.get(f'web.{kind}.default', 'ask')
            override = values.get(f'web.{kind}.chat:{chat_id}', 'inherit')
            result[kind] = dict(default=default, override=override,
                                automatic=(default if override == 'inherit' else override) == 'auto')
        return result

    def set_web_tool_policy(self, kind: str, chat_id: str, mode: str) -> None:
        if kind not in WEB_POLICIES:
            raise ValueError("Invalid approval category")
        if mode not in ("ask", "auto") and not (chat_id and mode == "inherit"):
            raise ValueError("Invalid tool approval policy")
        key = f"web.{kind}.chat:{chat_id}" if chat_id else f"web.{kind}.default"
        with self.transaction() as db:
            if chat_id and not db.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone():
                raise ValueError("Chat not found")
            if mode == "inherit":
                db.execute("DELETE FROM app_state WHERE key=?", (key,))
            else:
                db.execute("INSERT OR REPLACE INTO app_state(key,value) VALUES(?,?)", (key, mode))

    def delete_chat(self, chat_id: str) -> bool:
        with self.transaction() as db:
            db.executemany("DELETE FROM app_state WHERE key=?",
                           [(f"web.{kind}.chat:{chat_id}",) for kind in WEB_POLICIES])
            return db.execute("DELETE FROM chats WHERE id=?", (chat_id,)).rowcount > 0

    def set_chat_topic(self, chat_id: str, topic: str, source: str = "user") -> Chat | None:
        topic = topic.strip().lower()
        if topic and not re.fullmatch(r"[a-z0-9][a-z0-9 _.-]{0,63}", topic):
            raise ValueError("invalid topic name")
        if source not in ("", "model", "user"):
            raise ValueError("invalid topic source")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if row is None:
                return None
            chat = self._chat_from_row(row)
            chat.topic, chat.topic_source = topic, source
            chat.revision += 1
            chat.updated_at = time.time()
            db.execute(
                "UPDATE chats SET topic=?,topic_source=?,revision=?,updated_at=? WHERE id=?",
                (topic, source, chat.revision, chat.updated_at, chat_id),
            )
            return chat

    @staticmethod
    def validate_memory_key(value: str) -> str:
        key = (value or "").strip().lower().replace(" ", "-")
        if not key or not re.fullmatch(r"[a-z0-9][a-z0-9_.:/-]{0,127}", key):
            raise ValueError("invalid memory key")
        return key

    def add_memory(self, key: str, content: str, source: str, source_chat_id: str = "",
                   tags: list[str] | None = None, active: bool = True,
                   timestamp: str | None = None, *, project: str = "") -> MemoryEntry:
        key = self.validate_memory_key(key)
        if source not in ("user", "chat", "tool"):
            raise ValueError("source must be user, chat or tool")
        if not content.strip():
            raise ValueError("memory content cannot be empty")
        if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
            raise ValueError("tags must be a list of strings")
        now = timestamp or utc_now()
        entry = MemoryEntry(
            id=uuid.uuid4().hex[:12], key=key, content=content.strip(), source=source,
            source_chat_id=source_chat_id, created_at=now, updated_at=now,
            active=active, tags=tags or [], project=project,
        )
        with self.transaction() as db:
            current = db.execute(
                "SELECT id,updated_at FROM memory WHERE project=? AND key=? AND active=1 "
                "ORDER BY updated_at DESC,id DESC LIMIT 1", (project, key)).fetchone()
            if not active:
                entry.active = False
            elif current and (now, entry.id) <= (current["updated_at"], current["id"]):
                entry.active = False
            else:
                db.execute("UPDATE memory SET active=0 WHERE project=? AND key=? AND active=1", (project, key))
                entry.active = True
            db.execute(
                """INSERT INTO memory
                   (id,key,content,source,source_chat_id,created_at,updated_at,active,tags,project)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (entry.id, entry.key, entry.content, entry.source, entry.source_chat_id,
                 entry.created_at, entry.updated_at, int(entry.active),
                 json.dumps(entry.tags, ensure_ascii=False), project),
            )
        return entry

    @staticmethod
    def _memory_from_row(row: sqlite3.Row) -> MemoryEntry:
        item = dict(row)
        item["active"] = bool(item["active"])
        try:
            item["tags"] = json.loads(item.get("tags") or "[]")
        except (TypeError, json.JSONDecodeError):
            item["tags"] = []
        return MemoryEntry(**item)

    def get_memory_by_id(self, memory_id: str, *, project: str = "") -> MemoryEntry | None:
        rows = self.read("SELECT * FROM memory WHERE project=? AND id=?", (project, memory_id))
        return self._memory_from_row(rows[0]) if rows else None

    def get_memory(self, ref: str, *, key: str | None = None, project: str = "") -> MemoryEntry | None:
        if key is not None:
            rows = self.read(
                "SELECT * FROM memory WHERE project=? AND key=? AND active=1 "
                "ORDER BY updated_at DESC,id DESC LIMIT 1", (project, self.validate_memory_key(key)))
        else:
            rows = self.read(
                "SELECT * FROM memory WHERE project=? AND (id LIKE ? OR key=?) AND active=1 "
                "ORDER BY updated_at DESC,id DESC LIMIT 1", (project, ref + "%", ref.lower()))
        return self._memory_from_row(rows[0]) if rows else None

    def get_memory_in_project(self, ref: str, project: str) -> MemoryEntry | None:
        """Resolve an exact key first, then a unique id prefix in one project."""
        entry = self.get_memory(ref, key=ref, project=project)
        if entry is not None:
            return entry
        rows = self.read(
            "SELECT * FROM memory WHERE project=? AND id LIKE ? AND active=1 "
            "ORDER BY updated_at DESC,id DESC", (project, ref + "%"))
        if len(rows) == 1:
            return self._memory_from_row(rows[0])
        if len(rows) > 1:
            raise ValueError("ambiguous memory id prefix")
        return None

    def project_memory_preview(self, project: str) -> str:
        rows = self.read(
            "SELECT key, substr(content,1,512) AS preview FROM memory "
            "WHERE project=? AND active=1 ORDER BY updated_at DESC,id DESC LIMIT 20",
            (project,),
        )
        return "\n".join(f"{row['key']}: {row['preview']}" for row in rows)[:4096]

    def list_memory(self, query: str = "", *, include_inactive: bool = False,
                    project: str = "") -> list[MemoryEntry]:
        clauses, args = ["project=?"], [project]
        if not include_inactive:
            clauses.append("active=1")
        if query:
            clauses.append("(key LIKE ? OR content LIKE ?)")
            args += [f"%{query}%", f"%{query}%"]
        sql = "SELECT * FROM memory"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, id DESC"
        return [self._memory_from_row(row) for row in self.read(sql, tuple(args))]

    def list_memory_any_project(
        self, query: str = "", *, include_inactive: bool = False,
    ) -> list[MemoryEntry]:
        """Read memories across projects for an explicit cross-project tool."""
        clauses: list[str] = []
        args: list[str] = []
        if not include_inactive:
            clauses.append("active=1")
        if query:
            clauses.append("(key LIKE ? OR content LIKE ?)")
            args += [f"%{query}%", f"%{query}%"]
        sql = "SELECT * FROM memory"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, id DESC"
        return [self._memory_from_row(row) for row in self.read(sql, tuple(args))]

    def set_memory_active(self, memory_id: str, active: bool, *, project: str = "") -> MemoryEntry | None:
        with self.transaction() as db:
            row = db.execute("SELECT key FROM memory WHERE project=? AND id=?", (project, memory_id)).fetchone()
            if row is None:
                return None
            if active:
                db.execute("UPDATE memory SET active=0 WHERE project=? AND key=? AND id<>?",
                           (project, row["key"], memory_id))
            db.execute("UPDATE memory SET active=? WHERE id=?", (int(active), memory_id))
        return self.get_memory_by_id(memory_id, project=project)

    def create_ticket(self, project: str, title: str, description: str = '', priority: int = 0, model_hint: str | None = None, created_by: str = 'model') -> Ticket:
        now = datetime.now(timezone.utc).isoformat(timespec='microseconds')
        tid = uuid.uuid4().hex[:12]
        with self.transaction() as db:
            db.execute('INSERT INTO tickets(id,project,title,description,status,priority,model_hint,created_at,updated_at,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (tid, project, title, description, 'draft', priority, model_hint, now, now, created_by))
        return self.get_ticket(tid, project)

    @staticmethod
    def _ticket_from_row(r) -> Ticket:
        return Ticket(id=r['id'], project=r['project'], title=r['title'], description=r['description'],
                      status=r['status'], priority=r['priority'], model_hint=r['model_hint'],
                      created_at=r['created_at'], updated_at=r['updated_at'], created_by=r['created_by'],
                      assignee=r['assignee'], blocked_reason=r['blocked_reason'])

    def get_ticket(self, ticket_id: str, project: str | None = None) -> Ticket | None:
        if project is None:
            rows = self.read('SELECT * FROM tickets WHERE id=?', (ticket_id,))
        else:
            rows = self.read('SELECT * FROM tickets WHERE id=? AND project=?', (ticket_id, project))
        if not rows:
            return None
        return self._ticket_from_row(rows[0])

    def list_tickets(self, project: str, status: str | None = None, limit: int = 100) -> list[Ticket]:
        sql = 'SELECT * FROM tickets WHERE project=?'
        args = [project]
        if status:
            sql += ' AND status=?'
            args.append(status)
        sql += ' ORDER BY priority DESC, updated_at DESC LIMIT ?'
        args.append(limit)
        return [self._ticket_from_row(r) for r in self.read(sql, tuple(args))]

    def update_ticket_status(self, ticket_id: str, project: str, status: str,
                             blocked_reason: str | None = None,
                             expected_status: str | None = None) -> Ticket | None:
        """Validate and conditionally update a ticket in one transaction."""
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        with self.transaction() as db:
            cur = db.execute("SELECT status FROM tickets WHERE id=? AND project=?",
                             (ticket_id, project)).fetchone()
            if cur is None:
                return None
            if expected_status is not None and cur['status'] != expected_status:
                return None
            self._validate_ticket_transition(cur['status'], status)
            db.execute('UPDATE tickets SET status=?, updated_at=?, blocked_reason=? '
                       'WHERE id=? AND project=? AND status=?',
                       (status, now, blocked_reason, ticket_id, project, cur['status']))
        return self.get_ticket(ticket_id, project)

    def touch_ticket(self, ticket: Ticket) -> bool:
        """Keep a live running claim fresh without resurrecting finished work."""
        if ticket.status != 'running':
            return False
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        with self.transaction() as db:
            changed = db.execute(
                "UPDATE tickets SET updated_at=? WHERE id=? AND project=? AND status='running'",
                (now, ticket.id, ticket.project)).rowcount
        return bool(changed)

    def reclaim_stale_tickets(self, timeout_seconds: float,
                              protected_ids: tuple[str, ...] = ()) -> list[Ticket]:
        """Crash recovery: move 'running' tickets whose updated_at is older
        than timeout_seconds back to 'ready'. Returns the recovered tickets.

        The check and the update run inside one BEGIN IMMEDIATE transaction,
        so a reclaim can never race a live claim. ``protected_ids`` names
        claims that are live right now; their rows stay untouched even when
        they look stale (touch_ticket only refreshes registered claims, so
        protection makes live ownership independent of timestamps).
        timeout_seconds <= 0 disables the reclaim.
        """
        if timeout_seconds <= 0:
            return []
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=timeout_seconds)).isoformat(timespec="microseconds")
        placeholders = ",".join("?" * len(protected_ids)) if protected_ids else ""
        exclusion = f"AND id NOT IN ({placeholders})" if protected_ids else ""
        with self.transaction() as db:
            rows = db.execute(
                "SELECT id, project FROM tickets WHERE status='running' AND updated_at < ? "
                + exclusion,
                (cutoff, *protected_ids)).fetchall()
            for row in rows:
                db.execute("UPDATE tickets SET status='ready', updated_at=?, blocked_reason=? "
                           "WHERE id=? AND project=? AND status='running'",
                           (datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                            'claim reclaimed after timeout', row["id"], row["project"]))
        return [self.get_ticket(r["id"], r["project"]) for r in rows]

    def update_ticket_description(self, ticket_id: str, project: str, description: str) -> Ticket | None:
        now = datetime.now(timezone.utc).isoformat(timespec='microseconds')
        with self.transaction() as db:
            db.execute('UPDATE tickets SET description=?, updated_at=? WHERE id=? AND project=?',
                       (description, now, ticket_id, project))
        return self.get_ticket(ticket_id, project)

    def claim_next_ticket(self, project: str, skip_ids: tuple[str, ...] = ()) -> Ticket | None:
        """Atomically move the highest-priority ready ticket to running.

        Selection (priority DESC, oldest first) and the ready->running update
        happen inside one BEGIN IMMEDIATE transaction, so two concurrent claims
        cannot take the same ticket. Candidates in ``skip_ids`` (e.g. busy
        exclusive models) are skipped, not claimed. Returns None when no
        claimable ready ticket exists.
        """
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        placeholders = ",".join("?" * len(skip_ids)) if skip_ids else ""
        exclusion = f"AND id NOT IN ({placeholders})" if skip_ids else ""
        with self.transaction() as db:
            rows = db.execute(
                "SELECT id FROM tickets WHERE project=? AND status='ready' "
                + exclusion + " ORDER BY priority DESC, created_at ASC",
                (project, *skip_ids)).fetchall()
            for row in rows:
                db.execute("UPDATE tickets SET status='running', updated_at=? WHERE id=? AND project=?",
                           (now, row["id"], project))
                return self._ticket_from_row(db.execute(
                    "SELECT * FROM tickets WHERE id=? AND project=?", (row["id"], project)).fetchone())
            return None
