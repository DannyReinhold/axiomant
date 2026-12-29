"""Authenticated web actions for built-in embedded applications."""
from __future__ import annotations

from .apps import AppError, AppService, STORY, apps_metadata, get_app, story_consistency


def _scope(ws, body: dict) -> tuple[str, AppService]:
    project = str(body.get("project") or "").strip()
    if body.get("id") and not project:
        project = ws.chat(str(body["id"])).project
    service = AppService(ws.store.db)
    # AppService validates both syntax and that this is a known project.
    project = service.require_project(project)
    return project, service


def app_actions(ws, body: dict) -> dict:
    if not isinstance(body, dict):
        raise AppError("Invalid app request.")
    action = str(body.get("action") or "")
    project, service = _scope(ws, body)
    app_id = str(body.get("app") or STORY.id)
    get_app(app_id)
    if action == "list":
        return {"apps": apps_metadata(), "project": project}
    if action == "overview":
        entities = service.list_entities(project, app_id)
        relations = service.list_relations(project, app_id)
        spec = get_app(app_id)
        return {"app": {"id": spec.id, "name": spec.name, "description": spec.description,
                        "version": spec.version},
                "entities": entities, "relations": relations,
                "consistency": story_consistency(service, project) if app_id == STORY.id else {}}
    if action == "entity":
        entity_id = str(body.get("entity_id") or "")
        entity = service.get_entity(project, entity_id, app_id)
        if entity is None:
            raise AppError("Entity not found in this project.")
        return {"entity": entity, "relations": service.list_relations(project, app_id, entity_id)}
    if action == "create":
        entity = service.create_entity(project, app_id, str(body.get("entity_type") or ""),
                                       body.get("data") or {}, body.get("relations") or [])
        return {"entity": entity}
    if action == "update":
        entity = service.update_entity(project, str(body.get("entity_id") or ""),
                                       body.get("data") or {}, app_id=app_id,
                                       expected_revision=body.get("expected_revision"))
        return {"entity": entity}
    if action == "delete":
        # The browser asks explicitly before calling this action.  Keep a
        # second confirmation argument so an accidental API call cannot delete.
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to delete.")
        entity = service.delete_entity(project, str(body.get("entity_id") or ""), app_id)
        return {"deleted": entity["id"]}
    if action == "link":
        relation = service.create_relation(project, app_id, str(body.get("type") or ""),
                                           str(body.get("source_id") or ""),
                                           str(body.get("target_id") or ""), body.get("data") or {})
        return {"relation": relation}
    if action == "unlink":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to delete a relationship.")
        service.delete_relation(project, str(body.get("relation_id") or ""), app_id)
        return {"ok": True}
    if action == "consistency":
        if app_id != STORY.id:
            raise AppError("No consistency workflow for this application.")
        return {"consistency": story_consistency(service, project)}
    if action == "export":
        return {"export": service.export(project, app_id)}
    raise AppError("Unknown app action.")
