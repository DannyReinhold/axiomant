"""Tests for the live streaming UI: thinking box + bottom-pinned status strip."""

from __future__ import annotations

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rich.console import Console, Group
from rich.live_render import LiveRender
from rich.text import Text

from axiomant.config import AppConfig
from axiomant.ui import TurnRenderer, _BottomCrop


def _line_text(line) -> str:
    return "".join(seg.text for seg in line)


# ---------------------------------------------------------------- _BottomCrop


def test_bottom_crop_keeps_last_lines():
    """Tall content is anchored to the bottom: last lines survive, not first."""
    buf = io.StringIO()
    console = Console(file=buf, width=40, height=5)
    group = Group(*[Text(f"line {i}") for i in range(12)])
    console.print(_BottomCrop(group))
    out = buf.getvalue().splitlines()
    assert len(out) == 5
    assert "line 7" in out[0]
    assert "line 11" in out[-1]


def test_bottom_crop_short_content_untouched():
    buf = io.StringIO()
    console = Console(file=buf, width=40, height=10)
    console.print(_BottomCrop(Group(Text("alpha"), Text("beta"))))
    out = buf.getvalue().splitlines()
    assert len(out) == 2
    assert "alpha" in out[0]
    assert "beta" in out[1]


# ---------------------------------------------------- live thinking tail cap


def test_live_thinking_tail_truncates_to_budget():
    console = Console(width=60, height=12)
    renderer = TurnRenderer(console, AppConfig(), live=False)
    text = "\n".join(f"think {i}" for i in range(50))
    tail = renderer._live_thinking_tail(text)
    lines = tail.splitlines()
    # budget = height(12) - _LIVE_CHROME_LINES(7) = 5 -> marker + 5 lines
    assert len(lines) == 6
    assert lines[0].startswith("\u2026 (45 more lines above)")
    assert lines[-1] == "think 49"


def test_live_thinking_tail_short_text_untouched():
    console = Console(width=60, height=12)
    renderer = TurnRenderer(console, AppConfig(), live=False)
    text = "one\ntwo\nthree"
    assert renderer._live_thinking_tail(text) == text


# ------------------------------------------------------- composed live area


def test_compose_fits_terminal_with_long_thinking():
    """Live area (thinking panel + status strip) fits the terminal; stats visible."""
    console = Console(width=60, height=12)
    renderer = TurnRenderer(console, AppConfig(), live=False)
    renderer.thinking("\n".join(f"think {i}" for i in range(200)))
    renderer.set_stats({"tok_s": 12.3, "prompt_tokens": 1000})
    lines = console.render_lines(renderer._compose(), console.options)
    assert len(lines) <= 12
    bottom = "\n".join(_line_text(ln) for ln in lines[-3:])
    assert "tok/s" in bottom  # status strip is the last item and stays visible


def test_live_render_path_keeps_status_visible():
    """The rich.Live refresh path: even when the group is far taller than a
    short terminal, the bottom-anchored wrapper keeps the status strip visible
    (rich's default 'ellipsis' overflow would crop it away)."""
    buf = io.StringIO()
    console = Console(file=buf, width=60, height=8, force_terminal=True)
    renderer = TurnRenderer(console, AppConfig())
    renderer.thinking("\n".join(f"think {i}" for i in range(200)))
    renderer.set_stats({"tok_s": 5.0})
    live = _BottomCrop(renderer._compose())
    console.print(LiveRender(live, vertical_overflow="ellipsis"))
    out = buf.getvalue()
    assert "tok/s" in out


# ------------------------------------------------------------ smoke / e2e


def test_renderer_smoke_live_stream():
    """Full live turn with a long thinking block: no errors, and the complete
    thinking + answer end up in scrollback when the turn is flushed."""
    buf = io.StringIO()
    console = Console(file=buf, width=60, height=12, force_terminal=True)
    renderer = TurnRenderer(console, AppConfig(), live=True)
    renderer.start()
    renderer.thinking("\n".join(f"think {i}" for i in range(100)))
    renderer.content("hello world")
    renderer.flush()
    out = buf.getvalue()
    assert "hello world" in out
    assert "think 99" in out  # full thinking committed to scrollback


# ------------------------------------------------------------ status strip


def test_status_line_shows_think_and_tool_time():
    """The strip breaks out thinking tokens and tool-wait time separately."""
    from axiomant.ui import status_line
    plain = status_line({
        "tok_s": 98.6, "completion_tokens": 715,
        "think_tok": 120, "tool_s": 12.5,
    }).plain
    assert "98.6 tok/s" in plain
    assert "715 gen" in plain
    assert "~120 think" in plain
    assert "12.5s tools" in plain


def test_status_line_marks_estimated_rate():
    from axiomant.ui import status_line
    assert "~" in status_line({"tok_s": 5.0, "tok_est": True}).plain
    assert "tok/s~" not in status_line({"tok_s": 5.0, "tok_est": False}).plain
