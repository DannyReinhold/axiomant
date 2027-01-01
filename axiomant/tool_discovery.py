"""Compact tool discovery, lexical ranking and optional LLM-based preselection.

The main agent only receives full function schemas for tools it has explicitly
loaded.  This module deliberately exposes metadata rather than schemas through
``search_tools``; loading a schema is a separate operation.  The optional router
is a suggestion mechanism only: it can never execute a tool or grant permission.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Iterable

from .config import AppConfig, LLMConfig
from .llm import LLMClient


DISCOVERY_TOOL_NAMES = {"search_tools", "load_tools", "unload_tools", "load_tool"}


def discovery_tool_schemas() -> list[dict]:
    """Schemas for the small, always-available discovery toolset."""
    return [
        {
            "type": "function",
            "function": {
                "name": "search_tools",
                "description": (
                    "Search available tools by a natural-language query, exact name, "
                    "MCP server or parameter. Returns compact metadata only. Use an "
                    "empty query to browse; use server to restrict an MCP server or 'builtin'."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Natural-language tool search query; optional for browsing."},
                        "server": {"type": "string", "description": "Optional MCP server name or 'builtin'; '*' means all."},
                        "limit": {"type": "integer", "description": "Maximum results (default 8, maximum 50)."},
                        "offset": {"type": "integer", "description": "Result offset for pagination (default 0)."},
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "load_tools",
                "description": (
                    "Load full schemas for tool IDs returned by search_tools. Only the "
                    "next model request receives these schemas; no full schema is repeated "
                    "in the tool result or chat history."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Tool IDs to expose, for example ['create_pull_request'].",
                        },
                        "name": {"type": "string", "description": "Compatibility alias for one tool ID."},
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "unload_tools",
                "description": "Unload optionally loaded tool schemas to make room for others. Core and discovery tools cannot be unloaded.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional tool IDs to unload.",
                        },
                        "name": {"type": "string", "description": "Compatibility alias for one tool ID."},
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "load_tool",
                "description": (
                    "Backward-compatible alias for load_tools. Without a name, browse "
                    "compact tool metadata; with a name, load that exact tool ID."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Exact tool ID to load; omit to browse."},
                    },
                    "additionalProperties": False,
                },
            },
        },
    ]


def _function(tool: dict) -> dict:
    function = tool.get("function")
    return function if isinstance(function, dict) else tool


def _text(value: Any, cap: int = 500) -> str:
    text = str(value or "").strip()
    return text if len(text) <= cap else text[:cap].rstrip() + "..."


def _tokens(value: Any) -> set[str]:
    text = str(value or "").casefold().replace("_", " ").replace("-", " ")
    return set(re.findall(r"[a-z0-9]+", text))


def _parameter_metadata(parameters: Any, required: Iterable[str] = ()) -> list[dict]:
    if not isinstance(parameters, dict):
        return []
    required_set = {str(item) for item in required}
    result = []
    for name, definition in parameters.items():
        if not isinstance(definition, dict):
            definition = {"type": definition}
        item = {
            "name": str(name),
            "type": str(definition.get("type") or "any"),
            "required": str(name) in required_set,
        }
        description = _text(definition.get("description"), 180)
        if description:
            item["description"] = description
        result.append(item)
    return result


def compact_metadata(tool: dict, *, server: str = "builtin", loaded: bool = False) -> dict:
    """Return a bounded, schema-free description of one tool."""
    function = _function(tool)
    name = str(function.get("name") or "")
    parameters = function.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {}
    annotations = tool.get("annotations") or {}
    if not isinstance(annotations, dict):
        annotations = {}
    return {
        "id": name,
        "name": name,
        "title": _text(tool.get("title"), 200),
        "server": str(server or "builtin"),
        "description": _text(function.get("description"), 500),
        "parameters": _parameter_metadata(
            parameters.get("properties"), parameters.get("required") or []
        ),
        "annotations": {
            str(key): bool(value)
            for key, value in annotations.items()
            if key in {
                "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"
            } and isinstance(value, bool)
        },
        "loaded": bool(loaded),
    }


def _catalog_entry(tool: dict, server: str = "builtin") -> dict:
    function = _function(tool)
    name = str(function.get("name") or "")
    parameters = function.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {}
    metadata = compact_metadata(tool, server=server)
    # Keep the original parameter schema out of the search result.  The separate
    # fields below are enough for lexical matching and for a compact result.
    metadata["_parameters"] = parameters.get("properties") or {}
    metadata["_required"] = parameters.get("required") or []
    metadata["_description"] = str(function.get("description") or "")
    return metadata


def catalog_from_schemas(tools: Iterable[dict], *, server: str = "builtin") -> list[dict]:
    """Build searchable metadata from ordinary OpenAI function schemas."""
    return [_catalog_entry(tool, server=server) for tool in tools]


def mcp_catalog_entry(tool: dict) -> dict:
    """Convert the MCP manager's metadata record to the common catalog shape."""
    function = {
        "name": tool.get("name") or "",
        "description": tool.get("description") or "",
        "title": tool.get("title") or "",
        "parameters": {
            "type": "object",
            "properties": tool.get("parameters") or {},
            "required": tool.get("required") or [],
        },
    }
    return _catalog_entry(
        {"type": "function", "function": function, "annotations": tool.get("annotations") or {},
         "title": tool.get("title") or ""},
        server=str(tool.get("server") or "builtin"),
    )


def search_catalog(
    entries: list[dict], query: str = "", *, limit: int = 8, offset: int = 0,
) -> list[dict]:
    """Rank compact entries lexically and apply bounded pagination.

    Empty queries browse in catalog order.  Non-empty queries with no lexical
    match return no results rather than dumping the entire catalog.
    """
    query = str(query or "").strip()
    if not query:
        ranked = list(entries)
    else:
        query_tokens = _tokens(query)
        query_phrase = query.casefold()
        scored = []
        for entry in entries:
            name = str(entry.get("name") or "")
            title = str(entry.get("title") or "")
            description = str(entry.get("_description") or entry.get("description") or "")
            server = str(entry.get("server") or "")
            parameters = entry.get("_parameters") or {}
            name_tokens = _tokens(name) | _tokens(title)
            description_tokens = _tokens(description) | _tokens(title)
            parameter_tokens = set()
            for parameter_name, definition in parameters.items():
                parameter_tokens.update(_tokens(parameter_name))
                if isinstance(definition, dict):
                    parameter_tokens.update(_tokens(definition.get("description")))
            server_tokens = _tokens(server)
            score = 0
            if query_phrase in name.casefold():
                score += 10
            if query_phrase in description.casefold():
                score += 4
            matched = 0
            for token in query_tokens:
                if token in name_tokens:
                    score += 5
                    matched += 1
                elif any(token in candidate for candidate in name_tokens):
                    score += 2
                    matched += 1
                elif token in description_tokens:
                    score += 3
                    matched += 1
                elif token in parameter_tokens:
                    score += 2
                    matched += 1
                elif token in server_tokens:
                    score += 1
                    matched += 1
            if matched:
                score += 2 * matched
                scored.append((score, entry))
        scored.sort(key=lambda item: (-item[0], str(item[1].get("name") or "")))
        ranked = [entry for _, entry in scored]

    offset = max(0, int(offset))
    limit = max(1, min(50, int(limit)))
    selected = ranked[offset:offset + limit]
    return [
        {
            key: value for key, value in entry.items()
            if not key.startswith("_")
        }
        for entry in selected
    ]


def public_catalog_entry(entry: dict) -> dict:
    """Remove internal matching fields before returning a search result."""
    return {key: value for key, value in entry.items() if not key.startswith("_")}


def _router_payload(candidates: list[dict]) -> list[dict]:
    return [
        {
            "id": entry.get("id") or entry.get("name"),
            "server": entry.get("server"),
            "name": entry.get("name"),
            "title": entry.get("title"),
            "description": entry.get("description"),
            "parameters": [item.get("name") for item in entry.get("parameters") or []],
        }
        for entry in candidates
    ]


def _parse_router_ids(text: str, valid_ids: set[str]) -> list[str]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        # Accept a single JSON object surrounded by prose, but never arbitrary
        # tool names or arguments from the router.
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            raise ValueError("router returned no JSON object")
        payload = json.loads(match.group(0))
    ids = payload.get("ids") if isinstance(payload, dict) else payload
    if not isinstance(ids, list):
        raise ValueError("router response must contain an ids array")
    result = []
    for value in ids:
        if not isinstance(value, str):
            continue
        value = value.strip()
        if value in valid_ids and value not in result:
            result.append(value)
    return result


def rank_with_router(
    cfg: AppConfig, query: str, candidates: list[dict],
) -> tuple[list[dict], str]:
    """Optionally rerank a bounded candidate set with a separate small model.

    The router receives compact metadata only and may return any subset of the
    supplied IDs. Unknown IDs are ignored. Failures fall back to lexical order.
    """
    settings = cfg.tool_discovery
    if not settings.router_enabled or not settings.router_model or len(candidates) < 2:
        return candidates, ""
    valid_ids = {str(entry.get("id") or entry.get("name") or "") for entry in candidates}
    valid_ids.discard("")
    if not valid_ids:
        return candidates, ""
    base_url = settings.router_base_url or cfg.llm.base_url
    if settings.router_api_key_env:
        api_key = os.environ.get(settings.router_api_key_env, "")
    elif settings.router_base_url:
        # A separate endpoint must not receive the current endpoint's credential
        # unless the caller explicitly names its environment variable.
        api_key = ""
    else:
        api_key = cfg.llm.api_key
    router_cfg = LLMConfig(
        base_url=base_url,
        api_key=api_key,
        model=settings.router_model,
        temperature=0.0,
        max_tokens=settings.router_max_tokens,
        request_timeout=settings.router_timeout,
        max_tool_rounds=1,
        supports_vision=False,
    )
    messages = [
        {
            "role": "system",
            "content": (
                "You are a tool retrieval router. Select the tools most relevant to the "
                "user's query from the supplied candidates. Return only JSON in the form "
                "{\"ids\":[\"tool-id\",...]} using IDs from the input. You may return an "
                "empty ids array when none are relevant. Do not invent tools, call tools, "
                "or include explanations or arguments."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {"query": query, "candidates": _router_payload(candidates)},
                ensure_ascii=False,
            ),
        },
    ]
    client = None
    try:
        client = LLMClient(router_cfg)
        content: list[str] = []
        for kind, payload in client.stream_chat(messages, tools=None):
            if kind == "content":
                content.append(str(payload))
            elif kind == "tool_calls":
                raise ValueError("router must not request tools")
        text = "".join(content).strip()
        if not text:
            raise ValueError("router returned no content")
        ids = _parse_router_ids(text, valid_ids)
        by_id = {
            str(entry.get("id") or entry.get("name") or ""): entry
            for entry in candidates
        }
        ranked = [by_id[item] for item in ids]
        ranked.extend(entry for entry in candidates if entry not in ranked)
        return [public_catalog_entry(entry) for entry in ranked], ""
    except Exception:
        # A router is an optimization, never a dependency for discovery. Do not
        # expose endpoint details or credentials in the model-facing result.
        return [public_catalog_entry(entry) for entry in candidates], "optional tool router unavailable; using lexical ranking"
    finally:
        if client is not None:
            client.close()
