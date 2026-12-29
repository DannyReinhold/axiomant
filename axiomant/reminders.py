"""Reminders: LLM-scheduled self-instructions that fire as chat turns.

Persistence follows the same convention as chats (``storage.py``): one JSON
file per reminder in the reminders directory (``~/.axiomant/reminders/``),
written atomically via a temp file + ``replace``. No database involved.

A reminder carries:

- ``id``                unique hex id (same style as chat ids)
- ``trigger_at``        ISO-8601 timestamp in UTC (``+00:00``), e.g.
                        ``2026-12-22T14:00:00+00:00``
- ``prompt``            the self-instruction the LLM writes for itself
- ``status``            PENDING | CLAIMED | RUNNING | FIRED | CANCELLED | FAILED
- ``target_session_id`` optional chat id to run the turn in (else a new chat)
- ``recurrence``        optional simple interval (``30m``, ``2h``, ``1d``,
                        ``1w``); cron expressions are left for a future version
- ``created_at``        epoch seconds, like ``Chat.created_at``

The scheduler polls in-process. Due reminders move through CLAIMED and RUNNING;
only the UI execution boundary marks them FIRED or returns a recurrence to
PENDING. Claims carry an owner, token and expiring lease and are serialized with
an inter-process file lock. Expired one-shot claims are recoverable; an expired
recurrence retries the interrupted occurrence and preserves the following one in
next_trigger_at until the retry completes. Delivery is at least once, so a crash
can repeat an instruction.
"""

from __future__ import annotations

import json
import math
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .database import FUTURE_PERMISSIONS
from .fileutil import atomic_write_text, file_lock

# ---------------------------------------------------------------------------
# statuses
# ---------------------------------------------------------------------------

STATUS_PENDING = "PENDING"
STATUS_CLAIMED = "CLAIMED"
STATUS_RUNNING = "RUNNING"
STATUS_FIRED = "FIRED"
STATUS_CANCELLED = "CANCELLED"
STATUS_FAILED = "FAILED"
VALID_STATUSES = (STATUS_PENDING, STATUS_CLAIMED, STATUS_RUNNING, STATUS_FIRED, STATUS_CANCELLED, STATUS_FAILED)

# Numeric values at or above this magnitude are epoch *millis*, below are seconds.
_MILLIS_THRESHOLD = 1e11


# ---------------------------------------------------------------------------
# time parsing / formatting
# ---------------------------------------------------------------------------


def _epoch_from_number(n: float) -> float:
    if not math.isfinite(n):
        raise ValueError("trigger_at must be a finite number")
    if abs(n) >= _MILLIS_THRESHOLD:
        n /= 1000.0  # epoch millis -> seconds
    return n


def parse_trigger_at(value: Any) -> float:
    """Parse a trigger time into UTC epoch seconds.

    Accepts:

    - ISO-8601 with UTC offset: ``2026-12-22T15:00:00+01:00`` (``Z`` ok too)
    - ISO-8601 *without* offset: interpreted as local time
    - epoch seconds or epoch millis (numbers or numeric strings)
    """
    if isinstance(value, bool):
        raise ValueError("invalid trigger_at")
    if isinstance(value, (int, float)):
        return _epoch_from_number(float(value))
    text = str(value or "").strip()
    if not text:
        raise ValueError("trigger_at is required")
    try:
        return _epoch_from_number(float(text))
    except ValueError:
        pass
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"could not parse trigger_at {value!r} - use ISO-8601 with offset "
            "(e.g. 2026-12-22T15:00:00+01:00) or epoch seconds/millis"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive timestamps are local time
    return dt.timestamp()


def iso_utc(epoch: float) -> str:
    """UTC epoch seconds -> ISO-8601 string with a ``+00:00`` offset."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def format_local(epoch: float) -> str:
    """UTC epoch seconds -> local time with offset and timezone name."""
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone()
    tz = dt.tzname() or ""
    return f"{dt.strftime('%Y-%m-%d %H:%M:%S %z')} {tz}".strip()


def format_duration(seconds: float) -> str:
    """Human 'in 2d 3h' style duration (at least one unit is shown)."""
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


# ---------------------------------------------------------------------------
# recurrence (simple intervals; cron expressions are a future extension)
# ---------------------------------------------------------------------------

_RECUR_RE = re.compile(
    r"^(\d+)\s*(minutes|mins|minute|min|m|hours|hour|hrs|hr|h|days|day|d|weeks|week|w)$",
    re.IGNORECASE,
)
_RECUR_UNIT_SECONDS = {
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}


def parse_recurrence(rec: str) -> int:
    """Interval string -> seconds. Raises ValueError when unsupported."""
    m = _RECUR_RE.match((rec or "").strip())
    if not m:
        raise ValueError(
            f"unsupported recurrence {rec!r} - use a simple interval like "
            "'15m', '2h', '1d' or '1w' (cron expressions are not supported yet)"
        )
    count = int(m.group(1))
    if count <= 0:
        raise ValueError("recurrence interval must be a positive number")
    return count * _RECUR_UNIT_SECONDS[m.group(2).lower()]


def next_occurrence(rec: str, base_epoch: float, now: float) -> float:
    """Next trigger strictly after ``now``, keeping the cadence anchored at ``base_epoch``.

    A daily reminder at 15:00 that is three days overdue reschedules to the
    next 15:00 (not now + 24h), so the original schedule stays intact.
    """
    step = parse_recurrence(rec)
    nxt = base_epoch + step
    for _ in range(200000):  # safety bound for pathological inputs
        if nxt > now:
            return nxt
        nxt += step
    raise ValueError(f"recurrence {rec!r} cannot catch up to the current time")


# ---------------------------------------------------------------------------
# data model
# ---------------------------------------------------------------------------


@dataclass
class Reminder:
    id: str
    trigger_at: str  # ISO-8601 in UTC, e.g. 2026-12-22T14:00:00+00:00
    prompt: str
    status: str = STATUS_PENDING
    target_session_id: str = ""
    recurrence: str = ""
    created_at: float = field(default_factory=time.time)
    claimed_at: float | None = None
    last_trigger_at: str = ""
    claim_token: str = ""
    last_error: str = ""
    revision: int = 0
    owner_id: str = ""
    lease_expires_at: float = 0.0
    next_trigger_at: str = ""
    last_session_id: str = ""
    # Chat whose saved tool permissions this reminder inherits.
    source_session_id: str = ""
    # Categories requested by the model. These are not permissions by themselves.
    future_permissions: list[str] = field(default_factory=list)
    # Subset explicitly approved by the user during scheduling.
    approved_permissions: list[str] = field(default_factory=list)

    def trigger_epoch(self) -> float:
        return parse_trigger_at(self.trigger_at)

    def occurrence_epoch(self) -> float:
        return parse_trigger_at(self.last_trigger_at or self.trigger_at)

    def occurrence_copy(self) -> "Reminder":
        return Reminder.from_dict(self.to_dict())

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "trigger_at": self.trigger_at,
            "prompt": self.prompt,
            "status": self.status,
            "target_session_id": self.target_session_id,
            "recurrence": self.recurrence,
            "created_at": self.created_at,
            "claimed_at": self.claimed_at,
            "last_trigger_at": self.last_trigger_at,
            "claim_token": self.claim_token,
            "last_error": self.last_error,
            "revision": self.revision,
            "owner_id": self.owner_id,
            "lease_expires_at": self.lease_expires_at,
            "next_trigger_at": self.next_trigger_at,
            "last_session_id": self.last_session_id,
            "source_session_id": self.source_session_id,
            "future_permissions": list(self.future_permissions),
            "approved_permissions": list(self.approved_permissions),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Reminder":
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            trigger_at=str(data.get("trigger_at") or iso_utc(time.time())),
            prompt=str(data.get("prompt") or ""),
            status=(str(data.get("status") or STATUS_PENDING).strip().upper()
                    if str(data.get("status") or STATUS_PENDING).strip().upper() in VALID_STATUSES
                    else STATUS_FAILED),
            target_session_id=str(data.get("target_session_id") or ""),
            recurrence=str(data.get("recurrence") or ""),
            created_at=float(data.get("created_at") or time.time()),
            claimed_at=(float(data["claimed_at"]) if data.get("claimed_at") is not None else None),
            last_trigger_at=str(data.get("last_trigger_at") or ""),
            claim_token=str(data.get("claim_token") or ""),
            last_error=str(data.get("last_error") or ""),
            revision=int(data.get("revision") or 0),
            owner_id=str(data.get("owner_id") or ""),
            lease_expires_at=float(data.get("lease_expires_at") or 0.0),
            next_trigger_at=str(data.get("next_trigger_at") or ""),
            last_session_id=str(data.get("last_session_id") or ""),
            source_session_id=str(data.get("source_session_id") or ""),
            future_permissions=[k for k in (data.get("future_permissions") or [])
                                if isinstance(k, str)],
            approved_permissions=[k for k in (data.get("approved_permissions") or [])
                                  if isinstance(k, str)],
        )


# ---------------------------------------------------------------------------
# persistence: one JSON file per reminder, like ChatStore does for chats
# ---------------------------------------------------------------------------


class ReminderStore:
    _VALID_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.last_error: str | None = None
        self.owner_id = uuid.uuid4().hex
        self.lease_seconds = 300.0
        self._clock = time.time

    def _path(self, reminder_id: str) -> Path:
        if not self._VALID_ID.fullmatch(reminder_id or ""):
            raise ValueError("invalid reminder id")
        return self.dir / f"{reminder_id}.json"

    def _lock_path(self, reminder_id: str) -> Path:
        return self.dir / f"{reminder_id}.lock"

    def _read(self, path: Path) -> Reminder | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("invalid reminder structure")
            return Reminder.from_dict(data)
        except Exception as exc:
            self.last_error = f"{path.name}: {type(exc).__name__}: {exc}"
            return None

    def list(self) -> list[Reminder]:
        """All reminders, soonest trigger first."""
        with self._lock:
            out: list[Reminder] = []
            for path in self.dir.glob("*.json"):
                with file_lock(self._lock_path(path.stem)):
                    r = self._read(path)
                if r is not None:
                    out.append(r)

            def sort_key(r: Reminder):
                try:
                    return (0, r.trigger_epoch())
                except ValueError:
                    return (1, r.created_at)

            out.sort(key=sort_key)
            return out

    def get(self, ref: str) -> Reminder | None:
        """Resolve by exact id or unique id prefix (like :meth:`ChatStore.get`)."""
        ref = (ref or "").strip()
        if not ref:
            return None
        direct = self._path(ref) if self._VALID_ID.fullmatch(ref) else None
        if direct is not None and direct.is_file():
            # Read under the same lock as writers. On Windows, replacing a file
            # while another handle is open can fail with WinError 5.
            with file_lock(self._lock_path(ref)):
                return self._read(direct)
        matches = [r for r in self.list() if r.id.startswith(ref)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError("ambiguous reminder id: " + ", ".join(r.id for r in matches))
        return None

    def add(
        self,
        prompt: str,
        trigger_epoch_utc: float,
        *,
        target_session_id: str = "",
        recurrence: str = "",
        source_session_id: str = "",
        future_permissions: list[str] | None = None,
        approved_permissions: list[str] | None = None,
    ) -> Reminder:
        if recurrence:
            parse_recurrence(recurrence)  # validate early
        r = Reminder(
            id=uuid.uuid4().hex[:12],
            trigger_at=iso_utc(trigger_epoch_utc),
            prompt=prompt,
            target_session_id=target_session_id,
            recurrence=recurrence,
            source_session_id=source_session_id,
            future_permissions=sorted(set(future_permissions or [])),
            approved_permissions=sorted(set(approved_permissions or [])),
        )
        self.save(r)
        return r

    def save(self, r: Reminder) -> None:
        path = self._path(r.id)
        with self._lock, file_lock(self._lock_path(r.id)):
            current = self._read(path)
            if path.exists() and current is None:
                raise ValueError(f"refusing to overwrite unreadable reminder {path}")
            actual = current.revision if current is not None else 0
            if r.revision != actual:
                raise RuntimeError(f"reminder {r.id} changed on disk")
            self._save_unlocked(r, path)

    def _save_unlocked(self, r: Reminder, path: Path) -> None:
        current = self._read(path)
        r.revision = (current.revision if current is not None else 0) + 1
        atomic_write_text(path, json.dumps(r.to_dict(), ensure_ascii=False, indent=2), locked=True)

    def cancel(self, ref: str) -> Reminder | None:
        r = self.get(ref)
        if r is None:
            return None
        path = self._path(r.id)
        with self._lock, file_lock(self._lock_path(r.id)):
            current = self._read(path)
            if (current is not None and current.status == STATUS_PENDING
                    or current is not None and current.status == STATUS_CLAIMED
                    and current.owner_id == self.owner_id
                    and current.lease_expires_at > self._clock()):
                current.status = STATUS_CANCELLED
                current.claim_token = ""
                current.claimed_at = None
                current.lease_expires_at = 0.0
                self._save_unlocked(current, path)
            return current

    def recover_interrupted(self) -> list[Reminder]:
        """Requeue claims left by a crashed process (at-least-once delivery)."""
        recovered = []
        for stale in self.list():
            if stale.status not in (STATUS_CLAIMED, STATUS_RUNNING):
                continue
            if stale.lease_expires_at > self._clock():
                continue
            path = self._path(stale.id)
            with self._lock, file_lock(self._lock_path(stale.id)):
                current = self._read(path)
                if (current is None or current.status not in (STATUS_CLAIMED, STATUS_RUNNING)
                        or current.lease_expires_at > self._clock()):
                    continue
                if current.recurrence:
                    # Retry the occurrence that was interrupted, while keeping
                    # the already computed following occurrence for later.
                    if not current.next_trigger_at:
                        current.next_trigger_at = current.trigger_at
                    current.trigger_at = current.last_trigger_at or current.trigger_at
                    current.status = STATUS_PENDING
                    current.last_error = (current.last_error + "; previous claim expired").strip("; ")
                    current.claim_token = ""
                    current.claimed_at = None
                    current.lease_expires_at = 0.0
                    self._save_unlocked(current, path)
                    recovered.append(current)
                    continue
                current.status = STATUS_PENDING
                if current.last_trigger_at:
                    current.trigger_at = current.last_trigger_at
                current.claim_token = ""
                current.claimed_at = None
                current.lease_expires_at = 0.0
                self._save_unlocked(current, path)
                recovered.append(current)
        return recovered

    def claim_due(self, now: float | None = None, *, limit: int | None = None, busy=()) -> list[Reminder]:
        """Claim due occurrences under an inter-process lock."""
        now = time.time() if now is None else now
        due: list[Reminder] = []
        for candidate in self.list():
            if limit is not None and len(due) >= limit:
                break
            if candidate.status != STATUS_PENDING:
                continue
            path = self._path(candidate.id)
            with self._lock, file_lock(self._lock_path(candidate.id)):
                r = self._read(path)
                if r is None or r.status != STATUS_PENDING or r.target_session_id in busy:
                    continue
                try:
                    trig = r.trigger_epoch()
                except ValueError:
                    r.status = STATUS_FAILED
                    r.last_error = "invalid trigger_at"
                    self._save_unlocked(r, path)
                    continue
                if trig > now:
                    continue
                r.last_trigger_at = iso_utc(trig)
                r.claim_token = uuid.uuid4().hex
                claimed_at = self._clock()
                r.claimed_at = claimed_at
                r.owner_id = self.owner_id
                r.lease_expires_at = claimed_at + self.lease_seconds
                r.status = STATUS_CLAIMED
                if r.recurrence:
                    try:
                        if r.next_trigger_at:
                            r.trigger_at = r.next_trigger_at
                        else:
                            r.trigger_at = iso_utc(next_occurrence(r.recurrence, trig, now))
                    except ValueError as exc:
                        r.status = STATUS_FAILED
                        r.last_error = str(exc)
                        self._save_unlocked(r, path)
                        continue
                self._save_unlocked(r, path)
                occurrence = r.occurrence_copy()
                occurrence.trigger_at = iso_utc(trig)  # display the actual due occurrence
                due.append(occurrence)
        return due

    def mark_running(self, reminder: Reminder) -> Reminder | None:
        return self._transition(reminder, STATUS_CLAIMED, STATUS_RUNNING)

    def complete(self, reminder: Reminder, error: str = "", *, session_id: str = "") -> Reminder | None:
        path = self._path(reminder.id)
        with self._lock, file_lock(self._lock_path(reminder.id)):
            current = self._read(path)
            if (current is None or current.claim_token != reminder.claim_token
                    or current.owner_id != self.owner_id
                    or current.lease_expires_at <= self._clock()):
                return None
            if current.status not in (STATUS_CLAIMED, STATUS_RUNNING):
                return current
            current.last_session_id = session_id
            if error:
                current.status = STATUS_FAILED
                current.last_error = error[:2000]
            elif current.recurrence:
                current.status = STATUS_PENDING
                if current.next_trigger_at:
                    current.trigger_at = current.next_trigger_at
                    current.next_trigger_at = ""
            else:
                current.status = STATUS_FIRED
            current.claim_token = ""
            current.claimed_at = None
            current.lease_expires_at = 0.0
            self._save_unlocked(current, path)
            return current

    def renew(self, reminder: Reminder) -> bool:
        path = self._path(reminder.id)
        with self._lock, file_lock(self._lock_path(reminder.id)):
            current = self._read(path)
            if (current is None or current.claim_token != reminder.claim_token
                    or current.owner_id != self.owner_id
                    or current.status not in (STATUS_CLAIMED, STATUS_RUNNING)):
                return False
            current.lease_expires_at = self._clock() + self.lease_seconds
            self._save_unlocked(current, path)
            return True

    def _transition(self, reminder: Reminder, expected: str, new: str) -> Reminder | None:
        path = self._path(reminder.id)
        with self._lock, file_lock(self._lock_path(reminder.id)):
            current = self._read(path)
            if (current is None or current.claim_token != reminder.claim_token
                    or current.status != expected or current.owner_id != self.owner_id
                    or current.lease_expires_at <= self._clock()):
                return None
            current.status = new
            self._save_unlocked(current, path)
            updated = current.occurrence_copy()
            updated.trigger_at = reminder.trigger_at
            return updated


# ---------------------------------------------------------------------------
# in-process scheduler
# ---------------------------------------------------------------------------


class ReminderScheduler:
    """In-process polling scheduler: no OS cron jobs, no external daemon.

    ``on_fire`` runs on the scheduler thread and must be quick and
    non-blocking (the UI only enqueues an event and wakes the prompt).
    """

    def __init__(
        self,
        store: ReminderStore,
        *,
        interval: float = 20.0,
        on_fire: Callable[[Reminder], Any] = lambda r: None,
        bell: bool = False,
    ):
        self.store = store
        self.interval = max(1.0, float(interval or 20.0))
        self.on_fire = on_fire
        self.bell = bool(bell)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="axiomant-reminders", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def _run(self) -> None:
        self.tick()  # first tick immediately: catches up on overdue reminders
        while not self._stop.wait(self.interval):
            self.tick()

    def tick(self, now: float | None = None) -> list[Reminder]:
        """One scheduler pass: claim due reminders, then invoke the callback."""
        self.store.recover_interrupted()
        due = self.store.claim_due(now)
        for r in due:
            if self.bell:
                try:
                    sys.stdout.write("\a")
                    sys.stdout.flush()
                except Exception:
                    pass
            try:
                self.on_fire(r)
            except Exception as exc:
                print(
                    f"[reminders] callback failed for {r.id}: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
        return due


# ---------------------------------------------------------------------------
# the message injected when a reminder fires
# ---------------------------------------------------------------------------


def reminder_trigger_message(reminder: Reminder, now: float | None = None) -> str:
    """The structured message injected into the chat when a reminder fires.

    Carries both the scheduled time and the actual current time (local, with
    offset) so the model can tell whether it is running late - e.g. catch-up
    after Axiomant was closed when the reminder came due.
    """
    now = now if now is not None else time.time()
    try:
        trig = reminder.occurrence_epoch()
    except ValueError:
        trig = now
    lines = [
        f"[SCHEDULED REMINDER TRIGGERED - ID: {reminder.id}]",
        f"Scheduled time: {format_local(trig)}",
        f"Current time: {format_local(now)}",
    ]
    delay = now - trig
    if delay > 90:
        lines.append(
            f"Note: this fired {format_duration(delay)} late (catch-up - Axiomant "
            "was not running at the scheduled time)."
        )
    lines += ["Instruction:", reminder.prompt]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# LLM tool interface
# ---------------------------------------------------------------------------

SCHEDULE_REMINDER = "schedule_reminder"
LIST_REMINDERS = "list_reminders"
CANCEL_REMINDER = "cancel_reminder"
REMINDER_TOOL_NAMES = (SCHEDULE_REMINDER, LIST_REMINDERS, CANCEL_REMINDER)


def build_reminder_tool_schemas() -> list[dict[str, Any]]:
    """OpenAI function-calling schemas for the three reminder tools."""
    return [
        {
            "type": "function",
            "function": {
                "name": SCHEDULE_REMINDER,
                "description": (
                    "Schedule a reminder. At the given time Axiomant automatically "
                    "starts a chat turn containing your instruction below, so you can "
                    "act on it (inform the user, run a command, ...). Reminders only "
                    "fire while an Axiomant session is running; overdue ones fire on "
                    "the next start. Never use OS cron jobs or systemd timers for this."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "trigger_at": {
                            "type": "string",
                            "description": (
                                "When to fire, as ISO-8601 with UTC offset (e.g. "
                                "'2026-12-22T15:00:00+01:00') or epoch seconds/millis. "
                                "Resolve relative expressions like 'Tuesday at 15:00' "
                                "against the current date/time from the system prompt."
                            ),
                        },
                        "prompt": {
                            "type": "string",
                            "description": (
                                "The self-instruction to execute when the reminder "
                                "fires: what to do and what to tell the user."
                            ),
                        },
                        "target_session_id": {
                            "type": "string",
                            "description": (
                                "Optional chat id to run the turn in. Omit to start "
                                "a new chat."
                            ),
                        },
                        "future_permissions": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Tool categories this reminder is expected to need. "
                                "The user must confirm these before scheduling; "
                                "this field never grants permissions by itself."
                            ),
                        },
                        "recurrence": {
                            "type": "string",
                            "description": (
                                "Optional repeat interval, e.g. '15m', '2h', '1d', "
                                "'1w'. Cron expressions are not supported."
                            ),
                        },
                    },
                    "required": ["trigger_at", "prompt"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": LIST_REMINDERS,
                "description": "List scheduled reminders, optionally filtered by status.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": list(VALID_STATUSES),
                            "description": "Optional filter: PENDING, FIRED, CANCELLED or FAILED.",
                        },
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": CANCEL_REMINDER,
                "description": "Cancel a pending reminder by id (exact id or unique prefix).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "The reminder id to cancel."},
                    },
                    "required": ["id"],
                },
            },
        },
    ]


def execute_reminder_tool(name: str, args: dict, store: ReminderStore, *,
                          source_session_id: str = "",
                          approved_permissions: list[str] | None = None) -> tuple[str, bool]:
    """Run one reminder tool; returns (text for the model, ok)."""
    args = args if isinstance(args, dict) else {}

    if name == SCHEDULE_REMINDER:
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return "ERROR: 'prompt' is required - the instruction to run when the reminder fires.", False
        raw_trigger = args.get("trigger_at")
        if raw_trigger is None or str(raw_trigger).strip() == "":
            return "ERROR: 'trigger_at' is required (ISO-8601 with offset, or epoch seconds/millis).", False
        try:
            trig = parse_trigger_at(raw_trigger)
        except ValueError as exc:
            return f"ERROR: {exc}", False
        recurrence = str(args.get("recurrence") or "").strip()
        if recurrence:
            try:
                parse_recurrence(recurrence)
            except ValueError as exc:
                return f"ERROR: {exc}", False
        target = str(args.get("target_session_id") or "").strip()
        requested = args.get("future_permissions") or []
        if not isinstance(requested, list) or not all(isinstance(k, str) for k in requested):
            return "ERROR: 'future_permissions' must be a list of tool category names.", False
        unknown = sorted(set(requested) - set(FUTURE_PERMISSIONS))
        if unknown:
            return "ERROR: unsupported future permission(s): " + ", ".join(unknown), False
        source = source_session_id or target
        approved = sorted(set(approved_permissions or []))
        if not set(approved) <= set(requested):
            return "ERROR: approved future permissions must be a subset of the request.", False
        r = store.add(prompt, trig, target_session_id=target, recurrence=recurrence,
                      source_session_id=source, future_permissions=requested,
                      approved_permissions=approved)
        now = time.time()
        bits = [
            f"Scheduled reminder {r.id} for {format_local(trig)}.",
            f"Recurrence: {recurrence or 'once'}.",
            f"Status: {r.status}.",
        ]
        if trig <= now:
            bits.append("Note: this time is already past - it will fire on the next scheduler tick.")
        else:
            bits.append(f"Delay: {format_duration(trig - now)}.")
        if target:
            bits.append(f"Target chat: {target}.")
        return " ".join(bits), True

    if name == LIST_REMINDERS:
        status = str(args.get("status") or "").strip().upper()
        if status and status not in VALID_STATUSES:
            return (
                f"ERROR: unknown status {status!r} - "
                f"use one of {', '.join(VALID_STATUSES)}.",
                False,
            )
        reminders = store.list()
        if status:
            reminders = [r for r in reminders if r.status == status]
        if not reminders:
            return "No reminders" + (f" with status {status}." if status else "."), True
        lines = []
        for r in reminders:
            try:
                when = format_local(r.trigger_epoch())
            except ValueError:
                when = f"(invalid trigger_at {r.trigger_at!r})"
            extra = f" repeats {r.recurrence}" if r.recurrence else ""
            tgt = f" -> chat {r.target_session_id}" if r.target_session_id else ""
            lines.append(f"- {r.id} [{r.status}] {when}{extra}{tgt}: {r.prompt[:80]}")
        return "Reminders:\n" + "\n".join(lines), True

    if name == CANCEL_REMINDER:
        rid = str(args.get("id") or "").strip()
        if not rid:
            return "ERROR: 'id' is required.", False
        try:
            r = store.get(rid)
        except ValueError as exc:
            return f"ERROR: {exc}", False
        if r is None:
            return f"ERROR: no reminder matching {rid!r}.", False
        if r.status != STATUS_PENDING:
            return f"Reminder {r.id} is {r.status} and cannot be cancelled.", False
        r.status = STATUS_CANCELLED
        store.save(r)
        return f"Cancelled reminder {r.id} ({r.prompt[:60]}).", True

    return f"ERROR: unknown reminder tool {name!r}.", False