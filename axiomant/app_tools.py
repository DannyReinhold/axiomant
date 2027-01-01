"""AI and terminal tools for the Story Engineering novel workshop."""
from __future__ import annotations

import json
from typing import Callable

from .apps import AppError, AppService, STORY, apps_metadata, story_consistency

APP_TOOL_NAMES = {
    "list_apps", "story_list", "story_get", "story_create", "story_update",
    "story_delete", "story_link", "story_unlink", "story_list_links",
    "story_create_character", "story_create_scene", "story_check_consistency",
    "novel_list", "novel_get", "novel_create", "novel_update", "novel_delete",
    "chapter_list", "chapter_create", "chapter_update", "manuscript_get",
    "story_export", "story_versions", "story_restore_version",
}
WRITE_TOOL_NAMES = {
    "story_create", "story_update", "story_delete", "story_link", "story_unlink",
    "story_create_character", "story_create_scene", "novel_create", "novel_update",
    "novel_delete", "chapter_create", "chapter_update", "story_restore_version",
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
    data = {"type": "object", "description": "Entity fields; only fields defined by the app are accepted. Manuscript text may be long."}
    relation_data = {"type": "object", "description": "Relationship fields, if any."}
    novel_id = {"type": "string", "description": "Novel ID. Omit only for legacy single-novel projects."}
    return [
        _schema("list_apps", "List built-in embedded applications and their entity types.", {}),
        _schema("novel_list", "List all novels in the active project, including title and status.", {}),
        _schema("novel_get", "Get one novel and its chapters.", {"novel_id": novel_id}, ["novel_id"]),
        _schema("novel_create", "Create a new independent novel in the active project.", {
            "data": _obj({"title": {"type": "string"}, "author": {"type": "string"}, "genre": {"type": "string"},
                          "synopsis": {"type": "string"}, "theme": {"type": "string"}, "tone": {"type": "string"},
                          "pov": {"type": "string"}, "tense": {"type": "string"}, "target_words": {"type": "integer"},
                          "status": {"type": "string", "enum": ["idea", "outline", "writing", "revision", "complete"]}}),
        }, ["data"]),
        _schema("novel_update", "Update novel metadata with optimistic revision checking.", {
            "novel_id": novel_id, "data": _obj(), "expected_revision": {"type": "integer"},
        }, ["novel_id", "data"]),
        _schema("novel_delete", "Move a novel and its contents to the recoverable trash. Ask for confirmation first.", {
            "novel_id": novel_id,
        }, ["novel_id"]),
        _schema("chapter_list", "List chapters in a novel in reading order.", {"novel_id": novel_id}, ["novel_id"]),
        _schema("chapter_create", "Create a chapter in a novel.", {
            "novel_id": novel_id, "data": _obj({"title": {"type": "string"}, "order": {"type": "number"},
                                                "act": {"type": "string"}, "summary": {"type": "string"},
                                                "status": {"type": "string"}}),
        }, ["novel_id", "data"]),
        _schema("chapter_update", "Update a chapter and optionally its reading order.", {
            "novel_id": novel_id, "chapter_id": {"type": "string"}, "data": _obj(), "expected_revision": {"type": "integer"},
        }, ["novel_id", "chapter_id", "data"]),
        _schema("manuscript_get", "Assemble the complete ordered manuscript for one novel. Does not send text to a model.", {
            "novel_id": novel_id,
        }, ["novel_id"]),
        _schema("story_export", "Export one novel as a complete restorable JSON backup.", {"novel_id": novel_id}, ["novel_id"]),
        _schema("story_list", "List, filter or search story entities in one novel.", {
            "novel_id": novel_id, "entity_type": {"type": "string", "enum": ["world", "character", "location", "scene"]},
            "query": {"type": "string"},
        }),
        _schema("story_get", "Get one story entity and its relationships in the same novel.", {
            "id": {"type": "string"}, "novel_id": novel_id, "include_links": {"type": "boolean"},
        }, ["id", "novel_id"]),
        _schema("story_create", "Create a world, character, location or scene in a specific novel.", {
            "novel_id": novel_id, "chapter_id": {"type": "string", "description": "Required for scenes; must belong to the novel."},
            "entity_type": {"type": "string", "enum": ["world", "character", "location", "scene"]},
            "data": data, "relations": {"type": "array", "items": _obj({
                "type": {"type": "string"}, "target_id": {"type": "string"}, "data": relation_data,
            })},
        }, ["novel_id", "entity_type", "data"]),
        _schema("story_update", "Update entity fields, including scene manuscript text or chapter assignment.", {
            "id": {"type": "string"}, "novel_id": novel_id, "data": data, "expected_revision": {"type": "integer"},
        }, ["id", "novel_id", "data"]),
        _schema("story_delete", "Move a story entity to the recoverable trash. Ask for confirmation first.", {
            "id": {"type": "string"}, "novel_id": novel_id,
        }, ["id", "novel_id"]),
        _schema("story_link", "Create a typed relationship between two entities in the same novel.", {
            "novel_id": novel_id, "type": {"type": "string"}, "source_id": {"type": "string"},
            "target_id": {"type": "string"}, "data": relation_data,
        }, ["novel_id", "type", "source_id", "target_id"]),
        _schema("story_unlink", "Delete one story relationship. Ask for confirmation first.", {
            "id": {"type": "string"}, "novel_id": novel_id,
        }, ["id", "novel_id"]),
        _schema("story_list_links", "List relationships in a novel, optionally for one entity.", {
            "novel_id": novel_id, "entity_id": {"type": "string"},
        }, ["novel_id"]),
        _schema("story_create_character", "Create a character in a specific novel and optionally link its world and relationships.", {
            "novel_id": novel_id, "data": data, "world_id": {"type": "string"},
            "relationships": {"type": "array", "items": _obj({
                "target_id": {"type": "string"}, "kind": {"type": "string"}, "description": {"type": "string"},
            })},
        }, ["novel_id", "data"]),
        _schema("story_create_scene", "Create a scene with manuscript text in a specific chapter and novel.", {
            "novel_id": novel_id, "chapter_id": {"type": "string"}, "data": data,
            "world_id": {"type": "string"}, "location_id": {"type": "string"},
            "character_ids": {"type": "array", "items": {"type": "string"}},
            "precedes_id": {"type": "string"},
        }, ["novel_id", "chapter_id", "data"]),
        _schema("story_check_consistency", "Check structural story hints for one novel. Read-only.", {"novel_id": novel_id}, ["novel_id"]),
        _schema("story_versions", "List recent recoverable versions of a novel's entities, chapters and metadata.", {
            "novel_id": novel_id, "owner_id": {"type": "string"},
        }, ["novel_id"]),
        _schema("story_restore_version", "Restore a previous version. Ask for confirmation first; current state is saved first.", {
            "novel_id": novel_id, "version_id": {"type": "string"},
        }, ["novel_id", "version_id"]),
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
    value = args.get(key, "")
    if not isinstance(value, str) or (key != "chapter_id" and not value.strip()):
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


def _format(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _novel(service: AppService, project: str, args: dict, *, required: bool = True) -> dict:
    novel_id = args.get("novel_id", "")
    if not isinstance(novel_id, str):
        raise AppError("novel_id must be text.")
    if not novel_id.strip():
        if required:
            raise AppError("novel_id must be a non-empty string.")
        return service.ensure_novel(project)
    novel = service.get_novel(project, novel_id.strip())
    if novel is None:
        raise AppError("Novel not found in this project.")
    return novel


def _entity(service: AppService, project: str, args: dict) -> dict:
    # Legacy story tools did not have novel_id. Resolve their entity first and
    # then enforce the novel scope using the entity's own novel.
    if not args.get("novel_id"):
        entity = service.get_entity(project, _string(args, "id"))
        if entity is None:
            raise AppError("Story entity not found in this project.")
        scoped = dict(args)
        scoped["novel_id"] = entity["novel_id"]
        return _entity(service, project, scoped)
    novel = _novel(service, project, args)
    entity = service.get_entity(project, _string(args, "id"), novel_id=novel["id"])
    if entity is None:
        raise AppError("Story entity not found in this novel.")
    return entity


def execute_app_tool(name: str, raw_args: str, service: AppService, project: str,
                     confirmed: Callable[[str, str], bool] | None = None) -> tuple[str, bool, dict | None]:
    """Execute an app tool. Destructive operations always require approval."""
    try:
        args = _args(raw_args)
        if name == "list_apps":
            return _format(apps_metadata()), True, None
        if name == "novel_list":
            novels = service.list_novels(project)
            return _format({"count": len(novels), "novels": novels}), True, None
        if name == "novel_get":
            novel = _novel(service, project, args)
            return _format({"novel": novel, "chapters": service.list_chapters(project, novel["id"])}), True, None
        if name == "novel_create":
            novel = service.create_novel(project, _data(args))
            return "Created novel " + _format(novel), True, {"app": STORY.id, "novel": novel}
        if name == "novel_update":
            novel = _novel(service, project, args)
            updated = service.update_novel(project, novel["id"], _data(args), expected_revision=args.get("expected_revision"))
            return "Updated novel " + _format(updated), True, {"app": STORY.id, "novel": updated}
        if name == "novel_delete":
            novel = _novel(service, project, args)
            if confirmed is None or not confirmed("app_delete", f"Move novel {novel['title']} and its contents to trash?"):
                return "User declined this tool call. Do not retry without asking the user.", False, None
            deleted = service.delete_novel(project, novel["id"])
            return "Moved novel to trash " + _format(deleted), True, {"app": STORY.id, "novel": deleted}
        if name == "chapter_list":
            novel = _novel(service, project, args)
            chapters = service.list_chapters(project, novel["id"])
            return _format({"count": len(chapters), "chapters": chapters}), True, None
        if name == "chapter_create":
            novel = _novel(service, project, args)
            chapter = service.create_chapter(project, novel["id"], _data(args))
            return "Created chapter " + _format(chapter), True, {"app": STORY.id, "chapter": chapter}
        if name == "chapter_update":
            novel = _novel(service, project, args)
            chapter = service.get_chapter(project, _string(args, "chapter_id"), novel["id"])
            if chapter is None:
                raise AppError("Chapter not found in this novel.")
            updated = service.update_chapter(project, chapter["id"], _data(args), expected_revision=args.get("expected_revision"))
            return "Updated chapter " + _format(updated), True, {"app": STORY.id, "chapter": updated}
        if name == "manuscript_get":
            novel = _novel(service, project, args)
            return _format(service.manuscript(project, novel["id"])), True, None
        if name == "story_export":
            novel = _novel(service, project, args)
            return _format(service.export(project, novel_id=novel["id"])), True, None
        if name == "story_list":
            novel = _novel(service, project, args, required=False)
            entity_type, query = args.get("entity_type", ""), args.get("query", "")
            if not isinstance(entity_type, str) or not isinstance(query, str):
                raise AppError("entity_type and query must be strings.")
            entities = service.list_entities(project, entity_type=entity_type, query=query, novel_id=novel["id"])
            return _format({"count": len(entities), "entities": entities}), True, None
        if name == "story_get":
            entity = _entity(service, project, args)
            include_links = args.get("include_links", True)
            if not isinstance(include_links, bool):
                raise AppError("include_links must be true or false.")
            result = {"entity": entity}
            if include_links:
                result["relations"] = service.list_relations(project, entity_id=entity["id"], novel_id=entity["novel_id"])
            return _format(result), True, None
        if name == "story_create":
            novel = _novel(service, project, args, required=False)
            entity = service.create_entity(project, STORY.id, _string(args, "entity_type"), _data(args),
                                           _list(args, "relations"), novel_id=novel["id"], chapter_id=_string(args, "chapter_id"))
            return "Created " + _format(entity), True, {"app": STORY.id, "entity": entity}
        if name == "story_update":
            entity = _entity(service, project, args)
            updated = service.update_entity(project, entity["id"], _data(args), expected_revision=args.get("expected_revision"),
                                            novel_id=entity["novel_id"])
            return "Updated " + _format(updated), True, {"app": STORY.id, "entity": updated}
        if name == "story_delete":
            entity = _entity(service, project, args)
            if confirmed is None or not confirmed("app_delete", f"Move story entity {entity['data'].get('name')} to trash?"):
                return "User declined this tool call. Do not retry without asking the user.", False, None
            deleted = service.delete_entity(project, entity["id"], novel_id=entity["novel_id"])
            return "Moved entity to trash " + _format(deleted), True, {"app": STORY.id, "deleted": deleted["id"]}
        if name == "story_link":
            novel = _novel(service, project, args, required=False)
            relation = service.create_relation(project, STORY.id, _string(args, "type"), _string(args, "source_id"),
                                               _string(args, "target_id"), _data(args), novel_id=novel["id"])
            return "Created " + _format(relation), True, {"app": STORY.id, "relation": relation}
        if name == "story_unlink":
            relation_id = _string(args, "id")
            novel_id = args.get("novel_id", "")
            if not isinstance(novel_id, str):
                raise AppError("novel_id must be text.")
            relations = service.list_relations(project, novel_id=novel_id) if novel_id else service.list_relations(project)
            if not any(r["id"] == relation_id for r in relations):
                raise AppError("Story relationship not found in this project or novel.")
            if confirmed is None or not confirmed("app_delete", f"Permanently delete story relationship {relation_id}?"):
                return "User declined this tool call. Do not retry without asking the user.", False, None
            service.delete_relation(project, relation_id)
            return f"Deleted relationship {relation_id}", True, {"app": STORY.id, "deleted": relation_id}
        if name == "story_list_links":
            novel = _novel(service, project, args, required=False)
            entity_id = args.get("entity_id", "")
            if not isinstance(entity_id, str):
                raise AppError("entity_id must be a string.")
            links = service.list_relations(project, entity_id=entity_id, novel_id=novel["id"])
            return _format({"count": len(links), "relations": links}), True, None
        if name == "story_create_character":
            novel = _novel(service, project, args, required=False)
            relations = []
            if args.get("world_id") is not None:
                relations.append({"type": "character_in_world", "target_id": _string(args, "world_id")})
            for rel in _list(args, "relationships"):
                if not isinstance(rel, dict) or set(rel) - {"target_id", "kind", "description"}:
                    raise AppError("Invalid character relationship.")
                relations.append({"type": "character_relationship", "target_id": _string(rel, "target_id"),
                                  "data": {"kind": rel.get("kind", "other"), "description": rel.get("description", "")}})
            entity = service.create_entity(project, STORY.id, "character", _data(args), relations, novel_id=novel["id"])
            return "Created character " + _format(entity), True, {"app": STORY.id, "entity": entity}
        if name == "story_create_scene":
            novel = _novel(service, project, args, required=False)
            relations = []
            for key, kind in (("world_id", "scene_in_world"), ("location_id", "scene_at_location"), ("precedes_id", "scene_follows")):
                if args.get(key) is not None:
                    relations.append({"type": kind, "target_id": _string(args, key)})
            for character_id in _list(args, "character_ids"):
                if not isinstance(character_id, str) or not character_id.strip():
                    raise AppError("character_ids must contain strings.")
                relations.append({"type": "scene_character", "target_id": character_id, "data": {}})
            entity = service.create_entity(project, STORY.id, "scene", _data(args), relations,
                                           novel_id=novel["id"], chapter_id=_string(args, "chapter_id"))
            return "Created scene " + _format(entity), True, {"app": STORY.id, "entity": entity}
        if name == "story_check_consistency":
            novel = _novel(service, project, args, required=False)
            return _format(story_consistency(service, project, novel["id"])), True, None
        if name == "story_versions":
            novel = _novel(service, project, args, required=False)
            owner_id = args.get("owner_id", "")
            if not isinstance(owner_id, str):
                raise AppError("owner_id must be a string.")
            versions = service.list_versions(project, novel["id"], owner_id=owner_id)
            return _format({"count": len(versions), "versions": versions}), True, None
        if name == "story_restore_version":
            novel = _novel(service, project, args)
            version_id = _string(args, "version_id")
            rows = service.db.read("SELECT novel_id FROM app_versions WHERE id=? AND project=?", (version_id, project))
            if not rows or rows[0]["novel_id"] != novel["id"]:
                raise AppError("Version not found in this novel.")
            if confirmed is None or not confirmed("app_delete", f"Restore story version {version_id}? Current state will be saved first."):
                return "User declined this tool call. Do not retry without asking the user.", False, None
            restored = service.restore_version(project, version_id)
            return "Restored " + _format(restored), True, {"app": STORY.id, "entity": restored}
        raise AppError(f"Unknown app tool {name}.")
    except (AppError, TypeError, ValueError) as exc:
        return f"ERROR: {exc}", False, None
