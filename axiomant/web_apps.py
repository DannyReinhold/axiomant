"""Authenticated web actions for Story Engineering and its novel workshop."""
from __future__ import annotations

import base64
import json
import re

from .apps import AppError, AppService, STORY, apps_metadata, get_app, story_consistency
from . import novel_export


def _scope(ws, body: dict) -> tuple[str, AppService]:
    if not isinstance(body, dict) or not isinstance(body.get("project", ""), str):
        raise AppError("Project scope must be text.")
    project = body.get("project", "").strip()
    if body.get("id") and not project:
        if not isinstance(body["id"], str):
            raise AppError("Chat id must be text.")
        project = ws.chat(body["id"]).project
    service = AppService(ws.store.db)
    project = service.require_project(project)
    return project, service


def _text(body: dict, key: str, default: str = "") -> str:
    value = body.get(key, default)
    if not isinstance(value, str):
        raise AppError(f"{key} must be text.")
    return value


def _data(body: dict, key: str = "data") -> dict:
    value = body.get(key) or {}
    if not isinstance(value, dict):
        raise AppError(f"{key} must be an object.")
    return value


def _novel(service: AppService, project: str, body: dict) -> dict:
    novel_id = _text(body, "novel_id")
    if not novel_id:
        return service.ensure_novel(project)
    novel = service.get_novel(project, novel_id)
    if novel is None:
        raise AppError("Novel not found in this project.")
    return novel


def _ai_client(ws):
    # Reuse the configured workspace client; generation is explicit and never
    # automatically writes to the manuscript.
    if ws.client is None:
        raise AppError("No language model is configured for AI drafts.")
    return ws.client


def _generate(ws, system: str, user: str, max_tokens: int = 3500) -> str:
    from .llm import LLMError
    client = _ai_client(ws)
    parts = []
    try:
        for kind, payload in client.stream_chat(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                max_tokens=max_tokens):
            if kind == "content":
                parts.append(payload)
            elif kind == "tool_calls":
                raise AppError("The model returned tools instead of a draft. Please retry.")
    except LLMError as exc:
        raise AppError(f"AI generation failed: {exc}") from exc
    text = "".join(parts).strip()
    if not text:
        raise AppError("The model returned an empty draft.")
    return text


def _json_object(text: str) -> dict:
    start = text.find("{")
    if start < 0:
        raise AppError("The AI draft did not contain a JSON object.")
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
    except (ValueError, RecursionError) as exc:
        raise AppError("The AI draft contains invalid JSON. Please retry.") from exc
    if not isinstance(value, dict):
        raise AppError("The AI draft must be a JSON object.")
    return value


def _ai_prompt(service: AppService, project: str, novel: dict, kind: str, instruction: str) -> str:
    chapters = service.list_chapters(project, novel["id"])
    entities = service.list_entities(project, novel_id=novel["id"])
    # Bound context.  Full manuscripts stay in the editor and are never sent
    # wholesale to the model for a small structural request.
    compact = []
    for entity in entities[:80]:
        data = dict(entity["data"])
        if entity["entity_type"] == "scene":
            data["text"] = data.get("text", "")[:1200]
        compact.append({"id": entity["id"], "type": entity["entity_type"],
                        "chapter_id": entity.get("chapter_id", ""), "data": data})
    return json.dumps({
        "instruction": instruction[:12000], "novel": {"title": novel["title"], "data": novel["data"]},
        "chapters": [{"id": c["id"], "title": c["title"], "data": c["data"]} for c in chapters[:100]],
        "entities": compact,
    }, ensure_ascii=False)


def _generate_draft(ws, service: AppService, project: str, novel: dict, kind: str, instruction: str) -> dict:
    if kind == "scene":
        system = ("You are a careful novel writing assistant. Return ONLY one JSON object with keys "
                  "scene (object) and chapter_id (string). scene needs name, status, order, summary, goal, "
                  "plot, outcome, pov and text. Write a substantial original prose scene as an editable draft. "
                  "Do not include markdown fences or commentary. Never claim to have saved anything.")
    elif kind == "outline":
        system = ("You are a novel outline assistant. Return ONLY JSON: {items:[...]}. Each item has "
                  "entity_type chapter or scene and data with the fields required by Story Engineering. "
                  "Create a coherent bounded outline, at most 12 items. No prose outside JSON.")
    elif kind == "worldbuilding":
        system = ("You are a worldbuilding assistant. Return ONLY JSON: {items:[...]}. Each item has "
                  "entity_type world, character or location and data with the fields required by Story "
                  "Engineering. At most 12 items. No prose outside JSON.")
    elif kind == "revise":
        system = ("You are an editing assistant. Return ONLY JSON: {revisions:[{id, data}]}. Include only "
                  "the scene id and changed fields. Never invent unrelated changes. No markdown fences.")
    elif kind == "continuity":
        system = ("You are a continuity reviewer. Return ONLY JSON: {issues:[{severity,message,entity_id?}]}. "
                  "Report concrete structural or continuity hints, not literary judgments. No markdown fences.")
    else:
        system = ("You are a novel briefing assistant. Return ONLY JSON with title, synopsis, genre, theme, "
                  "tone, pov, tense and a concise list of questions. No markdown fences.")
    prompt = _ai_prompt(service, project, novel, kind, instruction)
    return _json_object(_generate(ws, system, prompt))


def app_actions(ws, body: dict) -> dict:
    if not isinstance(body, dict):
        raise AppError("Invalid app request.")
    action = str(body.get("action") or "")
    project, service = _scope(ws, body)
    app_id = body.get("app") or STORY.id
    if not isinstance(app_id, str):
        raise AppError("Application id must be text.")
    get_app(app_id)
    if action == "list":
        return {"apps": apps_metadata(), "project": project}
    if action == "overview":
        novel = _novel(service, project, body)
        nid = novel["id"]
        entities = service.list_entities(project, app_id, novel_id=nid)
        relations = service.list_relations(project, app_id, novel_id=nid)
        spec = get_app(app_id)
        return {"app": {"id": spec.id, "name": spec.name, "description": spec.description, "version": spec.version},
                "novels": service.list_novels(project), "novel": novel,
                "chapters": service.list_chapters(project, nid), "entities": entities, "relations": relations,
                "versions": service.list_versions(project, nid),
                "trash": {"novels": service.list_novels(project, include_deleted=True),
                          "chapters": service.list_chapters(project, nid, include_deleted=True),
                          "entities": service.list_entities(project, app_id, novel_id=nid, include_deleted=True),
                          "events": service.list_trash(project, nid)},
                "ai_drafts": service.list_ai_drafts(project, nid),
                "consistency": story_consistency(service, project, nid)}
    if action == "novel_create":
        novel = service.create_novel(project, _data(body))
        return {"novel": novel}
    if action == "novel_update":
        novel = _novel(service, project, body)
        return {"novel": service.update_novel(project, novel["id"], _data(body),
                                              expected_revision=body.get("expected_revision"),
                                              note=_text(body, "note"))}
    if action == "novel_delete":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to delete a novel.")
        novel = _novel(service, project, body)
        return {"novel": service.delete_novel(project, novel["id"])}
    if action == "novel_restore":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to restore a novel.")
        novel = service.get_novel(project, _text(body, "novel_id"), include_deleted=True)
        if novel is None:
            raise AppError("Novel not found.")
        return {"novel": service.delete_novel(project, novel["id"], restore=True)}
    if action == "chapter_create":
        novel = _novel(service, project, body)
        return {"chapter": service.create_chapter(project, novel["id"], _data(body))}
    if action == "chapter_update":
        novel = _novel(service, project, body)
        chapter = service.get_chapter(project, _text(body, "chapter_id"), novel["id"])
        if chapter is None:
            raise AppError("Chapter not found in this novel.")
        return {"chapter": service.update_chapter(project, chapter["id"], _data(body),
                                                  expected_revision=body.get("expected_revision"),
                                                  note=_text(body, "note"))}
    if action == "chapter_delete":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to delete a chapter.")
        novel = _novel(service, project, body)
        chapter = service.get_chapter(project, _text(body, "chapter_id"), novel["id"], include_deleted=True)
        if chapter is None:
            raise AppError("Chapter not found.")
        return {"chapter": service.delete_chapter(project, chapter["id"])}
    if action == "chapter_restore":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to restore a chapter.")
        novel = _novel(service, project, body)
        chapter = service.get_chapter(project, _text(body, "chapter_id"), novel["id"], include_deleted=True)
        if chapter is None:
            raise AppError("Chapter not found.")
        return {"chapter": service.delete_chapter(project, chapter["id"], restore=True)}
    if action == "chapters_reorder":
        novel = _novel(service, project, body)
        ordered = body.get("ordered_ids")
        if not isinstance(ordered, list) or not all(isinstance(x, str) for x in ordered):
            raise AppError("ordered_ids must be a list of strings.")
        return {"chapters": service.reorder_chapters(project, novel["id"], ordered)}
    if action == "scenes_reorder":
        novel = _novel(service, project, body)
        ordered = body.get("ordered_ids")
        if not isinstance(ordered, list) or not all(isinstance(x, str) for x in ordered):
            raise AppError("ordered_ids must be a list of strings.")
        return {"scenes": service.reorder_scenes(project, novel["id"], _text(body, "chapter_id"), ordered)}
    if action == "manuscript":
        novel = _novel(service, project, body)
        return service.manuscript(project, novel["id"])
    if action == "entity":
        novel = _novel(service, project, body)
        entity_id = _text(body, "entity_id")
        entity = service.get_entity(project, entity_id, app_id, novel["id"])
        if entity is None:
            raise AppError("Entity not found in this novel.")
        return {"entity": entity, "relations": service.list_relations(project, app_id, entity_id, novel["id"])}
    if action == "create":
        novel = _novel(service, project, body)
        entity = service.create_entity(project, app_id, _text(body, "entity_type"), _data(body),
                                       body.get("relations") or [], novel_id=novel["id"],
                                       chapter_id=_text(body, "chapter_id"))
        return {"entity": entity}
    if action == "update":
        novel = _novel(service, project, body)
        entity_id = _text(body, "entity_id")
        entity = service.get_entity(project, entity_id, app_id, novel["id"])
        if entity is None:
            raise AppError("Entity not found in this novel.")
        data = _data(body)
        chapter_id = data.pop("chapter_id", body.get("chapter_id"))
        if chapter_id is not None and not isinstance(chapter_id, str):
            raise AppError("chapter_id must be text.")
        if chapter_id is not None:
            data["chapter_id"] = chapter_id
        return {"entity": service.update_entity(project, entity_id, data, app_id=app_id,
                                                expected_revision=body.get("expected_revision"),
                                                novel_id=novel["id"], note=_text(body, "note"))}
    if action == "delete":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to delete.")
        novel = _novel(service, project, body)
        entity_id = _text(body, "entity_id")
        entity = service.get_entity(project, entity_id, app_id, novel["id"], include_deleted=True)
        if entity is None:
            raise AppError("Entity not found in this novel.")
        entity = service.delete_entity(project, entity_id, app_id, novel["id"])
        return {"deleted": entity["id"]}
    if action == "restore":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to restore.")
        novel = _novel(service, project, body)
        entity = service.get_entity(project, _text(body, "entity_id"), app_id, novel["id"], include_deleted=True)
        if entity is None:
            raise AppError("Entity not found in this novel.")
        return {"entity": service.delete_entity(project, entity["id"], app_id, entity["novel_id"], restore=True)}
    if action == "link":
        novel = _novel(service, project, body)
        relation = service.create_relation(project, app_id, _text(body, "type"), _text(body, "source_id"),
                                           _text(body, "target_id"), _data(body), novel_id=novel["id"])
        return {"relation": relation}
    if action == "unlink":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to delete a relationship.")
        novel = _novel(service, project, body)
        relation_id = _text(body, "relation_id")
        if not any(r["id"] == relation_id for r in service.list_relations(project, novel_id=novel["id"])):
            raise AppError("Relationship not found in this novel.")
        service.delete_relation(project, relation_id, app_id)
        return {"ok": True}
    if action == "versions":
        novel = _novel(service, project, body)
        return {"versions": service.list_versions(project, novel["id"], _text(body, "owner_type"),
                                                  _text(body, "owner_id"))}
    if action == "restore_version":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to restore a version.")
        novel = _novel(service, project, body)
        version_id = _text(body, "version_id")
        rows = service.db.read("SELECT novel_id FROM app_versions WHERE id=? AND project=?", (version_id, project))
        if not rows or rows[0]["novel_id"] != novel["id"]:
            raise AppError("Version not found in this novel.")
        return {"entity": service.restore_version(project, version_id)}
    if action == "consistency":
        novel = _novel(service, project, body)
        return {"consistency": story_consistency(service, project, novel["id"])}
    if action == "export":
        novel = _novel(service, project, body)
        kind = _text(body, "format", "json")
        if kind == "json":
            return {"export": service.export(project, app_id, novel["id"])}
        content, mime, extension = novel_export.export_novel(service, project, novel["id"], kind)
        if isinstance(content, str):
            content = content.encode("utf-8")
        safe_title = re.sub(r"[^\w .()\[\]-]", "_", novel["title"])[:100].strip() or "roman"
        return {"download": {"content": base64.b64encode(content).decode("ascii"), "media_type": mime,
                             "filename": safe_title + extension}}
    if action == "import":
        payload = body.get("backup")
        if not isinstance(payload, dict):
            raise AppError("backup must be an object.")
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to import a backup.")
        return service.import_backup(project, payload)
    if action == "ai_generate":
        novel = _novel(service, project, body)
        kind = _text(body, "kind")
        if kind not in ("briefing", "worldbuilding", "outline", "scene", "revise", "continuity"):
            raise AppError("Unknown AI draft kind.")
        instruction = _text(body, "instruction")
        if not instruction.strip():
            raise AppError("An AI instruction is required.")
        payload = _generate_draft(ws, service, project, novel, kind, instruction)
        draft = service.save_ai_draft(project, novel["id"], kind, payload)
        return {"draft": draft}
    if action == "ai_drafts":
        novel = _novel(service, project, body)
        return {"drafts": service.list_ai_drafts(project, novel["id"])}
    if action == "ai_apply":
        if body.get("confirm") is not True:
            raise AppError("Explicit confirmation is required to apply an AI draft.")
        novel = _novel(service, project, body)
        rows = service.db.read("SELECT novel_id FROM app_ai_drafts WHERE id=? AND project=?", (_text(body, "draft_id"), project))
        if not rows or rows[0]["novel_id"] != novel["id"]:
            raise AppError("AI draft not found in this novel.")
        return service.apply_ai_draft(project, _text(body, "draft_id"), confirmed=True)
    if action == "ai_discard":
        novel = _novel(service, project, body)
        rows = service.db.read("SELECT novel_id FROM app_ai_drafts WHERE id=? AND project=?", (_text(body, "draft_id"), project))
        if not rows or rows[0]["novel_id"] != novel["id"]:
            raise AppError("AI draft not found in this novel.")
        service.discard_ai_draft(project, _text(body, "draft_id"))
        return {"ok": True}
    raise AppError("Unknown app action.")
