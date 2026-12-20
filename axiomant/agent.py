"""The agent loop: stream from the LLM, execute tool calls, repeat."""

from __future__ import annotations

import datetime
import json
import os
import platform
import time
from typing import Any, Callable

from rich.panel import Panel
from rich.text import Text

from .config import AppConfig
from .compaction import compact_history, estimate_tokens, is_context_overflow, should_compact
from .llm import LLMClient, LLMError
from . import reminders
from . import shell_tool
from .storage import Chat, messages_for_api

def _default_system_prompt(shell_name: str) -> str:
    """Built-in system prompt, adapted to the platform's shell tool."""
    if shell_name == "powershell":
        shell_hint = (
            "Use the powershell tool for anything involving the local system. "
            "PowerShell commands run non-interactively: never wait for input, "
            "avoid commands that require confirmation, and prefer -Force/-Yes/"
            "-Confirm:$false flags where appropriate."
        )
    else:
        shell_hint = (
            f"Use the {shell_name} tool for anything involving the local system. "
            "Shell commands run non-interactively in a login shell: never wait for "
            "input, avoid commands that require confirmation, and prefer "
            "non-interactive flags (e.g. -y, --force) where appropriate."
        )
    return (
        "You are Axiomant, an AI assistant embedded in the user's terminal on their "
        "machine. You help with coding, system administration and general tasks. "
        "When a tool can answer better than your knowledge (current state of the "
        "machine, running processes, installed software, file contents), use it "
        "instead of guessing. Prefer short, direct answers. " + shell_hint
    )


# Kept for backwards compatibility; new code uses _default_system_prompt().
DEFAULT_SYSTEM_PROMPT = _default_system_prompt("powershell")


def build_system_prompt(cfg: AppConfig) -> str:
    shell_name = shell_tool.tool_name(cfg.shell.shell)
    base = cfg.llm.system_prompt.strip() or _default_system_prompt(shell_name)
    now_dt = datetime.datetime.now().astimezone()
    now = now_dt.strftime("%Y-%m-%d %H:%M")
    tz_name = now_dt.tzname() or "local time"
    env = (
        f"Environment: {platform.system()} {platform.release()} ({platform.machine()}), "
        f"shell: {shell_name}, working directory: {os.getcwd()}, "
        f"current date: {now} ({now_dt.strftime('%A')}, timezone {tz_name}, "
        f"UTC offset {now_dt.strftime('%z')})."
    )
    return f"{base}\n\n{env}"


class Agent:
    """Drives one conversation turn: LLM stream <-> tool execution."""

    def __init__(
        self,
        cfg: AppConfig,
        store,
        client: LLMClient,
        mcp=None,
        confirm_fn: Callable[[str], str] | None = None,
        reminder_store=None,
    ):
        self.cfg = cfg
        self.store = store
        self.client = client
        self.mcp = mcp
        self.confirm_fn = confirm_fn
        self.reminder_store = reminder_store
        self.chat: Chat | None = None
        self._renderer = None
        self._always_approve = False
        self._tools_unavailable = False
        self._last_prompt_tokens: int | None = None
        self._overflow_handled = False

    # ------------------------------------------------------------------ tools

    def tools(self) -> list[dict]:
        out: list[dict] = []
        if self.cfg.shell.enabled:
            out.append(shell_tool.build_tool_schema(self.cfg.shell.shell))
        if self.cfg.reminders.enabled and self.reminder_store is not None:
            out.extend(reminders.build_reminder_tool_schemas())
        if self.mcp is not None:
            out.extend(self.mcp.openai_tools)
        return out

    def reset_chat_state(self) -> None:
        """Forget per-conversation state when the UI switches to another chat.

        ``_last_prompt_tokens`` is the endpoint-reported prompt size of the
        previous conversation; carrying it into a fresh chat would make that
        chat look nearly full and trigger pointless compaction.
        ``_tools_unavailable`` and ``_overflow_handled`` are per-conversation
        fallback flags for the same reason. The UI calls this on ``/new``,
        ``/use`` and model switches.
        """
        self._last_prompt_tokens = None
        self._tools_unavailable = False
        self._overflow_handled = False

    # ------------------------------------------------------------------- run

    def run(self, user_text: str, renderer) -> None:
        if self.chat is None:
            raise RuntimeError("no chat set on agent")
        self._renderer = renderer
        try:
            self._run_turn(user_text)
        finally:
            self._renderer = None

    # ------------------------------------------------------------- internals

    def _run_turn(self, user_text: str) -> None:
        chat = self.chat
        assert chat is not None
        renderer = self._renderer
        assert renderer is not None

        chat.messages.append({"role": "user", "content": user_text})
        if not chat.title or chat.title == "untitled":
            first = user_text.strip().splitlines()[0] if user_text.strip() else "untitled"
            chat.title = first[:48]
        chat.model = self.cfg.llm.model
        self.store.save(chat)

        self._overflow_handled = False
        system_prompt = build_system_prompt(self.cfg)
        self._compact_if_needed(
            chat, renderer, last_prompt_tokens=self._last_prompt_tokens,
            system_prompt=system_prompt,
        )

        api_messages: list[dict] = [{"role": "system", "content": system_prompt}]
        api_messages.extend(messages_for_api(chat.messages))
        tools = self.tools()
        max_rounds = max(1, self.cfg.llm.max_tool_rounds)

        # Live stats rendered in the status strip (and the idle toolbar).
        # tool_s accumulates over the whole turn: time spent waiting for tools
        # to run, kept out of tok/s and shown as its own number.
        stats: dict[str, Any] = {"rounds": max_rounds, "round": 0, "tool_s": 0.0}
        renderer.set_stats(stats)
        cpt = max(0.5, float(self.cfg.compaction.chars_per_token or 4.0))

        for _round in range(max_rounds):
            thinking_parts: list[str] = []
            text_parts: list[str] = []
            tool_calls: list[dict] = []
            think_chars = 0
            stats.update(
                round=_round + 1, ttft=None, prompt_tokens=None,
                completion_tokens=None, tok_s=None, tok_est=False,
                elapsed=None, t0=time.monotonic(),
                timings=None, gen_s=None, think_tok=None,
            )
            renderer.set_stats(stats)
            t_stream = stats["t0"]
            n_chars = 0
            try:
                for kind, payload in self.client.stream_chat(api_messages, tools or None):
                    if kind == "ttft":
                        stats["ttft"] = payload
                        renderer.set_stats(stats)
                    elif kind == "usage":
                        stats["prompt_tokens"] = payload.get("prompt_tokens")
                        stats["completion_tokens"] = payload.get("completion_tokens")
                        self._last_prompt_tokens = stats["prompt_tokens"]
                    elif kind == "thinking":
                        thinking_parts.append(payload)
                        think_chars += len(payload)
                        stats["think_tok"] = max(1, round(think_chars / cpt))
                        renderer.thinking("".join(thinking_parts))
                    elif kind == "content":
                        text_parts.append(payload)
                        n_chars += len(payload)
                        renderer.content(payload)
                        # live token-rate estimate until real usage arrives:
                        # every generated character counts - answer text,
                        # thinking and tool-call arguments included
                        if stats.get("ttft") is not None and not stats.get("completion_tokens"):
                            gen = time.monotonic() - t_stream - stats["ttft"]
                            if gen > 0.2:
                                stats["tok_s"] = (n_chars / cpt) / gen
                                stats["tok_est"] = True
                    elif kind == "tool_delta":
                        n_chars += len(payload)   # counted, not rendered
                    elif kind == "gen_span":
                        stats["gen_s"] = payload
                    elif kind == "timings":
                        stats["timings"] = payload
                    elif kind == "tool_calls":
                        tool_calls = payload
            except KeyboardInterrupt:
                self._save_partial(chat, thinking_parts, text_parts)
                raise
            except LLMError as exc:
                message = str(exc).lower()
                if not self._overflow_handled and is_context_overflow(message):
                    # The endpoint says the prompt no longer fits: compact and retry once.
                    self._overflow_handled = True
                    renderer.notice("[compaction] endpoint reports the context is full - compacting and retrying")
                    if compact_history(self.cfg, chat, self.client):
                        self.store.save(chat)
                        self._last_prompt_tokens = None
                        api_messages = [{"role": "system", "content": system_prompt}]
                        api_messages.extend(messages_for_api(chat.messages))
                        renderer.notice("[compaction] history compacted - retrying")
                        continue
                    renderer.notice("[compaction] compaction could not shrink the history")
                # A context-overflow error (often HTTP 400) is not a tool-call
                # rejection: retrying without tools cannot fix a full context.
                if (
                    tools
                    and not self._tools_unavailable
                    and not is_context_overflow(message)
                    and ("tool" in message or "function" in message or "400" in message)
                ):
                    # The endpoint may not accept tools — retry once without them.
                    self._tools_unavailable = True
                    tools = []
                    renderer.notice("⚠ endpoint rejected tool calling — retrying without tools")
                    continue
                raise

            t_end = time.monotonic()
            stats["elapsed"] = t_end - t_stream
            ct = stats.get("completion_tokens")
            # tok/s, most honest first: the engine's own decode clock
            # (timings.predicted_per_second, which polystrata/llama.cpp send
            # on the final chunk and log themselves), else the client-measured
            # first-to-last token span, else the old rough span.  All three
            # exclude tool execution - that happens after the stream ends and
            # is timed separately as stats["tool_s"].
            tim = stats.get("timings") or {}
            pps = tim.get("predicted_per_second")
            if pps:
                stats["tok_s"] = float(pps)
                stats["tok_est"] = False
            elif ct:
                gen = stats.get("gen_s")
                if not gen or gen <= 0.05:
                    gen = stats["elapsed"] - (stats.get("ttft") or 0.0)
                if gen > 0.05:
                    stats["tok_s"] = ct / gen
                    stats["tok_est"] = False
            renderer.set_stats(stats)

            if not tool_calls:
                message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
                if thinking_parts and self.cfg.store_thinking:
                    message["thinking"] = "".join(thinking_parts)
                chat.messages.append(message)
                return

            # The model wants to call tools: persist its message, then run each call.
            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(text_parts) or None,
                "tool_calls": [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["function"]["name"],
                            "arguments": call["function"]["arguments"],
                        },
                    }
                    for call in tool_calls
                ],
            }
            if thinking_parts and self.cfg.store_thinking:
                assistant_message["thinking"] = "".join(thinking_parts)
            chat.messages.append(assistant_message)
            api_messages.append(assistant_message)
            renderer.commit()
            self.store.save(chat)

            # Everything appended since the request went out: this round's
            # assistant tool-call message plus its tool results.
            since_request: list[dict] = [assistant_message]
            t_tools0 = time.monotonic()
            for call in tool_calls:
                name = call["function"]["name"]
                raw_args = call["function"].get("arguments") or "{}"
                result_text, panel, ok = self._execute_tool(name, raw_args)
                tool_message = {"role": "tool", "tool_call_id": call["id"], "content": result_text}
                chat.messages.append(tool_message)
                api_messages.append(tool_message)
                since_request.append(tool_message)
                renderer.tool_done(panel, ok=ok)
                self.store.save(chat)
                renderer.checkpoint()
                # waiting on tools is not generation: keep it out of tok/s
                # and show it as its own number
                stats["tool_s"] = stats.get("tool_s", 0.0) + (time.monotonic() - t_tools0)
                t_tools0 = time.monotonic()
                renderer.set_stats(stats)

            # Tool output may have filled the context: compact before the next
            # round. The reported prompt tokens predate this round's tool
            # output, so add an estimate of what was appended since the
            # request - otherwise a round of large tool output slips past the
            # threshold and the next request overflows.
            reported = stats.get("prompt_tokens")
            last_prompt = reported
            if reported is not None:
                last_prompt = reported + estimate_tokens(
                    since_request, self.cfg.compaction.chars_per_token
                )
            if self._compact_if_needed(
                chat, renderer, last_prompt_tokens=last_prompt,
                system_prompt=system_prompt,
            ):
                api_messages = [{"role": "system", "content": system_prompt}]
                api_messages.extend(messages_for_api(chat.messages))
        else:
            renderer.notice(f"⚠ stopped after {max_rounds} tool rounds")

        self.store.save(chat)

    def _compact_if_needed(
        self, chat: Chat, renderer, last_prompt_tokens: int | None = None,
        system_prompt: str = "",
    ) -> bool:
        """Compact the chat history when the context is (nearly) full."""
        if not should_compact(
            self.cfg, chat.messages, last_prompt_tokens, extra_text=system_prompt
        ):
            return False
        renderer.notice("[compaction] context nearly full - compacting history...")
        try:
            ok = compact_history(self.cfg, chat, self.client)
        except KeyboardInterrupt:
            renderer.notice("[compaction] compaction interrupted")
            raise
        except Exception as exc:
            renderer.notice(f"[compaction] compaction failed ({type(exc).__name__}) - continuing")
            return False
        if ok:
            self.store.save(chat)
            self._last_prompt_tokens = None  # stale: the history just shrank
            renderer.notice("[compaction] history compacted into a summary")
        else:
            renderer.notice("[compaction] nothing to compact yet")
        return ok

    def _save_partial(self, chat: Chat, thinking_parts: list[str], text_parts: list[str]) -> None:
        text = "".join(text_parts)
        thinking = "".join(thinking_parts)
        if not text.strip() and not thinking:
            return
        message: dict[str, Any] = {"role": "assistant", "content": text or None, "interrupted": True}
        if thinking and self.cfg.store_thinking:
            message["thinking"] = thinking
        chat.messages.append(message)
        self.store.save(chat)

    def _execute_tool(self, name: str, raw_args: str) -> tuple[str, Panel, bool]:
        renderer = self._renderer
        assert renderer is not None

        # -- built-in shell tool ----------------------------------------------
        shell_name = shell_tool.tool_name(self.cfg.shell.shell)
        if name == shell_name:
            if not self.cfg.shell.enabled:
                return (
                    f"ERROR: the {shell_name} tool is disabled in the configuration.",
                    Panel(Text(f"{shell_name} tool disabled", style="red"),
                          title=f"[x] {shell_name}", border_style="red",
                          title_align="left"),
                    False,
                )
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
                if not isinstance(args, dict):
                    raise ValueError("arguments must be a JSON object")
            except (json.JSONDecodeError, ValueError) as exc:
                body = Text.assemble(("invalid arguments:\n", "red"), (raw_args, "dim"))
                return (
                    f"ERROR: invalid arguments: {exc}",
                    Panel(body, title=f"[x] {shell_name}", border_style="red",
                          title_align="left"),
                    False,
                )
            command = str(args.get("command", "")).strip()
            if not command:
                return (
                    "ERROR: no command provided.",
                    Panel(Text("(empty command)", style="red"), title=f"[x] {shell_name}",
                          border_style="red", title_align="left"),
                    False,
                )
            try:
                timeout = float(args.get("timeout") or self.cfg.shell.timeout)
            except (TypeError, ValueError):
                timeout = self.cfg.shell.timeout

            if self.cfg.shell.confirm and not self._always_approve:
                decision = self.confirm_fn(command) if self.confirm_fn else "no"
                if decision == "always":
                    self._always_approve = True
                elif decision != "yes":
                    body = Text.assemble(
                        (f"$ {command}\n\n", "bold yellow"),
                        ("not executed - user declined", "dim"),
                    )
                    return (
                        "User declined to run this command. Ask the user before trying "
                        "again, or suggest an alternative.",
                        Panel(body, title=f"[>] {shell_name} (declined)",
                              border_style="yellow", title_align="left"),
                        False,
                    )

            renderer.tool_start(f"{shell_name}: {command[:70]}")
            result = shell_tool.run_shell(
                command,
                shell=self.cfg.shell.shell,
                timeout=timeout,
                max_output_chars=self.cfg.shell.max_output_chars,
                cwd=self.cfg.shell.working_dir or None,
            )
            ok = bool(result.get("ok"))
            if result.get("error"):
                body = Text(result["error"], style="red")
            else:
                body = Text.assemble(
                    (f"$ {command}\n\n", "bold yellow"),
                    (result.get("stdout") or "", ""),
                    (result.get("stderr") or "", "red"),
                )
            title = f"[ok] {shell_name}" if ok else f"[x] {shell_name}"
            border = "green" if ok else "red"
            return (
                shell_tool.format_for_model(result),
                Panel(body, title=title, border_style=border, title_align="left"),
                ok,
            )

        # -- reminder tools ----------------------------------------------------
        if name in reminders.REMINDER_TOOL_NAMES:
            if self.reminder_store is None or not self.cfg.reminders.enabled:
                return (
                    "ERROR: the reminder tools are disabled in the configuration.",
                    Panel(Text("reminder tools disabled", style="red"),
                          title=f"[x] {name}", border_style="red",
                          title_align="left"),
                    False,
                )
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
                if not isinstance(args, dict):
                    args = {}
            except json.JSONDecodeError:
                args = {}
            renderer.tool_start(f"reminder: {name}")
            text, ok = reminders.execute_reminder_tool(name, args, self.reminder_store)
            title = f"[ok] {name}" if ok else f"[x] {name}"
            border = "green" if ok else "red"
            body = Text.assemble(
                (f"{name} {raw_args}\n\n", "bold cyan"),
                (text, ""),
            )
            return text, Panel(body, title=title, border_style=border,
                               title_align="left"), ok

        # -- MCP tools -----------------------------------------------------------
        if self.mcp is not None and name in self.mcp.tool_map:
            server_name, tool_name = self.mcp.tool_map[name]
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
                if not isinstance(args, dict):
                    args = {}
            except json.JSONDecodeError:
                args = {}
            renderer.tool_start(f"mcp: {server_name}.{tool_name}")
            output = self.mcp.call(name, args)
            ok = not output.startswith("ERROR")
            try:
                pretty_args = json.dumps(args, ensure_ascii=False)
            except Exception:
                pretty_args = raw_args
            body = Text.assemble(
                (f"{server_name}.{tool_name} {pretty_args}\n\n", "bold magenta"),
                (output, ""),
            )
            title = f"🔌 {name}" if ok else f"❌ {name}"
            border = "magenta" if ok else "red"
            return output, Panel(body, title=title, border_style=border, title_align="left"), ok

        # -- unknown ------------------------------------------------------------------
        available = shell_tool.tool_name(self.cfg.shell.shell) if self.cfg.shell.enabled else ""
        if self.mcp:
            available = (available + ", " if available else "") + "mcp tools"
        message = f"ERROR: unknown tool {name!r}. Available: {available or 'none'}."
        panel = Panel(
            Text(f"unknown tool: {name}", style="red"),
            title=f"❌ {name}",
            border_style="red",
            title_align="left",
        )
        return message, panel, False