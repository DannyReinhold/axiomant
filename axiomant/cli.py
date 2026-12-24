"""Command-line interface for axiomant."""

from __future__ import annotations

import argparse
import sys

from . import __version__, media
from .config import SAMPLE_CONFIG, AppConfig, load_config
from .shell_tool import build_tool_schema
from .screenshot_tool import TOOL_SCHEMA as SCREENSHOT_TOOL_SCHEMA


def _common_flags(parser: argparse.ArgumentParser) -> None:
    S = argparse.SUPPRESS
    parser.add_argument("--config", default=S, help="path to a TOML config file (default ~/.axiomant/config.toml)")
    parser.add_argument("--base-url", default=S, help="OpenAI-compatible endpoint, e.g. http://localhost:12345/v1")
    parser.add_argument("--api-key", default=S, help="API key (env: AXIOMANT_API_KEY / OPENAI_API_KEY)")
    parser.add_argument("--model", default=S, help="model name (env: AXIOMANT_MODEL)")
    parser.add_argument("--system", default=S, help="system prompt override")
    parser.add_argument("--chat", default=S, help="resume a chat by id or title")
    parser.add_argument(
        "-c", "--continue", dest="continue_last", action="store_true", default=S,
        help="resume the most recent chat",
    )
    parser.add_argument(
        "--yes", "-y", action="store_true", default=S,
        help="auto-approve shell commands (no confirmation)",
    )
    parser.add_argument(
        "--confirm", action="store_true", default=S,
        help="require approval before shell commands and MCP tool calls",
    )
    parser.add_argument(
        "--no-shell", "--no-powershell", dest="no_shell", action="store_true", default=S,
        help="disable the built-in shell tool",
    )
    parser.add_argument("--no-mcp", action="store_true", default=S, help="disable all MCP servers")
    parser.add_argument(
        "--no-reminders", dest="no_reminders", action="store_true", default=S,
        help="disable self-scheduled reminders",
    )
    parser.add_argument(
        "--shell-timeout", "--ps-timeout", dest="shell_timeout", type=float, default=S,
        help="shell command timeout in seconds",
    )
    parser.add_argument("-v", "--verbose", action="store_true", default=S, help="show full tracebacks on errors")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _common_flags(common)

    parser = argparse.ArgumentParser(
        prog="axiomant",
        description=(
            "Axiomant — rich terminal AI assistant: chat management, visible thinking, "
            "shell tool calling and MCP server support."
        ),
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"axiomant {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name: str, aliases=None, **kw):
        return sub.add_parser(name, aliases=aliases or (), parents=[common], **kw)

    from .maintenance import parsers
    parsers(add)
    chat = add("chat", help="interactive chat (default)")
    for target in (parser, chat):
        target.add_argument("--classic", action="store_true", default=argparse.SUPPRESS,
                            help="use the scrollback interface for this session")

    web = add("web", help="serve the private browser UI on loopback")
    web.add_argument("--allow-stdio-mcp", action="store_true",
                     help="allow the browser to register and start local MCP programs")
    web.add_argument("--port", type=int, default=8765, help="local HTTP port (default 8765)")

    ask = add("ask", help="one-shot: ask a question, print the answer, exit")
    ask.add_argument("prompt", nargs="+", help="question text")

    add("list", aliases=["ls"], help="list saved chats")

    new = add("new", help="create a new chat and print its id")
    new.add_argument("--title", default="untitled", help="chat title")

    show = add("show", help="print a chat transcript")
    show.add_argument("chat_ref", metavar="CHAT", help="chat id or title")

    rename = add("rename", help="rename a chat")
    rename.add_argument("chat_ref", metavar="CHAT", help="chat id or title")
    rename.add_argument("title", nargs="+", help="new title")

    delete = add("delete", aliases=["rm"], help="delete a chat")
    delete.add_argument("chat_ref", metavar="CHAT", help="chat id or title")

    export = add("export", help="export a chat to a file")
    export.add_argument("chat_ref", metavar="CHAT", help="chat id or title")
    export.add_argument("--out", "-o", default=None, help="output file (default: axiomant-<title>.json)")
    export.add_argument("--md", action="store_true", help="export as Markdown instead of JSON")

    models = add("models", help="list the model catalog")
    models.add_argument(
        "--endpoint", action="store_true",
        help="list models reported by the endpoint instead of the catalog",
    )

    model = add("model", help="show or set the default model (from the catalog)")
    model.add_argument(
        "selector", nargs="?", default=None,
        help="catalog id, name, tag or #index (see `axiomant models`)",
    )
    add("tools", help="list the tools the model can call (shell + MCP)")

    context = add("context", help="show or set global context included in every chat")
    context.add_argument("text", nargs="*", help="new global context; omit to show current")
    topic = add("topic", help="manage topics and chat topic assignment")
    topic.add_argument("action", nargs="?", default="list", help="list, add, set, remove, info or clear")
    topic.add_argument("values", nargs="*", help="topic name and optional description")
    topic.add_argument("--chat-ref", dest="topic_chat", help="chat to assign (default: latest)")
    memory = add("memory", help="manage durable memories")
    memory.add_argument("action", nargs="?", default="list", help="list, add, show, remove or restore")
    memory.add_argument("values", nargs="*", help="key/content or memory id")

    init = add("init", help="write a sample config file")
    init.add_argument("--force", action="store_true", help="overwrite an existing config")
    return parser


# ---------------------------------------------------------------------------
# command handlers
# ---------------------------------------------------------------------------


def _cmd_web(cfg: AppConfig, args) -> int:
    try:
        from .web import serve
    except ImportError as exc:
        raise RuntimeError("install the web extra: pip install 'axiomant[web]'") from exc
    return serve(cfg, args.port, allow_stdio=args.allow_stdio_mcp, force_confirm=getattr(args, "confirm", False))


def _cmd_interactive(cfg: AppConfig, args) -> int:
    from .ui import InteractiveApp

    if getattr(args, "classic", False):
        cfg.ui.fullscreen = False
    app = InteractiveApp(cfg, args)
    return app.run(
        chat_ref=getattr(args, "chat", None),
        continue_last=getattr(args, "continue_last", False),
    )


def _cmd_ask(cfg: AppConfig, args) -> int:
    from rich.console import Console
    from rich.panel import Panel
    from rich.text import Text

    from .agent import Agent
    from .llm import LLMClient, LLMError
    from .mcp_manager import MCPManager
    from .reminders import ReminderStore
    from .storage import ChatStore
    from .ui import TurnRenderer, ensure_model

    console = Console()
    store = ChatStore(cfg.chat_dir)
    client = LLMClient(cfg.llm)
    if not ensure_model(client, cfg, console):
        client.close()
        return 1

    chat = None
    ref = getattr(args, "chat", None)
    if ref:
        try:
            chat = store.get(ref)
        except ValueError as exc:
            Console(stderr=True).print(f"[red]{exc}[/]")
            client.close()
            return 1
    if chat is None:
        chat = store.draft(cfg.llm.model)
        chat.title = " ".join(args.prompt)[:60]

    mcp = None
    servers = [s for s in cfg.mcp_servers if s.enabled]
    if servers and not media.generator(cfg):
        mcp = MCPManager(servers, call_timeout=cfg.mcp_call_timeout)
        mcp.start(connect_timeout=cfg.mcp_connect_timeout)
        for name, status, count in mcp.summary():
            if status != "connected":
                console.print(f"[yellow]mcp {name}: {status}[/]")

    if getattr(args, "yes", False):
        cfg.shell.confirm = False
    elif not sys.stdin.isatty():
        cfg.shell.confirm = True
    confirm_fn = None
    if cfg.shell.confirm:
        if sys.stdin.isatty():
            def confirm_fn(command):
                console.print(
                    Panel(Text(command, style="bold yellow"), title="⚡ run command?",
                          border_style="yellow")
                )
                answer = input("[y]es/[n]o › ").strip().lower()
                return "yes" if answer.startswith("y") else "no"
        else:
            confirm_fn = lambda command: "no"  # non-interactive: deny

    agent = Agent(cfg, store, client, mcp=mcp, confirm_fn=confirm_fn,
                  reminder_store=ReminderStore(cfg.reminders_dir))
    agent.chat = chat
    renderer = TurnRenderer(console, cfg, live=sys.stdout.isatty())
    renderer.start()

    rc = 0
    try:
        agent.run(" ".join(args.prompt), renderer)
    except KeyboardInterrupt:
        renderer.flush()
        console.print("[yellow]interrupted[/]")
        rc = 130
    except LLMError as exc:
        renderer.flush()
        console.print(
            Panel(Text(str(exc), style="red"), title="⚠ LLM error",
                  border_style="red", title_align="left", expand=True)
        )
        rc = 1
    except Exception as exc:
        renderer.flush()
        if getattr(args, "verbose", False):
            raise
        console.print(
            Panel(Text(f"{type(exc).__name__}: {exc}", style="red"), title="⚠ error",
                  border_style="red", title_align="left", expand=True)
        )
        rc = 1
    else:
        renderer.flush()
        if agent.chat and agent.chat.messages and agent.chat.messages[-1].get("media"):
            console.print(Text(str(cfg.files_dir / agent.chat.messages[-1]["media"])))
    finally:
        if mcp:
            mcp.stop()
        client.close()
    return rc


def _cmd_list(cfg: AppConfig, args) -> int:
    import datetime as _dt

    from rich.console import Console
    from rich.table import Table

    from .storage import ChatStore

    store = ChatStore(cfg.chat_dir)
    chats = store.list()
    console = Console()
    if not chats:
        console.print("[dim]no chats yet — start one with `axiomant`[/]")
        return 0
    table = Table(header_style="bold")
    table.add_column("id", style="cyan", no_wrap=True)
    table.add_column("title")
    table.add_column("msgs", justify="right")
    table.add_column("updated")
    table.add_column("model", style="dim")
    for chat in chats:
        updated = _dt.datetime.fromtimestamp(chat.updated_at).strftime("%Y-%m-%d %H:%M")
        table.add_row(chat.id, chat.title, str(len(chat.messages)), updated, chat.model or "?")
    console.print(table)
    return 0


def _cmd_new(cfg: AppConfig, args) -> int:
    from rich.console import Console

    from .storage import ChatStore

    store = ChatStore(cfg.chat_dir)
    chat = store.create(title=getattr(args, "title", "untitled"), model=cfg.llm.model)
    console = Console()
    console.print(f"[green]created[/] chat [bold]{chat.title}[/] [dim]({chat.id})[/]")
    console.print(f"[dim]start it with:[/] axiomant --chat {chat.id}")
    return 0


def _cmd_show(cfg: AppConfig, args) -> int:
    from rich.console import Console

    from .storage import ChatStore
    from .ui import print_chat_transcript

    store = ChatStore(cfg.chat_dir)
    try:
        chat = store.get(args.chat_ref)
    except ValueError as exc:
        Console(stderr=True).print(f"[red]{exc}[/]")
        return 1
    if chat is None:
        Console(stderr=True).print(f"[red]no chat matching {args.chat_ref!r}[/]")
        return 1
    print_chat_transcript(Console(), chat, cfg)
    return 0


def _cmd_rename(cfg: AppConfig, args) -> int:
    from rich.console import Console

    from .storage import ChatStore

    store = ChatStore(cfg.chat_dir)
    title = " ".join(args.title)
    try:
        chat = store.rename(args.chat_ref, title[:120])
    except ValueError as exc:
        Console(stderr=True).print(f"[red]{exc}[/]")
        return 1
    if chat is None:
        Console(stderr=True).print(f"[red]no chat matching {args.chat_ref!r}[/]")
        return 1
    Console().print(f"[green]renamed[/] {chat.id} → [bold]{chat.title}[/]")
    return 0


def _cmd_delete(cfg: AppConfig, args) -> int:
    from rich.console import Console

    from .storage import ChatStore

    store = ChatStore(cfg.chat_dir)
    try:
        chat = store.get(args.chat_ref)
    except ValueError as exc:
        Console(stderr=True).print(f"[red]{exc}[/]")
        return 1
    if chat is None:
        Console(stderr=True).print(f"[red]no chat matching {args.chat_ref!r}[/]")
        return 1
    if not getattr(args, "yes", False):
        try:
            answer = input(f"delete chat '{chat.title}' ({chat.id})? [y/N] › ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer not in ("y", "yes"):
            Console().print("[dim]aborted[/]")
            return 1
    store.delete(chat.id)
    Console().print(f"[green]deleted[/] {chat.id} ('{chat.title}')")
    return 0


def _cmd_export(cfg: AppConfig, args) -> int:
    import json as _json
    from pathlib import Path

    from rich.console import Console

    from .storage import ChatStore, chat_to_markdown

    store = ChatStore(cfg.chat_dir)
    try:
        chat = store.get(args.chat_ref)
    except ValueError as exc:
        Console(stderr=True).print(f"[red]{exc}[/]")
        return 1
    if chat is None:
        Console(stderr=True).print(f"[red]no chat matching {args.chat_ref!r}[/]")
        return 1
    use_md = bool(getattr(args, "md", False))
    out = getattr(args, "out", None)
    if out:
        path = Path(out)
        if path.suffix.lower() == ".md":
            use_md = True
    else:
        slug = "".join(ch if ch.isalnum() else "-" for ch in chat.title.lower())
        slug = slug.strip("-")[:40] or "chat"
        path = Path(f"axiomant-{slug}.{'md' if use_md else 'json'}")
    if use_md:
        path.write_text(chat_to_markdown(chat), encoding="utf-8")
    else:
        path.write_text(_json.dumps(chat.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    Console().print(f"[green]exported[/] → {path.resolve()}")
    return 0


def _cmd_context(cfg: AppConfig, args) -> int:
    from rich.console import Console
    from rich.panel import Panel
    from rich.text import Text
    from .storage import ChatStore
    store = ChatStore(cfg.chat_dir)
    text = " ".join(args.text).strip()
    if text:
        store.db.set_global_context(text)
        Console().print("[green]global context saved[/]")
    else:
        Console().print(Panel(Text(store.db.get_global_context() or "(empty)"), title="global context"))
    return 0


def _cmd_topic(cfg: AppConfig, args) -> int:
    from rich.console import Console
    from rich.table import Table
    from .database import Topic
    from .storage import ChatStore
    store = ChatStore(cfg.chat_dir)
    console = Console()
    action = args.action.lower()
    values = args.values
    if action in ("add", "set"):
        if not values:
            console.print("[red]topic name required[/]")
            return 1
        name = values[0]
        if action == "add":
            existing = store.db.get_topic(name) or Topic(name=name)
            existing.description = " ".join(values[1:]) or existing.description
            store.db.save_topic(existing)
            console.print(f"[green]topic saved:[/] {existing.name}")
            return 0
        chat = store.get(args.topic_chat) if args.topic_chat else store.latest()
        if chat is None or not store.db.get_topic(name):
            console.print("[red]chat or topic not found[/]")
            return 1
        store.db.set_chat_topic(chat.id, name, source="user")
        console.print(f"[green]chat {chat.id} topic set to {name}[/]")
        return 0
    if action == "instructions":
        if len(values) < 2:
            console.print("[red]usage: axiomant topic instructions <name> [text][/]")
            return 1
        topic = store.db.get_topic(values[0])
        if topic is None:
            console.print("[red]topic not found[/]")
            return 1
        topic.instructions = " ".join(values[1:])
        store.db.save_topic(topic)
        console.print(f"[green]topic instructions saved:[/] {topic.name}")
        return 0
    if action in ("remove", "delete"):
        if not values:
            console.print("[red]topic name required[/]")
            return 1
        console.print("[green]topic removed[/]" if store.db.delete_topic(values[0]) else "[red]topic not found[/]")
        return 0
    if action == "info":
        topic = store.db.get_topic(values[0]) if values else None
        console.print(topic.prompt() if topic else "topic not found")
        return 0
    if action == "clear":
        chat = store.get(args.topic_chat) if args.topic_chat else store.latest()
        if chat:
            store.db.set_chat_topic(chat.id, "", source="user")
        return 0
    topics = store.db.list_topics()
    table = Table(title="topics", header_style="bold")
    table.add_column("name", style="cyan")
    table.add_column("description", overflow="fold")
    for item in topics:
        table.add_row(item.name, item.description)
    console.print(table if topics else "[dim]no topics yet[/]")
    return 0


def _cmd_memory(cfg: AppConfig, args) -> int:
    from rich.console import Console
    from rich.table import Table
    from .context_tools import format_memory
    from .storage import ChatStore
    store = ChatStore(cfg.chat_dir)
    console = Console()
    action = args.action.lower()
    values = args.values
    try:
        if action == "add":
            if len(values) < 2:
                console.print("[red]usage: axiomant memory add <key> <content>[/]")
                return 1
            entry = store.db.add_memory(values[0], " ".join(values[1:]), "user")
            console.print(format_memory(entry))
        elif action in ("remove", "delete", "deactivate", "restore", "activate"):
            if not values:
                console.print("[red]memory id required[/]")
                return 1
            entry = store.db.set_memory_active(values[0], action in ("restore", "activate"))
            console.print("updated" if entry else "memory id not found")
        elif action in ("show", "get"):
            entry = store.db.get_memory(values[0]) if values else None
            console.print(format_memory(entry) if entry else "memory not found")
        else:
            entries = store.db.list_memory(" ".join(values), include_inactive=True)
            table = Table(title="durable memory", header_style="bold")
            for column in ("id", "key", "source", "created", "updated", "active", "content"):
                table.add_column(column, overflow="fold")
            for entry in entries:
                table.add_row(entry.id, entry.key, entry.source, entry.created_at,
                              entry.updated_at, str(entry.active), entry.content)
            console.print(table if entries else "[dim]no memories[/]")
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        return 1
    return 0


def _cmd_models(cfg: AppConfig, args) -> int:
    from rich.console import Console
    from rich.table import Table

    from .catalog import format_context

    console = Console()

    if getattr(args, "endpoint", False):
        # legacy behaviour: what does the configured endpoint actually serve?
        from .llm import LLMClient, LLMError

        client = LLMClient(cfg.llm)
        try:
            models = client.models()
        except LLMError as exc:
            Console(stderr=True).print(f"[red]{exc}[/]")
            return 1
        finally:
            client.close()
        if not models:
            console.print("[dim](endpoint returned no models)[/]")
            return 0
        table = Table(header_style="bold", title=f"models at {cfg.llm.base_url}")
        table.add_column("model id", style="cyan")
        for model_id in models:
            table.add_row(model_id)
        console.print(table)
        return 0

    catalog = cfg.catalog
    if not catalog:
        console.print("[dim]no models in the catalog (see axiomant/models.toml)[/]")
        return 0
    table = Table(header_style="bold", title="model catalog")
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("model / provider", style="cyan", overflow="fold", ratio=3)
    table.add_column("capabilities", ratio=2, overflow="fold")
    table.add_column("ctx", justify="right")
    cur = (cfg.llm.model or "").lower()
    for i, m in enumerate(catalog, 1):
        is_cur = m.id.lower() == cur
        label = f"{m.id}\n{m.provider} / {m.label}"
        table.add_row(f"{i}{' *' if is_cur else ''}", label, m.capabilities,
                      format_context(m.context) if m.context else "-")
    console.print(table)
    console.print("[dim]* = current default.  set it with: axiomant model <id|name|#>[/]")
    return 0


def _cmd_model(cfg: AppConfig, args) -> int:
    from rich.console import Console

    from .catalog import apply_spec, missing_key_warning, resolve_model, save_selected_id
    from .llm import probe_endpoint

    console = Console()
    selector = getattr(args, "selector", None)
    if not selector:
        console.print(f"[dim]current model:[/] [bold]{cfg.llm.model or '(none)'}[/]")
        console.print(f"[dim]endpoint:[/] {cfg.llm.base_url}")
        if cfg.selected:
            console.print(f"[dim]saved default:[/] {cfg.selected.id}")
        console.print(
            "[dim]catalog: `axiomant models`   set default: `axiomant model <id|name|#>`[/]"
        )
        return 0
    try:
        spec = resolve_model(cfg.catalog, selector)
    except ValueError as exc:
        Console(stderr=True).print(f"[red]{exc}[/]")
        return 1
    warn = missing_key_warning(spec)
    if warn:
        Console(stderr=True).print(f"[red]{warn}[/] [dim]- model not saved as default[/]")
        return 1
    apply_spec(cfg.llm, spec)
    with console.status("[dim]checking reachability\u2026[/]"):
        reachable = spec.output != "text" or probe_endpoint(cfg.llm.base_url, cfg.llm.api_key)
    if not reachable:
        Console(stderr=True).print(
            f"[red]endpoint {cfg.llm.base_url} is not reachable[/] "
            f"[dim]- model not saved as default[/]"
        )
        return 1
    save_selected_id(spec.id)
    console.print(f"[green]default model set to[/] [bold]{spec.id}[/]")
    return 0


def _cmd_tools(cfg: AppConfig, args) -> int:
    from rich.console import Console
    from rich.table import Table

    from .mcp_manager import MCPManager

    console = Console()
    if media.generator(cfg):
        console.print("Media models use the current prompt only, without tools.")
        return 0
    table = Table(header_style="bold", title="tools available to the model")
    table.add_column("name", style="cyan", no_wrap=True)
    table.add_column("source")
    table.add_column("description", overflow="fold", max_width=70)
    from . import context_tools
    if cfg.shell.enabled:
        fn = build_tool_schema(cfg.shell.shell)["function"]
        table.add_row(fn["name"], "builtin", fn["description"])
    fn = SCREENSHOT_TOOL_SCHEMA["function"]
    table.add_row(fn["name"], "builtin", fn["description"])
    if cfg.memory_enabled:
        for tool in context_tools.build_memory_tool_schemas():
            fn = tool["function"]
            table.add_row(fn["name"], "memory", fn["description"])
    if cfg.topics_enabled:
        for tool in context_tools.build_topic_tool_schemas():
            fn = tool["function"]
            table.add_row(fn["name"], "topics", fn["description"])
    servers = [s for s in cfg.mcp_servers if s.enabled]
    if servers:
        mcp = MCPManager(servers, call_timeout=cfg.mcp_call_timeout)
        try:
            with console.status("[dim]connecting to MCP servers…[/]"):
                mcp.start(connect_timeout=cfg.mcp_connect_timeout)
            for name, status, count in mcp.summary():
                if status == "connected":
                    console.print(f"[green]✓[/] MCP [bold]{name}[/] [dim]({count} tools)[/]")
                else:
                    console.print(f"[red]✗[/] MCP [bold]{name}[/] [dim]({status})[/]")
            for tool in mcp.openai_tools:
                fn = tool["function"]
                server_name, _ = mcp.tool_map.get(fn["name"], ("?", "?"))
                table.add_row(fn["name"], f"mcp:{server_name}", (fn.get("description") or "")[:200])
        finally:
            mcp.stop()
    else:
        console.print("[dim]no MCP servers configured (see `axiomant init`)[/]")
    console.print(table)
    return 0


def _cmd_init(cfg: AppConfig, args) -> int:
    from rich.console import Console

    path = cfg.config_path
    if path.exists() and not getattr(args, "force", False):
        Console(stderr=True).print(
            f"[red]config already exists:[/] {path} [dim](use --force to overwrite)[/]"
        )
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    from .config_io import _write
    _write(path, SAMPLE_CONFIG)
    Console().print(f"[green]wrote[/] sample config → {path}")
    return 0


# ---------------------------------------------------------------------------


def _force_utf8_stdio() -> None:
    """Make sure stdin/stdout/stderr can carry the UI's Unicode.

    On Windows, piped/redirected streams fall back to the ANSI codepage
    (e.g. cp1252), which cannot encode the arrows and emoji the UI uses —
    that would crash on print. Reconfigure to UTF-8 (with replacement as a
    last resort). Real Windows consoles are already UTF-8 (PEP 528), so they
    are left untouched.
    """
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "").replace("_", "")
            if enc.startswith("utf"):
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in ("db", "doctor", "version", "backup", "config", "mcp"):
        from .maintenance import main as maintain
        return maintain(args)
    try:
        cfg = load_config(args)
    except ValueError as exc:
        from rich.console import Console

        Console(stderr=True).print(f"[red]{exc}[/]")
        return 1
    cfg.chat_dir.mkdir(parents=True, exist_ok=True)

    command = getattr(args, "command", None)
    spec = media.generator(cfg)
    if command in (None, "ask", "chat", "web") and spec and not spec.resolve_api_key():
        print(f"Set {spec.api_key_env or 'the catalog API key'} to use {spec.id}", file=sys.stderr)
        return 1
    handlers = {
        None: _cmd_interactive,
        "chat": _cmd_interactive,
        "web": _cmd_web,
        "ask": _cmd_ask,
        "list": _cmd_list,
        "ls": _cmd_list,
        "new": _cmd_new,
        "show": _cmd_show,
        "rename": _cmd_rename,
        "delete": _cmd_delete,
        "rm": _cmd_delete,
        "export": _cmd_export,
        "models": _cmd_models,
        "model": _cmd_model,
        "tools": _cmd_tools,
        "context": _cmd_context,
        "topic": _cmd_topic,
        "memory": _cmd_memory,
        "init": _cmd_init,
    }
    handler = handlers.get(command)
    if handler is None:  # pragma: no cover
        parser.print_help()
        return 2
    try:
        return handler(cfg, args) or 0
    except KeyboardInterrupt:
        print()
        return 130
    except Exception as exc:
        if getattr(args, "verbose", False):
            raise
        from rich.console import Console

        Console(stderr=True).print(f"[red]error:[/] {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())