"""Background dispatch for hosts without an input loop."""
import datetime
import logging
import threading


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='microseconds')

from .reminders import ReminderStore, reminder_trigger_message



class TicketQueueDispatcher:
    """Sequential queue processor for project tickets with a work window.

    Claiming marks ready tickets as running and honours exclusive-model locks,
    so an exclusive model only ever works on one ticket at a time. Processing
    itself happens in the agent turn that claims via ``queue_next``; this class
    only gates and tracks claims.
    """

    def __init__(self, db, cfg, work_hours=(17, 9), poll_interval=60.0):
        self.db = db
        self.cfg = cfg
        self.work_start, self.work_end = work_hours
        self.poll_interval = poll_interval
        self.active_model_uses: dict[str, str] = {}
        self.lock = threading.RLock()
        self.closed = True
        self.paused = False
        self.stop_after_current = False
        self.allow_outside_window = False
        self.current_ticket = None

    def is_queue_window(self, now=None):
        """True while we are inside the configured processing window."""
        h = (now or datetime.datetime.now()).hour
        if self.work_start <= self.work_end:
            return self.work_start <= h < self.work_end
        return h >= self.work_start or h < self.work_end  # wraps midnight

    def start(self, allow_outside_window=False):
        with self.lock:
            self.closed = False
            self.paused = False
            self.stop_after_current = False
            # A manual start runs even outside the work window until stopped.
            self.allow_outside_window = allow_outside_window

    def stop(self, cancel_current=False):
        with self.lock:
            if cancel_current:
                self.paused = True
                ticket, self.current_ticket = self.current_ticket, None
                # Free exclusive-model locks held by the abandoned claim.
                if ticket is not None:
                    model_id = ticket.model_hint or self.cfg.llm.model
                    if self._model_exclusive(model_id):
                        self.active_model_uses.pop(model_id, None)
            else:
                self.stop_after_current = True

    def is_running(self):
        return not self.closed and not self.paused

    def _model_exclusive(self, model_id):
        return any(m.id == model_id and getattr(m, 'exclusive', False) for m in self.cfg.catalog)

    def _can_claim(self, ticket):
        model_id = ticket.model_hint or self.cfg.llm.model
        if self._model_exclusive(model_id) and model_id in self.active_model_uses:
            return False
        return True

    def _claim_transaction(self, project):
        """Atomically claim the first claimable ready ticket of the project.

        Candidate selection and the ready->running update happen inside one
        BEGIN IMMEDIATE transaction, and the caller's ``self.lock`` is held, so
        two concurrent claims can never take the same ticket and the priority
        order is enforced in SQL (priority DESC, oldest first). A candidate
        whose exclusive model is already busy is skipped, not claimed.
        """
        now = _now()
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, model_hint FROM tickets WHERE project=? AND status='ready' "
                "ORDER BY priority DESC, created_at ASC", (project,)).fetchall()
            for row in rows:
                model_id = row["model_hint"] or self.cfg.llm.model
                if self._model_exclusive(model_id) and model_id in self.active_model_uses:
                    continue  # exclusive model busy: skip to the next candidate
                conn.execute(
                    "UPDATE tickets SET status='running', updated_at=? WHERE id=? AND project=?",
                    (now, row["id"], project))
                claimed = self.db.get_ticket(row["id"], project)
                if claimed is not None:
                    if self._model_exclusive(model_id):
                        self.active_model_uses[model_id] = claimed.id
                    self.current_ticket = claimed
                return claimed
            return None

    def dispatch_one(self, project, *, allow_outside_window=False):
        """Claim one ready ticket of the project, or None.

        Outside the processing window nothing new is claimed unless explicitly
        allowed (manual start from the UI). The default window covers the time
        *outside* working hours and wraps midnight.
        """
        with self.lock:
            if not self.is_running():
                return None
            if not (allow_outside_window or self.allow_outside_window) and not self.is_queue_window():
                return None
            try:
                return self._claim_transaction(project)
            except Exception:
                logging.exception("ticket claim failed for %s", project)
                return None

    def release(self, ticket, model_id=''):
        with self.lock:
            # Only free the lock slot this claim actually holds; a newer claim
            # of the same model must not lose its registration.
            model_id = model_id or getattr(ticket, 'model_hint', None) or self.cfg.llm.model
            if self._model_exclusive(model_id) and self.active_model_uses.get(model_id) == ticket.id:
                del self.active_model_uses[model_id]
            if self.current_ticket is not None and self.current_ticket.id == ticket.id:
                self.current_ticket = None
                if self.stop_after_current:
                    self.paused = True

    def forget_claims(self, stale_before: str):
        """Drop in-memory locks for tickets whose updated_at is older than
        ``stale_before`` (or that no longer exist).

        Used after a crash recovery: reclaim_stale_tickets already reset the
        DB rows to 'ready', and the workspace dropped its chat->claim map.
        Only registrations older than the cutoff go, so a live claim (whose
        row was refreshed by the reclaim heartbeat) is never released.
        Returns the released model ids.
        """
        released = []
        with self.lock:
            for model_id, ticket_id in list(self.active_model_uses.items()):
                ticket = self.db.get_ticket(ticket_id, '')
                if ticket is None or (ticket.updated_at or '') < stale_before:
                    del self.active_model_uses[model_id]
                    released.append(model_id)
            if self.current_ticket is not None:
                ticket = self.db.get_ticket(self.current_ticket.id, self.current_ticket.project)
                if ticket is None or (ticket.updated_at or '') < stale_before:
                    self.current_ticket = None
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
