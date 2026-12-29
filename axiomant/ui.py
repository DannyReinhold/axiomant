"""Rich terminal UI: streaming renderer, interactive chat loop, slash commands."""

from __future__ import annotations

import asyncio
import os
import queue
import subprocess
import sys
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__, media
from .agent import Agent, build_system_prompt
from .config import AppConfig
from .config_ui import ConfigUI
from .config_io import SETTINGS, parse_header_pairs as _headers_from_key_input  # noqa: F401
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
from .database import Topic
from .context_tools import format_memory
from .shell_tool import build_tool_schema, tool_name
from .screenshot_tool import TOOL_SCHEMA as SCREENSHOT_TOOL_SCHEMA, content_to_text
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


# ---------------------------------------------------------------------------
# streaming renderer for one assistant turn
# ---------------------------------------------------------------------------


from .rendering import TurnRenderer, _BottomCrop, _cap, status_line  # noqa: F401,E402


def print_chat_transcript(
    console: Console, chat: Chat, cfg: AppConfig, last: int | None = None, *, full: bool = False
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
                Panel(Text(content_to_text(msg.get("content"))), title="🧑 you",
                      border_style="blue", title_align="left")
            )
        elif role == "assistant":
            thinking = msg.get("thinking")
            if thinking and cfg.ui.show_thinking:
                if not full and hasattr(console, "section"):
                    console.section(f"Thinking: {len(str(thinking)):,} characters",
                                    Panel(Text(str(thinking), style="dim italic")), cfg.ui.fold_thinking)
                elif cfg.ui.fold_thinking and not full:
                    console.print(Text(
                        f"\U0001f9e0 thinking  {len(str(thinking)):,} characters folded  /history full",
                        style="dim",
                    ), no_wrap=True, overflow="ellipsis")
                else:
                    body = str(thinking) if full else _cap(str(thinking))
                    console.print(Panel(
                        Text(body, style="dim italic"), title="\U0001f9e0 thinking",
                        border_style="bright_black", title_align="left",
                    ))
            content = msg.get("content")
            if content:
                content = content_to_text(content)
                title = "🤖 assistant"
                if msg.get("interrupted"):
                    title += " [dim](interrupted)[/]"
                renderable = Markdown(str(content)) if cfg.ui.markdown else Text(str(content))
                console.print(
                    Panel(renderable, title=title, border_style="cyan", title_align="left")
                )
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                if not full and hasattr(console, "section"):
                    console.section(f"Call: {fn.get('name', '?')}",
                                    Panel(Text(str(fn.get('arguments', '')))), cfg.ui.fold_tools)
                    continue
                if cfg.ui.fold_tools and not full:
                    console.print(Text(f"Tool: {fn.get('name', '?')}", style="cyan"), no_wrap=True, overflow="ellipsis")
                    continue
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
                    Panel(Text(content_to_text(msg.get("content"))), title="[compaction] context summary",
                          border_style="bright_black", title_align="left")
                )
        elif role == "tool":
            content = content_to_text(msg.get("content"))
            if not full and hasattr(console, "section"):
                console.section(f"Result: {len(content):,} characters", Panel(Text(content)),
                                cfg.ui.fold_tools and msg.get("tool_ok") is True)
                continue
            if cfg.ui.fold_tools and not full and msg.get("tool_ok") is True:
                console.print(Text(f"OK  {len(content):,} chars folded  /history full", style="dim"))
                continue
            if not full and len(content) > 1200:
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
        "/context", "/topic", "/memory", "/project", "/projects", "/open", "/files",
        "/tickets", "/ticket", "/story", "/apps",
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


class _ReminderWakeup(Exception):
    """Internal control flow: idle prompt must process due reminders."""


class InteractiveApp(ConfigUI):
    def __init__(self, cfg: AppConfig, args: Any = None):
        self.cfg = cfg
        self.args = args if args is not None else type("Args", (), {})()
        self._screen = None
        self.console = Console()
        self.store = ChatStore(cfg.chat_dir)
        self.reminder_store = ReminderStore(cfg.reminders_dir)
        self._reminder_queue: queue.Queue = queue.Queue()
        self._reminder_scheduler: ReminderScheduler | None = None
        self._reminder_wakeup: asyncio.Event | None = None
        self._input_loop: asyncio.AbstractEventLoop | None = None
        self.client = LLMClient(cfg.llm)
        self.mcp: MCPManager | None = None
        self.chat: Chat | None = None
        self.agent: Agent | None = None
        self._renderer: TurnRenderer | None = None
        self._turn_error: Exception | None = None
        self._running_reminder = False
        self._active_reminder_lease = None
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
        topic = f" topic: {self.chat.topic} " if self.chat and self.chat.topic else ""
        if self._project:
            title = f"{self._project} / {title}"
        row = [
            ("", f" {title}{topic} "),
            ("", f"🧭 model: {model} "),
        ]
        if not self._project:
            row.append(("", f"📁 {self.cfg.shell.working_dir or os.getcwd()} "))
        s = self._last_stats
        if s and (
            s.get("tok_s") or s.get("prompt_tokens") is not None
            or s.get("ttft") is not None or s.get("tool_s")
        ):
            row.append(("", status_line(s).plain + " "))
        return row

    # -- run -------------------------------------------------------------------
    def run(self, chat_ref: str | None = None, continue_last: bool = False) -> int:
        try:
            if not ensure_model(self.client, self.cfg, self.console):
                self.console.print("[yellow]no usable model - chat turns will fail until one is set.[/]")
            if (self.cfg.ui.fullscreen and self._use_ptk and self.console.is_terminal
                    and not self.console.is_dumb_terminal):
                from .fullscreen import Screen
                try:
                    screen = Screen(self)
                    screen.start()
                except Exception as exc:
                    self.console.print(Text(f"Fullscreen unavailable; using classic mode: {exc}"))
                else:
                    self._screen = screen
                    self.console = screen.console
            self._print_banner()
            self._connect_mcp()
            self._resolve_chat(chat_ref, continue_last)
            self.agent = Agent(
                self.cfg, self.store, self.client, mcp=self.mcp,
                confirm_fn=self._confirm_command, reminder_store=self.reminder_store,
            )
            self.agent.chat = self.chat
            self.reminder_store.recover_interrupted()
            self._start_reminders()
            self._print_chat_header()

            while True:
                self._drain_reminders()
                try:
                    line = self._read_line()
                except (EOFError, KeyboardInterrupt):
                    self.console.print("\n[dim]goodbye[/]")
                    break
                except _ReminderWakeup:
                    continue
                line = line.strip()
                if not line:
                    continue
                if line.startswith("/"):
                    if self._handle_command(line):
                        break
                    continue
                if self._screen:
                    self.console.print(Panel(Text(line), title="you", border_style="blue"))
                self._run_turn(line)
            return 0
        finally:
            if self._screen:
                self._screen.stop()
                self._screen = None
                self.console = Console()
            self._cleanup()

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
            mgr = MCPManager(servers, call_timeout=self.cfg.mcp_call_timeout)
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
                + (f"[dim]topic[/] {chat.topic} [dim]({chat.topic_source})[/]\n" if chat.topic else "")
                + f"[dim]tools[/]  {self._tools_summary()}\n"
                f"[dim]Enter sends — Alt+Enter or a trailing \\ adds a newline — "
                f"/help for commands[/]",
                border_style="blue",
                title_align="left",
            )
        )

    def _tools_summary(self) -> str:
        if media.generator(self.cfg):
            return "none (media generation)"
        parts = []
        if self.cfg.shell.enabled:
            parts.append(f"[green]{tool_name(self.cfg.shell.shell)}[/]")
        parts.append(f"[green]{SCREENSHOT_TOOL_SCHEMA['function']['name']}[/]")
        parts.append("[green]share_file[/]")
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
        """Read input while allowing due reminders to interrupt an idle prompt."""
        if self._screen:
            line = self._screen.read()
            if line is None:
                raise _ReminderWakeup
            return line
        if self._use_ptk and self.session is not None:
            try:
                return asyncio.run(self._read_line_async())
            except EOFError:
                raise
            except _ReminderWakeup:
                raise
            except Exception as exc:
                self.console.print(f"[dim]rich prompt unavailable ({type(exc).__name__}) - fallback[/]")
                self._use_ptk = False
                self.session = None
        return input("> ")

    async def _read_line_async(self) -> str:
        loop = asyncio.get_running_loop()
        self._input_loop = loop
        self._reminder_wakeup = asyncio.Event()
        prompt_task = asyncio.create_task(self.session.prompt_async("> "))
        wake_task = asyncio.create_task(self._reminder_wakeup.wait())
        try:
            done, _ = await asyncio.wait(
                {prompt_task, wake_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if wake_task in done and not prompt_task.done():
                prompt_task.cancel()
                try:
                    await prompt_task
                except (asyncio.CancelledError, KeyboardInterrupt):
                    pass
                raise _ReminderWakeup
            if prompt_task in done:
                return prompt_task.result()
            raise _ReminderWakeup
        finally:
            for task in (prompt_task, wake_task):
                if not task.done():
                    task.cancel()
            self._input_loop = None
            self._reminder_wakeup = None

    def _run_turn(self, text: str) -> None:
        assert self.agent is not None
        self.agent.chat = self.chat
        self._run_turn_locked(text, self.chat)

    def _run_turn_locked(self, text: str, chat: Chat) -> None:
        self.agent.chat = chat
        if self._screen:
            renderer = self._screen.renderer()
        else:
            renderer = TurnRenderer(self.console, self.cfg)
        self.agent.reminder_lease = self._active_reminder_lease
        self._renderer = renderer
        renderer.start()
        self._turn_error = None
        try:
            self.agent.run(text, renderer)
            renderer.flush()  # normal end of turn: stop live area, commit panels
            if media.generator(self.cfg):
                self.console.print(Text(f"Saved in {self.cfg.files_dir}  /open to view or play  /files to list"))
        except KeyboardInterrupt as exc:
            self._turn_error = exc
            renderer.flush()
            self.console.print("[yellow]interrupted[/]")
            if self._running_reminder:
                raise
        except LLMError as exc:
            self._turn_error = exc
            renderer.flush()
            self.console.print(
                Panel(Text(str(exc), style="red"), title="⚠ LLM error",
                      border_style="red", title_align="left", expand=True)
            )
        except Exception as exc:
            self._turn_error = exc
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
            if getattr(self.args, "verbose", False) or self._running_reminder:
                raise
        finally:
            if self.agent.chat is not None:
                self.chat = self.agent.chat
            self._last_stats = dict(renderer.stats)
            self._renderer = None
            if self._screen:
                self._screen.console.preview = None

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
            answer = self._question("execute? [y]es / [n]o / [a]lways / [q]uit (default n) › ").strip().lower()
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
        if enabled:
            self._start_reminders()
        else:
            self._stop_reminders()

    def _apply_reminder_settings(self) -> None:
        """Live-apply interval/bell changes without losing pending claims."""
        was_running = self._reminder_scheduler is not None
        self._stop_reminders()
        if was_running and self.cfg.reminders.enabled:
            self._start_reminders()

    def _on_reminder_fire(self, r) -> None:
        """Scheduler-thread callback: enqueue only - the main loop runs the turn."""
        self._reminder_queue.put(r)
        loop, event = self._input_loop, self._reminder_wakeup
        if loop is not None and event is not None:
            loop.call_soon_threadsafe(event.set)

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
        running = self.reminder_store.mark_running(r)
        if running is None:
            return  # cancelled, completed, or claimed by another process
        r = running
        self._active_reminder_lease = (r, self.reminder_store)
        msg = reminder_trigger_message(r)
        self.console.print(Panel(Text(msg), title=f"reminder {r.id} fired", border_style="cyan"))
        previous_chat = self.chat
        previous_source = getattr(self.agent, "reminder_source_session_id", "")
        target: Chat | None = None
        if r.target_session_id:
            try:
                target = self.store.get(r.target_session_id)
            except ValueError:
                target = None
        if target is None:
            target = self.store.draft(self.cfg.llm.model)
            target.title = f"reminder: {' '.join(r.prompt.split())[:56]}"
        error = ""
        self._running_reminder = True
        try:
            self.chat = target
            self.agent.chat = target
            self.agent.reminder_source_session_id = (
                r.source_session_id or (previous_chat.id if previous_chat else ""))
            self.agent.reset_chat_state()
            self._run_turn(msg)
            if self._turn_error is not None:
                raise self._turn_error
        except (KeyboardInterrupt, Exception) as exc:
            error = f"{type(exc).__name__}: {exc}"
            self.console.print(f"[red]reminder {r.id} failed: {error}[/]")
        finally:
            self._running_reminder = False
            self._active_reminder_lease = None
            self.reminder_store.complete(r, error=error)
            self.chat = previous_chat
            self.agent.chat = previous_chat
            self.agent.reminder_source_session_id = previous_source
            self.agent.reminder_lease = None
            self.agent.reset_chat_state()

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

    def _context_command(self, rest: str) -> None:
        """Show or replace the short global context included in every chat."""
        if rest:
            self.store.db.set_global_context(rest)
            self.console.print("[dim]global context saved[/]")
        else:
            self.console.print(Panel(Text(self.store.db.get_global_context() or "(empty)"),
                                     title="global context"))

    def _topic_command(self, rest: str) -> None:
        """Inspect topics and override the current chat's automatic assignment."""
        parts = rest.split(maxsplit=1)
        action = parts[0].lower() if parts else ""
        value = parts[1].strip() if len(parts) > 1 else ""
        if action in ("add", "set", "instructions") and not value:
            self.console.print("[red]usage: /topic add|set|instructions <name> [text][/]")
            return
        if action in ("add", "set", "instructions"):
            name, _, description = value.partition(" ")
            if action == "add":
                topic = self.store.db.get_topic(name) or Topic(name=name)
                if description.strip():
                    topic.description = description.strip()
                self.store.db.save_topic(topic)
                self.console.print(f"[dim]topic saved:[/] [bold]{topic.name}[/]")
                return
            if action == "instructions":
                topic = self.store.db.get_topic(name)
                if topic is None:
                    self.console.print(f"[red]unknown topic {name!r}[/]")
                    return
                topic.instructions = description.strip()
                self.store.db.save_topic(topic)
                self.console.print(f"[dim]topic instructions saved:[/] [bold]{topic.name}[/]")
                return
            if not self.store.db.get_topic(name):
                self.console.print(f"[red]unknown topic: {name!r}[/]")
                return
            if self.chat is None:
                self.chat = self.store.draft(self.cfg.llm.model)
            if self.store.get(self.chat.id) is None:
                self.store.save(self.chat)
            updated = self.store.db.set_chat_topic(self.chat.id, name, source="user")
            if updated:
                self.chat = updated
                if self.agent is not None:
                    self.agent.chat = updated
                self.console.print(f"[dim]topic changed to[/] [bold]{name}[/]")
            return
        if action in ("remove", "delete"):
            if self.store.db.delete_topic(value):
                if self.chat and self.chat.topic.lower() == value.lower():
                    self.chat.topic = ""
                self.console.print(f"[dim]topic removed:[/] {value}")
            else:
                self.console.print(f"[red]no topic matching {value!r}[/]")
            return
        if action == "clear" and self.chat:
            self.store.db.set_chat_topic(self.chat.id, "", source="user")
            self.chat.topic = ""
            self.console.print("[dim]topic cleared[/]")
            return
        if action == "info":
            topic = self.store.db.get_topic(value)
            self.console.print(Panel(Text(topic.prompt() if topic else "not found"), title="topic"))
            return
        if rest and action not in ("list", "add", "set", "instructions", "remove", "delete", "info", "clear"):
            topic = self.store.db.get_topic(rest)
            if topic is None:
                self.console.print(f"[red]unknown topic {rest!r}[/]")
                return
            if self.chat is None:
                self.chat = self.store.draft(self.cfg.llm.model)
            if self.store.get(self.chat.id) is None:
                self.store.save(self.chat)
            updated = self.store.db.set_chat_topic(self.chat.id, topic.name, source="user")
            if updated:
                self.chat = updated
                if self.agent is not None:
                    self.agent.chat = updated
                self.console.print(f"[dim]topic changed to[/] [bold]{topic.name}[/]")
            return
        topics = self.store.db.list_topics()
        if topics:
            table = Table(title="topics", header_style="bold")
            table.add_column("name", style="cyan")
            table.add_column("description", overflow="fold")
            for topic in topics:
                table.add_row(topic.name, topic.description)
            self.console.print(table)
        else:
            self.console.print("[dim]no topics yet; the model will propose one when needed[/]")
        if self.chat:
            self.console.print(f"[dim]current chat topic:[/] {self.chat.topic or '(none)'} "
                               f"[dim]({self.chat.topic_source or 'automatic'})[/]")

    @property
    def _project(self) -> str:
        return self.chat.project if self.chat else ""

    def _project_command(self, rest: str) -> None:
        db = self.store.db
        parts = rest.split(maxsplit=1)
        action = parts[0].lower() if parts else ""
        value = parts[1] if len(parts) > 1 else ""
        try:
            if action == "list":
                table = Table(title="projects")
                table.add_column("name")
                table.add_column("working directory")
                for name, path in db.projects().items():
                    table.add_row(name + (" *" if name == self._project else ""), Text(path))
                self.console.print(table)
                self.console.print("[dim]/project add <name> [directory] or /project <name>[/]")
                return
            if not action:
                name = self._project
            elif action == "add":
                args = value.split(maxsplit=1)
                if not args:
                    raise ValueError("usage: /project add <name> [existing directory]")
                if len(args) == 1:
                    name = db.add_project(args[0], create_under=self.cfg.projects_dir)
                else:
                    path = args[1]
                    if len(path) >= 2 and path[0] == path[-1] and path[0] in ('"', "'"):
                        path = path[1:-1]
                    name = db.add_project(args[0], path)
            elif action == "use" and value:
                name = value.lower()
            elif value or action == "use":
                raise ValueError("usage: /project <name> or /project off")
            else:
                name = "" if action == "off" else action
            directory = db.project_directory(name) if name else self.cfg.shell.working_dir or os.getcwd()
            if name != self._project:
                chat = db.latest_in_project(name) or self.store.draft(self.cfg.llm.model)
                chat.project = name
                self.chat = chat
                if self.agent is not None:
                    self.agent.chat = chat
                    self.agent.reset_chat_state()
                self._last_stats = {}
            title = self.chat.title if self.chat else "untitled"
            self.console.print(Text(f"Project: {name or '(none)'} | {directory} | chat: {title}"))
        except (OSError, ValueError, RuntimeError) as exc:
            self.console.print(Text(str(exc), style="red"))

    def _memory_command(self, rest: str) -> None:
        """Manage durable facts; every entry retains source and timestamps."""
        parts = rest.split(maxsplit=1)
        action = parts[0].lower() if parts else "list"
        value = parts[1].strip() if len(parts) > 1 else ""
        try:
            if action == "add":
                key, _, content = value.partition(" ")
                if not key or not content.strip():
                    self.console.print("[red]usage: /memory add <key> <content>[/]")
                    return
                entry = self.store.db.add_memory(key, content, "user",
                                                  source_chat_id=self.chat.id if self.chat else "", project=self._project)
                self.console.print(Panel(Text(format_memory(entry)), title="memory saved"))
            elif action in ("remove", "delete", "deactivate"):
                entry = self.store.db.set_memory_active(value, False, project=self._project)
                self.console.print("[dim]memory deactivated[/]" if entry else "[red]memory id not found[/]")
            elif action in ("restore", "activate"):
                entry = self.store.db.set_memory_active(value, True, project=self._project)
                self.console.print("[dim]memory activated[/]" if entry else "[red]memory id not found[/]")
            elif action in ("show", "get"):
                entry = self.store.db.get_memory(value, project=self._project)
                self.console.print(Panel(Text(format_memory(entry) if entry else "not found"), title="memory"))
            elif action == "list":
                entries = self.store.db.list_memory(value, include_inactive=True, project=self._project)
                if not entries:
                    self.console.print("[dim]no memories[/]")
                else:
                    table = Table(title=f"durable memory: {self._project or 'global'}", header_style="bold")
                    for column in ("id", "key", "source", "created", "updated", "active", "content"):
                        table.add_column(column, overflow="fold")
                    for entry in entries:
                        table.add_row(entry.id, entry.key, entry.source, entry.created_at,
                                      entry.updated_at, str(entry.active), entry.content)
                    self.console.print(table)
            else:
                self.console.print("[red]usage: /memory [list|add|show|remove|restore][/]")
        except ValueError as exc:
            self.console.print(f"[red]{exc}[/]")

    # -- slash commands -----------------------------------------------------------
    def _handle_ticket_detail(self, args):
        parts=args.split()
        if not parts:
            self.console.print('Usage: /ticket <id> [ready|done]')
            return
        tid=parts[0]
        project=self.chat.project or ''
        if not project:
            self.console.print('[red]No project selected[/red]')
            return
        t=self.store.db.get_ticket(tid, project)
        if not t:
            self.console.print('Ticket not found')
            return
        if len(parts)>1:
            new_status=parts[1].lower()
            try:
                if t.status == 'running' and new_status != 'running' and \
                        self.agent is not None and self.agent.ticket_queue is not None and \
                        t.id in self.agent.ticket_queue.claims:
                    raise ValueError('Stop the running ticket turn before changing its status')
                self.store.db.update_ticket_status(t.id, project, new_status)
                self.console.print(f'Ticket {t.id[:8]} -> {new_status}')
            except Exception as e:
                self.console.print(f'[red]{e}[/red]')
            return
        self.console.print(f"{t.id} [{t.status}] p{t.priority}")
        self.console.print(f"Title: {t.title}")
        self.console.print(f"Description: {t.description}")

    def _handle_tickets(self, args):
        project = self.chat.project or ''
        if not project:
            self.console.print('[red]No project selected[/red]')
            return
        tickets = self.store.db.list_tickets(project)
        if not tickets:
            self.console.print('No tickets')
            return
        for t in tickets:
            self.console.print(f"{t.id[:8]} [{t.status}] p{t.priority} {t.title}")

    def _handle_story(self) -> None:
        """Read-only terminal view; editing stays available through chat tools."""
        project = self.chat.project if self.chat else ''
        if not project:
            self.console.print('[red]No project selected[/red]')
            return
        from .apps import AppService
        entities = AppService(self.store.db).list_entities(project)
        if not entities:
            self.console.print('No story entries yet. Ask Axiomant to create a world, character, location or scene.')
            return
        for entity in entities:
            self.console.print(f"{entity['id']} [{entity['entity_type']}] {entity['data'].get('name', '')}")

    def _handle_command(self, line: str) -> bool:
        """Dispatch through a registry; handlers return True only to quit."""
        parts = line.split(maxsplit=1)
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("/quit", "/exit", "/q"):
            return True
        handlers = {
            "/help": lambda: self._print_help(),
            "/new": lambda: self._new_chat(rest),
            "/chats": self._print_chats,
            "/use": lambda: self._use_chat(rest),
            "/rename": lambda: self._rename_chat(rest),
            "/delete": lambda: self._delete_chat(rest),
            "/history": lambda: self._show_history(rest),
            "/export": lambda: self._export(rest),
            "/system": lambda: self._system_command(rest),
            "/model": lambda: self._model_command(rest),
            "/models": self._print_models,
            "/files": lambda: self._media_command(rest, False),
            "/open": lambda: self._media_command(rest, True),
            "/thinking": lambda: self._thinking_command(rest),
            "/tools": self._print_tools,
            "/reminders": lambda: self._reminders_command(rest),
            "/context": lambda: self._context_command(rest),
            "/topic": lambda: self._topic_command(rest),
            "/projects": lambda: self._project_command("list"),
            "/project": lambda: self._project_command(rest),
            "/memory": lambda: self._memory_command(rest),
            "/tickets": lambda: self._handle_tickets(rest),
            "/ticket": lambda: self._handle_ticket_detail(rest),
            "/story": self._handle_story,
            "/apps": self._handle_story,
            "/compact": self._compact_now,
            "/config": lambda: self._config_command(rest),
            "/clear": self.console.clear,
        }
        handler = handlers.get(cmd)
        if handler is None:
            self.console.print(f"[red]unknown command {cmd}[/] - try /help")
            return False
        handler()
        return False

    def _media_command(self, rest: str, launch: bool) -> None:
        names = [m["media"] for m in (self.chat.messages if self.chat else [])
                 if m.get("role") == "assistant" and media.valid_name(m.get("media"))]
        if not names:
            self.console.print("No generated files in this chat.")
            return
        if not launch:
            for i, name in enumerate(names, 1):
                self.console.print(Text(f"/open {i}  {self.cfg.files_dir / name}"))
            return
        try:
            index = int(rest) if rest else len(names)
            if not 1 <= index <= len(names):
                raise ValueError("Choose a number from /files")
            path = str(media.file_path(self.cfg.files_dir, names[index - 1]))
            if sys.platform == "win32":
                os.startfile(path)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        except (ValueError, OSError) as exc:
            self.console.print(Text(f"Cannot open media: {exc}", style="red"))

    def _new_chat(self, rest: str) -> None:
        project = self._project
        self.chat = self.store.draft(self.cfg.llm.model)
        self.chat.project = project
        if rest:
            self.chat.title = rest[:60]
        if self.agent is not None:
            self.agent.reset_chat_state()
        self.console.print(f"[dim]new chat started:[/] [bold]{self.chat.title}[/]")
        self._print_chat_header()

    def _use_chat(self, rest: str) -> None:
        if not rest:
            self.console.print("[red]usage: /use <id|title>[/]")
            return
        try:
            chat = self.store.get(rest)
        except ValueError as exc:
            self.console.print(f"[red]{exc}[/]")
            return
        if chat is None:
            self.console.print(f"[red]no chat matching {rest!r}[/]")
            return
        self.chat = chat
        if self.agent is not None:
            self.agent.reset_chat_state()
        self.console.print(f"[dim]switched to[/] [bold]{chat.title}[/] [dim]({len(chat.messages)} messages)[/]")
        if chat.messages:
            print_chat_transcript(self.console, chat, self.cfg)

    def _rename_chat(self, rest: str) -> None:
        if not rest or self.chat is None:
            self.console.print("[red]usage: /rename <new title>[/]")
            return
        self.chat.title = rest[:80]
        self.store.save(self.chat)
        self.console.print(f"[dim]chat renamed to[/] [bold]{self.chat.title}[/]")

    def _show_history(self, rest: str) -> None:
        if not self.chat:
            return
        args = rest.lower().split()
        full = args[:1] == ["full"]
        if full:
            args.pop(0)
        if args and (len(args) != 1 or not args[0].isdecimal() or len(args[0]) > 9):
            self.console.print("[red]usage: /history [full] [n][/]")
            return
        if args:
            n = max(1, int(args[0]))
        elif full:
            # Include every tool round since the last prompt, even for long turns.
            messages = self.chat.messages
            n = next((i for i, msg in enumerate(reversed(messages), 1)
                      if msg.get("role") == "user" and not msg.get("image_path")), len(messages))
        else:
            n = 10
        print_chat_transcript(self.console, self.chat, self.cfg, last=n, full=full)

    def _system_command(self, rest: str) -> None:
        if rest:
            self.cfg.llm.system_prompt = rest
            self.console.print("[dim]system prompt updated for this session[/]")
        else:
            try:
                prompt = build_system_prompt(self.cfg, self.chat, self.store)
            except ValueError as exc:
                self.console.print(Text(str(exc), style="red"))
                return
            self.console.print(Panel(Text(prompt), title="system prompt"))

    def _thinking_command(self, rest: str) -> None:
        mode = rest.strip().lower()
        if mode == "fold":
            self.cfg.ui.show_thinking = True
            self.cfg.ui.fold_thinking = True
        elif mode in ("on", "off", ""):
            if mode:
                self.cfg.ui.show_thinking = mode == "on"
            else:
                self.cfg.ui.show_thinking = not self.cfg.ui.show_thinking
            self.cfg.ui.fold_thinking = False
        else:
            self.console.print("[red]usage: /thinking [on|off|fold][/]")
            return
        if not self.cfg.ui.show_thinking:
            state = "off"
        else:
            state = "folded" if self.cfg.ui.fold_thinking else "full"
        self.console.print(f"[dim]thinking display {state}[/]")

    def _print_help(self) -> None:
        rows = [
            ("/help", "show this help"),
            ("/new [title]", "start a new chat"),
            ("/chats", "list all chats"),
            ("/use <id|title>", "switch to a chat"),
            ("/rename <title>", "rename the current chat"),
            ("/delete [id]", "delete a chat (default: current)"),
            ("/history [n]", "print the last n messages (default 10)"),
            ("/history full [n]", "expand saved output for the last turn or n messages"),
            ("/export [file]", "export the current chat (json, or .md)"),
            ("/system [text]", "show or replace the system prompt (session)"),
            ("/model <id|name|#>", "switch model (becomes the default)"),
            ("/models", "show the model catalog"),
            ("/files", "list generated files in this chat"),
            ("/open [number]", "open a generated file (default: latest)"),
            ("/thinking [on|off|fold]", "full, hidden, or folded thinking display"),
            ("/tools", "list tools the model can call"),
            ("/reminders [cancel <id>]", "list scheduled reminders or cancel one"),
            ("/context [text]", "show or set global context included in every chat"),
            ("/topic [name|list|add|remove]", "show, change or manage chat topics"),
            ("/projects", "list projects (* active)"),
            ("/project [name|off]", "show or switch project and resume its latest chat"),
            ("/project add <name> [directory]", "create a project or link an existing directory"),
            ("/memory [list|add|remove|show]", "manage durable memories"),
            ("/tickets", "list tickets of the active project"),
            ("/story", "list Story Engineering entries of the active project"),
            ("/ticket <id> [status]", "show a ticket or change its status"),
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
        table.add_column("project")
        table.add_column("title")
        table.add_column("msgs", justify="right")
        table.add_column("updated")
        for chat in chats:
            updated = _dt.datetime.fromtimestamp(chat.updated_at).strftime("%Y-%m-%d %H:%M")
            marker = " →" if self.chat and chat.id == self.chat.id else ""
            table.add_row(chat.id, chat.project or "-", chat.title + marker, str(len(chat.messages)), updated)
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
            answer = self._question(f"delete chat '{chat.title}' ({chat.id})? [y/N] › ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer in ("y", "yes"):
            self.store.delete(chat.id)
            self.console.print("[dim]deleted[/]")
            if self.chat and self.chat.id == chat.id:
                self._new_chat("")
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
        if media.generator(self.cfg):
            self.console.print("Media models use the current prompt only, without tools.")
            return
        table = Table(title="tools available to the model", header_style="bold")
        table.add_column("name", style="cyan", no_wrap=True)
        table.add_column("source")
        table.add_column("description", overflow="fold")
        if self.cfg.shell.enabled:
            fn = build_tool_schema(self.cfg.shell.shell)["function"]
            table.add_row(fn["name"], "builtin", fn["description"])
        fn = SCREENSHOT_TOOL_SCHEMA["function"]
        table.add_row(fn["name"], "builtin", fn["description"])
        from .sharing import TOOL_SCHEMA as SHARE_TOOL_SCHEMA
        fn = SHARE_TOOL_SCHEMA["function"]
        table.add_row(fn["name"], "builtin", (fn.get("description") or "")[:120])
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
        try:
            return resolve_model(self.cfg.catalog, cur)
        except ValueError:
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
            self.console.print(Text(spec.capabilities))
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
        table = Table(header_style="bold", title="model catalog")
        table.add_column("#", justify="right", style="dim", no_wrap=True)
        table.add_column("model / provider", style="cyan", overflow="fold", ratio=3)
        table.add_column("capabilities", ratio=2, overflow="fold")
        table.add_column("ctx", justify="right")
        cur = (self.cfg.llm.model or "").lower()
        for i, m in enumerate(catalog, 1):
            is_cur = m.id.lower() == cur
            label = f"{m.id}\n{m.provider} / {m.label}"
            table.add_row(f"{i}{' *' if is_cur else ''}", label, m.capabilities,
                          format_context(m.context) if m.context else "-")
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
        self.cfg.selected = spec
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
            reachable = spec.output != "text" or probe_endpoint(self.cfg.llm.base_url, self.cfg.llm.api_key)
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
        if media.generator(self.cfg):
            self.console.print("Select a text model before compacting.")
            return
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