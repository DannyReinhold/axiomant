"""Background dispatch for hosts without an input loop."""
import logging
import threading

from .reminders import ReminderStore, reminder_trigger_message




class TicketQueueDispatcher:
    """Sequential queue processor for project tickets with configurable window."""
    def __init__(self, db, cfg, work_hours=(9,17), poll_interval=60):
        self.db = db
        self.cfg = cfg
        self.work_start, self.work_end = work_hours
        self.poll_interval = poll_interval
        self.active_model_uses = {}
        self.closed = False
        self.paused = False
        self.stop_after_current = False
        self.current_ticket = None

    def is_queue_window(self):
        import datetime
        h = datetime.datetime.now().hour
        # window 17:00-09:00 next day
        if self.work_start <= h < self.work_end:
            return False
        return True

    def start(self):
        self.closed = False
        self.paused = False

    def stop(self, cancel_current=False):
        if cancel_current:
            self.paused = True
            self.current_ticket = None
        else:
            self.stop_after_current = True

    def is_running(self):
        return not self.closed and not self.paused

    def _model_exclusive(self, model_id):
        for m in self.cfg.catalog:
            if m.id == model_id and getattr(m, 'exclusive', False):
                return True
        return False

    def _can_claim(self, ticket):
        model_id = ticket.model_hint or self.cfg.llm.model
        if self._model_exclusive(model_id) and model_id in self.active_model_uses:
            return False
        return True

    def dispatch_one(self, project):
        if self.paused or self.stop_after_current and self.current_ticket:
            return None
        if not self.is_queue_window():
            # allow manual override via start()
            pass
        tickets = self.db.list_tickets(project, status='ready', limit=10)
        for t in tickets:
            if not self._can_claim(t):
                continue
            self.db.update_ticket_status(t.id, project, 'running')
            model_id = t.model_hint or self.cfg.llm.model
            if self._model_exclusive(model_id):
                self.active_model_uses[model_id] = t.id
            self.current_ticket = t
            return t
        return None

    def release(self, ticket, model_id):
        if self._model_exclusive(model_id):
            self.active_model_uses.pop(model_id, None)
        if self.current_ticket and self.current_ticket.id == ticket.id:
            self.current_ticket = None
            if self.stop_after_current:
                self.paused = True

    """Sequential queue processor for project tickets outside working hours."""
    def __init__(self, db, cfg, work_hours=(9,17), poll_interval=60):
        self.db = db
        self.cfg = cfg
        self.work_start, self.work_end = work_hours
        self.poll_interval = poll_interval
        self.active_model_uses = {}  # model_id -> ticket_id
        self.closed = False

    def is_work_hours(self):
        import datetime
        h = datetime.datetime.now().hour
        return self.work_start <= h < self.work_end

    def _model_exclusive(self, model_id):
        # check catalog
        for m in self.cfg.catalog:
            if m.id == model_id and getattr(m, 'exclusive', False):
                return True
        return False

    def _can_claim(self, ticket):
        model_id = ticket.model_hint or self.cfg.llm.model
        if self._model_exclusive(model_id) and model_id in self.active_model_uses:
            return False
        return True

    def dispatch_one(self, project):
        if self.is_work_hours():
            return None
        tickets = self.db.list_tickets(project, status='ready', limit=10)
        for t in tickets:
            if not self._can_claim(t):
                continue
            # claim
            self.db.update_ticket_status(t.id, project, 'running')
            model_id = t.model_hint or self.cfg.llm.model
            if self._model_exclusive(model_id):
                self.active_model_uses[model_id] = t.id
            return t
        return None

    def release(self, ticket, model_id):
        if self._model_exclusive(model_id):
            self.active_model_uses.pop(model_id, None)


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
