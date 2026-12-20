"""Rich streaming renderer for assistant turns."""

from __future__ import annotations

import time
from typing import Any

from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.segment import Segment
from rich.text import Text

from .config import AppConfig

_THINKING_DISPLAY_CAP = 8000
_LIVE_CHROME_LINES = 7


def _fmt_tokens(n) -> str:
    if n is None:
        return "\u2013"
    if n >= 10000:
        return f"{n / 1000:.1f}k"
    return f"{n:,}"



def _cap(text: str, limit: int = _THINKING_DISPLAY_CAP) -> str:
    return text if len(text) <= limit else "…\n" + text[-limit:]


def status_line(stats, *, state: str = "") -> Text:
    """Compact one-line stats summary, shared by the live strip and toolbar."""
    s = stats or {}
    segs = []
    if state:
        segs.append((state, "bold yellow"))
    tok = s.get("tok_s")
    if tok:
        mark = "~" if s.get("tok_est") else ""
        segs.append((f"\u26a1 {tok:,.1f} tok/s{mark}", "green"))
    else:
        segs.append(("\u26a1 \u2013", "bright_black"))
    pt = s.get("prompt_tokens")
    ttft = s.get("ttft")
    if pt is not None:
        segs.append((f"\u2191 {_fmt_tokens(pt)} prompt", "magenta"))
    if ttft is not None:
        segs.append((f"\u23f3 {ttft:.2f}s prefill", "bright_magenta"))
    ct = s.get("completion_tokens")
    if ct is not None:
        segs.append((f"\u2193 {_fmt_tokens(ct)} gen", "cyan"))
    th = s.get("think_tok")
    if th:
        segs.append((f"\U0001F9E0 ~{_fmt_tokens(th)} think", "yellow"))
    ts = s.get("tool_s")
    if ts:
        segs.append((f"\U0001F527 {ts:.1f}s tools", "bright_blue"))
    rnd, rounds = s.get("round"), s.get("rounds")
    if rnd and rounds and rounds > 1:
        segs.append((f"round {rnd}/{rounds}", "blue"))
    elapsed = s.get("elapsed")
    t0 = s.get("t0")
    if elapsed is None and t0 is not None:
        elapsed = time.monotonic() - t0
    if elapsed:
        segs.append((f"\u23f1 {elapsed:.1f}s", "bright_black"))
    t = Text()
    for i, (text, style) in enumerate(segs):
        if i:
            t.append(" \u2502 ", style="bright_black")
        t.append(text, style=style)
    return t




class _BottomCrop:
    """Renderable that keeps only the last lines of its content.

    ``rich.Live`` crops content taller than the terminal from the top
    (``vertical_overflow="ellipsis"``), which hides the status strip - the
    last item of the live group. This wrapper anchors the content to the
    bottom instead: only the last ``height`` lines are emitted, so the
    status strip stays visible at the bottom of the terminal even while a
    long thinking block streams by.
    """

    def __init__(self, renderable: Any) -> None:
        self.renderable = renderable

    def __rich_console__(self, console: Console, options: Any):
        # render with height=None so render_lines does not crop from the top;
        # the bottom lines are kept instead.
        lines = console.render_lines(self.renderable, options.update(height=None), pad=False)
        height = options.size.height
        if height > 0 and len(lines) > height:
            lines = lines[-height:]
        last = len(lines) - 1
        for i, line in enumerate(lines):
            yield from line
            if i != last:
                yield Segment.line()


class TurnRenderer:
    """Live-streaming renderer for one assistant turn.

    While a turn runs, a ``rich.Live`` area shows the thinking text, the
    streaming answer and tool activity. ``checkpoint()`` / ``flush()`` move
    everything into persistent scrollback.
    """

    def __init__(self, console: Console, cfg: AppConfig, live: bool | None = None):
        self.console = console
        self.cfg = cfg
        self.live_enabled = console.is_terminal if live is None else live
        self._thinking = ""
        self._text_parts: list[str] = []
        self._done: list[Any] = []
        self._running: str | None = None
        self._live: Live | None = None
        self.stats: dict[str, Any] = {}

    # -- public API -----------------------------------------------------------
    def start(self) -> None:
        if self.live_enabled and self._live is None:
            self._live = Live(
                _BottomCrop(self._compose()),
                console=self.console,
                transient=True,
                refresh_per_second=12,
            )
            self._live.start()

    def thinking(self, full_text: str) -> None:
        self._thinking = full_text
        self._refresh()

    def content(self, chunk: str) -> None:
        self._text_parts.append(chunk)
        self._refresh()

    def tool_start(self, label: str) -> None:
        self._running = label
        self._refresh()

    def tool_done(self, panel: Panel, ok: bool = True) -> None:
        self._running = None
        self._done.append(panel)
        self._refresh()

    def notice(self, text: str) -> None:
        self._done.append(Text(text, style="dim yellow"))
        self._refresh()

    def set_stats(self, stats: dict) -> None:
        self.stats = stats
        self._refresh()

    def commit(self) -> None:
        """Move the current thinking/text buffers into the done list."""
        if self._thinking and self.cfg.ui.show_thinking:
            self._done.append(self._thinking_panel(self._thinking))
        text = "".join(self._text_parts)
        if text.strip():
            self._done.append(self._answer_panel(text, streaming=False))
        self._thinking = ""
        self._text_parts = []

    def checkpoint(self, restart: bool = True) -> None:
        """Persist everything so far into scrollback (optionally restart live)."""
        self._stop_live()
        self.commit()
        self._print_done()
        self._running = None
        if restart:
            self.start()

    def flush(self) -> None:
        """Persist everything and stop (end of turn)."""
        self._stop_live()
        self.commit()
        self._print_done()
        self._running = None

    # -- internals --------------------------------------------------------------
    def _thinking_panel(self, text: str, *, live: bool = False) -> Panel:
        body = self._live_thinking_tail(text) if live else _cap(text)
        return Panel(
            Text(body, style="dim italic"),
            title="🧠 thinking",
            border_style="bright_black",
            title_align="left",
            expand=True,
        )

    def _live_thinking_tail(self, text: str) -> str:
        """Tail of the thinking text that fits the live area while streaming.

        The full text goes to scrollback when the turn ends; the live view
        only shows the most recent reasoning. Keeping the panel short enough
        that the whole live area (panel + status strip) fits on screen keeps
        the stats visible at the bottom of the terminal.
        """
        height = self.console.size.height
        budget = height - _LIVE_CHROME_LINES if height else 0
        if budget < 3:
            return text
        lines = text.splitlines()
        if len(lines) <= budget:
            return text
        dropped = len(lines) - budget
        word = "line" if dropped == 1 else "lines"
        marker = f"\u2026 ({dropped} more {word} above)"
        return marker + "\n" + "\n".join(lines[-budget:])

    def _answer_panel(self, text: str, streaming: bool) -> Panel:
        body = Markdown(text) if self.cfg.ui.markdown else Text(text)
        title = "🤖 assistant" + (" [dim]…streaming[/]" if streaming else "")
        return Panel(body, title=title, border_style="cyan", title_align="left", expand=True)

    def _compose(self):
        items: list[Any] = list(self._done)
        if self._thinking and self.cfg.ui.show_thinking:
            items.append(self._thinking_panel(self._thinking, live=True))
        text = "".join(self._text_parts)
        if text:
            items.append(self._answer_panel(text, streaming=True))
        if self._running:
            items.append(
                Panel(
                    Text(f"⏳ {self._running}", style="yellow"),
                    title="⚙ working",
                    border_style="yellow",
                    title_align="left",
                    expand=True,
                )
            )
        items.append(self._status_strip())
        return Group(*items) if items else Group(Text(""))

    def _refresh(self) -> None:
        if self._live is not None:
            try:
                self._live.update(_BottomCrop(self._compose()))
            except Exception:
                pass

    def _status_strip(self) -> Panel:
        if self._running:
            state = f"\u2699 {self._running}"
        elif self._thinking and self.cfg.ui.show_thinking:
            state = "\U0001f9e0 thinking"
        elif self._text_parts:
            state = "\u270d generating"
        else:
            state = "\u23f3 waiting"
        return Panel(
            status_line(self.stats, state=state),
            border_style="bright_black",
            title_align="left",
            expand=True,
        )

    def _print_done(self) -> None:
        for item in self._done:
            self.console.print(item)
        self._done = []

    def _stop_live(self) -> None:
        if self._live is not None:
            try:
                self._live.stop()
            except Exception:
                pass
            self._live = None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


