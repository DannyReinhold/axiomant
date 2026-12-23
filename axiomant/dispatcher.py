"""Background dispatch for hosts without an input loop."""
import logging
import threading

from .reminders import ReminderStore, reminder_trigger_message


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
