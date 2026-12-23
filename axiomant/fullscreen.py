"""Alternate-screen frontend. Only prompt_toolkit writes to the terminal.

The synchronous agent, store and command loop stay on the main thread. The
UI thread owns the buffers and viewport, even while a tool is blocking.
"""
from __future__ import annotations

import _thread
import io
import queue
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.application import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.formatted_text.utils import split_lines
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (
    ConditionalContainer, Dimension, Float, FloatContainer, FormattedTextControl, HSplit, Layout,
    UIContent, UIControl, Window,
)
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.widgets import TextArea
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from .rendering import TurnRenderer, status_line, tool_panel


@dataclass
class Block:
    args: tuple
    kwargs: dict
    label: str = ""
    folded: bool = False
    width: int = 0
    lines: Any = None

    def render(self, width):
        if self.width != width:
            out = io.StringIO()
            Console(file=out, width=width, force_terminal=True, color_system="standard",
                    force_jupyter=False).print(*self.args, **self.kwargs)
            ansi = ANSI(out.getvalue().rstrip("\n"))
            self.lines = list(split_lines(to_formatted_text(ansi)))
            self.width = width
        return self.lines


class Transcript(Console):
    def __init__(self):
        super().__init__(file=io.StringIO(), force_terminal=False)
        self.blocks = []
        self.preview = None
        self.invalidate = lambda: None

    def print(self, *args, **kwargs):
        self.blocks.append(Block(args, kwargs))
        self.invalidate()

    def section(self, label, panel, folded):
        self.blocks.append(Block((panel,), {}, " ".join(label.split()), folded))
        self.invalidate()

    def clear(self, *args, **kwargs):
        self.blocks = []
        self.invalidate()

    @contextmanager
    def status(self, status, **kwargs):
        self.preview = Block((status,), {})
        self.invalidate()
        try:
            yield
        finally:
            self.preview = None
            self.invalidate()


class Viewport(UIControl):
    def __init__(self, transcript):
        self.log = transcript
        self.selected = self.top = None  # None follows the tail
        self.height = self.total = 0
        self.starts = {}
        self.reveal = False

    def move(self, step):
        ids = list(self.starts)
        if not ids:
            return
        if self.selected in ids:
            self.selected = ids[(ids.index(self.selected) + step) % len(ids)]
        else:
            self.selected = ids[0 if step > 0 else -1]
        self.reveal = True

    def toggle(self):
        if self.selected is None:
            self.move(-1)
        blocks = self.log.blocks
        if self.selected in self.starts and self.selected < len(blocks):
            block = blocks[self.selected]
            block.folded = not block.folded
            self.reveal = True

    def page(self, step):
        end = max(0, self.total - self.height)
        pos = end if self.top is None else self.top
        self.top = max(0, pos + step * max(1, self.height - 1))
        if self.top >= end:
            self.follow()

    def follow(self):
        self.top = self.selected = None
        self.reveal = False

    def create_content(self, width, height):
        rows = []
        self.starts = {}
        self.height = height or 1
        blocks = self.log.blocks.copy()
        preview = self.log.preview
        if preview:
            blocks.append(preview)
        for i, block in enumerate(blocks):
            if block.label:
                self.starts[i] = len(rows)
                style = "bold black bg:ansicyan" if i == self.selected else "ansicyan"
                rows.append([(style, (" [+] " if block.folded else " [-] ") + block.label)])
            if not block.folded:
                rows.extend(block.render(max(1, width)))
        self.total = len(rows)
        end = max(0, self.total - self.height)
        if self.reveal:
            self.top = self.starts.get(self.selected)
            self.reveal = False
        if self.top is not None:
            self.top = min(end, self.top)
        start = end if self.top is None else self.top
        visible = rows[start:start + self.height] or [[]]
        return UIContent(get_line=visible.__getitem__, line_count=len(visible), show_cursor=False)


class ScreenRenderer(TurnRenderer):
    """Reuse Rich answer and status rendering, without starting a second Live."""
    def start(self):
        self.next_frame = 0
        self._refresh()

    def _refresh(self):
        now = time.monotonic()
        if not self._running and now < self.next_frame:
            return
        self.next_frame = now + 0.08
        self.console.preview = Block((self._compose(),), {})
        self.console.invalidate()

    def tool_done(self, panel, ok=True):
        panel = tool_panel(panel, ok)
        label = self._running or str(panel.title or "tool")
        self.console.section(("OK  " if ok else "Failed  ") + label, panel,
                             ok and self.cfg.ui.fold_tools)
        self._running = None

    def commit(self):
        self.console.preview = None
        if self._thinking and self.cfg.ui.show_thinking:
            self.console.section(f"Thinking: {len(self._thinking):,} characters",
                                 Panel(Text(self._thinking, style="dim italic")),
                                 self.cfg.ui.fold_thinking)
        self._thinking = ""
        super().commit()


class Screen:
    def __init__(self, owner):
        self.owner = owner
        self.console = Transcript()
        self.view = Viewport(self.console)
        self.lines = queue.Queue()
        self.answers = queue.Queue()
        self.ready = threading.Event()
        self.idle = False
        self.question = ""
        self.error = None
        session = owner.session
        self.editor = TextArea(history=session.history, completer=session.completer,
                               prompt="> ", height=Dimension(min=1, max=5), dont_extend_height=True)
        self.reply = TextArea(multiline=False, prompt="? ")
        kb = KeyBindings()
        for key, action in [("f6", lambda: self.view.move(-1)),
                            ("f7", lambda: self.view.move(1)), ("f8", self.view.toggle),
                            ("pageup", lambda: self.view.page(-1)),
                            ("pagedown", lambda: self.view.page(1)), ("c-end", self.view.follow)]:
            kb.add(key, eager=True)(lambda event, fn=action: fn())

        @kb.add("escape", "enter")
        def newline(event):
            if not self.question:
                self.editor.buffer.insert_text("\n")

        @kb.add("enter", eager=True)
        def submit(event):
            buf = event.current_buffer
            if self.question:
                self.finish_question(buf.text)
            elif buf.text.endswith("\\") and buf.cursor_position == len(buf.text):
                buf.delete_before_cursor()
                buf.insert_text("\n")
            elif self.idle and buf.text.strip():
                self.idle = False
                self.view.follow()
                self.lines.put(buf.text)
                buf.reset(append_to_history=True)

        @kb.add("c-c", eager=True)
        @kb.add("c-d", eager=True)
        def cancel(event):
            if self.question:
                self.finish_question(None)
            elif not self.idle:
                _thread.interrupt_main()
            elif self.editor.text:
                self.editor.buffer.reset()
            else:
                self.lines.put(None)

        asking = Condition(lambda: bool(self.question))
        body = HSplit([
            Window(FormattedTextControl(self.header), height=1, style="reverse"),
            Window(self.view),
            Window(FormattedTextControl(self.hints), height=1, style="bold ansicyan"),
            ConditionalContainer(self.editor, ~asking),
            ConditionalContainer(self.reply, asking),
        ])
        root = FloatContainer(body, floats=[Float(xcursor=True, ycursor=True,
                                                  content=CompletionsMenu(max_height=6))])
        self.app = Application(layout=Layout(root, focused_element=self.editor),
                               key_bindings=kb, full_screen=True, min_redraw_interval=.04,
                               input=session.app.input, output=session.app.output)
        self.console.invalidate = self.app.invalidate
        self.app.after_render += self._rendered
        self.thread = threading.Thread(target=self.run, daemon=True)

    def header(self):
        title = self.owner.chat.title if self.owner.chat else "Axiomant"
        if project := getattr(self.owner.chat, "project", ""):
            title = f"{project} / {title}"
        stats = self.owner._last_stats
        suffix = "  |  " + status_line(stats).plain if stats and self.idle else ""
        return f" {self.owner.cfg.llm.model}  |  {title}{suffix}"

    def hints(self):
        if self.question:
            return self.question
        state = "Ready" if self.idle else "Busy (Ctrl+C stops)"
        return f" {state}   F6/F7 select   F8 toggle   PgUp/Dn scroll   Ctrl+End latest"

    def renderer(self):
        return ScreenRenderer(self.console, self.owner.cfg, live=False)

    def _rendered(self, app):
        self.ready.set()

    def run(self):
        try:
            self.app.run(handle_sigint=False, set_exception_handler=False)
        except BaseException as exc:
            self.error = exc
        finally:
            self.ready.set()
            self.lines.put(None)
            self.answers.put(None)

    def start(self):
        self.thread.start()
        self.ready.wait()
        if self.error:
            raise RuntimeError(str(self.error))

    def stop(self):
        loop = self.app.loop
        if loop and self.app.is_running:
            loop.call_soon_threadsafe(self.app.exit)
        self.thread.join()

    def read(self):
        self.idle = self.lines.empty()
        self.app.invalidate()
        while True:
            try:
                line = self.lines.get(timeout=.15)
            except queue.Empty:
                if self.owner._reminder_queue.empty():
                    continue
                self.idle = False
                return None
            if line is None:
                if self.error and not isinstance(self.error, EOFError):
                    raise self.error
                raise EOFError
            return line

    def ask(self, prompt):
        def begin():
            self.view.follow()
            self.question = prompt
            self.app.layout.focus(self.reply)
            self.app.invalidate()

        if not self.app.is_running:
            raise EOFError
        self.app.loop.call_soon_threadsafe(begin)
        answer = self.answers.get()
        if answer is None:
            raise EOFError
        return answer

    def finish_question(self, answer):
        self.question = ""
        self.reply.buffer.reset()
        self.app.layout.focus(self.editor)
        self.answers.put(answer)
