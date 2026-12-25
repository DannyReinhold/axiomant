"""Background dispatch for hosts without an input loop."""
import datetime
import logging
import threading


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='microseconds')

from .reminders import ReminderStore, reminder_trigger_message



class TicketQueueDispatcher:
    """Coordinate ticket claims, work windows and exclusive models.

    Workspace owns LiveTurn cancellation and completion. This class owns only
    scheduler state; a claim remains registered until its turn has finished.
    """

    def __init__(self, db, cfg, work_hours=(17, 9), poll_interval=60.0):
        self.db = db
        self.cfg = cfg
        self.work_start, self.work_end = work_hours
        self.poll_interval = poll_interval
        self.active_model_uses: dict[str, str] = {}
        self.claims: dict[str, object] = {}
        self.lock = threading.RLock()
        self.closed = True
        self.paused = False
        self.stop_after_current = False
        self.allow_outside_window = False

    def is_queue_window(self, now=None):
        h = (now or datetime.datetime.now()).hour
        if self.work_start <= self.work_end:
            return self.work_start <= h < self.work_end
        return h >= self.work_start or h < self.work_end

    def start(self, allow_outside_window=False):
        with self.lock:
            self.closed = False
            self.paused = False
            self.stop_after_current = False
            self.allow_outside_window = allow_outside_window

    def stop(self, cancel_current=False):
        # Workspace cancels LiveTurn objects; scheduler only pauses claims.
        with self.lock:
            self.paused = True
            self.stop_after_current = True

    def is_running(self):
        with self.lock:
            return not self.closed and not self.paused

    @property
    def current_ticket(self):
        """Compatibility view for the existing single-ticket status API."""
        with self.lock:
            return next(iter(self.claims.values()), None)

    def _model_exclusive(self, model_id):
        return any(m.id == model_id and getattr(m, 'exclusive', False)
                   for m in self.cfg.catalog)

    def _effective_model(self, ticket):
        hint = ticket.model_hint
        if not hint:
            return self.cfg.llm.model
        if not any(m.id == hint and m.enabled for m in self.cfg.catalog):
            raise ValueError(f"Ticket model {hint!r} is not available")
        return hint

    def _claim_transaction(self, project):
        now = _now()
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT id FROM tickets WHERE project=? AND status='ready' "
                "ORDER BY priority DESC, created_at ASC, id ASC", (project,)).fetchall()
            for row in rows:
                candidate = self.db.get_ticket(row['id'], project)
                try:
                    model_id = self._effective_model(candidate)
                except ValueError as exc:
                    logging.warning('Skipping ticket %s: %s', candidate.id, exc)
                    continue
                if self._model_exclusive(model_id) and model_id in self.active_model_uses:
                    continue
                changed = conn.execute(
                    "UPDATE tickets SET status='running', updated_at=?, blocked_reason=NULL "
                    "WHERE id=? AND project=? AND status='ready'",
                    (now, candidate.id, project)).rowcount
                if not changed:
                    continue
                claimed = self.db.get_ticket(candidate.id, project)
                claimed.effective_model = model_id
                self.claims[claimed.id] = claimed
                if self._model_exclusive(model_id):
                    self.active_model_uses[model_id] = claimed.id
                return claimed
            return None

    def dispatch_one(self, project, *, allow_outside_window=False):
        with self.lock:
            if not self.is_running():
                return None
            if not (allow_outside_window or self.allow_outside_window) and not self.is_queue_window():
                return None
            try:
                return self._claim_transaction(project)
            except Exception:
                logging.exception('ticket claim failed for %s', project)
                return None

    def release(self, ticket, model_id=''):
        """Release only this claim, never a newer claim of the same model."""
        with self.lock:
            current = self.claims.get(ticket.id)
            if current is not None and current.id != ticket.id:
                return
            model_id = model_id or getattr(ticket, 'effective_model', None) or ticket.model_hint or self.cfg.llm.model
            if self._model_exclusive(model_id) and self.active_model_uses.get(model_id) == ticket.id:
                del self.active_model_uses[model_id]
            self.claims.pop(ticket.id, None)
            if self.stop_after_current and not self.claims:
                self.paused = True

    def forget_claims(self, recovered_ids):
        """Release only claims whose database rows were actually reclaimed."""
        released = []
        with self.lock:
            for ticket_id in set(recovered_ids):
                ticket = self.claims.pop(ticket_id, None)
                if ticket is None:
                    continue
                model_id = getattr(ticket, 'effective_model', None) or ticket.model_hint or self.cfg.llm.model
                if self._model_exclusive(model_id) and self.active_model_uses.get(model_id) == ticket_id:
                    del self.active_model_uses[model_id]
                    released.append(model_id)
        return released

class ReminderDispatcher:
    """Skip busy target chats. Never hold queued, unrenewed claims.

    The host calls dispatch_one under its turn admission lock and wakes the
    dispatcher after every turn. The agent renews the running lease.
    """
    def __init__(self, directory, interval, dispatch):
        self.store = ReminderStore(directory)
        self.interval = interval
        self.dispatch = dispatch
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._poll, name="reminder-dispatch", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.closed.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join()

    def _poll(self):
        while not self.closed.is_set():
            self.wake.clear()
            try:
                self.dispatch()
            except Exception:
                logging.exception("Reminder polling failed; will retry")
            self.wake.wait(max(1, min(self.interval, 86400)))

    def dispatch_one(self, chats, model, launch, *, busy=()):
        self.store.recover_interrupted()
        for claim in self.store.claim_due(limit=1, busy=busy):
            reminder = self.store.mark_running(claim)
            if not reminder:
                return
            try:
                target = reminder.target_session_id
                chat = chats.db.get_chat(target) if target else None
                if not chat:
                    title = "reminder: " + " ".join(reminder.prompt.split())[:56]
                    chat = chats.create(title, model)
                launch(chat, reminder_trigger_message(reminder), reminder)
                self.wake.set()
            except Exception as exc:
                self.store.complete(reminder, error=f"Dispatch failed: {type(exc).__name__}")
                raise
