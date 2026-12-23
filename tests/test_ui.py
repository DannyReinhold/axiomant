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
    renderer.cfg.ui.fold_thinking = False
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
    renderer.cfg.ui.fold_thinking = False
    renderer.thinking("\n".join(f"think {i}" for i in range(200)))
    renderer.set_stats({"tok_s": 5.0})
    live = _BottomCrop(renderer._compose())
    console.print(LiveRender(live, vertical_overflow="ellipsis"))
    out = buf.getvalue()
    assert "tok/s" in out


# ------------------------------------------------------------ smoke / e2e


def test_renderer_smoke_live_stream():
    """A long reasoning stream folds when the answer starts; the answer and
    a compact reasoning summary end up in scrollback when flushed."""
    buf = io.StringIO()
    console = Console(file=buf, width=60, height=12, force_terminal=True)
    renderer = TurnRenderer(console, AppConfig(), live=True)
    renderer.start()
    renderer.cfg.ui.fold_thinking = False
    renderer.thinking("\n".join(f"think {i}" for i in range(100)))
    renderer.content("hello world")
    renderer.flush()
    out = buf.getvalue()
    assert "hello world" in out
    assert "characters folded" in out  # reasoning cannot bury the final answer
    assert "think 99" not in out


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


# ------------------------------------------------------- readable live output


def test_reasoning_folds_when_answer_starts_and_answer_survives_flush():
    buf = io.StringIO()
    console = Console(file=buf, width=60, height=20, force_terminal=True)
    renderer = TurnRenderer(console, AppConfig(), live=False)
    renderer.thinking("private reasoning " * 100)
    renderer.content("final answer")
    live_text = "\n".join(
        _line_text(line) for line in console.render_lines(renderer._compose())
    )
    assert "reasoning folded" in live_text
    assert "private reasoning" not in live_text
    assert "final answer" in live_text

    renderer.flush()
    output = buf.getvalue()
    assert "characters folded" in output  # reasoning cannot bury the answer
    assert "private reasoning" not in output
    assert "final answer" in output


def test_fold_mode_commits_compact_reasoning_summary():
    buf = io.StringIO()
    console = Console(file=buf, width=60, height=20)
    cfg = AppConfig()
    cfg.ui.fold_thinking = True
    renderer = TurnRenderer(console, cfg, live=False)
    renderer.thinking("reasoning that should stay folded")
    renderer.flush()
    output = buf.getvalue()
    assert "characters folded" in output
    assert "reasoning that should stay folded" not in output


def test_live_answer_preview_is_bounded_but_flush_prints_complete_answer():
    buf = io.StringIO()
    console = Console(file=buf, width=50, height=30, force_terminal=True)
    cfg = AppConfig()
    cfg.ui.markdown = False
    cfg.ui.live_answer_lines = 5
    renderer = TurnRenderer(console, cfg, live=False)
    answer = "\n".join(f"answer line {i}" for i in range(30))
    renderer.content(answer)
    panel = renderer._answer_panel(answer, streaming=True)
    assert panel.height == 5
    preview = "\n".join(
        _line_text(line) for line in console.render_lines(renderer._compose())
    )
    assert "answer line 29" in preview
    assert "answer line 0" not in preview
    assert "assistant" in preview  # cropping must not remove the panel title
    assert len(console.render_lines(renderer._compose())) <= 9  # panel + status

    renderer.flush()
    output = buf.getvalue()
    assert "answer line 0" in output
    assert "answer line 29" in output


def test_zero_live_answer_lines_preserves_unbounded_preview():
    console = Console(width=50, height=30)
    cfg = AppConfig()
    cfg.ui.live_answer_lines = 0
    renderer = TurnRenderer(console, cfg, live=False)
    panel = renderer._answer_panel("answer", streaming=True)
    assert panel.height is None  # ordinary Panel: no preview height cap


def test_short_live_answer_is_not_padded_to_preview_height():
    console = Console(width=50, height=30)
    cfg = AppConfig()
    cfg.ui.markdown = False
    cfg.ui.live_answer_lines = 10
    renderer = TurnRenderer(console, cfg, live=False)
    renderer.content("short answer")
    lines = console.render_lines(renderer._compose())
    assert len(lines) == 5  # 3-line answer panel + 2-line status content


def test_renderer_restores_unicode_icons_instead_of_literal_question_marks():
    renderer = TurnRenderer(Console(width=60, height=20), AppConfig(), live=False)
    assert renderer._thinking_panel("think").title == "\U0001f9e0 thinking"
    assert renderer._thinking_folded_line("think").plain.startswith("\U0001f9e0 thinking")
    assert renderer._answer_panel("answer", streaming=False).title == "\U0001f916 assistant"

    renderer.thinking("think")
    renderer._running = "powershell"
    composed = "\n".join(
        _line_text(line)
        for line in renderer.console.render_lines(renderer._compose())
    )
    assert "??" not in composed
    assert "\U0001f9e0" in composed
    assert composed.count("powershell") == 1
    assert "\u2699" in composed


def test_transcript_thinking_titles_are_not_literal_question_marks(tmp_path):
    import io
    from axiomant.storage import ChatStore
    from axiomant.ui import print_chat_transcript

    store = ChatStore(tmp_path / "chats")
    chat = store.draft("m")
    chat.messages.append({"role": "assistant", "content": "answer", "thinking": "think"})
    cfg = AppConfig()
    for folded in (False, True):
        cfg.ui.fold_thinking = folded
        buf = io.StringIO()
        console = Console(file=buf, width=60, legacy_windows=False)
        print_chat_transcript(console, chat, cfg)
        output = buf.getvalue()
        assert "\U0001f9e0 thinking" in output
        assert "?? thinking" not in output


def test_cli_startup_forces_utf8_before_rich_console_is_created():
    import os
    import subprocess
    import sys

    code = (
        "import sys; "
        "from axiomant.cli import _force_utf8_stdio; "
        "_force_utf8_stdio(); "
        "from rich.console import Console; "
        "c=Console(); "
        "print(c.encoding); "
        "c.print('\\U0001f9e0 thinking')"
    )
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, env=env, check=False,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    output = result.stdout.decode("utf-8")
    assert output.splitlines()[0].lower().replace("-", "") == "utf8"
    assert "\U0001f9e0 thinking" in output


def test_compact_tool_checkpoint_and_failure():
    from rich.panel import Panel
    buf = io.StringIO()
    console = Console(file=buf, width=48)
    renderer = TurnRenderer(console, AppConfig(), live=False)
    renderer.thinking("long reasoning" * 100)
    renderer.checkpoint()
    renderer.tool_start("powershell: git status\n" + "x" * 200)
    renderer.tool_done(Panel(Text("verbose output" * 200)))
    renderer.checkpoint()
    assert len(buf.getvalue().splitlines()) == 2
    assert "git status" in buf.getvalue()
    assert "verbose output" not in buf.getvalue()
    assert "folded tools: 1" in renderer._status_strip().renderable.plain
    renderer.tool_done(Panel(Text("permission denied")), ok=False)
    renderer.checkpoint()
    renderer.content("final answer")
    renderer.flush()
    out = buf.getvalue()
    assert out.index("permission denied") < out.index("1 tool folded") < out.index("final answer")
    renderer.cfg.ui.fold_tools = False
    renderer.tool_done(Panel(Text("expanded result")))
    renderer.flush()
    assert "expanded result" in buf.getvalue()


def test_history_full_expands_last_turn_without_changing_config():
    from types import SimpleNamespace
    from axiomant.ui import InteractiveApp
    chat = SimpleNamespace(title="demo", messages=[
        {"role": "user", "content": "previous turn"},
        {"role": "user", "content": "current request"},
        {"role": "assistant", "thinking": "stored thinking", "tool_calls": [
            {"function": {"name": "shell", "arguments": "saved args"}}]},
        {"role": "tool", "tool_ok": True, "content": "x" * 1500 + "\nend of output"},
        {"role": "user", "content": "image", "image_path": "demo.png"},
        {"role": "assistant", "content": "done"},
    ])
    app = SimpleNamespace(chat=chat, cfg=AppConfig())

    def show(args):
        buf = io.StringIO()
        app.console = Console(file=buf, width=80)
        InteractiveApp._show_history(app, args)
        return buf.getvalue()

    expanded = show("full")
    assert "previous turn" not in expanded
    assert "current request" in expanded
    for detail in ("end of output", "stored thinking", "saved args"):
        assert detail in expanded and detail not in show("")
    assert "current request" not in show("full 2")
    app.cfg.ui.show_thinking = False
    assert "stored thinking" not in show("full")
