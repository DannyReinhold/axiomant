"""Tool schemas and execution for memory, topics, chats and projects."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .database import Database, MemoryEntry, Topic


def _schema(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required or []},
    }}


def build_memory_tool_schemas() -> list[dict]:
    return [
        _schema("list_memory", "List durable memories with source, source chat, project and timestamps. Defaults to the current project; use project='*' or all_projects=true for an explicit cross-project read.", {
            "query": {"type": "string", "description": "Optional text filter for key or content."},
            "include_inactive": {"type": "boolean", "description": "Include historical/deactivated entries."},
            "project": {"type": "string", "description": "Optional project name. Default: current project; use '*' for all projects."},
            "all_projects": {"type": "boolean", "description": "Read across all projects. Default false."},
            "limit": {"type": "integer", "description": "Maximum memories to return (default 50, maximum 200)."},
        }),
        _schema("get_memory", "Get active durable memories by exact key or unique id prefix. Defaults to the current project; use project='*' or all_projects=true for an explicit cross-project read. Cross-project exact keys return all matching projects.", {
            "key": {"type": "string"},
            "project": {"type": "string", "description": "Optional project name. Default: current project; use '*' for all projects."},
            "all_projects": {"type": "boolean", "description": "Read across all projects. Default false."},
        }, ["key"]),
        _schema("remember", "Propose a durable fact to remember. Requires user approval before storage.", {
            "key": {"type": "string", "description": "Stable key such as hardware.gpu."},
            "content": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
        }, ["key", "content"]),
        _schema("forget_memory", "Deactivate a durable memory. Requires user approval.", {
            "id": {"type": "string"},
        }, ["id"]),
    ]


def build_topic_tool_schemas() -> list[dict]:
    return [_schema(
        "set_chat_topic",
        "Classify the current chat. Reuse an existing topic when it fits; otherwise create a concise new topic. Applied immediately without confirmation; the user can override with /topic. Call only when the topic is clear.",
        {
            "name": {"type": "string", "description": "Existing topic name or new concise name."},
            "description": {"type": "string", "description": "Required for a new topic."},
            "instructions": {"type": "string", "description": "Optional topic-specific instructions."},
        }, ["name"]),
    ]


def format_memory(entry: MemoryEntry) -> str:
    return (f"id={entry.id} key={entry.key} project={entry.project or '-'}\ncontent={entry.content}\n"
            f"source={entry.source} source_chat_id={entry.source_chat_id or '-'}\n"
            f"created_at={entry.created_at} updated_at={entry.updated_at} active={entry.active}\n"
            f"tags={json.dumps(entry.tags, ensure_ascii=False)}")


def execute_memory_tool(name: str, args: dict[str, Any], db: Database,
                        chat_id: str = "", *, project: str = "") -> tuple[str, bool]:
    try:
        if name in ("list_memory", "get_memory"):
            requested_project = str(args.get("project") or "").strip().lower()
            all_projects = bool(args.get("all_projects", False)) or requested_project == "*"
            if requested_project == "*":
                requested_project = ""
            if requested_project and requested_project not in db.projects():
                return f"ERROR: unknown project: {requested_project}", False
            scope = requested_project or project
            if name == "list_memory":
                try:
                    limit = max(1, min(200, int(args.get("limit", 50))))
                except (TypeError, ValueError):
                    return "ERROR: limit must be an integer", False
                entries = (
                    db.list_memory_any_project(
                        str(args.get("query") or ""),
                        include_inactive=bool(args.get("include_inactive", False)),
                    ) if all_projects else db.list_memory(
                        str(args.get("query") or ""), project=scope,
                        include_inactive=bool(args.get("include_inactive", False)),
                    )
                )
                if not args.get("include_inactive"):
                    # Keep the newest entry per key within the selected scope.
                    seen: set[tuple[str, str]] = set()
                    entries = [e for e in entries if not ((e.project, e.key) in seen or seen.add((e.project, e.key)))]
                entries = entries[:limit]
                return ("\n\n".join(format_memory(e) for e in entries) if entries else "No matching memories."), True
            key = str(args.get("key") or "")
            if all_projects:
                # Resolve exact keys first, then unique id prefixes.  A key may
                # legitimately exist in several projects; return all of them
                # rather than silently choosing an arbitrary project's value.
                exact = [entry for entry in db.list_memory_any_project()
                         if entry.key.lower() == key.lower()]
                if exact:
                    entry_text = "\n\n".join(format_memory(entry) for entry in exact)
                    return entry_text, True
                matches = [entry for entry in db.list_memory_any_project()
                           if entry.id.startswith(key)]
                if len(matches) > 1:
                    return "ERROR: ambiguous memory id prefix across projects", False
                entry = matches[0] if matches else None
            else:
                entry = db.get_memory_in_project(key, scope)
            return (format_memory(entry) if entry else "No active memory with that key or id prefix."), entry is not None
        if name == "remember":
            tags = args.get("tags") or []
            if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
                return "ERROR: tags must be a list of strings.", False
            entry = db.add_memory(str(args.get("key") or ""), str(args.get("content") or ""),
                                  source="chat", source_chat_id=chat_id, tags=tags, project=project)
            return "Saved durable memory.\n" + format_memory(entry), True
        if name == "forget_memory":
            entry = db.set_memory_active(str(args.get("id") or ""), False, project=project)
            return ("Deactivated memory " + entry.id) if entry else "ERROR: memory id not found.", entry is not None
    except ValueError as exc:
        return f"ERROR: {exc}", False
    return f"ERROR: unknown memory tool {name}.", False

CHAT_CONTEXT_TOOL_NAMES = {
    "list_chats", "get_chat", "search_chats", "list_projects", "get_project",
    "create_project", "move_chat", "list_topics", "get_topic",
}
CHAT_CONTEXT_WRITE_TOOL_NAMES = {"create_project", "move_chat"}


def build_chat_context_tool_schemas() -> list[dict]:
    """Access to saved chats and registered projects."""
    return [
        _schema("list_chats", "List saved chats with id, title, project and timestamps. Use query to filter title or message content.", {
            "query": {"type": "string", "description": "Optional title/message text filter."},
            "project": {"type": "string", "description": "Optional project name; '*' means all projects."},
            "limit": {"type": "integer", "description": "Maximum chats to return (default 20, maximum 100)."},
            "offset": {"type": "integer", "description": "Number of newest chats to skip for pagination (default 0)."},
        }),
        _schema("get_chat", "Read a bounded excerpt of one saved chat by exact id, unique id prefix, or exact title. Read-only; does not open or modify the chat.", {
            "chat_id": {"type": "string", "description": "Chat id, unique id prefix, or exact title."},
            "limit": {"type": "integer", "description": "Maximum messages to return, newest first (default 20, maximum 100)."},
            "offset": {"type": "integer", "description": "Number of newest messages to skip for pagination (default 0)."},
        }, ["chat_id"]),
        _schema("search_chats", "Search saved chat titles and message text. Returns matching chat metadata and bounded message excerpts.", {
            "query": {"type": "string", "description": "Text to find in titles or messages."},
            "project": {"type": "string", "description": "Optional project name; '*' means all projects."},
            "limit": {"type": "integer", "description": "Maximum chats to return (default 10, maximum 50)."},
            "offset": {"type": "integer", "description": "Number of newest chats to skip for pagination (default 0)."},
        }, ["query"]),
        _schema("list_projects", "List registered projects and their directories. Read-only project information.", {}),
        _schema("get_project", "Get one registered project's directory, chat count and durable-memory preview.", {
            "project": {"type": "string"},
        }, ["project"]),
        _schema("create_project", "Create and register a new Axiomant project in the configured projects directory. Requires user approval; does not assign a chat.", {
            "name": {"type": "string", "description": "Project name: 1-64 lowercase letters, digits, dots, underscores or hyphens; must start with a letter or digit."},
        }, ["name"]),
        _schema("move_chat", "Assign a saved chat to an existing registered Axiomant project without changing its messages. Requires user approval. Use an exact chat id or resolve an ambiguous reference with list_chats first.", {
            "chat_id": {"type": "string", "description": "Exact saved chat id; unique id prefix or exact title is accepted."},
            "project": {"type": "string", "description": "Existing registered project name; must name an existing project."},
        }, ["chat_id", "project"]),
        _schema("list_topics", "List available chat topics with names and descriptions on demand.", {}),
        _schema("get_topic", "Read one chat topic, including purpose and instructions.", {
            "name": {"type": "string", "description": "Exact topic name."},
        }, ["name"]),
    ]


def _chat_metadata(chat) -> str:
    return (f"id={chat.id} title={chat.title!r} project={chat.project or '-'!r} "
            f"topic={chat.topic or '-'!r} model={chat.model or '-'!r} "
            f"messages={len(chat.messages)} created_at={chat.created_at} updated_at={chat.updated_at}")


def _message_excerpt(message: dict, cap: int = 1200) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = " ".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    text = str(content or "")
    if len(text) > cap:
        text = text[:cap] + " ...[truncated]"
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        calls.append(f"{function.get('name', '?')}({function.get('arguments', '')})")
    suffix = f" tool_calls={calls}" if calls else ""
    return f"role={message.get('role', '?')}{suffix} content={text!r}"


def execute_chat_context_tool(name: str, args: dict[str, Any], db: Database,
                              current_project: str = "", *, projects_dir: Path | None = None) -> tuple[str, bool]:
    """Execute chat/project tools through the Database API."""
    try:
        if name == "create_project":
            project_name = str(args.get("name") or "").strip().lower()
            if not project_name:
                return "ERROR: name required", False
            if project_name in db.projects():
                return f"ERROR: project already exists: {project_name}", False
            db.add_project(project_name, create_under=projects_dir)
            return f"Created project '{project_name}' at {db.project_directory(project_name)}.", True
        if name == "move_chat":
            ref = str(args.get("chat_id") or "").strip()
            if not ref:
                return "ERROR: chat_id required", False
            project = str(args.get("project") or "").strip().lower()
            if not project or project not in db.projects():
                return f"ERROR: unknown project: {project or '(empty)'}", False
            chats = db.list_chats()
            matches = [chat for chat in chats if chat.id == ref]
            if not matches:
                matches = [chat for chat in chats
                           if chat.id.startswith(ref) or chat.title.lower() == ref.lower()]
            if not matches:
                matches = [chat for chat in chats if chat.title.lower().startswith(ref.lower())]
            if len(matches) != 1:
                return (f"ERROR: expected one chat, found {len(matches)}; "
                        "use an exact id from list_chats/search_chats"), False
            chat = db.move_chat(matches[0].id, project, expected_revision=matches[0].revision)
            if chat is None:
                return "ERROR: chat not found", False
            return (f"Moved chat {chat.id} ({chat.title!r}) to project '{project}'. "
                    "Messages were preserved."), True
        if name == "list_topics":
            topics = db.list_topics()
            if not topics:
                return "No topics yet.", True
            return "\n\n".join(t.prompt() for t in topics), True
        if name == "get_topic":
            requested = str(args.get("name") or "").strip()
            if not requested:
                return "ERROR: name required", False
            topic = db.get_topic(requested)
            if topic is None:
                return f"ERROR: unknown topic: {requested}", False
            return topic.prompt(), True
        if name == "list_projects":
            projects = db.projects()
            if not projects:
                return "No registered projects.", True
            return "\n".join(f"{project}: {directory}" for project, directory in projects.items()), True
        if name == "get_project":
            project = str(args.get("project") or current_project).strip().lower()
            if not project:
                return "ERROR: project required (open a project chat or pass project explicitly)", False
            if project not in db.projects():
                return f"ERROR: unknown project: {project}", False
            chats = [chat for chat in db.list_chats() if chat.project == project]
            preview = db.project_memory_preview(project) or "No active memories."
            return (f"project={project}\ndirectory={db.projects()[project]}\nchats={len(chats)}\n"
                    f"memory_preview:\n{preview}"), True
        if name == "get_chat":
            ref = str(args.get("chat_id") or "").strip()
            if not ref:
                return "ERROR: chat_id required", False
            matches = [chat for chat in db.list_chats()
                       if chat.id == ref or chat.id.startswith(ref) or chat.title.lower() == ref.lower()]
            if not matches:
                matches = [chat for chat in db.list_chats()
                           if chat.title.lower().startswith(ref.lower())]
            if len(matches) != 1:
                return (f"ERROR: expected one chat, found {len(matches)}; use list_chats/search_chats", False)
            chat = matches[0]
            try:
                limit = max(1, min(100, int(args.get("limit", 20))))
                offset = max(0, int(args.get("offset", 0)))
            except (TypeError, ValueError):
                return "ERROR: limit and offset must be integers", False
            selected = list(reversed(chat.messages))[offset:offset + limit]
            messages = "\n".join(_message_excerpt(message) for message in selected) or "(no messages in this range)"
            return (_chat_metadata(chat) + f"\nshowing={len(selected)} offset={offset} limit={limit}\n" + messages), True
        if name in ("list_chats", "search_chats"):
            query = str(args.get("query") or "").strip().lower()
            requested_project = str(args.get("project") or "").strip().lower()
            if requested_project == "*":
                requested_project = ""
            if requested_project and requested_project not in db.projects():
                return f"ERROR: unknown project: {requested_project}", False
            chats = db.list_chats()
            if requested_project:
                chats = [chat for chat in chats if chat.project == requested_project]
            if name == "search_chats" and not query:
                return "ERROR: query required", False
            if query:
                chats = [chat for chat in chats if query in chat.title.lower() or any(
                    query in str(message.get("content") or "").lower() for message in chat.messages
                )]
            try:
                limit = max(1, min(100 if name == "list_chats" else 50, int(args.get("limit", 20 if name == "list_chats" else 10))))
                offset = max(0, int(args.get("offset", 0)))
            except (TypeError, ValueError):
                return "ERROR: limit and offset must be integers", False
            selected = chats[offset:offset + limit]
            if not selected:
                return "No matching chats.", True
            lines = [_chat_metadata(chat) for chat in selected]
            if name == "search_chats":
                lines += ["\nExcerpts:"] + [
                    f"chat={chat.id}: " + _message_excerpt(message, cap=500)
                    for chat in selected for message in chat.messages
                    if query in str(message.get("content") or "").lower()
                ][:30]
            return "\n".join(lines), True
    except ValueError as exc:
        return f"ERROR: {exc}", False
    return f"ERROR: unknown chat context tool {name}.", False


TICKET_TOOL_NAMES = {
    "create_ticket", "list_tickets", "get_ticket", "update_ticket_status",
    "update_ticket_description", "queue_next", "finish_ticket",
}


def build_ticket_tool_schemas() -> list[dict]:
    """Tool schemas for project ticket management and queue claiming."""
    def _schema(name, description, properties, required=None):
        return {"type": "function", "function": {"name": name, "description": description,
                "parameters": {"type": "object", "properties": properties,
                               "required": required or []}}}
    return [
        _schema("create_ticket", "Create a new project ticket in draft status.",
                {"project": {"type": "string"}, "title": {"type": "string"},
                 "description": {"type": "string"}, "priority": {"type": "integer"},
                 "model_hint": {"type": "string"}}, ["project", "title"]),
        _schema("list_tickets", "List tickets for a project, optionally filtered by status.",
                {"project": {"type": "string"}, "status": {"type": "string"},
                 "limit": {"type": "integer"}}, ["project"]),
        _schema("get_ticket", "Get one ticket including its description.",
                {"id": {"type": "string"}, "project": {"type": "string"}}, ["id", "project"]),
        _schema("update_ticket_status", "Move a ticket to a valid next status with validation.",
                {"id": {"type": "string"}, "project": {"type": "string"},
                 "status": {"type": "string"}, "blocked_reason": {"type": "string"}},
                ["id", "project", "status"]),
        _schema("update_ticket_description", "Replace a ticket's description text.",
                {"id": {"type": "string"}, "project": {"type": "string"},
                 "description": {"type": "string"}}, ["id", "project", "description"]),
        _schema("queue_next", "Claim the next ready ticket of a project for processing.",
                {"project": {"type": "string"}}, ["project"]),
        _schema("finish_ticket", "Mark a running ticket as review when its work is done.",
                {"id": {"type": "string"}, "project": {"type": "string"}}, ["id", "project"]),
    ]


def execute_ticket_tool(name: str, args: dict, db: Database, chat_id: str = "",
                        project: str = "", dispatcher=None) -> tuple[str, bool]:
    """Run one ticket tool. ``dispatcher`` (optional) routes queue_next claims
    through the TicketQueueDispatcher so work-window and exclusive-model rules
    apply to every claim path, not just the worker."""
    try:
        proj = str(args.get("project") or project).strip()
        if not proj:
            return "ERROR: project required", False
        if name == "create_ticket":
            t = db.create_ticket(proj, str(args.get("title", "")), str(args.get("description", "")),
                                 int(args.get("priority", 0)), args.get("model_hint"))
            return f"Created ticket {t.id} in draft status", True
        if name == "list_tickets":
            tickets = db.list_tickets(proj, args.get("status"), int(args.get("limit", 100)))
            if not tickets:
                return "No tickets", True
            return "\n".join(f"{t.id} [{t.status}] p{t.priority} {t.title}" for t in tickets), True
        if name == "get_ticket":
            t = db.get_ticket(str(args.get("id")), proj)
            if not t:
                return "Ticket not found", False
            return (f"id={t.id}\nproject={t.project}\nstatus={t.status}\n"
                    f"title={t.title}\ndescription={t.description}"), True
        if name == "update_ticket_status":
            tid = str(args.get("id"))
            before = db.get_ticket(tid, proj) if args.get("id") else None
            target = str(args.get("status"))
            if before is not None and before.status == "running" and target != "running":
                if dispatcher is not None and tid in dispatcher.claims:
                    return "ERROR: stop the running ticket turn before changing its status", False
            t = db.update_ticket_status(tid, proj, target,
                                        args.get("blocked_reason"))
            if t is None:
                return "Not found", False
            return f"Ticket {t.id} status -> {t.status}", True
        if name == "update_ticket_description":
            t = db.update_ticket_description(str(args.get("id")), proj, str(args.get("description")))
            return (f"Ticket {t.id} description updated", True) if t else ("Not found", False)
        if name == "queue_next":
            if dispatcher is not None:
                t = dispatcher.dispatch_one(proj)
            else:
                t = db.claim_next_ticket(proj)
            return (f"Claimed {t.id}: {t.title}", True) if t else ("No ready tickets", True)
        if name == "finish_ticket":
            tid = str(args.get("id"))
            before = db.get_ticket(tid, proj)
            if before is not None and before.status == "running" \
                    and dispatcher is not None and tid in dispatcher.claims:
                return "ERROR: stop the running ticket turn before finishing it", False
            t = db.update_ticket_status(tid, proj, "review",
                                        expected_status=before.status if before else None)
            if t is None:
                return "Not found or ticket changed", False
            return f"Ticket {t.id} -> review", True
    except Exception as e:
        return f"ERROR: {e}", False
    return f"ERROR: unknown ticket tool {name}", False


def execute_topic_tool(name: str, args: dict[str, Any], db: Database,
                       chat_id: str) -> tuple[str, bool]:
    if name != "set_chat_topic":
        return f"ERROR: unknown topic tool {name}.", False
    topic_name = str(args.get("name") or "").strip().lower()
    description = str(args.get("description") or "").strip()
    instructions = str(args.get("instructions") or "").strip()
    if not topic_name:
        return "ERROR: name is required.", False
    try:
        topic = db.get_topic(topic_name)
        if topic is None:
            if not description:
                return "ERROR: description is required when creating a new topic.", False
            topic = db.save_topic(Topic(name=topic_name, description=description, instructions=instructions))
        chat = db.set_chat_topic(chat_id, topic.name, source="model")
    except ValueError as exc:
        return f"ERROR: {exc}", False
    if chat is None:
        return "ERROR: current chat was not saved yet.", False
    return f"Assigned chat {chat_id} to topic '{topic.name}' (source=model). Use /topic to override.", True