"""Automatic project assignment for chats."""
from __future__ import annotations
import re
import math
from typing import List, Tuple, Optional
from .database import Database
from .titles import transcript

PROJECT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")

def _normalize(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())

def _tokenize(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", _normalize(s)))

def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0

def _project_profile(name: str, db: Database) -> dict:
    rows = db.read("SELECT title, topic FROM chats WHERE project=? ORDER BY updated_at DESC LIMIT 20", (name,))
    titles = " ".join(r["title"] for r in rows if r["title"])
    topics = " ".join(r["topic"] for r in rows if r["topic"])
    text = f"{name} {titles} {topics}"
    return {"name": name, "tokens": _tokenize(text), "text": text}

def _score_by_overlap(text: str, profile: dict) -> float:
    t_tokens = _tokenize(text)
    p_tokens = profile["tokens"]
    j = _jaccard(t_tokens, p_tokens)
    name_in_text = profile["name"].lower() in text.lower()
    score = 0.5 * j + (0.5 if name_in_text else 0.0)
    overlap = len(t_tokens & p_tokens)
    score += min(0.3, overlap * 0.02)
    return min(1.0, score)

def _llm_score(text: str, project_name: str, db: Database) -> Optional[float]:
    return None

def best_project_for_text(text: str, db: Database, *, allow_create: bool) -> Tuple[Optional[str], float, str]:
    projects = db.projects()
    if not projects:
        return None, 0.0, ""
    best_name = None
    best_score = 0.0
    best_reason = ""
    for name in projects:
        profile = _project_profile(name, db)
        score = _score_by_overlap(text, profile)
        llm = _llm_score(text, name, db)
        if llm is not None:
            score = max(score, llm)
        reason = f"Overlap {score:.2f} with project '{name}'"
        if score > best_score:
            best_score = score
            best_name = name
            best_reason = reason
    # If no good match and creation allowed, suggest new project
    if best_score < 0.35 and allow_create and len(text.strip()) >= 20:
        existing = projects
        new_name = suggest_new_project_name(text, existing)
        return new_name, 0.0, "new"
    if best_score == 0:
        return None, 0.0, ""
    return best_name, round(best_score, 3), best_reason

def suggest_new_project_name(text: str, existing: List[str]) -> str:
    first = text.strip().splitlines()[0][:60]
    name = re.sub(r"[^a-z0-9]+", "-", first.lower()).strip("-")
    if not name:
        name = "new-project"
    base = name
    i = 1
    while name in existing:
        name = f"{base}-{i}"
        i += 1
    return name[:63]

def should_create_new(text: str, db: Database, *, threshold: float = 0.35) -> bool:
    name, score, _ = best_project_for_text(text, db, allow_create=False)
    if name and score >= threshold:
        return False
    return len(text.strip()) >= 20
