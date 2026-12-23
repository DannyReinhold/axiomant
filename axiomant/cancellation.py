"""Cooperative per-turn cancellation, using the existing Ctrl+C cleanup paths."""
from contextvars import ContextVar
from threading import Event
import time

current: ContextVar[Event | None] = ContextVar('turn_cancel', default=None)


class Stopped(KeyboardInterrupt):
    """Stop just the current web turn, not the server."""


def check():
    event = current.get()
    if event is not None and event.is_set():
        raise Stopped


def sleep(seconds):
    event = current.get()
    if event is None:
        time.sleep(seconds)
    elif event.wait(seconds):
        raise Stopped
