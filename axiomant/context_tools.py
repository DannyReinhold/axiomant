"""Tool schemas and execution for durable memory and chat topics."""
from __future__ import annotations

import json
from typing import Any

from .database import Database, MemoryEntry, Topic


def _schema(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required or []},
    }}


def build_memory_tool_schemas() -> list[dict]:
    return [
        _schema("list_memory", "List durable memories with source, source chat and timestamps. Newer entries supersede older entries with the same key.", {
            "query": {"type": "string", "description": "Optional text filter for key or content."},
            "include_inactive": {"type": "boolean", "description": "Include historical/deactivated entries."},
        }),
        _schema("get_memory", "Get one active durable memory by exact key or id prefix.", {
            "key": {"type": "string"},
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
    return (f"id={entry.id} key={entry.key}\ncontent={entry.content}\n"
            f"source={entry.source} source_chat_id={entry.source_chat_id or '-'}\n"
            f"created_at={entry.created_at} updated_at={entry.updated_at} active={entry.active}\n"
            f"tags={json.dumps(entry.tags, ensure_ascii=False)}")


def execute_memory_tool(name: str, args: dict[str, Any], db: Database,
                        chat_id: str = "", *, project: str = "") -> tuple[str, bool]:
    try:
        if name == "list_memory":
            entries = db.list_memory(str(args.get("query") or ""),
                                     project=project, include_inactive=bool(args.get("include_inactive", False)))
            if not args.get("include_inactive"):
                seen: set[str] = set()
                entries = [e for e in entries if not (e.key in seen or seen.add(e.key))]
            return ("\n\n".join(format_memory(e) for e in entries) if entries else "No matching memories."), True
        if name == "get_memory":
            entry = db.get_memory(str(args.get("key") or ""), project=project)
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



def build_ticket_tool_schemas() -> list[dict]:
    def _schema(name, description, properties, required=None):
        return {"type": "function", "function": {"name": name, "description": description, "parameters": {"type": "object", "properties": properties, "required": required or []}}}
    return [
        _schema("create_ticket", "Create a new project ticket in draft status.", {"project": {"type": "string"}, "title": {"type": "string"}, "description": {"type": "string"}, "priority": {"type": "integer"}, "model_hint": {"type": "string"}}, ["project","title"]),
        _schema("list_tickets", "List tickets for a project.", {"project": {"type": "string"}, "status": {"type": "string"}, "limit": {"type": "integer"}}, ["project"]),
        _schema("get_ticket", "Get a ticket by id.", {"id": {"type": "string"}, "project": {"type": "string"}}, ["id","project"]),
        _schema("update_ticket_status", "Update ticket status with validation.", {"id": {"type": "string"}, "project": {"type": "string"}, "status": {"type": "string"}, "blocked_reason": {"type": "string"}}, ["id","project","status"]),
        _schema("update_ticket_description", "Edit ticket description for corrections.", {"id": {"type": "string"}, "project": {"type": "string"}, "description": {"type": "string"}}, ["id","project","description"]),
        _schema("queue_next", "Claim next ready ticket for processing.", {"project": {"type": "string"}}, ["project"]),
        _schema("finish_ticket", "Mark ticket as reviewed/done.", {"id": {"type": "string"}, "project": {"type": "string"}, "result_summary": {"type": "string"}}, ["id","project"]),
    ]

def execute_ticket_tool(name: str, args: dict, db, chat_id: str = "", project: str = "") -> tuple[str, bool]:
    try:
        proj = str(args.get("project") or project).strip()
        if not proj:
            return "ERROR: project required", False
        if name == "create_ticket":
            t = db.create_ticket(proj, str(args.get("title","")), str(args.get("description","")), int(args.get("priority",0)), args.get("model_hint"))
            return f"Created ticket {t.id} draft", True
        if name == "list_tickets":
            tickets = db.list_tickets(proj, args.get("status"), int(args.get("limit",100)))
            if not tickets:
                return "No tickets", True
            lines = [f"{t.id} [{t.status}] p{t.priority} {t.title}" for t in tickets]
            return "\n".join(lines), True
        if name == "get_ticket":
            t = db.get_ticket(str(args.get("id")), proj)
            if not t:
                return "Ticket not found", False
            return f"id={t.id}\nproject={t.project}\nstatus={t.status}\ntitle={t.title}\ndescription={t.description}", True
        if name == "update_ticket_status":
            t = db.update_ticket_status(str(args.get("id")), proj, str(args.get("status")), args.get("blocked_reason"))
            return f"Ticket {t.id} status -> {t.status}" if t else "Not found", t is not None
        if name == "update_ticket_description":
            t = db.update_ticket_description(str(args.get("id")), proj, str(args.get("description")))
            return f"Ticket {t.id} description updated" if t else "Not found", t is not None
        if name == "queue_next":
            tickets = db.list_tickets(proj, status="ready", limit=1)
            if not tickets:
                return "No ready tickets", True
            t = tickets[0]
            db.update_ticket_status(t.id, proj, "running")
            return f"Claimed {t.id}", True
        if name == "finish_ticket":
            t = db.update_ticket_status(str(args.get("id")), proj, "review")
            return f"Ticket {t.id} -> review" if t else "Not found", t is not None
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