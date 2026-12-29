"""Built-in, project-scoped applications and their validated persistence.

Applications are code shipped with Axiomant, not downloaded plugins.  The
registry contains metadata and validation rules; AppService is the only
persistence API used by the web controls and AI tools.  No model-supplied SQL
or application code is executed.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import re
import uuid
from typing import Any


MAX_JSON_BYTES = 100_000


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
    # True means at most one outgoing relation of this type per source entity.
    unique_source: bool = True


@dataclass(frozen=True)
class AppSpec:
    id: str
    name: str
    description: str
    version: int
    entities: dict[str, EntitySpec]
    relations: dict[str, RelationSpec]


def _text(label: str, *, required=False, multiline=False) -> Field:
    return Field("text", label, required, multiline)


def _choice(label: str, options: tuple[str, ...], default: str, *, required=False) -> Field:
    return Field("choice", label, required, options=options, default=default)


def _number(label: str, default: Any = "") -> Field:
    return Field("number", label, default=default)


STORY = AppSpec(
    id="story-engineering", name="Story Engineering", version=1,
    description="Worlds, characters, locations, relationships and scenes for one story project.",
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
            "status": _choice("Status", ("outline", "draft", "revised", "published"), "outline"),
            "order": _number("Story order", 0),
            "summary": _text("Summary", multiline=True),
            "goal": _text("Goal and conflict", multiline=True),
            "plot": _text("Plot", multiline=True),
            "outcome": _text("Outcome and consequences", multiline=True),
        }),
    },
    relations={
        "character_in_world": RelationSpec(
            "character_in_world", "World", "character", "world", {}),
        "location_in_world": RelationSpec(
            "location_in_world", "World", "location", "world", {}),
        "scene_in_world": RelationSpec(
            "scene_in_world", "World", "scene", "world", {}),
        "scene_at_location": RelationSpec(
            "scene_at_location", "Location", "scene", "location", {}),
        "scene_character": RelationSpec(
            "scene_character", "Character", "scene", "character", {
                "role_in_scene": _text("Role in this scene", multiline=True),
            }, unique_source=False),
        "character_relationship": RelationSpec(
            "character_relationship", "Relationship", "character", "character", {
                "kind": _choice("Relationship", ("family", "romance", "friend", "rival", "mentor", "other"), "other", required=True),
                "description": _text("Relationship and dynamics", multiline=True),
            }, unique_source=False),
        # Source scene follows target scene.  This direction is also used by
        # story_create_scene(precedes_id=...).
        "scene_follows": RelationSpec(
            "scene_follows", "Follows scene", "scene", "scene", {}),
    },
)

APPS: dict[str, AppSpec] = {STORY.id: STORY}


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
            "options": list(field.options), "default": field.default}


def apps_metadata() -> list[dict]:
    """JSON-safe registry description used by tools and native UI forms."""
    result = []
    for spec in APPS.values():
        entities = []
        for entity in spec.entities.values():
            fields = []
            for name, field in entity.fields.items():
                item = _field_metadata(name, field)
                fields.append(item)
            entities.append({"type": entity.type, "label": entity.label,
                             "singular": entity.singular, "title_field": entity.title_field,
                             "fields": fields})
        relations = []
        for relation in spec.relations.values():
            fields = []
            for name, field in relation.fields.items():
                item = _field_metadata(name, field)
                fields.append(item)
            relations.append({"type": relation.type, "label": relation.label,
                              "source": relation.source, "target": relation.target,
                              "unique_source": relation.unique_source, "fields": fields})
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
        raise AppError(f"{label} is too large (maximum 100 KB).")
    return value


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
        value = value.strip()
        if len(value) > 20_000:
            raise AppError(f"{field.label} is too long.")
        if field.type == "choice" and value not in field.options:
            raise AppError(f"Choose a valid {field.label.lower()}.")
        return value
    if field.type == "number":
        if isinstance(value, bool):
            raise AppError(f"{field.label} must be a number.")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise AppError(f"{field.label} must be a number.") from exc
        if not math.isfinite(number) or not (-1_000_000 <= number <= 1_000_000):
            raise AppError(f"{field.label} is out of range.")
        return int(number) if number.is_integer() else number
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


def _dump(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False)


class AppService:
    """Project-scoped CRUD with revision checks and atomic relation creation."""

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
        raw = item["relation_data"] if "relation_data" in item else item["data"]
        item["data"] = json.loads(raw)
        item.pop("relation_data", None)
        return item

    def list_entities(self, project: str, app_id: str = STORY.id, entity_type: str = "", query: str = "") -> list[dict]:
        if not isinstance(entity_type, str):
            raise AppError("Entity type must be text.")
        if not isinstance(query, str):
            raise AppError("Search query must be text.")
        project = self.require_project(project)
        spec = get_app(app_id)
        if entity_type and entity_type not in spec.entities:
            raise AppError("Unknown entity type for this application.")
        sql = "SELECT * FROM app_entities WHERE project=? AND app_id=?"
        args: list[Any] = [project, app_id]
        if entity_type:
            sql += " AND entity_type=?"
            args.append(entity_type)
        sql += " ORDER BY entity_type, updated_at DESC, id"
        rows = [self._row(row) for row in self.db.read(sql, tuple(args))]
        if query.strip():
            needle = query.strip().casefold()
            rows = [row for row in rows if needle in _dump(row["data"]).casefold()
                    or needle in row["id"].casefold()]
        return rows

    def get_entity(self, project: str, entity_id: str, app_id: str = STORY.id) -> dict | None:
        if not isinstance(entity_id, str):
            raise AppError("Entity id must be text.")
        project = self.require_project(project)
        get_app(app_id)
        rows = self.db.read("SELECT * FROM app_entities WHERE id=? AND project=? AND app_id=?",
                            (entity_id, project, app_id))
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
                      relations: list[dict] | None = None) -> dict:
        """Create an entity and outgoing relations in one transaction."""
        if not isinstance(entity_type, str):
            raise AppError("Entity type must be text.")
        project = self.require_project(project)
        spec = get_app(app_id)
        data = validate_values(spec, entity_type, values)
        if relations is None:
            relations = []
        if not isinstance(relations, list):
            raise AppError("Relations must be a list.")
        entity_id = uuid.uuid4().hex[:16]
        now = _now()
        prepared = []
        for item in relations:
            if not isinstance(item, dict) or set(item) - {"type", "target_id", "data"}:
                raise AppError("Each relation needs type, target_id and optional data.")
            target_id = item.get("target_id")
            if not isinstance(target_id, str) or not target_id.strip() or target_id == entity_id:
                raise AppError("Relationship target not found in this project.")
            target = self.get_entity(project, target_id, app_id)
            if target is None:
                raise AppError("Relationship target not found in this project.")
            relation, relation_data = self._relation_definition(
                spec, item.get("type"), entity_type, target, item.get("data") or {})
            for old_type, old_target, _ in prepared:
                if relation.type == old_type and target_id == old_target:
                    raise AppError("This relationship already exists.")
                if relation.unique_source and relation.type == old_type:
                    raise AppError(f"{relation.label} is already set for this entity.")
            prepared.append((relation, target_id, relation_data))
        with self.db.transaction() as tx:
            tx.execute("INSERT INTO app_entities(id,project,app_id,entity_type,data,revision,created_at,updated_at) VALUES(?,?,?,?,?,1,?,?)",
                       (entity_id, project, app_id, entity_type, _dump(data), now, now))
            for relation, target_id, relation_data in prepared:
                relation_id = uuid.uuid4().hex[:16]
                tx.execute("INSERT INTO app_relations(id,project,app_id,relation_type,source_id,target_id,relation_data,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                           (relation_id, project, app_id, relation.type, entity_id, target_id,
                            _dump(relation_data), now, now))
        return self.get_entity(project, entity_id, app_id)

    def update_entity(self, project: str, entity_id: str, values: dict[str, Any], *,
                      app_id: str = STORY.id, expected_revision: int | None = None) -> dict:
        if not isinstance(entity_id, str):
            raise AppError("Entity id must be text.")
        project = self.require_project(project)
        spec = get_app(app_id)
        current = self.get_entity(project, entity_id, app_id)
        if current is None:
            raise AppError("Entity not found in this project.")
        if expected_revision is not None:
            if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
                raise AppError("expected_revision must be an integer.")
            if current["revision"] != expected_revision:
                raise AppError("This entity changed elsewhere. Reload it before saving.")
        if not isinstance(values, dict):
            raise AppError("Changes must be an object.")
        merged = dict(current["data"])
        merged.update(values)
        data = validate_values(spec, current["entity_type"], merged)
        # Always use the read revision in the UPDATE, even for AI calls that
        # did not supply one, so a concurrent edit is never silently lost.
        with self.db.transaction() as tx:
            changed = tx.execute("UPDATE app_entities SET data=?,revision=revision+1,updated_at=? WHERE id=? AND project=? AND app_id=? AND revision=?",
                                 (_dump(data), _now(), entity_id, project, app_id,
                                  current["revision"])).rowcount
            if not changed:
                raise AppError("This entity changed elsewhere. Reload it before saving.")
        return self.get_entity(project, entity_id, app_id)

    def delete_entity(self, project: str, entity_id: str, app_id: str = STORY.id) -> dict:
        if not isinstance(entity_id, str):
            raise AppError("Entity id must be text.")
        project = self.require_project(project)
        get_app(app_id)
        current = self.get_entity(project, entity_id, app_id)
        if current is None:
            raise AppError("Entity not found in this project.")
        with self.db.transaction() as tx:
            tx.execute("DELETE FROM app_relations WHERE project=? AND app_id=? AND (source_id=? OR target_id=?)",
                       (project, app_id, entity_id, entity_id))
            tx.execute("DELETE FROM app_entities WHERE id=? AND project=? AND app_id=?",
                       (entity_id, project, app_id))
        return current

    def list_relations(self, project: str, app_id: str = STORY.id, entity_id: str = "") -> list[dict]:
        if not isinstance(entity_id, str):
            raise AppError("Entity id must be text.")
        project = self.require_project(project)
        get_app(app_id)
        sql = "SELECT * FROM app_relations WHERE project=? AND app_id=?"
        args: list[Any] = [project, app_id]
        if entity_id:
            sql += " AND (source_id=? OR target_id=?)"
            args.extend([entity_id, entity_id])
        sql += " ORDER BY relation_type, created_at, id"
        return [self._row(row) for row in self.db.read(sql, tuple(args))]

    def create_relation(self, project: str, app_id: str, relation_type: str,
                        source_id: str, target_id: str, values: dict[str, Any]) -> dict:
        if not isinstance(source_id, str) or not isinstance(target_id, str):
            raise AppError("Relationship entity ids must be text.")
        project = self.require_project(project)
        spec = get_app(app_id)
        source = self.get_entity(project, source_id, app_id)
        target = self.get_entity(project, target_id, app_id)
        if source is None or target is None:
            raise AppError("Both entities must exist in this project.")
        relation, data = self._relation_definition(spec, relation_type, source["entity_type"], target, values)
        relation_id = uuid.uuid4().hex[:16]
        now = _now()
        with self.db.transaction() as tx:
            # BEGIN IMMEDIATE serializes the check and insert across web and AI
            # writers, so two concurrent links cannot both pass validation.
            rows = tx.execute("SELECT * FROM app_relations WHERE project=? AND app_id=? AND relation_type=? AND source_id=?",
                              (project, app_id, relation.type, source_id)).fetchall()
            existing = [self._row(row) for row in rows]
            self._check_relation_pair(relation, source_id, target_id, existing)
            if relation.type == 'scene_follows':
                # A scene may follow only one previous scene.  Walk the target's
                # chain before inserting so a new link cannot create a cycle.
                chain_rows = tx.execute("SELECT source_id,target_id FROM app_relations WHERE project=? AND app_id=? AND relation_type='scene_follows'",
                                        (project, app_id)).fetchall()
                follows = {row['source_id']: row['target_id'] for row in chain_rows}
                current, seen = target_id, set()
                while current in follows and current not in seen:
                    if current == source_id:
                        raise AppError('Scene sequence cannot contain a cycle.')
                    seen.add(current)
                    current = follows[current]
                if current == source_id:
                    raise AppError('Scene sequence cannot contain a cycle.')
            tx.execute("INSERT INTO app_relations(id,project,app_id,relation_type,source_id,target_id,relation_data,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (relation_id, project, app_id, relation.type, source_id, target_id,
                        _dump(data), now, now))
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

    def export(self, project: str, app_id: str = STORY.id) -> dict:
        spec = get_app(app_id)
        project = self.require_project(project)
        return {"app": app_id, "app_name": spec.name, "version": spec.version,
                "project": project, "exported_at": _now(),
                "entities": self.list_entities(project, app_id),
                "relations": self.list_relations(project, app_id)}


def story_consistency(service: AppService, project: str) -> dict:
    """Read-only checks for missing links, broken references and bad sequences."""
    entities = service.list_entities(project)
    links = service.list_relations(project)
    by_id = {e["id"]: e for e in entities}
    issues = []
    for entity in entities:
        kind, eid, data = entity["entity_type"], entity["id"], entity["data"]
        connected = [r for r in links if r["source_id"] == eid or r["target_id"] == eid]
        if kind == "character" and not any(r["relation_type"] == "character_in_world" and r["source_id"] == eid for r in connected):
            issues.append({"severity": "warning", "entity_id": eid,
                           "message": f"Character '{data.get('name')}' is not linked to a world."})
        if kind == "scene":
            if not any(r["relation_type"] == "scene_in_world" and r["source_id"] == eid for r in connected):
                issues.append({"severity": "warning", "entity_id": eid,
                               "message": f"Scene '{data.get('name')}' has no world."})
            if not any(r["relation_type"] == "scene_at_location" and r["source_id"] == eid for r in connected):
                issues.append({"severity": "info", "entity_id": eid,
                               "message": f"Scene '{data.get('name')}' has no specific location."})
            if not any(r["relation_type"] == "scene_character" and r["source_id"] == eid for r in connected):
                issues.append({"severity": "warning", "entity_id": eid,
                               "message": f"Scene '{data.get('name')}' has no characters."})
    for link in links:
        if link["source_id"] not in by_id or link["target_id"] not in by_id:
            issues.append({"severity": "error", "entity_id": link["source_id"],
                           "message": f"Broken relationship {link['id']}."})
        if link["source_id"] == link["target_id"]:
            issues.append({"severity": "warning", "entity_id": link["source_id"],
                           "message": f"Self-relationship {link['id']}."})
    scenes = [e for e in entities if e["entity_type"] == "scene"]
    orders: dict[Any, list[str]] = {}
    for scene in scenes:
        orders.setdefault(scene["data"].get("order", 0), []).append(scene["id"])
    for order, ids in orders.items():
        if len(ids) > 1:
            issues.append({"severity": "info", "entity_id": ids[0],
                           "message": f"Multiple scenes have story order {order}."})
    # Detect cycles in the explicit scene_follows chain.
    follows = {r["source_id"]: r["target_id"] for r in links if r["relation_type"] == "scene_follows"}
    for start in follows:
        seen = set()
        current = start
        while current in follows and current not in seen:
            seen.add(current)
            current = follows[current]
        if current in seen:
            issues.append({"severity": "warning", "entity_id": start,
                           "message": "Scene sequence contains a cycle."})
            break
    return {"ok": not any(i["severity"] == "error" for i in issues),
            "entity_count": len(entities), "relation_count": len(links), "issues": issues}
