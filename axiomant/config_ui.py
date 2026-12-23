"""Interactive /config and MCP wizard mixin for :mod:`axiomant.ui`."""

from __future__ import annotations

from rich.panel import Panel
from rich.table import Table

from .catalog import resolve_model, save_selected_id
from .config import MCPServerConfig, _expand_env
from .config_io import (
    SETTINGS, add_mcp_server_to_file, apply_setting, find_setting, get_setting,
    remove_mcp_server_from_file, save_setting, set_mcp_server_enabled,
    parse_header_pairs,
)
from .llm import LLMClient
from .mcp_manager import MCPManager


class ConfigUI:
    """Methods are mixed into InteractiveApp; no second app state is created."""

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
        if spec.key == "ui.fullscreen":
            note = "restart to switch interface"
        elif spec.key == "llm.model":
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
        elif spec.key in ("reminders.poll_interval", "reminders.bell"):
            self._apply_reminder_settings()

        msg = f"[green]updated[/] {key} = {self._fmt_value(spec, coerced)}"
        if saved:
            msg += f" [dim](saved to {self.cfg.config_path})[/]"
        else:
            msg += f" [yellow](session only - saving failed: {save_error})[/]"
        if note:
            msg += f" [dim]{note}[/]"
        self.console.print(msg)

    def _reload_llm_client(self) -> None:
        """Recreate the LLM client without losing a working client on failure."""
        try:
            new_client = LLMClient(self.cfg.llm)
        except Exception as exc:
            self.console.print(f"[red]could not recreate the LLM client:[/] {exc}")
            return
        old_client = self.client
        self.client = new_client
        if self.agent is not None:
            self.agent.client = new_client
            self.agent.reset_chat_state()
        try:
            old_client.close()
        except Exception:
            pass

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
                    status_cell = (f"[green]{status}[/]" if status == "connected"
                                   else f"[yellow]{status}[/]" if status.startswith("reconnecting")
                                   else f"[red]{status}[/]")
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
            answer = self._question(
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
            mgr = MCPManager(servers, call_timeout=self.cfg.mcp_call_timeout)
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

    def _question(self, prompt: str) -> str:
        screen = getattr(self, "_screen", None)
        return screen.ask(prompt) if screen else input(prompt)

    def _ask(self, prompt: str, default: str = "") -> str | None:
        """One interactive question. Returns None when the user cancels."""
        suffix = f" [{default}]" if default else ""
        try:
            answer = self._question(f"{prompt}{suffix}: ").strip()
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
            headers = parse_header_pairs(key_raw)
            if headers is not None:
                return MCPServerConfig(name=name, url=url.strip(), headers=headers)
            self.console.print(
                "[red]expected KEY=VAL pairs[/] like 'X-Api-Key=abc'[/]"
            )

    def _test_mcp_server(self, server) -> tuple[bool, str]:
        """Connect to a single server on a throwaway manager; report the result."""
        try:
            mgr = MCPManager([server], call_timeout=self.cfg.mcp_call_timeout)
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
