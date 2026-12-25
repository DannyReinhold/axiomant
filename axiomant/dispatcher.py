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

    def __init__(self, db, cfg, work_hours=(9, 17), poll_interval=60.0):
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

    def dispatch_one(self, project, *, allow_outside_window=False):
        """Claim one ready ticket of the project, or None.

        Outside the work window nothing new is claimed unless explicitly
        allowed (manual start from the UI).
        """
        with self.lock:
            if not self.is_running():
                return None
            if not (allow_outside_window or self.allow_outside_window) and not self.is_queue_window():
                return None
            try:
                tickets = self.db.list_tickets(project, status='ready', limit=10)
            except Exception:
                logging.exception("ticket list failed for %s", project)
                return None
            for t in tickets:
                if not self._can_claim(t):
                    continue
                model_id = t.model_hint or self.cfg.llm.model
                with self.db.transaction() as conn:
                    cur = conn.execute(
                        "SELECT status FROM tickets WHERE id=? AND project=?", (t.id, project)).fetchone()
                    if cur is None or cur['status'] != 'ready':
                        continue
                    conn.execute(
                        "UPDATE tickets SET status='running', updated_at=? WHERE id=? AND project=?",
                        (_now(), t.id, project))
                if self._model_exclusive(model_id):
                    self.active_model_uses[model_id] = t.id
                self.current_ticket = t
                return t
            return None

    def release(self, ticket, model_id=''):
        with self.lock:
            if self._model_exclusive(model_id):
                self.active_model_uses.pop(model_id, None)
            if self.current_ticket is not None and self.current_ticket.id == ticket.id:
                self.current_ticket = None
                if self.stop_after_current:
                    self.paused = True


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
