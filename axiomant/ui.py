"""Rich terminal UI: streaming renderer, interactive chat loop, slash commands."""

from __future__ import annotations

import os
import queue
import sys
import time
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.segment import Segment
from rich.table import Table
from rich.text import Text

from . import __version__
from .agent import Agent, build_system_prompt
from .config import AppConfig, MCPServerConfig, _expand_env
from .config_io import (
    SETTINGS,
    add_mcp_server_to_file,
    apply_setting,
    find_setting,
    get_setting,
    remove_mcp_server_from_file,
    save_setting,
    set_mcp_server_enabled,
)
from .catalog import (
    apply_spec,
    format_context,
    missing_key_warning,
    resolve_model,
    save_selected_id,
)
from .compaction import compact_history
from .llm import LLMClient, LLMError, probe_endpoint
from .mcp_manager import MCPManager
from .storage import Chat, ChatStore, chat_to_markdown
from .shell_tool import build_tool_schema, tool_name
from .reminders import (
    ReminderScheduler,
    ReminderStore,
    build_reminder_tool_schemas,
    format_local,
    reminder_trigger_message,
)

_THINKING_DISPLAY_CAP = 8000

# Lines the live view consumes besides the thinking text itself: status
# strip panel (3), thinking panel borders (2), the more-lines-above marker
# (1) and one line of slack.
_LIVE_CHROME_LINES = 7


def _fmt_tokens(n) -> str:
    if n is None:
        return "\u2013"
    if n >= 10000:
        return f"{n / 1000:.1f}k"
    return f"{n:,}"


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


def _cap(text: str, limit: int = _THINKING_DISPLAY_CAP) -> str:
    if len(text) <= limit:
        return text
    return "…\n" + text[-limit:]


def _headers_from_key_input(text: str) -> dict[str, str] | None:
    """Turn what the user pasted into HTTP headers.

    A bare value (no ``=``) is treated as an API key and sent as
    ``Authorization: Bearer <key>`` - by far the most common case.
    ``KEY=VAL`` pairs are taken literally for providers that expect a
    specific header name (e.g. ``X-Api-Key=...``). Returns None when the
    input contains a malformed KEY=VAL pair.
    """
    text = text.strip()
    if not text:
        return {}
    if "=" not in text:
        # a pasted "Bearer xyz" is already a full Authorization value
        if text.lower().startswith("bearer "):
            return {"Authorization": text}
        return {"Authorization": f"Bearer {text}"}
    out: dict[str, str] = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        k, sep, v = part.partition("=")
        if not sep or not k.strip():
            return None
        out[k.strip()] = v.strip()
    return out


# ---------------------------------------------------------------------------
# streaming renderer for one assistant turn
# ---------------------------------------------------------------------------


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


def print_chat_transcript(
    console: Console, chat: Chat, cfg: AppConfig, last: int | None = None
) -> None:
    """Print a chat's messages as styled panels (used by /history and `axiomant show`)."""
    messages = chat.messages
    if last:
        messages = messages[-last:]
    if not messages:
        console.print("[dim](no messages)[/]")
        return
    console.rule(f"[dim]{chat.title}[/]")
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            console.print(
                Panel(Text(str(msg.get("content", ""))), title="🧑 you",
                      border_style="blue", title_align="left")
            )
        elif role == "assistant":
            thinking = msg.get("thinking")
            if thinking and cfg.ui.show_thinking:
                console.print(
                    Panel(Text(_cap(str(thinking)), style="dim italic"), title="🧠 thinking",
                          border_style="bright_black", title_align="left")
                )
            content = msg.get("content")
            if content:
                title = "🤖 assistant"
                if msg.get("interrupted"):
                    title += " [dim](interrupted)[/]"
                renderable = Markdown(str(content)) if cfg.ui.markdown else Text(str(content))
                console.print(
                    Panel(renderable, title=title, border_style="cyan", title_align="left")
                )
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                console.print(
                    Panel(
                        Text(f"{fn.get('name', '?')}\n{fn.get('arguments', '')}"),
                        title="🔧 tool call",
                        border_style="yellow",
                        title_align="left",
                    )
                )
        elif role == "system":
            if msg.get("compacted"):
                console.print(
                    Panel(Text(str(msg.get("content", ""))), title="[compaction] context summary",
                          border_style="bright_black", title_align="left")
                )
        elif role == "tool":
            content = str(msg.get("content", ""))
            if len(content) > 1200:
                content = content[:1200] + "\n…"
            console.print(
                Panel(Text(content), title="↩ tool result",
                      border_style="dim", title_align="left")
            )


def ensure_model(client: LLMClient, cfg: AppConfig, console: Console) -> bool:
    """If no model is configured, pick the first one the endpoint reports."""
    if cfg.llm.model:
        return True
    try:
        models = client.models()
    except LLMError as exc:
        console.print(f"[red]no model configured and could not list models:[/] {exc}")
        return False
    if not models:
        console.print("[red]no model configured and the endpoint returned no models[/]")
        return False
    cfg.llm.model = models[0]
    console.print(
        f"[dim]no model configured — using[/] [bold]{cfg.llm.model}[/] [dim]from the endpoint[/]"
    )
    return True


class SlashCompleter(Completer):
    COMMANDS = [
        "/help", "/new", "/chats", "/use", "/rename", "/delete", "/history",
        "/export", "/system", "/model", "/models", "/thinking", "/tools",
        "/reminders", "/clear", "/quit", "/exit", "/config", "/compact",
    ]

    def __init__(self, catalog: list | None = None):
        self.catalog = list(catalog or [])

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/"):
            return
        cmd_part, sep, rest = text.partition(" ")
        if not sep:
            # completing the command word itself
            for cmd in self.COMMANDS:
                if cmd.startswith(text):
                    yield Completion(cmd, start_position=-len(text))
            return
        # completing arguments of a command
        if cmd_part.lower() == "/config":
            stripped = rest.strip()
            if stripped.startswith("set "):
                key_part = stripped[4:]
                for _spec in SETTINGS:
                    if _spec.key.startswith(key_part.lower()):
                        yield Completion(_spec.key, start_position=-len(key_part))
                return
            _subs = ["show", "list", "get", "set", "mcp"]
            if not stripped:
                for _s in _subs:
                    yield Completion(_s, start_position=0)
            else:
                for _s in _subs:
                    if _s.startswith(stripped.lower()):
                        yield Completion(_s, start_position=-len(stripped))
            return
        if cmd_part.lower() == "/model" and self.catalog:
            low = rest.lower()
            if not rest:
                yield Completion("list", start_position=0)
            for m in self.catalog:
                hays = (m.id.lower(), m.id.rsplit("/", 1)[-1].lower(), m.name.lower())
                if any(h.startswith(low) for h in hays):
                    yield Completion(m.id, start_position=-len(rest))


# ---------------------------------------------------------------------------
# interactive app
# ---------------------------------------------------------------------------


class InteractiveApp:
    def __init__(self, cfg: AppConfig, args: Any = None):
        self.cfg = cfg
        self.args = args
        self.console = Console()
        self.store = ChatStore(cfg.chat_dir)
        self.reminder_store = ReminderStore(cfg.reminders_dir)
        self._reminder_queue: queue.Queue = queue.Queue()
        self._reminder_scheduler: ReminderScheduler | None = None
        self.client = LLMClient(cfg.llm)
        self.mcp: MCPManager | None = None
        self.chat: Chat | None = None
        self.agent: Agent | None = None
        self._renderer: TurnRenderer | None = None
        self._last_stats: dict[str, Any] = {}
        # prompt_toolkit needs a real console (on Windows a Win32 screen
        # buffer); with piped stdio fall back to plain input().
        self._use_ptk = bool(sys.stdin.isatty() and sys.stdout.isatty())
        self.session = self._make_session() if self._use_ptk else None
        if self.session is None:
            self._use_ptk = False

    # -- setup -----------------------------------------------------------------
    def _make_session(self) -> PromptSession:
        kb = KeyBindings()

        @kb.add("enter")
        def _submit(event):
            buf = event.current_buffer
            text = buf.text
            # trailing backslash = line continuation
            if text.endswith("\\") and buf.cursor_position == len(text):
                buf.cursor_position = len(text) - 1
                buf.delete()
                buf.insert_text("\n")
                return
            buf.validate_and_handle()

        @kb.add("escape", "enter")
        def _newline(event):
            event.current_buffer.insert_text("\n")

        history_path = self.cfg.history_file
        try:
            history_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        try:
            return PromptSession(
                history=FileHistory(str(history_path)),
                key_bindings=kb,
                completer=SlashCompleter(self.cfg.catalog),
                multiline=True,
                prompt_continuation="  ",
                bottom_toolbar=self._toolbar,
            )
        except Exception:
            # e.g. Win32Output fails under MinGW/Git-Bash even with a tty
            return None

    def _toolbar(self):
        title = self.chat.title if self.chat else "…"
        model = self.cfg.llm.model or "?"
        row = [
            ("", f" {title} "),
            ("", f"🧭 model: {model} "),
            ("", f"📁 {os.getcwd()} "),
        ]
        s = self._last_stats
        if s and (
            s.get("tok_s") or s.get("prompt_tokens") is not None
            or s.get("ttft") is not None or s.get("tool_s")
        ):
            row.append(("", status_line(s).plain + " "))
        return row

    # -- run -------------------------------------------------------------------
    def run(self, chat_ref: str | None = None, continue_last: bool = False) -> int:
        if not ensure_model(self.client, self.cfg, self.console):
            self.console.print(
                "[yellow]no usable model - chat turns will fail until one is set. "
                "Use /config set llm.model <id>, /model, or restart with a working endpoint.[/]" 
            )
        self._print_banner()
        self._connect_mcp()
        self._resolve_chat(chat_ref, continue_last)
        self.agent = Agent(
            self.cfg, self.store, self.client, mcp=self.mcp, confirm_fn=self._confirm_command,
            reminder_store=self.reminder_store,
        )
        self.agent.chat = self.chat
        self._start_reminders()
        self._print_chat_header()

        while True:
            self._drain_reminders()
            try:
                line = self._read_line()
            except (EOFError, KeyboardInterrupt):
                self.console.print("\n[dim]— goodbye —[/]")
                break
            line = line.strip()
            if not line:
                continue
            if line.startswith("/"):
                if self._handle_command(line):
                    break
                continue
            self._run_turn(line)
        self._cleanup()
        return 0

    # -- pieces ------------------------------------------------------------------
    def _print_banner(self) -> None:
        self.console.print(
            Panel.fit(
                f"[bold cyan]⬢ AXIOMANT[/] [dim]v{__version__}[/] — terminal AI assistant\n"
                f"[dim]endpoint[/] {self.cfg.llm.base_url}   "
                f"[dim]model[/] [bold]{self.cfg.llm.model or '(auto)'}[/]",
                border_style="cyan",
                title="axiomant",
                title_align="left",
            )
        )

    def _connect_mcp(self) -> None:
        servers = [s for s in self.cfg.mcp_servers if s.enabled]
        if not servers:
            return
        self.console.print(f"[dim]connecting to {len(servers)} MCP server(s)…[/]")
        try:
            mgr = MCPManager(servers)
        except Exception as exc:
            self.console.print(f"[red]MCP setup failed:[/] {exc}")
            return
        with self.console.status("[dim]connecting…[/]"):
            mgr.start(connect_timeout=self.cfg.mcp_connect_timeout)
        for name, status, count in mgr.summary():
            if status == "connected":
                self.console.print(f"  [green]✓[/] {name} [dim]({count} tools)[/]")
            else:
                self.console.print(f"  [red]✗[/] {name} [dim]({status})[/]")
        self.mcp = mgr

    def _resolve_chat(self, ref: str | None, continue_last: bool) -> None:
        if ref:
            try:
                chat = self.store.get(ref)
            except ValueError as exc:
                self.console.print(f"[red]{exc}[/]")
                chat = None
            if chat is not None:
                self.chat = chat
                self.console.print(
                    f"[dim]resumed[/] [bold]{chat.title}[/] "
                    f"[dim]({chat.id}, {len(chat.messages)} messages)[/]"
                )
                if chat.messages:
                    print_chat_transcript(self.console, chat, self.cfg)
                return
            self.console.print(f"[yellow]chat {ref!r} not found — starting a new chat[/]")
        elif continue_last:
            chat = self.store.latest()
            if chat is not None:
                self.chat = chat
                self.console.print(
                    f"[dim]resumed latest[/] [bold]{chat.title}[/] [dim]({chat.id})[/]"
                )
                if chat.messages:
                    print_chat_transcript(self.console, chat, self.cfg)
                return
            self.console.print("[yellow]no saved chats yet — starting a new chat[/]")
        self.chat = self.store.draft(self.cfg.llm.model)

    def _print_chat_header(self) -> None:
        chat = self.chat
        assert chat is not None
        self.console.print(
            Panel.fit(
                f"[dim]chat[/]   [bold]{chat.title}[/] [dim]({chat.id})[/]\n"
                f"[dim]tools[/]  {self._tools_summary()}\n"
                f"[dim]Enter sends — Alt+Enter or a trailing \\ adds a newline — "
                f"/help for commands[/]",
                border_style="blue",
                title_align="left",
            )
        )

    def _tools_summary(self) -> str:
        parts = []
        if self.cfg.shell.enabled:
            parts.append(f"[green]{tool_name(self.cfg.shell.shell)}[/]")
        if self.cfg.reminders.enabled:
            parts.append("[cyan]reminders[/]")
        if self.mcp:
            for name, status, count in self.mcp.summary():
                if status == "connected":
                    parts.append(f"[magenta]{name}[/] [dim]({count})[/]")
                else:
                    parts.append(f"[red]{name}[/] [dim](✗)[/]")
        return " ".join(parts) or "[dim]none[/]"

    def _read_line(self) -> str:
        """Read one input line, preferring prompt_toolkit when available."""
        if self._use_ptk and self.session is not None:
            try:
                return self.session.prompt("❯ ")
            except EOFError:
                raise
            except Exception as exc:
                self.console.print(
                    f"[dim]rich prompt unavailable ({type(exc).__name__}) — "
                    "falling back to basic input[/]"
                )
                self._use_ptk = False
                self.session = None
        return input("❯ ")

    def _run_turn(self, text: str) -> None:
        assert self.agent is not None
        self.agent.chat = self.chat
        renderer = TurnRenderer(self.console, self.cfg)
        self._renderer = renderer
        renderer.start()
        try:
            self.agent.run(text, renderer)
            renderer.flush()  # normal end of turn: stop live area, commit panels
        except KeyboardInterrupt:
            renderer.flush()
            self.console.print("[yellow]⚠ interrupted[/]")
        except LLMError as exc:
            renderer.flush()
            self.console.print(
                Panel(Text(str(exc), style="red"), title="⚠ LLM error",
                      border_style="red", title_align="left", expand=True)
            )
        except Exception as exc:
            renderer.flush()
            self.console.print(
                Panel(
                    Text(f"{type(exc).__name__}: {exc}", style="red"),
                    title="⚠ unexpected error",
                    border_style="red",
                    title_align="left",
                    expand=True,
                )
            )
            if getattr(self.args, "verbose", False):
                raise
        finally:
            self._last_stats = dict(renderer.stats)
            self._renderer = None

    def _confirm_command(self, command: str) -> str:
        renderer = self._renderer
        if renderer is not None:
            renderer.checkpoint(restart=False)
            self.console.print(status_line(renderer.stats, state="\u23f8 awaiting confirmation"))
        self.console.print(
            Panel(
                Text(command, style="bold yellow"),
                title="⚡ axiomant wants to run",
                subtitle=f"[dim]{tool_name(self.cfg.shell.shell)} - approve before execution[/]",
                border_style="yellow",
                title_align="left",
                expand=True,
            )
        )
        try:
            answer = input("execute? [y]es / [n]o / [a]lways / [q]uit (default n) › ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if renderer is not None:
            renderer.start()
        if answer.startswith("y"):
            return "yes"
        if answer.startswith("a"):
            return "always"
        if answer.startswith("q"):
            raise KeyboardInterrupt
        return "no"

    # -- reminders -----------------------------------------------------------------

    def _start_reminders(self) -> None:
        """Start the in-process reminder scheduler (no-op when disabled)."""
        if not self.cfg.reminders.enabled or self._reminder_scheduler is not None:
            return
        self._reminder_scheduler = ReminderScheduler(
            self.reminder_store,
            interval=self.cfg.reminders.poll_interval,
            on_fire=self._on_reminder_fire,
            bell=self.cfg.reminders.bell,
        )
        self._reminder_scheduler.start()

    def _stop_reminders(self) -> None:
        sched = self._reminder_scheduler
        self._reminder_scheduler = None
        if sched is not None:
            try:
                sched.stop()
            except Exception:
                pass

    def _apply_reminders_enabled(self, enabled: bool) -> None:
        """Live-apply ``/config set reminders.enabled``: start or stop the scheduler."""
        if enabled:
            self._start_reminders()
        else:
            self._stop_reminders()

    def _on_reminder_fire(self, r) -> None:
        """Scheduler-thread callback: enqueue only - the main loop runs the turn."""
        self._reminder_queue.put(r)

    def _drain_reminders(self) -> None:
        """Run reminders that fired since the last checkpoint as chat turns.

        Called at the top of every input-loop iteration, so a reminder that
        fired mid-turn - or while the user was typing - becomes a chat turn as
        soon as the loop is idle again.
        """
        fired: list[Any] = []
        while True:
            try:
                fired.append(self._reminder_queue.get_nowait())
            except queue.Empty:
                break
        for r in fired:
            self._run_reminder(r)

    def _run_reminder(self, r) -> None:
        assert self.agent is not None
        msg = reminder_trigger_message(r)
        self.console.print(
            Panel(
                Text(msg),
                title=f"reminder {r.id} fired",
                border_style="cyan",
                title_align="left",
                expand=True,
            )
        )
        target: Chat | None = None
        if r.target_session_id:
            try:
                target = self.store.get(r.target_session_id)
            except ValueError:
                target = None  # deleted or ambiguous ref: fall back to a new chat
        if target is None:
            target = self.store.draft(self.cfg.llm.model)
            target.title = f"reminder: {' '.join(r.prompt.split())[:56]}"
        if self.chat is None or target.id != self.chat.id:
            self.agent.reset_chat_state()
        self.chat = target
        self._run_turn(msg)

    def _reminders_command(self, rest: str) -> None:
        """/reminders - list all reminders; /reminders cancel <id> cancels one."""
        parts = rest.split(maxsplit=1)
        if parts and parts[0].lower() == "cancel":
            rid = parts[1].strip() if len(parts) > 1 else ""
            if not rid:
                self.console.print("[red]usage: /reminders cancel <id>[/]")
                return
            try:
                r = self.reminder_store.get(rid)
            except ValueError as exc:
                self.console.print(f"[red]{exc}[/]")
                return
            if r is None:
                self.console.print(f"[red]no reminder matching {rid!r}[/]")
            elif r.status != "PENDING":
                self.console.print(
                    f"[yellow]reminder {r.id} is {r.status} - nothing to cancel[/]"
                )
            else:
                self.reminder_store.cancel(rid)
                self.console.print(f"[dim]cancelled reminder[/] [bold]{r.id}[/]")
            return
        reminders = self.reminder_store.list()
        if not reminders:
            self.console.print("[dim]no reminders scheduled[/]")
            return
        table = Table(title="reminders", header_style="bold")
        table.add_column("id", style="cyan", no_wrap=True)
        table.add_column("status")
        table.add_column("trigger")
        table.add_column("repeats")
        table.add_column("prompt", overflow="fold")
        status_style = {
            "PENDING": "green", "FIRED": "dim", "CANCELLED": "red", "FAILED": "red",
        }
        for r in reminders:
            try:
                when = format_local(r.trigger_epoch())
            except ValueError:
                when = f"(invalid: {r.trigger_at})"
            st = status_style.get(r.status, "")
            table.add_row(
                r.id,
                f"[{st}]{r.status}[/{st}]" if st else r.status,
                when,
                r.recurrence or "-",
                r.prompt[:80],
            )
        self.console.print(table)
        pending = sum(1 for r in reminders if r.status == "PENDING")
        self.console.print(
            f"[dim]{pending} pending - reminders fire while this session is "
            "running; overdue ones fire on the next start. "
            "Cancel with /reminders cancel <id>.[/]"
        )

    # -- slash commands -----------------------------------------------------------
    def _handle_command(self, line: str) -> bool:
        """Handle a /command. Returns True when the app should quit."""
        parts = line.split(maxsplit=1)
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/quit", "/exit", "/q"):
            return True
        elif cmd == "/help":
            self._print_help()
        elif cmd == "/new":
            self.chat = self.store.draft(self.cfg.llm.model)
            if rest:
                self.chat.title = rest[:60]
            if self.agent is not None:
                # fresh chat: drop token/tool state from the previous conversation
                self.agent.reset_chat_state()
            self.console.print(f"[dim]new chat started:[/] [bold]{self.chat.title}[/]")
            self._print_chat_header()
        elif cmd == "/chats":
            self._print_chats()
        elif cmd == "/use":
            if not rest:
                self.console.print("[red]usage: /use <id|title>[/]")
            else:
                try:
                    chat = self.store.get(rest)
                except ValueError as exc:
                    self.console.print(f"[red]{exc}[/]")
                    chat = None
                if chat:
                    self.chat = chat
                    if self.agent is not None:
                        # different conversation: drop stale per-chat state
                        self.agent.reset_chat_state()
                    self.console.print(
                        f"[dim]switched to[/] [bold]{chat.title}[/] "
                        f"[dim]({len(chat.messages)} messages)[/]"
                    )
                    if chat.messages:
                        print_chat_transcript(self.console, chat, self.cfg)
        elif cmd == "/rename":
            if not rest or self.chat is None:
                self.console.print("[red]usage: /rename <new title>[/]")
            else:
                self.chat.title = rest[:80]
                self.store.save(self.chat)
                self.console.print(f"[dim]chat renamed to[/] [bold]{self.chat.title}[/]")
        elif cmd == "/delete":
            self._delete_chat(rest)
        elif cmd == "/history":
            n = 10
            if rest:
                try:
                    n = max(1, int(rest))
                except ValueError:
                    pass
            if self.chat:
                print_chat_transcript(self.console, self.chat, self.cfg, last=n)
        elif cmd == "/export":
            self._export(rest)
        elif cmd == "/system":
            if rest:
                self.cfg.llm.system_prompt = rest
                self.console.print("[dim]system prompt updated for this session[/]")
            else:
                self.console.print(
                    Panel(Text(build_system_prompt(self.cfg)), title="system prompt",
                          title_align="left", expand=True)
                )
        elif cmd == "/model":
            self._model_command(rest)
        elif cmd == "/models":
            self._print_models()
        elif cmd == "/thinking":
            if rest in ("on", "off"):
                self.cfg.ui.show_thinking = rest == "on"
            else:
                self.cfg.ui.show_thinking = not self.cfg.ui.show_thinking
            self.console.print(
                f"[dim]thinking display {'on' if self.cfg.ui.show_thinking else 'off'}[/]"
            )
        elif cmd == "/tools":
            self._print_tools()
        elif cmd == "/reminders":
            self._reminders_command(rest)
        elif cmd == "/compact":
            self._compact_now()
        elif cmd == "/config":
            self._config_command(rest)
        elif cmd == "/clear":
            self.console.clear()
        else:
            self.console.print(f"[red]unknown command {cmd}[/] — try /help")
        return False

    def _print_help(self) -> None:
        rows = [
            ("/help", "show this help"),
            ("/new [title]", "start a new chat"),
            ("/chats", "list all chats"),
            ("/use <id|title>", "switch to a chat"),
            ("/rename <title>", "rename the current chat"),
            ("/delete [id]", "delete a chat (default: current)"),
            ("/history [n]", "print the last n messages (default 10)"),
            ("/export [file]", "export the current chat (json, or .md)"),
            ("/system [text]", "show or replace the system prompt (session)"),
            ("/model <id|name|#>", "switch model (becomes the default)"),
            ("/models", "show the model catalog"),
            ("/thinking [on|off]", "toggle thinking display"),
            ("/tools", "list tools the model can call"),
            ("/reminders [cancel <id>]", "list scheduled reminders or cancel one"),
            ("/config [sub]", "show/change settings + MCP servers (saved to file)"),
            ("/compact", "summarize old history to free up context"),
            ("/clear", "clear the screen"),
            ("/quit", "leave (also Ctrl+D)"),
        ]
        table = Table(title="commands", header_style="bold", show_lines=False)
        table.add_column("command", style="cyan", no_wrap=True)
        table.add_column("description")
        for name, desc in rows:
            table.add_row(name, desc)
        self.console.print(table)
        self.console.print(
            "[dim]Enter sends — Alt+Enter or a trailing \\ adds a newline. "
            "Ctrl+C interrupts a running turn.[/]"
        )

    def _print_chats(self) -> None:
        import datetime as _dt

        chats = self.store.list()
        if not chats:
            self.console.print("[dim]no chats yet[/]")
            return
        table = Table(header_style="bold", title="chats")
        table.add_column("id", style="cyan", no_wrap=True)
        table.add_column("title")
        table.add_column("msgs", justify="right")
        table.add_column("updated")
        for chat in chats:
            updated = _dt.datetime.fromtimestamp(chat.updated_at).strftime("%Y-%m-%d %H:%M")
            marker = " →" if self.chat and chat.id == self.chat.id else ""
            table.add_row(chat.id, chat.title + marker, str(len(chat.messages)), updated)
        self.console.print(table)

    def _delete_chat(self, rest: str) -> None:
        target = rest or (self.chat.id if self.chat else "")
        if not target:
            self.console.print("[red]usage: /delete [id][/]")
            return
        try:
            chat = self.store.get(target)
        except ValueError as exc:
            self.console.print(f"[red]{exc}[/]")
            return
        if chat is None:
            self.console.print(f"[red]no chat matching {target!r}[/]")
            return
        try:
            answer = input(f"delete chat '{chat.title}' ({chat.id})? [y/N] › ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer in ("y", "yes"):
            self.store.delete(chat.id)
            self.console.print("[dim]deleted[/]")
            if self.chat and self.chat.id == chat.id:
                self.chat = self.store.draft(self.cfg.llm.model)
        else:
            self.console.print("[dim]kept[/]")

    def _export(self, rest: str) -> None:
        import json as _json
        from pathlib import Path

        if self.chat is None:
            self.console.print("[red]no chat[/]")
            return
        use_md = rest.lower().endswith(".md")
        path = Path(rest) if rest else None
        if path is None:
            slug = "".join(ch if ch.isalnum() else "-" for ch in self.chat.title.lower())
            slug = slug.strip("-")[:40] or "chat"
            path = Path(f"axiomant-{slug}.{'md' if use_md else 'json'}")
        if use_md:
            path.write_text(chat_to_markdown(self.chat), encoding="utf-8")
        else:
            path.write_text(
                _json.dumps(self.chat.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
            )
        self.console.print(f"[dim]exported to[/] {path.resolve()}")

    def _print_tools(self) -> None:
        table = Table(title="tools available to the model", header_style="bold")
        table.add_column("name", style="cyan", no_wrap=True)
        table.add_column("source")
        table.add_column("description", overflow="fold")
        if self.cfg.shell.enabled:
            fn = build_tool_schema(self.cfg.shell.shell)["function"]
            table.add_row(fn["name"], "builtin", fn["description"])
        if self.cfg.reminders.enabled:
            for tool in build_reminder_tool_schemas():
                fn = tool["function"]
                table.add_row(fn["name"], "builtin", (fn.get("description") or "")[:120])
        if self.mcp:
            for tool in self.mcp.openai_tools:
                fn = tool["function"]
                server_name, _ = self.mcp.tool_map.get(fn["name"], ("?", "?"))
                table.add_row(fn["name"], f"mcp:{server_name}", (fn.get("description") or "")[:120])
        self.console.print(table)

    # -- model catalog ---------------------------------------------------------
    def _model_command(self, rest: str) -> None:
        if not rest:
            self._print_current_model()
            return
        if rest.lower() in ("list", "ls"):
            self._print_models()
            return
        self._switch_model(rest)

    def _current_spec(self):
        """The catalog entry matching the currently active model (or None)."""
        cur = (self.cfg.llm.model or "").lower()
        if not cur:
            return None
        for m in self.cfg.catalog:
            if m.id.lower() == cur or m.id.rsplit("/", 1)[-1].lower() == cur:
                return m
        return None

    def _print_current_model(self) -> None:
        spec = self._current_spec()
        self.console.print(
            f"[dim]current model:[/] [bold]{self.cfg.llm.model or '(none)'}[/]"
        )
        self.console.print(f"[dim]endpoint:[/] {self.cfg.llm.base_url}")
        if spec:
            ctx = f" - context {format_context(spec.context)}" if spec.context else ""
            self.console.print(
                f"[dim]catalog entry:[/] {spec.id} ({spec.provider}){ctx}"
            )
            if spec.notes:
                self.console.print(f"[dim]notes:[/] {spec.notes}")
        else:
            self.console.print("[dim](not a catalog entry)[/]")
        self.console.print(
            "[dim]switch with /model <id|name|#> - see /models for the full catalog[/]"
        )

    def _print_models(self) -> None:
        catalog = self.cfg.catalog
        if not catalog:
            self.console.print(
                "[dim]no models in the catalog (see axiomant/models.toml)[/]"
            )
            return
        table = Table(title="model catalog", header_style="bold")
        table.add_column("#", justify="right", style="dim", no_wrap=True)
        table.add_column("model", style="cyan", no_wrap=True)
        table.add_column("name")
        table.add_column("provider")
        table.add_column("ctx", justify="right")
        table.add_column("tags")
        cur = (self.cfg.llm.model or "").lower()
        for i, m in enumerate(catalog, 1):
            is_cur = m.id.lower() == cur or m.id.rsplit("/", 1)[-1].lower() == cur
            table.add_row(
                f"{i}{' *' if is_cur else ''}",
                m.id,
                m.name,
                m.provider,
                format_context(m.context) if m.context else "?",
                ", ".join(m.tags),
            )
        self.console.print(table)
        self.console.print(
            "[dim]switch with /model <id|name|#> - the choice becomes your default[/]"
        )

    def _switch_model(self, selector: str) -> None:
        try:
            spec = resolve_model(self.cfg.catalog, selector)
        except ValueError as exc:
            self.console.print(f"[red]{exc}[/]")
            self._print_models()
            return
        warn = missing_key_warning(spec)
        if warn:
            self.console.print(f"[red]{warn}[/] [dim]- model not switched[/]")
            return
        apply_spec(self.cfg.llm, spec)
        # recreate the client so base_url / api_key changes take effect
        try:
            self.client.close()
        except Exception:
            pass
        self.client = LLMClient(self.cfg.llm)
        if self.agent is not None:
            self.agent.client = self.client
            # token stats and tool-fallback flags belong to the old endpoint
            self.agent.reset_chat_state()
        with self.console.status("[dim]checking reachability\u2026[/]"):
            reachable = probe_endpoint(self.cfg.llm.base_url, self.cfg.llm.api_key)
        if reachable:
            save_selected_id(spec.id)
            self.console.print(
                f"[green]switched to[/] [bold]{spec.id}[/]"
                "[green] - saved as default for future sessions"
            )
        else:
            self.console.print(
                f"[yellow]switched to[/] [bold]{spec.id}[/]"
                "[yellow] for this session, but the endpoint is not reachable"
                " - not saved as default"
            )

    # -- cleanup ---------------------------------------------------------------
    # -- in-session configuration -----------------------------------------------

    def _compact_now(self) -> None:
        """Manually compact the current chat (/compact)."""
        chat = self.chat
        if chat is None or not chat.messages:
            self.console.print("[dim]nothing to compact[/]")
            return
        if not self.cfg.compaction.enabled:
            self.console.print(
                "[yellow]compaction is disabled - enable it with "
                "/config set compaction.enabled true[/]"
            )
            return
        with self.console.status("[dim]summarizing old history...[/]"):
            try:
                ok = compact_history(self.cfg, chat, self.client)
            except Exception as exc:
                self.console.print(f"[red]compaction failed:[/] {type(exc).__name__}: {exc}")
                ok = False
        if ok:
            self.store.save(chat)
            self.console.print(
                f"[green]compacted[/] - {len(chat.messages)} messages remain "
                "[dim](summary + recent history)[/]"
            )
        else:
            self.console.print(
                "[yellow]nothing to compact yet - the chat fits inside the "
                "keep_recent window[/]"
            )

    def _config_command(self, rest: str) -> None:
        tokens = rest.split(maxsplit=1)
        sub = tokens[0].lower() if tokens else "show"
        arg = tokens[1].strip() if len(tokens) > 1 else ""
        if sub in ("", "show"):
            self._config_show()
        elif sub in ("list", "ls"):
            self._config_list()
        elif sub == "get":
            self._config_get(arg)
        elif sub == "set":
            self._config_set(arg)
        elif sub == "mcp":
            self._config_mcp(arg)
        else:
            self.console.print(
                f"[red]unknown /config subcommand {sub!r}[/] - "
                "try /config show | list | get | set | mcp"
            )

    def _config_show(self) -> None:
        cfg = self.cfg
        servers = ", ".join(s.name for s in cfg.mcp_servers) or "none"
        self.console.print(
            Panel.fit(
                f"[dim]file[/]     {cfg.config_path}\n"
                f"[dim]endpoint[/] {cfg.llm.base_url}\n"
                f"[dim]model[/]    [bold]{cfg.llm.model or '(auto)'}[/]\n"
                f"[dim]tools[/]    {self._tools_summary()}\n"
                f"[dim]mcp[/]      {servers}\n"
                "\n"
                "[dim]change settings with[/] [bold]/config set <key> <value>[/]"
                "  [dim](activated + saved to file)[/]\n"
                "[dim]see all keys with[/] /config list   [dim]MCP: /config mcp add[/]",
                border_style="blue",
                title="configuration",
                title_align="left",
            )
        )

    def _config_list(self) -> None:
        table = Table(title=f"settings  [dim]({self.cfg.config_path})[/]", header_style="bold")
        table.add_column("key", style="cyan", no_wrap=True)
        table.add_column("value")
        table.add_column("description", style="dim")
        for spec in SETTINGS:
            try:
                value = get_setting(self.cfg, spec.key)
            except ValueError:
                value = "?"
            table.add_row(spec.key, self._fmt_value(spec, value), spec.help)
        self.console.print(table)
        self.console.print(
            "[dim]env vars and CLI flags still override these at startup. "
            "change one with: /config set <key> <value>[/]"
        )

    @staticmethod
    def _fmt_value(spec, value) -> str:
        if spec.toml_key == "api_key":
            return "(set)" if value else "(not set)"
        if isinstance(value, bool):
            return "true" if value else "false"
        return repr(value)

    def _config_get(self, arg: str) -> None:
        if not arg:
            self.console.print("[red]usage: /config get <key>[/] - see /config list")
            return
        try:
            value = get_setting(self.cfg, arg)
        except ValueError as exc:
            self.console.print(f"[red]{exc}[/]")
            return
        spec = find_setting(arg)
        self.console.print(f"{arg} = {self._fmt_value(spec, value)}")

    def _config_set(self, arg: str) -> None:
        key, _, value = arg.partition(" ")
        key = key.strip().lower()
        value = value.strip()
        if not key or not value:
            self.console.print(
                "[red]usage: /config set <key> <value>[/] - see /config list for keys"
            )
            return
        spec = find_setting(key)
        if spec is None:
            self.console.print(f"[red]unknown setting {key!r}[/] - see /config list")
            return
        try:
            coerced = apply_setting(self.cfg, key, value)
        except ValueError as exc:
            self.console.print(f"[red]{exc}[/]")
            return

        # keep state.toml in sync so the change survives the next session
        note = ""
        if spec.key == "llm.model":
            try:
                sel = resolve_model(self.cfg.catalog, str(coerced))
                save_selected_id(sel.id)
                note = "matches a catalog entry - saved as default"
            except ValueError:
                save_selected_id("")
                note = "saved catalog default cleared so this value wins"
        elif spec.key in ("llm.base_url", "llm.api_key"):
            save_selected_id("")
            note = "saved catalog default cleared so this value wins"

        saved = True
        save_error = ""
        try:
            save_setting(self.cfg.config_path, spec, coerced)
        except Exception as exc:  # keep the session usable even if the file write fails
            saved = False
            save_error = str(exc)

        if spec.key.startswith("llm."):
            self._reload_llm_client()
        if spec.key == "reminders.enabled":
            self._apply_reminders_enabled(bool(coerced))

        msg = f"[green]updated[/] {key} = {self._fmt_value(spec, coerced)}"
        if saved:
            msg += f" [dim](saved to {self.cfg.config_path})[/]"
        else:
            msg += f" [yellow](session only - saving failed: {save_error})[/]"
        if note:
            msg += f" [dim]{note}[/]"
        self.console.print(msg)

    def _reload_llm_client(self) -> None:
        """Recreate the LLM client so endpoint/key/timeout changes take effect."""
        try:
            self.client.close()
        except Exception:
            pass
        try:
            self.client = LLMClient(self.cfg.llm)
        except Exception as exc:
            self.console.print(f"[red]could not recreate the LLM client:[/] {exc}")
            return
        if self.agent is not None:
            self.agent.client = self.client
            # endpoint/key changes invalidate stale per-chat state
            self.agent.reset_chat_state()

    # -- /config mcp ---------------------------------------------------------------

    def _config_mcp(self, arg: str) -> None:
        tokens = arg.split(maxsplit=1)
        sub = tokens[0].lower() if tokens else "list"
        rest = tokens[1].strip() if len(tokens) > 1 else ""
        if sub in ("", "list", "ls"):
            self._config_mcp_list()
        elif sub == "add":
            self._config_mcp_add()
        elif sub in ("remove", "rm", "del"):
            self._config_mcp_remove(rest)
        elif sub in ("on", "enable"):
            self._config_mcp_toggle(rest, True)
        elif sub in ("off", "disable"):
            self._config_mcp_toggle(rest, False)
        else:
            self.console.print(
                f"[red]unknown /config mcp subcommand {sub!r}[/] - "
                "try: list | add | remove <name> | on <name> | off <name>"
            )

    def _config_mcp_list(self) -> None:
        status_map = {}
        if self.mcp:
            for name, status, count in self.mcp.summary():
                status_map[name] = (status, count)
        if not self.cfg.mcp_servers:
            self.console.print("[dim]no MCP servers configured[/]")
        else:
            table = Table(title="mcp servers", header_style="bold")
            table.add_column("name", style="cyan", no_wrap=True)
            table.add_column("type")
            table.add_column("enabled")
            table.add_column("status")
            table.add_column("tools", justify="right")
            for s in self.cfg.mcp_servers:
                kind = "stdio" if s.command else "http"
                if s.enabled:
                    status, count = status_map.get(s.name, ("not connected", 0))
                    status_cell = f"[green]{status}[/]" if status == "connected" \
                        else f"[red]{status}[/]"
                    enabled_cell, tools_cell = "[green]yes[/]", str(count)
                else:
                    status_cell, enabled_cell, tools_cell = "[dim]off[/]", "[dim]no[/]", "-"
                table.add_row(s.name, kind, enabled_cell, status_cell, tools_cell)
            self.console.print(table)
        self.console.print("[dim]add one with /config mcp add[/]")

    def _find_mcp_server(self, name: str):
        name = name.strip()
        if not name:
            self.console.print("[red]usage: /config mcp <sub> <name>[/]")
            return None
        matches = [s for s in self.cfg.mcp_servers if s.name == name]
        if not matches:
            matches = [s for s in self.cfg.mcp_servers if s.name.startswith(name)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(s.name for s in matches)
            self.console.print(f"[red]ambiguous server {name!r}:[/] {names}")
            return None
        self.console.print(f"[red]no MCP server matching {name!r}[/]")
        return None

    def _config_mcp_remove(self, name: str) -> None:
        server = self._find_mcp_server(name)
        if server is None:
            return
        try:
            answer = input(
                f"remove mcp server '{server.name}' from the config and disconnect? [y/N] "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer not in ("y", "yes"):
            self.console.print("[dim]kept[/]")
            return
        self.cfg.mcp_servers = [s for s in self.cfg.mcp_servers if s.name != server.name]
        saved = True
        try:
            remove_mcp_server_from_file(self.cfg.config_path, server.name)
        except Exception as exc:
            saved = False
            self.console.print(
                f"[yellow]removed for this session, but the config file edit failed: {exc}[/]"
            )
        self._restart_mcp()
        self.console.print(
            f"[green]removed[/] mcp server [bold]{server.name}[/]"
            + (" [dim](saved)[/]" if saved else "")
        )

    def _config_mcp_toggle(self, name: str, enable: bool) -> None:
        server = self._find_mcp_server(name)
        if server is None:
            return
        server.enabled = enable
        saved = True
        try:
            set_mcp_server_enabled(self.cfg.config_path, server.name, enable)
        except Exception as exc:
            saved = False
            self.console.print(
                f"[yellow]changed for this session, but the config file edit failed: {exc}[/]"
            )
        self._restart_mcp()
        state = "enabled" if enable else "disabled"
        self.console.print(
            f"[green]{state}[/] mcp server [bold]{server.name}[/]"
            + (" [dim](saved)[/]" if saved else "")
        )

    def _restart_mcp(self) -> None:
        """Rebuild the live MCP connections from the current configuration."""
        if self.mcp:
            try:
                self.mcp.stop()
            except Exception:
                pass
            self.mcp = None
        self._start_mcp()
        # The agent captured the manager when it was built; keep its
        # reference in sync so MCP changes made mid-session reach the model.
        if self.agent is not None:
            self.agent.mcp = self.mcp

    def _start_mcp(self) -> None:
        servers = [s for s in self.cfg.mcp_servers if s.enabled]
        if not servers:
            return
        try:
            mgr = MCPManager(servers)
        except Exception as exc:
            self.console.print(f"[red]MCP setup failed:[/] {exc}")
            return
        with self.console.status("[dim]connecting...[/]"):
            mgr.start(connect_timeout=self.cfg.mcp_connect_timeout)
        for name, status, count in mgr.summary():
            if status == "connected":
                self.console.print(f"  [green]ok[/] {name} [dim]({count} tools)[/]")
            else:
                self.console.print(f"  [red]fail[/] {name} [dim]({status})[/]")
        self.mcp = mgr

    # -- MCP add wizard ---------------------------------------------------------------

    def _ask(self, prompt: str, default: str = "") -> str | None:
        """One interactive question. Returns None when the user cancels."""
        suffix = f" [{default}]" if default else ""
        try:
            answer = input(f"{prompt}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt):
            self.console.print()
            return None
        return answer if answer else default

    def _parse_pairs(self, text: str) -> dict[str, str] | None:
        """Parse ``KEY=VAL, KEY=VAL`` input. None on malformed pairs."""
        out: dict[str, str] = {}
        for part in text.split(","):
            part = part.strip()
            if not part:
                continue
            k, sep, v = part.partition("=")
            if not sep or not k.strip():
                self.console.print(
                    f"[red]expected KEY=VAL pairs[/] like 'X-Api-Key=abc', "
                    f"got {part!r}"
                )
                return None
            out[k.strip()] = v.strip()
        return out

    def _config_mcp_add(self) -> None:
        self.console.print(
            Panel(
                "[bold]MCP servers[/] give me extra tools - web search, "
                "databases, your notes, third-party APIs, ...\n"
                "There are two kinds:\n"
                "  [bold]http[/]  -  a remote server I reach over the network "
                "(paste its URL - most common)\n"
                "  [bold]stdio[/] -  a local program I launch myself "
                "(e.g. [dim]npx -y some-package[/])\n"
                "[dim]press Enter to accept the value in brackets; "
                "Ctrl-C cancels[/]",
                border_style="blue",
                title="add an MCP server",
                title_align="left",
            )
        )
        default_name = f"server{len(self.cfg.mcp_servers) + 1}"
        name = self._ask("nickname for this server", default_name)
        if name is None:
            return
        name = name.strip() or default_name
        if any(s.name == name for s in self.cfg.mcp_servers):
            self.console.print(f"[red]a server named {name!r} already exists[/]")
            return
        kind = self._ask(
            "type: [1] http (remote URL - most common) / [2] stdio (local command)",
            "1",
        )
        if kind is None:
            return
        use_http = not kind.strip().lower().startswith(("2", "s"))
        previous = None
        raw = None
        live = None
        while True:
            if raw is None:
                raw = self._wizard_http(name, previous) if use_http \
                    else self._wizard_stdio(name, previous)
                if raw is None:
                    return
                # ${VAR} references stay untouched in the file, but are
                # expanded for the live connection so the server can actually
                # authenticate.
                live = MCPServerConfig(
                    name=raw.name,
                    command=_expand_env(raw.command),
                    args=[_expand_env(a) for a in raw.args],
                    env={k: _expand_env(v) for k, v in raw.env.items()},
                    url=_expand_env(raw.url),
                    headers={k: _expand_env(v) for k, v in raw.headers.items()},
                    enabled=True,
                )
            ok, detail = self._test_mcp_server(live)
            if ok:
                self.console.print(f"[green]connected[/] - {detail}")
                break
            self.console.print(f"[red]connection failed:[/] {detail}")
            action = self._ask("[r]etry / [e]dit / [q]uit", "r")
            if action is None or action.strip().lower().startswith("q"):
                return
            if action.strip().lower().startswith("e"):
                # re-collect the fields prefilled with these values, then test
                previous = raw
                raw = None

        self.cfg.mcp_servers.append(live)
        saved = True
        try:
            add_mcp_server_to_file(self.cfg.config_path, raw)
        except Exception as exc:
            saved = False
            self.console.print(
                f"[yellow]active for this session, but saving to the config file failed: {exc}[/]"
            )
        self._restart_mcp()
        self.console.print(
            f"[green]added[/] mcp server [bold]{name}[/]"
            + (" [dim](saved to config)[/]" if saved else "")
            + " [dim]- its tools are live now, see /tools[/]"
        )

    def _wizard_stdio(self, name: str, previous):
        self.console.print(
            "[dim]stdio servers are local programs I start myself; they talk "
            "to me through stdin/stdout pipes. Typical setup: a package runner "
            "like [bold]npx[/] or [bold]uvx[/] plus the server package.[/]"
        )
        command = ""
        while True:
            command = self._ask(
                "command to run (e.g. npx)",
                previous.command if previous else "",
            )
            if command is None:
                return None
            if command.strip():
                break
            self.console.print("[red]a stdio server needs a command to run[/]")
        args_raw = self._ask(
            "arguments for it (space-separated, e.g. -y my-server-package)",
            " ".join(previous.args) if previous else "",
        )
        if args_raw is None:
            return None
        self.console.print(
            "[dim]env vars are environment variables for that program - often "
            "an API key it needs, e.g. GITHUB_TOKEN=ghp_xxx[/]"
        )
        while True:
            env_raw = self._ask(
                "env vars (KEY=VAL, comma-separated)",
                ", ".join(f"{k}={v}" for k, v in previous.env.items()) if previous else "",
            )
            if env_raw is None:
                return None
            env = self._parse_pairs(env_raw)
            if env is not None:
                break
        return MCPServerConfig(
            name=name, command=command.strip(), args=args_raw.split(), env=env
        )

    def _wizard_http(self, name: str, previous):
        self.console.print(
            "[dim]http servers run elsewhere - you reach them over the network "
            "by URL. Providers usually hand you a URL and an API key.[/]"
        )
        url = ""
        while True:
            url = self._ask(
                "url (paste the server URL, e.g. https://api.githubcopilot.com/mcp/)",
                previous.url if previous else "",
            )
            if url is None:
                return None
            if url.strip().startswith(("http://", "https://")):
                break
            self.console.print("[red]url must start with http:// or https://[/]")
        # Most remote servers authenticate with nothing but an API key; a bare
        # paste becomes "Authorization: Bearer <key>". Providers that want a
        # custom header name can type it as KEY=VAL instead.
        self.console.print(
            "[dim]the API key is sent as 'Authorization: Bearer <key>'. "
            "Need a different header name? type KEY=VAL, e.g. X-Api-Key=abc123 "
            "(or ${ENV_VAR} to keep the secret out of the config file)[/]"
        )
        if previous is not None and previous.headers:
            prompt = "API key (paste to replace, empty keeps the current one)"
        else:
            prompt = "API key (paste it; empty if this server needs none)"
        while True:
            key_raw = self._ask(prompt, "")
            if key_raw is None:
                return None
            if not key_raw.strip():
                # empty: no key needed (or keep the previous one when editing)
                headers = dict(previous.headers) if previous is not None else {}
                return MCPServerConfig(name=name, url=url.strip(), headers=headers)
            headers = _headers_from_key_input(key_raw)
            if headers is not None:
                return MCPServerConfig(name=name, url=url.strip(), headers=headers)
            self.console.print(
                "[red]expected KEY=VAL pairs[/] like 'X-Api-Key=abc'[/]"
            )

    def _test_mcp_server(self, server) -> tuple[bool, str]:
        """Connect to a single server on a throwaway manager; report the result."""
        try:
            mgr = MCPManager([server])
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        try:
            mgr.start(connect_timeout=min(self.cfg.mcp_connect_timeout, 45.0))
            rows = mgr.summary()
        except Exception as exc:
            return False, str(exc)
        finally:
            try:
                mgr.stop()
            except Exception:
                pass
        if not rows:
            return False, "no status reported"
        _name, status, count = rows[0]
        if status == "connected":
            return True, f"{count} tools"
        return False, status

    def _cleanup(self) -> None:
        self._stop_reminders()
        if self.mcp:
            try:
                self.mcp.stop()
            except Exception:
                pass
        try:
            self.client.close()
        except Exception:
            pass