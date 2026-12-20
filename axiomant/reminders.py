"""Reminders: LLM-scheduled self-instructions that fire as chat turns.

Persistence follows the same convention as chats (``storage.py``): one JSON
file per reminder in the reminders directory (``~/.axiomant/reminders/``),
written atomically via a temp file + ``replace``. No database involved.

A reminder carries:

- ``id``                unique hex id (same style as chat ids)
- ``trigger_at``        ISO-8601 timestamp in UTC (``+00:00``), e.g.
                        ``2026-12-22T14:00:00+00:00``
- ``prompt``            the self-instruction the LLM writes for itself
- ``status``            PENDING | FIRED | CANCELLED | FAILED
- ``target_session_id`` optional chat id to run the turn in (else a new chat)
- ``recurrence``        optional simple interval (``30m``, ``2h``, ``1d``,
                        ``1w``); cron expressions are left for a future version
- ``created_at``        epoch seconds, like ``Chat.created_at``

The scheduler is a lightweight in-process polling loop (no OS cron jobs, no
external daemon): every ``poll_interval`` seconds it claims due reminders and
atomically transitions their status *before* invoking the callback, so a crash
mid-turn - or a second tick - can never execute the same reminder twice.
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

# ---------------------------------------------------------------------------
# statuses
# ---------------------------------------------------------------------------

STATUS_PENDING = "PENDING"
STATUS_FIRED = "FIRED"
STATUS_CANCELLED = "CANCELLED"
STATUS_FAILED = "FAILED"
VALID_STATUSES = (STATUS_PENDING, STATUS_FIRED, STATUS_CANCELLED, STATUS_FAILED)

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

    def trigger_epoch(self) -> float:
        return parse_trigger_at(self.trigger_at)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "trigger_at": self.trigger_at,
            "prompt": self.prompt,
            "status": self.status,
            "target_session_id": self.target_session_id,
            "recurrence": self.recurrence,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Reminder":
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            trigger_at=str(data.get("trigger_at") or iso_utc(time.time())),
            prompt=str(data.get("prompt") or ""),
            status=str(data.get("status") or STATUS_PENDING).strip().upper(),
            target_session_id=str(data.get("target_session_id") or ""),
            recurrence=str(data.get("recurrence") or ""),
            created_at=float(data.get("created_at") or time.time()),
        )


# ---------------------------------------------------------------------------
# persistence: one JSON file per reminder, like ChatStore does for chats
# ---------------------------------------------------------------------------


class ReminderStore:
    """One JSON file per reminder - the same convention as :class:`ChatStore`."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _path(self, reminder_id: str) -> Path:
        return self.dir / f"{reminder_id}.json"

    def _read(self, path: Path) -> Reminder | None:
        try:
            return Reminder.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            return None

    def list(self) -> list[Reminder]:
        """All reminders, soonest trigger first."""
        with self._lock:
            out: list[Reminder] = []
            for path in self.dir.glob("*.json"):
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
        direct = self._path(ref)
        if direct.is_file():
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
    ) -> Reminder:
        if recurrence:
            parse_recurrence(recurrence)  # validate early
        r = Reminder(
            id=uuid.uuid4().hex[:12],
            trigger_at=iso_utc(trigger_epoch_utc),
            prompt=prompt,
            target_session_id=target_session_id,
            recurrence=recurrence,
        )
        self.save(r)
        return r

    def save(self, r: Reminder) -> None:
        with self._lock:
            path = self._path(r.id)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(r.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)

    def cancel(self, ref: str) -> Reminder | None:
        """PENDING -> CANCELLED. Returns the reminder (or None when unknown)."""
        with self._lock:
            r = self.get(ref)
            if r is None:
                return None
            if r.status == STATUS_PENDING:
                r.status = STATUS_CANCELLED
                self.save(r)
            return r

    def claim_due(self, now: float | None = None) -> list[Reminder]:
        """Atomically claim every PENDING reminder due at ``now`` (UTC epoch).

        The status transition is persisted *before* the caller runs anything,
        so a crash mid-turn - or a second scheduler tick - can never fire the
        same reminder twice. One-shot reminders become FIRED; recurring
        reminders stay PENDING with ``trigger_at`` moved to the next
        occurrence. Reminders with an unparseable trigger or recurrence are
        marked FAILED and skipped.
        """
        now = now if now is not None else time.time()
        due: list[Reminder] = []
        with self._lock:
            for path in sorted(self.dir.glob("*.json")):
                r = self._read(path)
                if r is None or r.status != STATUS_PENDING:
                    continue
                try:
                    trig = r.trigger_epoch()
                except ValueError:
                    r.status = STATUS_FAILED
                    self.save(r)
                    continue
                if trig > now:
                    continue
                if r.recurrence:
                    try:
                        r.trigger_at = iso_utc(next_occurrence(r.recurrence, trig, now))
                    except ValueError:
                        r.status = STATUS_FAILED
                        self.save(r)
                        continue
                    self.save(r)
                    due.append(r)
                else:
                    r.status = STATUS_FIRED
                    self.save(r)
                    due.append(r)
        return due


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
        trig = reminder.trigger_epoch()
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


def execute_reminder_tool(name: str, args: dict, store: ReminderStore) -> tuple[str, bool]:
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
        r = store.add(prompt, trig, target_session_id=target, recurrence=recurrence)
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