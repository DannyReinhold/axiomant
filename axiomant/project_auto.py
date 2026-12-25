
"""Automatic project assignment for chats."""
from __future__ import annotations
import re
from typing import List, Tuple
from .database import Database

PROJECT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")

def _normalize(name: str) -> str:
    return name.strip().lower()

def _extract_project_names(text: str) -> List[str]:
    # very naive: find words that look like project names and are known
    # For now just return empty; real implementation uses LLM or embeddings.
    return []

def score_project(chat_text: str, project_name: str, db: Database) -> float:
    # Placeholder scoring: keyword overlap
    # Real implementation would use embeddings.
    return 0.0

def best_project_for_text(text: str, db: Database, *, allow_create: bool) -> Tuple[str | None, float, str | None]:
    # Very naive heuristic for demo: check if project name appears in text
    # Real implementation would use embeddings / LLM
    text_low = text.lower()
    projects = db.projects()
    if not projects:
        return None, 0.0, None
    best_name = None
    best_score = 0.0
    reasons = []
    for name in projects:
        name_low = name.lower()
        if name_low in text_low:
            score = 0.95
            if score > best_score:
                best_score = score
                best_name = name
                reasons = [f"Project name '{name}' mentioned in text"]
        else:
            # keyword overlap: count words
            name_words = set(name_low.split())
            text_words = set(text_low.split())
            overlap = len(name_words & text_words)
            if overlap > 0:
                score = 0.6 + 0.1*overlap
                if score > best_score:
                    best_score = score
                    best_name = name
                    reasons = [f"Keyword overlap with '{name}'"]
    if best_score == 0:
        return None, 0.0, None
    return best_name, min(best_score, 1.0), "; ".join(reasons)
    projects = db.projects()
    if not projects:
        return None, 0.0, None
    best_name = None
    best_score = 0.0
    reasons = []
    for name in projects:
        # simple heuristic: name in text
        if _normalize(name) in _normalize(text):
            score = 0.95
            if score > best_score:
                best_score = score
                best_name = name
                reasons = [f"Name '{name}' mentioned"]
    # If no match, return none
    if best_score == 0:
        return None, 0.0, None
    return best_name, best_score, "; ".join(reasons)

def suggest_project_for_chat(chat_id: str, db: Database, cfg, *, allow_create: bool=False) -> dict:
    # Placeholder: returns no suggestion
    return {"project": None, "confidence": 0.0, "reason": ""}
