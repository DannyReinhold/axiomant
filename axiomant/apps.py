"""Story Engineering: project-scoped, multi-novel persistence and validation.

The legacy story registry remains the public metadata contract.  Novel,
chapter, manuscript, version and AI-draft storage lives beside the original
entity/relation tables so existing story projects can be migrated safely.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import re
import uuid
from typing import Any

MAX_JSON_BYTES = 2_000_000
MAX_TEXT_CHARS = 1_000_000
STORY_ID = "story-engineering"
SCENE_STATUSES = ("outline", "draft", "revised", "published")
NOVEL_STATUSES = ("idea", "outline", "writing", "revision", "complete")


class AppError(ValueError):
    """A safe, user-correctable application error."""


@dataclass(frozen=True)
class Field:
    type: str
    label: str
    required: bool = False
    multiline: bool = False
    options: tuple[str, ...] = ()
    default: Any = ""
    max_chars: int = 20_000


@dataclass(frozen=True)
class EntitySpec:
    type: str
    label: str
    singular: str
    fields: dict[str, Field]
    title_field: str = "name"


@dataclass(frozen=True)
class RelationSpec:
    type: str
    label: str
    source: str
    target: str
    fields: dict[str, Field]
    unique_source: bool = True


@dataclass(frozen=True)
class AppSpec:
    id: str
    name: str
    description: str
    version: int
    entities: dict[str, EntitySpec]
    relations: dict[str, RelationSpec]


def _text(label: str, *, required=False, multiline=False, max_chars=20_000) -> Field:
    return Field("text", label, required, multiline, max_chars=max_chars)


def _choice(label: str, options: tuple[str, ...], default: str, *, required=False) -> Field:
    return Field("choice", label, required, options=options, default=default)


def _number(label: str, default: Any = "") -> Field:
    return Field("number", label, default=default)


STORY = AppSpec(
    id=STORY_ID, name="Story Engineering", version=2,
    description="Multiple novels with worlds, characters, locations, chapters, scenes and manuscripts.",
    entities={
        "world": EntitySpec("world", "Worlds", "world", {
            "name": _text("World name", required=True),
            "summary": _text("Summary", multiline=True),
            "rules": _text("Rules, history and lore", multiline=True),
        }),
        "character": EntitySpec("character", "Characters", "character", {
            "name": _text("Name", required=True),
            "role": _choice("Role", ("protagonist", "antagonist", "supporting", "minor"), "supporting"),
            "status": _choice("Status", ("active", "deceased", "unknown", "absent"), "active"),
            "summary": _text("Summary", multiline=True),
            "personality": _text("Personality and motivation", multiline=True),
            "backstory": _text("Backstory and secrets", multiline=True),
        }),
        "location": EntitySpec("location", "Locations", "location", {
            "name": _text("Location name", required=True),
            "summary": _text("Summary", multiline=True),
            "details": _text("Details and atmosphere", multiline=True),
        }),
        "scene": EntitySpec("scene", "Scenes", "scene", {
            "name": _text("Scene title", required=True),
            "status": _choice("Status", SCENE_STATUSES, "outline"),
            "order": _number("Story order", 0),
            "summary": _text("Summary", multiline=True),
            "goal": _text("Goal and conflict", multiline=True),
            "plot": _text("Plot", multiline=True),
            "outcome": _text("Outcome and consequences", multiline=True),
            "pov": _choice("Perspective", ("", "first", "third", "omniscient"), ""),
            "text": _text("Manuscript text", multiline=True, max_chars=MAX_TEXT_CHARS),
        }),
    },
    relations={
        "character_in_world": RelationSpec("character_in_world", "World", "character", "world", {}),
        "location_in_world": RelationSpec("location_in_world", "World", "location", "world", {}),
        "scene_in_world": RelationSpec("scene_in_world", "World", "scene", "world", {}),
        "scene_at_location": RelationSpec("scene_at_location", "Location", "scene", "location", {}),
        "scene_character": RelationSpec("scene_character", "Character", "scene", "character", {
            "role_in_scene": _text("Role in this scene", multiline=True),
        }, unique_source=False),
        "character_relationship": RelationSpec("character_relationship", "Relationship", "character", "character", {
            "kind": _choice("Relationship", ("family", "romance", "friend", "rival", "mentor", "other"), "other", required=True),
            "description": _text("Relationship and dynamics", multiline=True),
        }, unique_source=False),
        "scene_follows": RelationSpec("scene_follows", "Follows scene", "scene", "scene", {}),
    },
)
APPS: dict[str, AppSpec] = {STORY.id: STORY}

NOVEL_DEFAULTS = {
    "author": "", "genre": "", "synopsis": "", "theme": "", "tone": "",
    "pov": "", "tense": "", "target_words": 0, "status": "idea",
}
CHAPTER_DEFAULTS = {"act": "", "summary": "", "status": "outline", "order": 0}


def get_app(app_id: str) -> AppSpec:
    if not isinstance(app_id, str):
        raise AppError("Application id must be text.")
    try:
        return APPS[app_id]
    except KeyError as exc:
        raise AppError("Unknown application") from exc


def _field_metadata(name: str, field: Field) -> dict:
    return {"name": name, "label": field.label, "type": field.type,
            "required": field.required, "multiline": field.multiline,
            "options": list(field.options), "default": field.default,
            "max_chars": field.max_chars}


def apps_metadata() -> list[dict]:
    result = []
    for spec in APPS.values():
        entities = [{"type": e.type, "label": e.label, "singular": e.singular,
                     "title_field": e.title_field,
                     "fields": [_field_metadata(n, f) for n, f in e.fields.items()]}
                    for e in spec.entities.values()]
        relations = [{"type": r.type, "label": r.label, "source": r.source,
                      "target": r.target, "unique_source": r.unique_source,
                      "fields": [_field_metadata(n, f) for n, f in r.fields.items()]}
                     for r in spec.relations.values()]
        result.append({"id": spec.id, "name": spec.name, "description": spec.description,
                       "version": spec.version, "entities": entities, "relations": relations})
    return result


def validate_project(project: str) -> str:
    if not isinstance(project, str):
        raise AppError("Project scope must be text.")
    project = project.strip()
    if not project:
        raise AppError("Open a chat with an active project first.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", project):
        raise AppError("Invalid project scope.")
    return project


def _object(value: Any, label: str = "Data") -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AppError(f"{label} must be an object.")
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise AppError(f"{label} must contain JSON values.") from exc
    if len(encoded.encode("utf-8")) > MAX_JSON_BYTES:
        raise AppError(f"{label} is too large (maximum 2 MB).")
    return value


def _number_value(value: Any, label: str) -> int | float:
    if isinstance(value, bool):
        raise AppError(f"{label} must be a number.")
    if isinstance(value, str) and not value.strip():
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise AppError(f"{label} must be a number.") from exc
    if not math.isfinite(number) or not (-1_000_000 <= number <= 1_000_000):
        raise AppError(f"{label} is out of range.")
    return int(number) if number.is_integer() else number


def _field_value(field: Field, value: Any) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        if field.required:
            raise AppError(f"{field.label} is required.")
        if field.type == "number":
            return 0 if field.default == "" else field.default
        return field.default
    if field.type in ("text", "choice"):
        if not isinstance(value, str):
            raise AppError(f"{field.label} must be text.")
        value = value.strip() if field.type == "choice" else value
        if len(value) > field.max_chars:
            raise AppError(f"{field.label} is too long (maximum {field.max_chars:,} characters).")
        if field.type == "choice" and value not in field.options:
            raise AppError(f"Choose a valid {field.label.lower()}.")
        return value
    if field.type == "number":
        return _number_value(value, field.label)
    raise AppError(f"Unsupported field type for {field.label}.")


def validate_values(spec: AppSpec, entity_type: str, values: dict[str, Any]) -> dict[str, Any]:
    definition = spec.entities.get(entity_type)
    if definition is None:
        raise AppError("Unknown entity type for this application.")
    _object(values)
    unknown = set(values) - set(definition.fields)
    if unknown:
        raise AppError("Unknown field(s): " + ", ".join(sorted(unknown)))
    result = {name: _field_value(field, values.get(name, field.default))
              for name, field in definition.fields.items()}
    title = result.get(definition.title_field, "")
    if not isinstance(title, str) or not title.strip():
        raise AppError(f"{definition.fields[definition.title_field].label} is required.")
    return result


def _relation_values(relation: RelationSpec, values: dict[str, Any]) -> dict[str, Any]:
    _object(values, "Relationship data")
    unknown = set(values) - set(relation.fields)
    if unknown:
        raise AppError("Unknown relationship field(s): " + ", ".join(sorted(unknown)))
    return {name: _field_value(field, values.get(name, field.default))
            for name, field in relation.fields.items()}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _id(prefix: str) -> str:
    return prefix + "_" + uuid.uuid4().hex[:16]


def word_count(text: str) -> int:
    return len(re.findall(r"[^\W_]+(?:['’\-][^\W_]+)*", text, re.UNICODE)) if text else 0


def manuscript(chapters: list[dict], scenes: list[dict]) -> str:
    """Assemble chapters in numeric order, then scene order; never duplicate text."""
    by_chapter: dict[str, list[dict]] = {}
    for scene in scenes:
        by_chapter.setdefault(scene.get("chapter_id", ""), []).append(scene)
    result = []
    for chapter in sorted(chapters, key=lambda c: (c["data"].get("order", 0), c["title"], c["id"])):
        result.append(f"# Kapitel {chapter['data'].get('order', 0)}: {chapter['title']}")
        ordered = sorted(by_chapter.get(chapter["id"], []),
                         key=lambda s: (s["data"].get("order", 0), s["data"].get("name", ""), s["id"]))
        for scene in ordered:
            body = scene["data"].get("text", "").strip()
            if body:
                result.append(f"## {scene['data']['name']}\n\n{body}")
    return "\n\n".join(result).strip() + ("\n" if result else "")


class AppService:
    """Transactional project-scoped CRUD with optimistic revision checks."""

    def __init__(self, db):
        self.db = db

    def require_project(self, project: str) -> str:
        project = validate_project(project)
        if project not in self.db.projects():
            raise AppError("Unknown project.")
        return project

    @staticmethod
    def _row(row) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        raw = item["relation_data"] if "relation_data" in item else item.get("data", "{}")
        item["data"] = json.loads(raw)
        item.pop("relation_data", None)
        if "meta" in item:
            item["meta"] = json.loads(item["meta"])
        if "payload" in item:
            item["payload"] = json.loads(item["payload"])
        return item

    def _rows(self, table: str, where: str, args: tuple) -> list[dict]:
        return [self._row(r) for r in self.db.read(f"SELECT * FROM {table} {where}", args)]

    # ----- legacy story entities, now scoped to one novel -------------------
    def list_entities(self, project: str, app_id: str = STORY.id, entity_type: str = "",
                      query: str = "", novel_id: str = "", include_deleted: bool = False) -> list[dict]:
        if not isinstance(entity_type, str) or not isinstance(query, str) or not isinstance(novel_id, str):
            raise AppError("Entity type, search query and novel id must be text.")
        project = self.require_project(project)
        spec = get_app(app_id)
        if entity_type and entity_type not in spec.entities:
            raise AppError("Unknown entity type for this application.")
        sql = "SELECT * FROM app_entities WHERE project=? AND app_id=?"
        args: list[Any] = [project, app_id]
        if not include_deleted:
            sql += " AND deleted_at=''"
        if not novel_id:
            sql += " AND novel_id IN (SELECT id FROM novels WHERE project=? AND deleted_at='')"
            args.append(project)
        if novel_id:
            sql += " AND novel_id=?"
            args.append(novel_id)
        if entity_type:
            sql += " AND entity_type=?"
            args.append(entity_type)
        sql += " ORDER BY entity_type, updated_at DESC, id"
        rows = [self._row(r) for r in self.db.read(sql, tuple(args))]
        if query.strip():
            needle = query.strip().casefold()
            rows = [r for r in rows if needle in _dump(r["data"]).casefold() or needle in r["id"].casefold()]
        return rows

    def get_entity(self, project: str, entity_id: str, app_id: str = STORY.id,
                   novel_id: str = "", include_deleted: bool = False) -> dict | None:
        if not isinstance(entity_id, str) or not isinstance(novel_id, str):
            raise AppError("Entity and novel ids must be text.")
        project = self.require_project(project)
        get_app(app_id)
        sql = "SELECT * FROM app_entities WHERE id=? AND project=? AND app_id=?"
        args: list[Any] = [entity_id, project, app_id]
        if novel_id:
            sql += " AND novel_id=?"
            args.append(novel_id)
        if not include_deleted:
            sql += " AND deleted_at=''"
        rows = self.db.read(sql, tuple(args))
        return self._row(rows[0]) if rows else None

    def _relation_definition(self, spec: AppSpec, relation_type: str, source_type: str,
                             target: dict, values: dict[str, Any]) -> tuple[RelationSpec, dict]:
        if not isinstance(relation_type, str):
            raise AppError("Relationship type must be text.")
        relation = spec.relations.get(relation_type)
        if relation is None:
            raise AppError("Unknown relationship type for this application.")
        if relation.source != source_type or relation.target != target["entity_type"]:
            raise AppError(f"This relationship requires {relation.source} → {relation.target}.")
        return relation, _relation_values(relation, values)

    @staticmethod
    def _check_relation_pair(relation: RelationSpec, source_id: str, target_id: str,
                             existing: list[dict]) -> None:
        if source_id == target_id:
            raise AppError("An entity cannot be linked to itself.")
        if any(r["relation_type"] == relation.type and r["source_id"] == source_id
               and r["target_id"] == target_id for r in existing):
            raise AppError("This relationship already exists.")
        if relation.unique_source and any(r["relation_type"] == relation.type
                                          and r["source_id"] == source_id for r in existing):
            raise AppError(f"{relation.label} is already set for this entity.")

    def create_entity(self, project: str, app_id: str, entity_type: str, values: dict[str, Any],
                      relations: list[dict] | None = None, *, novel_id: str = "", chapter_id: str = "") -> dict:
        if not isinstance(entity_type, str) or not isinstance(novel_id, str) or not isinstance(chapter_id, str):
            raise AppError("Entity type and scope ids must be text.")
        project = self.require_project(project)
        spec = get_app(app_id)
        data = validate_values(spec, entity_type, values)
        relations = relations or []
        if not isinstance(relations, list):
            raise AppError("Relations must be a list.")
        entity_id = _id("entity")
        now = _now()
        novel = (self.get_novel(project, novel_id) if novel_id
                 else (self.default_novel(project) or self.ensure_novel(project)))
        if novel is None:
            raise AppError("Choose an existing novel.")
        novel_id = novel["id"]
        if chapter_id and entity_type != "scene":
            raise AppError("Only scenes can be assigned to a chapter.")
        if chapter_id:
            chapter = self.get_chapter(project, chapter_id, novel_id)
            if chapter is None:
                raise AppError("Chapter not found in this novel.")
        elif entity_type == "scene":
            chapter_id = self.default_chapter(project, novel_id)["id"]
        prepared = []
        for item in relations:
            if not isinstance(item, dict) or set(item) - {"type", "target_id", "data"}:
                raise AppError("Each relation needs type, target_id and optional data.")
            target_id = item.get("target_id")
            if not isinstance(target_id, str) or not target_id.strip() or target_id == entity_id:
                raise AppError("Relationship target not found in this project.")
            target = self.get_entity(project, target_id, app_id, novel_id)
            if target is None:
                raise AppError("Relationship target not found in this novel.")
            relation, relation_data = self._relation_definition(spec, item.get("type"), entity_type, target, item.get("data") or {})
            for old_type, old_target, _ in prepared:
                if relation.type == old_type and target_id == old_target:
                    raise AppError("This relationship already exists.")
                if relation.unique_source and relation.type == old_type:
                    raise AppError(f"{relation.label} is already set for this entity.")
            prepared.append((relation, target_id, relation_data))
        with self.db.transaction() as tx:
            tx.execute("""INSERT INTO app_entities
              (id,project,app_id,entity_type,data,revision,created_at,updated_at,novel_id,chapter_id,deleted_at)
              VALUES (?,?,?,?,?,1,?,?,?,?,?)""",
              (entity_id, project, app_id, entity_type, _dump(data), now, now, novel_id, chapter_id, ""))
            for relation, target_id, relation_data in prepared:
                tx.execute("""INSERT INTO app_relations
                  (id,project,app_id,relation_type,source_id,target_id,relation_data,created_at,updated_at)
                  VALUES (?,?,?,?,?,?,?,?,?)""",
                  (_id("rel"), project, app_id, relation.type, entity_id, target_id,
                   _dump(relation_data), now, now))
        return self.get_entity(project, entity_id, app_id, novel_id)

    def update_entity(self, project: str, entity_id: str, values: dict[str, Any], *,
                      app_id: str = STORY.id, expected_revision: int | None = None,
                      novel_id: str = "", note: str = "") -> dict:
        if not isinstance(entity_id, str) or not isinstance(novel_id, str):
            raise AppError("Entity and novel ids must be text.")
        project = self.require_project(project)
        spec = get_app(app_id)
        current = self.get_entity(project, entity_id, app_id, novel_id)
        if current is None and not novel_id:
            current = self.get_entity(project, entity_id, app_id)
        if current is None:
            raise AppError("Entity not found in this novel.")
        if expected_revision is not None:
            if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
                raise AppError("expected_revision must be an integer.")
            if current["revision"] != expected_revision:
                raise AppError("This entity changed elsewhere. Reload it before saving.")
        if not isinstance(values, dict):
            raise AppError("Changes must be an object.")
        transport_chapter = values.get("chapter_id", current.get("chapter_id", ""))
        merged = dict(current["data"])
        merged.update({k: v for k, v in values.items() if k != "chapter_id"})
        data = validate_values(spec, current["entity_type"], merged)
        chapter_id = current.get("chapter_id", "")
        if "chapter_id" in values:
            requested = transport_chapter
            if not isinstance(requested, str):
                raise AppError("chapter_id must be text.")
            if requested and current["entity_type"] != "scene":
                raise AppError("Only scenes can be assigned to a chapter.")
            if requested:
                if self.get_chapter(project, requested, current["novel_id"]) is None:
                    raise AppError("Chapter not found in this novel.")
            elif current["entity_type"] == "scene":
                raise AppError("A scene needs a chapter.")
            chapter_id = requested
        with self.db.transaction() as tx:
            self._save_version_tx(tx, project, current["novel_id"], "entity", entity_id,
                                  current["entity_type"], current, note)
            changed = tx.execute("""UPDATE app_entities SET data=?,revision=revision+1,updated_at=?
              WHERE id=? AND project=? AND app_id=? AND revision=? AND deleted_at=''""",
              (_dump(data), _now(), entity_id, project, app_id, current["revision"])).rowcount
            if not changed:
                raise AppError("This entity changed elsewhere. Reload it before saving.")
            if chapter_id != current.get("chapter_id", ""):
                tx.execute("UPDATE app_entities SET chapter_id=? WHERE id=? AND project=? AND app_id=?",
                           (chapter_id, entity_id, project, app_id))
        return self.get_entity(project, entity_id, app_id, current["novel_id"])

    def delete_entity(self, project: str, entity_id: str, app_id: str = STORY.id,
                      novel_id: str = "", *, restore: bool = False) -> dict:
        project = self.require_project(project)
        get_app(app_id)
        current = self.get_entity(project, entity_id, app_id, novel_id, include_deleted=True)
        if current is None and not novel_id:
            current = self.get_entity(project, entity_id, app_id, include_deleted=True)
        if current is None:
            raise AppError("Entity not found in this novel.")
        now = _now()
        with self.db.transaction() as tx:
            if restore:
                event = tx.execute("SELECT id FROM app_trash WHERE project=? AND owner_type='entity' AND owner_id=? AND restored_at='' LIMIT 1",
                                   (project, entity_id)).fetchone()
                if event is None:
                    raise AppError("Entity is not in the trash.")
                tx.execute("UPDATE app_trash SET restored_at=? WHERE project=? AND owner_type='entity' AND owner_id=? AND restored_at=''",
                           (_now(), project, entity_id))
            else:
                if current.get("deleted_at"):
                    raise AppError("Entity is already in the trash.")
                tx.execute("INSERT INTO app_trash(id,project,novel_id,owner_type,owner_id,deleted_at) VALUES (?,?,?,?,?,?)",
                           (_id('trash'), project, current['novel_id'], 'entity', entity_id, now))
            tx.execute("UPDATE app_entities SET deleted_at=? WHERE id=? AND project=? AND app_id=?",
                       ('' if restore else now, entity_id, project, app_id))
        return self.get_entity(project, entity_id, app_id, current["novel_id"], include_deleted=True)

    def list_relations(self, project: str, app_id: str = STORY.id, entity_id: str = "",
                       novel_id: str = "") -> list[dict]:
        if not isinstance(entity_id, str) or not isinstance(novel_id, str):
            raise AppError("Entity and novel ids must be text.")
        project = self.require_project(project)
        get_app(app_id)
        sql = """SELECT r.* FROM app_relations r
                 JOIN app_entities s ON s.id=r.source_id AND s.project=r.project AND s.app_id=r.app_id
                 JOIN app_entities t ON t.id=r.target_id AND t.project=r.project AND t.app_id=r.app_id
                 WHERE r.project=? AND r.app_id=? AND s.deleted_at='' AND t.deleted_at=''"""
        args: list[Any] = [project, app_id]
        if novel_id:
            sql += " AND s.novel_id=? AND t.novel_id=?"
            args.extend([novel_id, novel_id])
        else:
            # Legacy callers receive only relations belonging to active novels.
            sql += " AND s.novel_id IN (SELECT id FROM novels WHERE project=? AND deleted_at='')"
            sql += " AND t.novel_id IN (SELECT id FROM novels WHERE project=? AND deleted_at='')"
            args.extend([project, project])
        if entity_id:
            sql += " AND (r.source_id=? OR r.target_id=?)"
            args.extend([entity_id, entity_id])
        sql += " ORDER BY r.relation_type,r.created_at,r.id"
        return [self._row(r) for r in self.db.read(sql, tuple(args))]

    def create_relation(self, project: str, app_id: str, relation_type: str,
                        source_id: str, target_id: str, values: dict[str, Any], *, novel_id: str = "") -> dict:
        if not isinstance(source_id, str) or not isinstance(target_id, str) or not isinstance(novel_id, str):
            raise AppError("Relationship ids must be text.")
        project = self.require_project(project)
        spec = get_app(app_id)
        source = self.get_entity(project, source_id, app_id, novel_id)
        target = self.get_entity(project, target_id, app_id, novel_id)
        if source is None and not novel_id:
            source = self.get_entity(project, source_id, app_id)
        if target is None and not novel_id:
            target = self.get_entity(project, target_id, app_id)
        if source is None or target is None:
            raise AppError("Both entities must exist in this novel.")
        if novel_id and (source["novel_id"] != novel_id or target["novel_id"] != novel_id):
            raise AppError("Relationships must stay within the selected novel.")
        if source["novel_id"] != target["novel_id"]:
            raise AppError("Relationships must stay within one novel.")
        relation, data = self._relation_definition(spec, relation_type, source["entity_type"], target, values)
        relation_id = _id("rel")
        now = _now()
        with self.db.transaction() as tx:
            rows = tx.execute("""SELECT * FROM app_relations WHERE project=? AND app_id=?
              AND relation_type=? AND source_id=?""", (project, app_id, relation.type, source_id)).fetchall()
            existing = [self._row(r) for r in rows]
            self._check_relation_pair(relation, source_id, target_id, existing)
            if relation.type == "scene_follows":
                chain_rows = tx.execute("""SELECT source_id,target_id FROM app_relations
                  WHERE project=? AND app_id=? AND relation_type='scene_follows'""", (project, app_id)).fetchall()
                follows = {r["source_id"]: r["target_id"] for r in chain_rows}
                current, seen = target_id, set()
                while current in follows and current not in seen:
                    if current == source_id:
                        raise AppError("Scene sequence cannot contain a cycle.")
                    seen.add(current)
                    current = follows[current]
                if current == source_id:
                    raise AppError("Scene sequence cannot contain a cycle.")
            tx.execute("""INSERT INTO app_relations
              (id,project,app_id,relation_type,source_id,target_id,relation_data,created_at,updated_at)
              VALUES (?,?,?,?,?,?,?,?,?)""",
              (relation_id, project, app_id, relation.type, source_id, target_id, _dump(data), now, now))
        rows = self.db.read("SELECT * FROM app_relations WHERE id=? AND project=? AND app_id=?",
                            (relation_id, project, app_id))
        return self._row(rows[0])

    def delete_relation(self, project: str, relation_id: str, app_id: str = STORY.id) -> None:
        if not isinstance(relation_id, str):
            raise AppError("Relationship id must be text.")
        project = self.require_project(project)
        get_app(app_id)
        with self.db.transaction() as tx:
            changed = tx.execute("DELETE FROM app_relations WHERE id=? AND project=? AND app_id=?",
                                 (relation_id, project, app_id)).rowcount
        if not changed:
            raise AppError("Relationship not found in this project.")

    # ----- novels and chapters ---------------------------------------------
    def _novel_row(self, row) -> dict:
        item = self._row(row)
        item.setdefault("data", {}).setdefault("status", "idea")
        return item

    def list_novels(self, project: str, include_deleted: bool = False) -> list[dict]:
        project = self.require_project(project)
        sql = "SELECT * FROM novels WHERE project=?"
        if not include_deleted:
            sql += " AND deleted_at=''"
        sql += " ORDER BY updated_at DESC,id"
        return [self._novel_row(r) for r in self.db.read(sql, (project,))]

    def get_novel(self, project: str, novel_id: str, include_deleted: bool = False) -> dict | None:
        project = self.require_project(project)
        if not isinstance(novel_id, str):
            raise AppError("Novel id must be text.")
        sql = "SELECT * FROM novels WHERE id=? AND project=?"
        if not include_deleted:
            sql += " AND deleted_at=''"
        rows = self.db.read(sql, (novel_id, project))
        return self._novel_row(rows[0]) if rows else None

    def default_novel(self, project: str) -> dict | None:
        # Legacy tools predate novel_id. Keep their original project novel
        # stable instead of silently switching to the most recently edited one.
        novels = self.list_novels(project)
        legacy_id = "legacy-" + project
        return next((n for n in novels if n["id"] == legacy_id),
                    min(novels, key=lambda n: (n["created_at"], n["id"])) if novels else None)

    def ensure_novel(self, project: str) -> dict:
        project = self.require_project(project)
        novel = self.default_novel(project)
        if novel:
            # Also repair a pre-migration/legacy project on first app use.
            entities = self.db.read("SELECT id FROM app_entities WHERE project=? AND app_id=? AND novel_id='' LIMIT 1",
                                    (project, STORY.id))
            if not entities:
                return novel
        return self.create_novel(project, {"title": "Standardroman"}, legacy=True)

    def create_novel(self, project: str, values: dict[str, Any], *, legacy: bool = False) -> dict:
        project = self.require_project(project)
        if not isinstance(values, dict):
            raise AppError("Novel data must be an object.")
        title = values.get("title", "")
        if not isinstance(title, str) or not title.strip():
            raise AppError("Novel title is required.")
        unknown = set(values) - ({"title"} | set(NOVEL_DEFAULTS))
        if unknown:
            raise AppError("Unknown novel field(s): " + ", ".join(sorted(unknown)))
        data = dict(NOVEL_DEFAULTS)
        if "target_words" in values:
            values = dict(values)
            values["target_words"] = _number_value(values["target_words"], "Target word count")
            if not isinstance(values["target_words"], int):
                raise AppError("Target word count must be an integer.")
        for key, value in values.items():
            if key == "title":
                continue
            if key == "status":
                if value not in NOVEL_STATUSES:
                    raise AppError("Choose a valid novel status.")
            if key == "target_words":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value > 100_000_000:
                    raise AppError("Target word count must be a non-negative number.")
                value = int(value)
            elif not isinstance(value, str) or len(value) > MAX_TEXT_CHARS:
                raise AppError(f"Invalid {key}.")
            data[key] = value
        if legacy and self.get_novel(project, "legacy-" + project, include_deleted=True) is not None:
            raise AppError("A legacy novel already exists for this project.")
        novel_id = "legacy-" + project if legacy else _id("novel")
        now = _now()
        with self.db.transaction() as tx:
            tx.execute("""INSERT INTO novels(id,project,title,data,revision,created_at,updated_at,deleted_at)
              VALUES (?,?,?,?,1,?,?,?)""", (novel_id, project, title.strip(), _dump(data), now, now, ""))
            if legacy:
                tx.execute("""INSERT OR IGNORE INTO chapters
                  (id,project,novel_id,title,data,revision,created_at,updated_at,deleted_at)
                  VALUES (?,?,?, ?, '{}',1,?,?,?)""",
                  ("legacy-chapter-" + project, project, novel_id, "Bestandsszenen", now, now, ""))
                tx.execute("UPDATE app_entities SET novel_id=?,chapter_id=CASE WHEN entity_type='scene' AND chapter_id='' THEN ? ELSE chapter_id END WHERE project=? AND app_id=? AND novel_id=''",
                           (novel_id, "legacy-chapter-" + project, project, STORY.id))
        return self.get_novel(project, novel_id)

    def update_novel(self, project: str, novel_id: str, values: dict[str, Any], *,
                     expected_revision: int | None = None, note: str = "") -> dict:
        if not isinstance(values, dict):
            raise AppError("Novel data must be an object.")
        current = self.get_novel(project, novel_id)
        if current is None:
            raise AppError("Novel not found.")
        self._check_revision(current, expected_revision)
        merged = dict(current["data"])
        merged.update({k: v for k, v in values.items() if k != "title"})
        if "target_words" in values:
            merged["target_words"] = _number_value(values["target_words"], "Target word count")
        title = values.get("title", current["title"])
        if not isinstance(title, str) or not title.strip():
            raise AppError("Novel title is required.")
        unknown = set(values) - ({"title"} | set(NOVEL_DEFAULTS))
        if unknown:
            raise AppError("Unknown novel field(s): " + ", ".join(sorted(unknown)))
        if merged.get("status") not in NOVEL_STATUSES:
            raise AppError("Choose a valid novel status.")
        if not isinstance(merged.get("target_words"), int) or merged["target_words"] < 0:
            raise AppError("Target word count must be a non-negative integer.")
        for key, value in merged.items():
            if key != "target_words" and (not isinstance(value, str) or len(value) > MAX_TEXT_CHARS):
                raise AppError(f"Invalid {key}.")
        with self.db.transaction() as tx:
            self._save_version_tx(tx, project, novel_id, "novel", novel_id, "", current, note)
            changed = tx.execute("""UPDATE novels SET title=?,data=?,revision=revision+1,updated_at=?
              WHERE id=? AND project=? AND revision=? AND deleted_at=''""",
              (title.strip(), _dump(merged), _now(), novel_id, project, current["revision"])).rowcount
            if not changed:
                raise AppError("This novel changed elsewhere. Reload before saving.")
        return self.get_novel(project, novel_id)

    def delete_novel(self, project: str, novel_id: str, *, restore: bool = False) -> dict:
        current = self.get_novel(project, novel_id, include_deleted=True)
        if current is None:
            raise AppError("Novel not found.")
        now = _now()
        with self.db.transaction() as tx:
            if restore:
                event = tx.execute("SELECT deleted_at FROM app_trash WHERE project=? AND novel_id=? AND owner_type='novel' AND owner_id=? AND restored_at='' ORDER BY deleted_at DESC LIMIT 1",
                                   (project, novel_id, novel_id)).fetchone()
                if event is None:
                    raise AppError("Novel is not in the trash.")
                deleted_at = event["deleted_at"]
                tx.execute("UPDATE app_trash SET restored_at=? WHERE project=? AND novel_id=? AND owner_type='novel' AND owner_id=? AND restored_at=''",
                           (_now(), project, novel_id, novel_id))
                tx.execute("UPDATE novels SET deleted_at='' WHERE id=? AND project=?", (novel_id, project))
                tx.execute("UPDATE chapters SET deleted_at='' WHERE novel_id=? AND project=? AND deleted_at=?", (novel_id, project, deleted_at))
                tx.execute("UPDATE app_entities SET deleted_at='' WHERE novel_id=? AND project=? AND deleted_at=?", (novel_id, project, deleted_at))
            else:
                if current.get("deleted_at"):
                    raise AppError("Novel is already in the trash.")
                tx.execute("INSERT INTO app_trash(id,project,novel_id,owner_type,owner_id,deleted_at) VALUES (?,?,?,'novel',?,?)",
                           (_id('trash'), project, novel_id, novel_id, now))
                tx.execute("UPDATE novels SET deleted_at=? WHERE id=? AND project=?", (now, novel_id, project))
                tx.execute("UPDATE chapters SET deleted_at=? WHERE novel_id=? AND project=? AND deleted_at=''", (now, novel_id, project))
                tx.execute("UPDATE app_entities SET deleted_at=? WHERE novel_id=? AND project=? AND deleted_at=''", (now, novel_id, project))
        return self.get_novel(project, novel_id, include_deleted=True)

    def reorder_chapters(self, project: str, novel_id: str, ordered_ids: list[str]) -> list[dict]:
        self.get_novel(project, novel_id)
        if not isinstance(ordered_ids, list) or len(ordered_ids) > 1000 or len(set(ordered_ids)) != len(ordered_ids):
            raise AppError("ordered_ids must be a list of unique chapter ids.")
        chapters = self.list_chapters(project, novel_id)
        by_id = {c["id"]: c for c in chapters}
        if set(ordered_ids) != set(by_id):
            raise AppError("ordered_ids must contain every chapter exactly once.")
        revisions = {cid: c["revision"] for cid, c in by_id.items()}
        with self.db.transaction() as tx:
            for index, chapter_id in enumerate(ordered_ids, 1):
                chapter = by_id[chapter_id]
                current = tx.execute("SELECT revision FROM chapters WHERE id=? AND project=? AND deleted_at=''", (chapter_id, project)).fetchone()
                if current is None or current["revision"] != revisions[chapter_id]:
                    raise AppError("A chapter changed elsewhere. Reload before reordering.")
                self._save_version_tx(tx, project, novel_id, "chapter", chapter_id, "", chapter, "Reordered chapters")
                data = dict(chapter["data"])
                data["order"] = index
                tx.execute("UPDATE chapters SET data=?,revision=revision+1,updated_at=? WHERE id=? AND project=? AND revision=?",
                           (_dump(data), _now(), chapter_id, project, chapter["revision"]))
        return self.list_chapters(project, novel_id)

    def reorder_scenes(self, project: str, novel_id: str, chapter_id: str, ordered_ids: list[str]) -> list[dict]:
        if self.get_chapter(project, chapter_id, novel_id) is None:
            raise AppError("Chapter not found in this novel.")
        if not isinstance(ordered_ids, list) or len(ordered_ids) > 10000 or len(set(ordered_ids)) != len(ordered_ids):
            raise AppError("ordered_ids must be a list of unique scene ids.")
        scenes = [e for e in self.list_entities(project, novel_id=novel_id, entity_type="scene") if e.get("chapter_id") == chapter_id]
        by_id = {e["id"]: e for e in scenes}
        if set(ordered_ids) != set(by_id):
            raise AppError("ordered_ids must contain every scene in the chapter exactly once.")
        revisions = {eid: e["revision"] for eid, e in by_id.items()}
        with self.db.transaction() as tx:
            for index, scene_id in enumerate(ordered_ids, 1):
                scene = by_id[scene_id]
                current = tx.execute("SELECT revision FROM app_entities WHERE id=? AND project=? AND deleted_at=''", (scene_id, project)).fetchone()
                if current is None or current["revision"] != revisions[scene_id]:
                    raise AppError("A scene changed elsewhere. Reload before reordering.")
                self._save_version_tx(tx, project, novel_id, "entity", scene_id, "scene", scene, "Reordered scenes")
                data = dict(scene["data"])
                data["order"] = index
                tx.execute("UPDATE app_entities SET data=?,revision=revision+1,updated_at=? WHERE id=? AND project=? AND revision=?",
                           (_dump(data), _now(), scene_id, project, scene["revision"]))
        return [e for e in self.list_entities(project, novel_id=novel_id, entity_type="scene") if e.get("chapter_id") == chapter_id]

    def list_trash(self, project: str, novel_id: str = "") -> list[dict]:
        project = self.require_project(project)
        sql = "SELECT * FROM app_trash WHERE project=? AND restored_at=''"
        args: list[Any] = [project]
        if novel_id:
            sql += " AND novel_id=?"
            args.append(novel_id)
        sql += " ORDER BY deleted_at DESC LIMIT 200"
        return [dict(r) for r in self.db.read(sql, tuple(args))]

    def list_chapters(self, project: str, novel_id: str, include_deleted: bool = False) -> list[dict]:
        novel = self.get_novel(project, novel_id, include_deleted=include_deleted)
        if novel is None:
            raise AppError("Novel not found.")
        sql = "SELECT * FROM chapters WHERE project=? AND novel_id=?"
        if not include_deleted:
            sql += " AND deleted_at=''"
        sql += " ORDER BY json_extract(data,'$.order'),title,id"
        result = []
        for row in self.db.read(sql, (project, novel_id)):
            chapter = self._row(row)
            merged = dict(CHAPTER_DEFAULTS)
            merged.update(chapter["data"])
            chapter["data"] = merged
            result.append(chapter)
        return result

    def get_chapter(self, project: str, chapter_id: str, novel_id: str = "", include_deleted: bool = False) -> dict | None:
        project = self.require_project(project)
        sql = "SELECT * FROM chapters WHERE id=? AND project=?"
        args: list[Any] = [chapter_id, project]
        if novel_id:
            sql += " AND novel_id=?"
            args.append(novel_id)
        if not include_deleted:
            sql += " AND deleted_at=''"
        rows = self.db.read(sql, tuple(args))
        return self._row(rows[0]) if rows else None

    def default_chapter(self, project: str, novel_id: str) -> dict:
        chapters = self.list_chapters(project, novel_id)
        if chapters:
            return chapters[0]
        return self.create_chapter(project, novel_id, {"title": "Kapitel 1", "order": 1})

    def create_chapter(self, project: str, novel_id: str, values: dict[str, Any]) -> dict:
        if self.get_novel(project, novel_id) is None:
            raise AppError("Novel not found.")
        if not isinstance(values, dict):
            raise AppError("Chapter data must be an object.")
        title = values.get("title", "")
        if not isinstance(title, str) or not title.strip():
            raise AppError("Chapter title is required.")
        unknown = set(values) - ({"title"} | set(CHAPTER_DEFAULTS))
        if unknown:
            raise AppError("Unknown chapter field(s): " + ", ".join(sorted(unknown)))
        data = dict(CHAPTER_DEFAULTS)
        data.update({k: v for k, v in values.items() if k != "title"})
        data["order"] = _number_value(data["order"], "Chapter order")
        if data["status"] not in ("outline", "draft", "revised", "published"):
            raise AppError("Choose a valid chapter status.")
        if not isinstance(data["order"], (int, float)) or isinstance(data["order"], bool):
            raise AppError("Chapter order must be a number.")
        for key in ("act", "summary"):
            if not isinstance(data[key], str) or len(data[key]) > MAX_TEXT_CHARS:
                raise AppError(f"Invalid {key}.")
        chapter_id = _id("chapter")
        now = _now()
        with self.db.transaction() as tx:
            tx.execute("""INSERT INTO chapters(id,project,novel_id,title,data,revision,created_at,updated_at,deleted_at)
              VALUES (?,?,?,?,?,1,?,?,?)""", (chapter_id, project, novel_id, title.strip(), _dump(data), now, now, ""))
        return self.get_chapter(project, chapter_id, novel_id)

    def update_chapter(self, project: str, chapter_id: str, values: dict[str, Any], *,
                       expected_revision: int | None = None, note: str = "") -> dict:
        current = self.get_chapter(project, chapter_id)
        if current is None:
            raise AppError("Chapter not found.")
        self._check_revision(current, expected_revision)
        if not isinstance(values, dict):
            raise AppError("Chapter data must be an object.")
        unknown = set(values) - ({"title"} | set(CHAPTER_DEFAULTS))
        if unknown:
            raise AppError("Unknown chapter field(s): " + ", ".join(sorted(unknown)))
        merged = dict(current["data"])
        merged.update({k: v for k, v in values.items() if k != "title"})
        if "order" in values:
            merged["order"] = _number_value(values["order"], "Chapter order")
        title = values.get("title", current["title"])
        if not isinstance(title, str) or not title.strip():
            raise AppError("Chapter title is required.")
        if merged.get("status") not in ("outline", "draft", "revised", "published"):
            raise AppError("Choose a valid chapter status.")
        if not isinstance(merged.get("order"), (int, float)) or isinstance(merged.get("order"), bool):
            raise AppError("Chapter order must be a number.")
        for key in ("act", "summary"):
            if not isinstance(merged[key], str) or len(merged[key]) > MAX_TEXT_CHARS:
                raise AppError(f"Invalid {key}.")
        with self.db.transaction() as tx:
            self._save_version_tx(tx, project, current["novel_id"], "chapter", chapter_id, "", current, note)
            changed = tx.execute("""UPDATE chapters SET title=?,data=?,revision=revision+1,updated_at=?
              WHERE id=? AND project=? AND revision=? AND deleted_at=''""",
              (title.strip(), _dump(merged), _now(), chapter_id, project, current["revision"])).rowcount
            if not changed:
                raise AppError("This chapter changed elsewhere. Reload before saving.")
        return self.get_chapter(project, chapter_id, current["novel_id"])

    def delete_chapter(self, project: str, chapter_id: str, *, restore: bool = False) -> dict:
        current = self.get_chapter(project, chapter_id, include_deleted=True)
        if current is None:
            raise AppError("Chapter not found.")
        now = _now()
        with self.db.transaction() as tx:
            if restore:
                event = tx.execute("SELECT deleted_at FROM app_trash WHERE project=? AND owner_type='chapter' AND owner_id=? AND restored_at='' ORDER BY deleted_at DESC LIMIT 1",
                                   (project, chapter_id)).fetchone()
                if event is None:
                    raise AppError("Chapter is not in the trash.")
                deleted_at = event["deleted_at"]
                tx.execute("UPDATE app_trash SET restored_at=? WHERE project=? AND owner_type='chapter' AND owner_id=? AND restored_at=''",
                           (_now(), project, chapter_id))
                tx.execute("UPDATE chapters SET deleted_at='' WHERE id=? AND project=?", (chapter_id, project))
                tx.execute("UPDATE app_entities SET deleted_at='' WHERE chapter_id=? AND project=? AND entity_type='scene' AND deleted_at=?",
                           (chapter_id, project, deleted_at))
            else:
                if current.get("deleted_at"):
                    raise AppError("Chapter is already in the trash.")
                tx.execute("INSERT INTO app_trash(id,project,novel_id,owner_type,owner_id,deleted_at) VALUES (?,?,?,'chapter',?,?)",
                           (_id('trash'), project, current['novel_id'], chapter_id, now))
                tx.execute("UPDATE chapters SET deleted_at=? WHERE id=? AND project=?", (now, chapter_id, project))
                tx.execute("UPDATE app_entities SET deleted_at=? WHERE chapter_id=? AND project=? AND entity_type='scene' AND deleted_at=''",
                           (now, chapter_id, project))
        return self.get_chapter(project, chapter_id, include_deleted=True)

    @staticmethod
    def _check_revision(current: dict, expected: int | None) -> None:
        if expected is not None:
            if isinstance(expected, bool) or not isinstance(expected, int):
                raise AppError("expected_revision must be an integer.")
            if current["revision"] != expected:
                raise AppError("This entry changed elsewhere. Reload it before saving.")

    def _save_version_tx(self, tx, project: str, novel_id: str, owner_type: str,
                         owner_id: str, entity_type: str, current: dict, note: str = "") -> None:
        if not isinstance(note, str) or len(note) > 500:
            raise AppError("Version note must be text of at most 500 characters.")
        tx.execute("""INSERT INTO app_versions
          (id,project,novel_id,owner_type,owner_id,entity_type,revision,data,meta,note,created_at)
          VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
          (_id("version"), project, novel_id, owner_type, owner_id, entity_type,
           current["revision"], _dump(current["data"]), _dump({"title": current.get("title", ""), "chapter_id": current.get("chapter_id", "")}),
           note, _now()))

    def list_versions(self, project: str, novel_id: str, owner_type: str = "", owner_id: str = "") -> list[dict]:
        self.get_novel(project, novel_id)
        sql = "SELECT * FROM app_versions WHERE project=? AND novel_id=?"
        args: list[Any] = [project, novel_id]
        if owner_type:
            sql += " AND owner_type=?"
            args.append(owner_type)
        if owner_id:
            sql += " AND owner_id=?"
            args.append(owner_id)
        sql += " ORDER BY created_at DESC,id DESC LIMIT 200"
        return [self._row(r) for r in self.db.read(sql, tuple(args))]

    def restore_version(self, project: str, version_id: str) -> dict:
        rows = self.db.read("SELECT * FROM app_versions WHERE id=? AND project=?", (version_id, project))
        if not rows:
            raise AppError("Version not found.")
        version = self._row(rows[0])
        owner_type, owner_id = version["owner_type"], version["owner_id"]
        if owner_type == "entity":
            values = dict(version["data"])
            chapter_id = version.get("meta", {}).get("chapter_id")
            if chapter_id and self.get_chapter(project, chapter_id, version["novel_id"]) is None:
                raise AppError("The chapter from this version no longer exists.")
            if chapter_id:
                values["chapter_id"] = chapter_id
            return self.update_entity(project, owner_id, values, novel_id=version["novel_id"],
                                      note=f"Restored version {version_id}")
        if owner_type == "novel":
            values = dict(version["data"])
            if version.get("meta", {}).get("title"):
                values["title"] = version["meta"]["title"]
            return self.update_novel(project, owner_id, values, note=f"Restored version {version_id}")
        if owner_type == "chapter":
            values = dict(version["data"])
            if version.get("meta", {}).get("title"):
                values["title"] = version["meta"]["title"]
            return self.update_chapter(project, owner_id, values, note=f"Restored version {version_id}")
        raise AppError("Unknown version owner.")

    # ----- manuscript, export and trash -------------------------------------
    def manuscript(self, project: str, novel_id: str) -> dict:
        novel = self.get_novel(project, novel_id)
        if novel is None:
            raise AppError("Novel not found.")
        chapters = self.list_chapters(project, novel_id)
        scenes = self.list_entities(project, novel_id=novel_id, entity_type="scene")
        text = manuscript(chapters, scenes)
        return {"novel": novel, "chapters": chapters, "scenes": scenes,
                "text": text, "word_count": word_count(text), "target_words": novel["data"].get("target_words", 0)}

    def export(self, project: str, app_id: str = STORY.id, novel_id: str = "") -> dict:
        spec = get_app(app_id)
        project = self.require_project(project)
        if novel_id:
            novels = [self.get_novel(project, novel_id)]
            if novels[0] is None:
                raise AppError("Novel not found.")
        else:
            novels = self.list_novels(project)
        result = {"format": "axiomant-story", "version": 2, "app": app_id,
                  "app_name": spec.name, "project": project, "exported_at": _now(),
                  "novels": [], "entities": [], "relations": []}
        for novel in novels:
            nid = novel["id"]
            result["novels"].append({"novel": novel, "chapters": self.list_chapters(project, nid)})
            entities = self.list_entities(project, app_id, novel_id=nid)
            result["entities"].extend(entities)
            result["relations"].extend(self.list_relations(project, app_id, novel_id=nid))
        if not novel_id:
            # Backwards-compatible top-level entity list for a single-novel project.
            result["entities"] = self.list_entities(project, app_id)
            result["relations"] = self.list_relations(project, app_id)
        return result

    def import_backup(self, project: str, payload: dict, *, replace: bool = False) -> dict:
        """Validate and import a version-2 backup without partial writes."""
        project = self.require_project(project)
        if not isinstance(payload, dict) or payload.get("format") != "axiomant-story" or payload.get("version") != 2:
            raise AppError("Unsupported story backup format.")
        novels, entities, relations = payload.get("novels"), payload.get("entities", []), payload.get("relations", [])
        if not isinstance(novels, list) or not isinstance(entities, list) or not isinstance(relations, list):
            raise AppError("Invalid story backup lists.")
        if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_JSON_BYTES:
            raise AppError("Backup is too large (maximum 2 MB).")
        if replace and self.list_novels(project):
            raise AppError("Replace requires an empty project.")
        existing_titles = {n["title"].casefold() for n in self.list_novels(project)}
        novel_map, chapter_map, entity_map = {}, {}, {}
        prepared_novels, prepared_chapters, prepared_entities, prepared_relations = [], [], [], []
        for item in novels:
            if not isinstance(item, dict) or not isinstance(item.get("novel"), dict) or not isinstance(item.get("chapters"), list):
                raise AppError("Invalid novel in backup.")
            n = item["novel"]
            title, old_nid = n.get("title"), n.get("id")
            if not isinstance(title, str) or not title.strip() or not isinstance(old_nid, str) or old_nid in novel_map:
                raise AppError("Invalid or duplicate novel in backup.")
            if title.strip().casefold() in existing_titles:
                raise AppError("A novel with this title already exists. Import into an empty project or rename it.")
            existing_titles.add(title.strip().casefold())
            data = dict(NOVEL_DEFAULTS)
            raw = n.get("data", {})
            if not isinstance(raw, dict):
                raise AppError("Invalid novel data in backup.")
            data.update({k: v for k, v in raw.items() if k in NOVEL_DEFAULTS})
            self._validate_novel_values(data)
            new_nid = _id("novel")
            novel_map[old_nid] = new_nid
            prepared_novels.append((new_nid, title.strip(), data))
            for c in item["chapters"]:
                if not isinstance(c, dict) or not isinstance(c.get("id"), str) or c["id"] in chapter_map:
                    raise AppError("Invalid or duplicate chapter in backup.")
                self._validate_chapter_values({"title": c.get("title"), **c.get("data", {})})
                cdata = dict(CHAPTER_DEFAULTS)
                cdata.update({k: v for k, v in c.get("data", {}).items() if k in CHAPTER_DEFAULTS})
                new_cid = _id("chapter")
                chapter_map[c["id"]] = new_cid
                prepared_chapters.append((new_cid, new_nid, c["title"].strip(), cdata))
        for e in entities:
            if not isinstance(e, dict):
                raise AppError("Invalid entity in backup.")
            et, old_eid, old_nid = e.get("entity_type"), e.get("id"), e.get("novel_id")
            if et not in STORY.entities or not isinstance(old_eid, str) or old_eid in entity_map or old_nid not in novel_map:
                raise AppError("Invalid entity scope or duplicate id in backup.")
            data = validate_values(STORY, et, e.get("data", {}))
            old_cid = e.get("chapter_id", "")
            if not isinstance(old_cid, str) or (old_cid and old_cid not in chapter_map) or (et == "scene" and not old_cid):
                raise AppError("Entity chapter not found in backup.")
            new_eid = _id("entity")
            entity_map[old_eid] = new_eid
            prepared_entities.append((new_eid, novel_map[old_nid], chapter_map.get(old_cid, ""), et, data))
        for r in relations:
            if not isinstance(r, dict) or r.get("source_id") not in entity_map or r.get("target_id") not in entity_map:
                raise AppError("Invalid relationship in backup.")
            source = next(e for e in prepared_entities if e[0] == entity_map[r["source_id"]])
            target = next(e for e in prepared_entities if e[0] == entity_map[r["target_id"]])
            if source[1] != target[1]:
                raise AppError("Relationship crosses novel boundaries.")
            relation, data = self._relation_definition(STORY, r.get("relation_type"), source[3], {"entity_type": target[3]}, r.get("data", {}))
            prepared_relations.append((relation.type, entity_map[r["source_id"]], entity_map[r["target_id"]], data))
        now = _now()
        with self.db.transaction() as tx:
            for nid, title, data in prepared_novels:
                tx.execute("""INSERT INTO novels(id,project,title,data,revision,created_at,updated_at,deleted_at)
                  VALUES (?,?,?,?,1,?,?,?)""", (nid, project, title, _dump(data), now, now, ""))
            for cid, nid, title, data in prepared_chapters:
                tx.execute("""INSERT INTO chapters(id,project,novel_id,title,data,revision,created_at,updated_at,deleted_at)
                  VALUES (?,?,?,?,?,1,?,?,?)""", (cid, project, nid, title, _dump(data), now, now, ""))
            for eid, nid, cid, et, data in prepared_entities:
                tx.execute("""INSERT INTO app_entities
                  (id,project,app_id,entity_type,data,revision,created_at,updated_at,novel_id,chapter_id,deleted_at)
                  VALUES (?,?,?,?,?,1,?,?,?,?,?)""", (eid, project, STORY.id, et, _dump(data), now, now, nid, cid, ""))
            for relation_type, source_id, target_id, data in prepared_relations:
                tx.execute("""INSERT INTO app_relations
                  (id,project,app_id,relation_type,source_id,target_id,relation_data,created_at,updated_at)
                  VALUES (?,?,?,?,?,?,?,?,?)""", (_id("rel"), project, STORY.id, relation_type, source_id, target_id, _dump(data), now, now))
        return {"novels": len(prepared_novels), "entities": len(prepared_entities)}

    # ----- AI draft proposals: generation never applies changes -------------
    def save_ai_draft(self, project: str, novel_id: str, kind: str, payload: dict) -> dict:
        if self.get_novel(project, novel_id) is None:
            raise AppError("Novel not found.")
        if kind not in ("briefing", "worldbuilding", "outline", "scene", "revise", "continuity"):
            raise AppError("Unknown AI draft kind.")
        _object(payload, "AI draft")
        draft_id = _id("aidraft")
        now = _now()
        with self.db.transaction() as tx:
            tx.execute("""INSERT INTO app_ai_drafts(id,project,novel_id,kind,payload,status,created_at,applied_at)
              VALUES (?,?,?,?,?,'pending',?,?)""", (draft_id, project, novel_id, kind, _dump(payload), now, ""))
        rows = self.db.read("SELECT * FROM app_ai_drafts WHERE id=? AND project=?", (draft_id, project))
        return self._row(rows[0])

    def list_ai_drafts(self, project: str, novel_id: str = "") -> list[dict]:
        project = self.require_project(project)
        sql = "SELECT * FROM app_ai_drafts WHERE project=?"
        args: list[Any] = [project]
        if novel_id:
            sql += " AND novel_id=?"
            args.append(novel_id)
        sql += " ORDER BY created_at DESC LIMIT 100"
        return [self._row(r) for r in self.db.read(sql, tuple(args))]

    def apply_ai_draft(self, project: str, draft_id: str, *, confirmed: bool = False) -> dict:
        if not confirmed:
            raise AppError("Explicit confirmation is required to apply an AI draft.")
        rows = self.db.read("SELECT * FROM app_ai_drafts WHERE id=? AND project=? AND status='pending'", (draft_id, project))
        if not rows:
            raise AppError("AI draft not found or already applied.")
        draft = self._row(rows[0])
        payload, nid, kind = draft["payload"], draft["novel_id"], draft["kind"]
        if self.get_novel(project, nid) is None:
            raise AppError("The novel for this draft no longer exists.")
        if kind == "briefing":
            allowed = {"title", "questions", *NOVEL_DEFAULTS}
            unknown = set(payload) - allowed
            if unknown:
                raise AppError("Briefing contains unknown fields: " + ", ".join(sorted(unknown)))
            # A briefing is a proposal for the existing novel, never a second novel.
            candidate = dict(payload)
            candidate.pop("questions", None)  # review questions are not novel metadata
            title = candidate.pop("title", self.get_novel(project, nid)["title"])
            if not isinstance(title, str) or not title.strip():
                raise AppError("Briefing title is required.")
            self._validate_novel_values(candidate)
            with self.db.transaction() as tx:
                self._claim_ai_draft_tx(tx, project, draft_id)
                current = self._novel_row(tx.execute("SELECT * FROM novels WHERE id=? AND project=? AND deleted_at=''", (nid, project)).fetchone())
                self._save_version_tx(tx, project, nid, "novel", nid, "", current, f"AI briefing {draft_id}")
                data = dict(current["data"])
                data.update(candidate)
                changed = tx.execute("UPDATE novels SET title=?,data=?,revision=revision+1,updated_at=? WHERE id=? AND project=? AND revision=?",
                           (title.strip(), _dump(data), _now(), nid, project, current["revision"])).rowcount
                if not changed:
                    raise AppError("The novel changed while the AI draft was being applied. Reload and try again.")
                tx.execute("UPDATE app_ai_drafts SET status='applied',applied_at=? WHERE id=? AND project=?",
                           (_now(), draft_id, project))
            return {"draft_id": draft_id, "updated": ["novel:" + nid]}
        if kind in ("revise", "continuity"):
            # These produce review material only. Applying revisions is an
            # explicit per-scene editor action, not a hidden mass update.
            if kind == "revise":
                revisions = payload.get("revisions", [])
                if not isinstance(revisions, list) or len(revisions) > 12:
                    raise AppError("Revision draft must contain at most 12 items.")
                for revision in revisions:
                    if not isinstance(revision, dict) or not isinstance(revision.get("id"), str) or not isinstance(revision.get("data"), dict):
                        raise AppError("Invalid revision in AI draft.")
                    entity = self.get_entity(project, revision["id"], novel_id=nid)
                    if entity is None or entity["entity_type"] != "scene":
                        raise AppError("Revision refers to an unknown scene.")
                    validate_values(STORY, "scene", {**entity["data"], **revision["data"]})
            with self.db.transaction() as tx:
                self._claim_ai_draft_tx(tx, project, draft_id)
                tx.execute("UPDATE app_ai_drafts SET status='reviewed',applied_at=? WHERE id=? AND project=?",
                           (_now(), draft_id, project))
            return {"draft_id": draft_id, "review_only": True,
                    "message": "Open the referenced scene and apply the reviewed changes manually."}
        if kind == "scene":
            scene = payload.get("scene")
            if not isinstance(scene, dict):
                raise AppError("Scene draft has no scene object.")
            chapter_id = payload.get("chapter_id", "")
            if not isinstance(chapter_id, str) or self.get_chapter(project, chapter_id, nid) is None:
                raise AppError("Scene draft chapter is invalid.")
            validate_values(STORY, "scene", scene)
            items = [("scene", chapter_id, scene)]
        elif kind in ("outline", "worldbuilding"):
            raw_items = payload.get("items", [])
            if not isinstance(raw_items, list) or len(raw_items) > 12:
                raise AppError("Draft must contain at most 12 items.")
            allowed = {"outline": {"chapter", "scene"}, "worldbuilding": {"world", "character", "location"}}[kind]
            items = []
            for item in raw_items:
                if not isinstance(item, dict) or item.get("entity_type") not in allowed or not isinstance(item.get("data"), dict):
                    raise AppError("Invalid item in AI draft.")
                et, data = item["entity_type"], item["data"]
                if et == "chapter":
                    self._validate_chapter_values(data)
                    items.append((et, "", data))
                else:
                    validate_values(STORY, et, data)
                    cid = item.get("chapter_id", "")
                    if et == "scene" and cid and (not isinstance(cid, str) or self.get_chapter(project, cid, nid) is None):
                        raise AppError("Every drafted scene needs a valid existing chapter.")
                    items.append((et, cid, data))
        else:
            raise AppError("Unknown AI draft kind.")
        with self.db.transaction() as tx:
            self._claim_ai_draft_tx(tx, project, draft_id)
            created = []
            for et, cid, data in items:
                now = _now()
                if et == "chapter":
                    entity_id = _id("chapter")
                    title = data["title"].strip()
                    cdata = dict(CHAPTER_DEFAULTS)
                    cdata.update({k: v for k, v in data.items() if k in CHAPTER_DEFAULTS})
                    tx.execute("""INSERT INTO chapters(id,project,novel_id,title,data,revision,created_at,updated_at,deleted_at)
                      VALUES (?,?,?,?,?,1,?,?,?)""", (entity_id, project, nid, title, _dump(cdata), now, now, ""))
                else:
                    entity_id = _id("entity")
                    if et == "scene" and not cid:
                        chapter = tx.execute("SELECT id FROM chapters WHERE project=? AND novel_id=? AND deleted_at='' ORDER BY json_extract(data,'$.order'),id LIMIT 1",
                                             (project, nid)).fetchone()
                        if chapter is None:
                            cid = _id("chapter")
                            tx.execute("""INSERT INTO chapters(id,project,novel_id,title,data,revision,created_at,updated_at,deleted_at)
                              VALUES (?,?,?,'Kapitel 1','{"order":1}',1,?,?,?)""", (cid, project, nid, now, now, ""))
                        else:
                            cid = chapter["id"]
                    tx.execute("""INSERT INTO app_entities
                      (id,project,app_id,entity_type,data,revision,created_at,updated_at,novel_id,chapter_id,deleted_at)
                      VALUES (?,?,?,?,?,1,?,?,?,?,?)""",
                      (entity_id, project, STORY.id, et, _dump(validate_values(STORY, et, data)), now, now, nid, cid, ""))
                created.append(entity_id)
            tx.execute("UPDATE app_ai_drafts SET status='applied',applied_at=? WHERE id=? AND project=?",
                       (_now(), draft_id, project))
        return {"draft_id": draft_id, "created": created}

    @staticmethod
    def _claim_ai_draft_tx(tx, project: str, draft_id: str) -> None:
        changed = tx.execute("UPDATE app_ai_drafts SET status='applying' WHERE id=? AND project=? AND status='pending'",
                             (draft_id, project)).rowcount
        if not changed:
            raise AppError("AI draft not found or already handled.")

    def _validate_novel_values(self, values: dict) -> None:
        if set(values) - set(NOVEL_DEFAULTS):
            raise AppError("Unknown novel field in AI draft.")
        data = dict(NOVEL_DEFAULTS)
        data.update(values)
        if data["status"] not in NOVEL_STATUSES:
            raise AppError("Invalid novel status in AI draft.")
        if isinstance(data["target_words"], bool) or not isinstance(data["target_words"], int) or data["target_words"] < 0:
            raise AppError("Invalid target word count in AI draft.")
        for key, value in data.items():
            if key != "target_words" and (not isinstance(value, str) or len(value) > MAX_TEXT_CHARS):
                raise AppError(f"Invalid {key} in AI draft.")

    @staticmethod
    def _validate_chapter_values(data: dict) -> None:
        title = data.get("title", "")
        if not isinstance(title, str) or not title.strip():
            raise AppError("Every drafted chapter needs a title.")
        if set(data) - ({"title"} | set(CHAPTER_DEFAULTS)):
            raise AppError("Unknown chapter field in AI draft.")
        values = dict(CHAPTER_DEFAULTS)
        values.update({k: v for k, v in data.items() if k in CHAPTER_DEFAULTS})
        if values["status"] not in ("outline", "draft", "revised", "published"):
            raise AppError("Invalid chapter status in AI draft.")
        if isinstance(values["order"], bool) or not isinstance(values["order"], (int, float)):
            raise AppError("Invalid chapter order in AI draft.")
        for key in ("act", "summary"):
            if not isinstance(values[key], str) or len(values[key]) > MAX_TEXT_CHARS:
                raise AppError(f"Invalid {key} in AI draft.")


    def discard_ai_draft(self, project: str, draft_id: str) -> None:
        with self.db.transaction() as tx:
            changed = tx.execute("UPDATE app_ai_drafts SET status='discarded' WHERE id=? AND project=? AND status='pending'",
                                 (draft_id, project)).rowcount
        if not changed:
            raise AppError("AI draft not found or already handled.")


def story_consistency(service: AppService, project: str, novel_id: str = "") -> dict:
    """Read-only structural checks; these are hints, not literary judgments."""
    if novel_id and service.get_novel(project, novel_id) is None:
        raise AppError("Novel not found.")
    novels = [service.get_novel(project, novel_id)] if novel_id else service.list_novels(project)
    issues = []
    total_entities = total_relations = 0
    for novel in novels:
        if novel is None:
            continue
        nid = novel["id"]
        entities = service.list_entities(project, novel_id=nid)
        links = service.list_relations(project, novel_id=nid)
        chapters = service.list_chapters(project, nid)
        total_entities += len(entities)
        total_relations += len(links)
        by_id = {e["id"]: e for e in entities}
        chapter_ids = {c["id"] for c in chapters}
        for entity in entities:
            kind, eid, data = entity["entity_type"], entity["id"], entity["data"]
            connected = [r for r in links if r["source_id"] == eid or r["target_id"] == eid]
            if kind == "character" and not any(r["relation_type"] == "character_in_world" and r["source_id"] == eid for r in connected):
                issues.append({"severity": "warning", "novel_id": nid, "entity_id": eid,
                               "message": f"Figure '{data.get('name')}' is not linked to a world."})
            if kind == "scene":
                if entity.get("chapter_id") not in chapter_ids:
                    issues.append({"severity": "error", "novel_id": nid, "entity_id": eid,
                                   "message": f"Scene '{data.get('name')}' has no valid chapter."})
                if not any(r["relation_type"] == "scene_in_world" and r["source_id"] == eid for r in connected):
                    issues.append({"severity": "warning", "novel_id": nid, "entity_id": eid,
                                   "message": f"Scene '{data.get('name')}' has no world."})
                if not any(r["relation_type"] == "scene_at_location" and r["source_id"] == eid for r in connected):
                    issues.append({"severity": "info", "novel_id": nid, "entity_id": eid,
                                   "message": f"Scene '{data.get('name')}' has no specific location."})
                if not any(r["relation_type"] == "scene_character" and r["source_id"] == eid for r in connected):
                    issues.append({"severity": "warning", "novel_id": nid, "entity_id": eid,
                                   "message": f"Scene '{data.get('name')}' has no figures."})
        for link in links:
            if link["source_id"] not in by_id or link["target_id"] not in by_id:
                issues.append({"severity": "error", "novel_id": nid, "entity_id": link["source_id"],
                               "message": f"Broken relationship {link['id']}."})
            if link["source_id"] == link["target_id"]:
                issues.append({"severity": "warning", "novel_id": nid, "entity_id": link["source_id"],
                               "message": f"Self-relationship {link['id']}."})
        scenes = [e for e in entities if e["entity_type"] == "scene"]
        orders: dict[Any, list[str]] = {}
        for scene in scenes:
            orders.setdefault((scene.get("chapter_id"), scene["data"].get("order", 0)), []).append(scene["id"])
        for (_, _), ids in orders.items():
            if len(ids) > 1:
                issues.append({"severity": "info", "novel_id": nid, "entity_id": ids[0],
                               "message": "Multiple scenes in one chapter have the same story order."})
        follows = {r["source_id"]: r["target_id"] for r in links if r["relation_type"] == "scene_follows"}
        for start in follows:
            seen, current = set(), start
            while current in follows and current not in seen:
                seen.add(current)
                current = follows[current]
            if current in seen:
                issues.append({"severity": "warning", "novel_id": nid, "entity_id": start,
                               "message": "Scene sequence contains a cycle."})
                break
        written = sum(word_count(e["data"].get("text", "")) for e in scenes)
        target = novel["data"].get("target_words", 0)
        if target and written < target * 0.5:
            issues.append({"severity": "info", "novel_id": nid,
                           "message": f"Manuscript has {written:,} of {target:,} target words."})
    return {"ok": not any(i["severity"] == "error" for i in issues),
            "entity_count": total_entities, "relation_count": total_relations, "issues": issues}
