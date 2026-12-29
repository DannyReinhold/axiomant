"""AI tool schemas and execution for built-in embedded applications."""
from __future__ import annotations

import json
from typing import Any, Callable

from .apps import AppError, AppService, STORY, apps_metadata, story_consistency


APP_TOOL_NAMES = {
    "list_apps", "story_list", "story_get", "story_create", "story_update",
    "story_delete", "story_link", "story_unlink", "story_list_links",
    "story_create_character", "story_create_scene", "story_check_consistency",
}
WRITE_TOOL_NAMES = {
    "story_create", "story_update", "story_delete", "story_link", "story_unlink",
    "story_create_character", "story_create_scene",
}


def _schema(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": required or [], "additionalProperties": False},
    }}


def _obj(properties: dict | None = None) -> dict:
    return {"type": "object", "properties": properties or {}, "additionalProperties": False}


def build_app_tool_schemas() -> list[dict]:
    data = {"type": "object", "description": "Entity fields; only fields defined by the app are accepted."}
    relation_data = {"type": "object", "description": "Relationship fields, if any."}
    return [
        _schema("list_apps", "List built-in embedded applications and their entity types. Use this before app tools when unsure which app is available.", {}),
        _schema("story_list", "List, filter or search Story Engineering entities. Use IDs from this result in later story tools.", {
            "entity_type": {"type": "string", "enum": ["world", "character", "location", "scene"]},
            "query": {"type": "string", "description": "Case-insensitive search in names, text fields and IDs."},
        }),
        _schema("story_get", "Get one Story Engineering entity and all its relationships.", {
            "id": {"type": "string"}, "include_links": {"type": "boolean"},
        }, ["id"]),
        _schema("story_create", "Create a story world, character, location or scene. Optionally create outgoing links atomically.", {
            "entity_type": {"type": "string", "enum": ["world", "character", "location", "scene"]},
            "data": data,
            "relations": {"type": "array", "items": _obj({
                "type": {"type": "string"}, "target_id": {"type": "string"}, "data": relation_data,
            })},
        }, ["entity_type", "data"]),
        _schema("story_update", "Update fields of an existing story entity. Unspecified fields stay unchanged.", {
            "id": {"type": "string"}, "data": data, "expected_revision": {"type": "integer"},
        }, ["id", "data"]),
        _schema("story_delete", "Permanently delete a story entity and its relationships. Ask the user for confirmation first.", {"id": {"type": "string"}}, ["id"]),
        _schema("story_link", "Create a typed relationship between two existing story entities.", {
            "type": {"type": "string", "description": "One of character_in_world, location_in_world, scene_in_world, scene_at_location, scene_character, character_relationship, scene_follows."},
            "source_id": {"type": "string"}, "target_id": {"type": "string"}, "data": relation_data,
        }, ["type", "source_id", "target_id"]),
        _schema("story_unlink", "Delete one story relationship. Ask for confirmation first.", {"id": {"type": "string"}}, ["id"]),
        _schema("story_list_links", "List relationships, optionally only those connected to one entity.", {
            "entity_id": {"type": "string"},
        }),
        _schema("story_create_character", "Create a character and optionally link it to a world and other characters in one atomic workflow.", {
            "data": data,
            "world_id": {"type": "string", "description": "Optional existing world ID."},
            "relationships": {"type": "array", "items": _obj({
                "target_id": {"type": "string"}, "kind": {"type": "string"}, "description": {"type": "string"},
            })},
        }, ["data"]),
        _schema("story_create_scene", "Create a scene and atomically link its world, location and characters.", {
            "data": data,
            "world_id": {"type": "string"}, "location_id": {"type": "string"},
            "character_ids": {"type": "array", "items": {"type": "string"}},
            "precedes_id": {"type": "string", "description": "Optional previous scene ID."},
        }, ["data"]),
        _schema("story_check_consistency", "Check story data for missing world/location links, unlinked scenes or characters, self-links, duplicate scene order and broken references. Read-only.", {}),
    ]


def _args(raw_args: str) -> dict:
    try:
        value = json.loads(raw_args) if raw_args.strip() else {}
    except (json.JSONDecodeError, TypeError) as exc:
        raise AppError("Invalid JSON tool arguments.") from exc
    if not isinstance(value, dict):
        raise AppError("Tool arguments must be a JSON object.")
    if "approved_permissions" in value or "approved" in value:
        raise AppError("Approval flags are not accepted as tool arguments.")
    return value


def _string(args: dict, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AppError(f"{key} must be a non-empty string.")
    return value.strip()


def _data(args: dict, key: str = "data") -> dict:
    value = args.get(key, {})
    if not isinstance(value, dict):
        raise AppError(f"{key} must be an object.")
    return value


def _list(args: dict, key: str) -> list:
    value = args.get(key, [])
    if not isinstance(value, list):
        raise AppError(f"{key} must be a list.")
    return value


def _format_entity(entity: dict) -> str:
    return json.dumps(entity, ensure_ascii=False)


def _one(service: AppService, project: str, entity_id: str) -> dict:
    entity = service.get_entity(project, entity_id)
    if entity is None:
        raise AppError("Story entity not found in this project.")
    return entity


def execute_app_tool(name: str, raw_args: str, service: AppService, project: str,
                     confirmed: Callable[[str, str], bool] | None = None) -> tuple[str, bool, dict | None]:
    """Execute an app tool. Returns model text, success and optional UI payload.

    ``confirmed`` is called for destructive operations.  It must not be replaced
    by model-supplied approval flags.
    """
    try:
        args = _args(raw_args)
        if name == "list_apps":
            return json.dumps(apps_metadata(), ensure_ascii=False), True, None
        if name == "story_list":
            entity_type = args.get("entity_type", "")
            query = args.get("query", "")
            if not isinstance(entity_type, str) or not isinstance(query, str):
                raise AppError("entity_type and query must be strings.")
            entities = service.list_entities(project, entity_type=entity_type, query=query)
            return json.dumps({"count": len(entities), "entities": entities}, ensure_ascii=False), True, None
        if name == "story_get":
            entity = _one(service, project, _string(args, "id"))
            result = {"entity": entity}
            include_links = args.get("include_links", True)
            if not isinstance(include_links, bool):
                raise AppError("include_links must be true or false.")
            if include_links:
                result["relations"] = service.list_relations(project, entity_id=entity["id"])
            return json.dumps(result, ensure_ascii=False), True, None
        if name == "story_create":
            entity = service.create_entity(project, STORY.id, _string(args, "entity_type"),
                                           _data(args), _list(args, "relations"))
            return "Created " + _format_entity(entity), True, {"app": STORY.id, "entity": entity}
        if name == "story_update":
            entity = service.update_entity(project, _string(args, "id"), _data(args),
                                           expected_revision=args.get("expected_revision"))
            return "Updated " + _format_entity(entity), True, {"app": STORY.id, "entity": entity}
        if name == "story_delete":
            _one(service, project, _string(args, "id"))
            label = f"Permanently delete story entity {args.get('id')} and its relationships?"
            if confirmed is None or not confirmed("app_delete", label):
                return "User declined this tool call. Do not retry without asking the user.", False, None
            entity = service.delete_entity(project, _string(args, "id"))
            return "Deleted " + _format_entity(entity), True, {"app": STORY.id, "deleted": entity["id"]}
        if name == "story_link":
            relation = service.create_relation(project, STORY.id, _string(args, "type"),
                                               _string(args, "source_id"), _string(args, "target_id"),
                                               _data(args))
            return "Created " + json.dumps(relation, ensure_ascii=False), True, {"app": STORY.id, "relation": relation}
        if name == "story_unlink":
            relation_id = _string(args, "id")
            matches = [r for r in service.list_relations(project) if r["id"] == relation_id]
            if not matches:
                raise AppError("Story relationship not found in this project.")
            label = f"Permanently delete story relationship {relation_id}?"
            if confirmed is None or not confirmed("app_delete", label):
                return "User declined this tool call. Do not retry without asking the user.", False, None
            service.delete_relation(project, relation_id)
            return f"Deleted relationship {relation_id}", True, {"app": STORY.id, "deleted": relation_id}
        if name == "story_list_links":
            entity_id = args.get("entity_id", "")
            if not isinstance(entity_id, str):
                raise AppError("entity_id must be a string.")
            links = service.list_relations(project, entity_id=entity_id)
            return json.dumps({"count": len(links), "relations": links}, ensure_ascii=False), True, None
        if name == "story_create_character":
            data = _data(args)
            relations = []
            if args.get("world_id") is not None:
                relations.append({"type": "character_in_world", "target_id": _string(args, "world_id")})
            for rel in _list(args, "relationships"):
                if not isinstance(rel, dict):
                    raise AppError("Each character relationship must be an object.")
                if set(rel) - {"target_id", "kind", "description"}:
                    raise AppError("Unknown character relationship field.")
                relations.append({"type": "character_relationship", "target_id": _string(rel, "target_id"),
                                  "data": {"kind": rel.get("kind", "other"),
                                           "description": rel.get("description", "")}})
            entity = service.create_entity(project, STORY.id, "character", data, relations)
            return "Created character " + _format_entity(entity), True, {"app": STORY.id, "entity": entity}
        if name == "story_create_scene":
            relations = []
            for key, kind in (("world_id", "scene_in_world"), ("location_id", "scene_at_location"),
                              ("precedes_id", "scene_follows")):
                if args.get(key) is not None:
                    relations.append({"type": kind, "target_id": _string(args, key)})
            for character_id in _list(args, "character_ids"):
                if not isinstance(character_id, str) or not character_id.strip():
                    raise AppError("character_ids must contain strings.")
                relations.append({"type": "scene_character", "target_id": character_id, "data": {}})
            entity = service.create_entity(project, STORY.id, "scene", _data(args), relations)
            return "Created scene " + _format_entity(entity), True, {"app": STORY.id, "entity": entity}
        if name == "story_check_consistency":
            result = story_consistency(service, project)
            return json.dumps(result, ensure_ascii=False), True, None
        raise AppError(f"Unknown app tool {name}.")
    except (AppError, TypeError, ValueError) as exc:
        return f"ERROR: {exc}", False, None
