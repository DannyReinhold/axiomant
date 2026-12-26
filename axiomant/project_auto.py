"""Automatic project assignment for chats.

Two paths decide which project a chat belongs to:

* mode "auto" assigns immediately with the deterministic token-overlap
  heuristic (cheap, reproducible, no extra model call).
* mode "suggest" shows a proposal. The proposal is made by one LLM call that
  both matches the conversation against the existing projects and, when there
  is no match, names a new project - or decides the topic is too general to
  need one at all. New-project names come from the model, never from quoting
  the first prompt line.

The judging model is the chat's own text model when it has one, else the
configured default when that is a text model, else no suggestion is made.
Failures are silent: a suggestion may be missing, never wrong or blocking.
"""
from __future__ import annotations
import json
import re

from typing import Optional, Tuple

from .database import Database
from .titles import transcript

PROJECT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
RESERVED_NAMES = {"add", "off", "list", "use"}

PROMPT = """Decide where this conversation belongs. Reply with ONE JSON object only, no other text.

Existing projects (name: what their chats cover):
{projects}

Conversation:
{transcript}

Choose exactly one of these replies:
1. It clearly belongs to an existing project: {{"action":"match","project":"<exact existing name>"}}
2. It is a distinct ongoing topic worth its own project: {{"action":"new","name":"<short lowercase slug, letters digits dots hyphens underscores, max 4 words>"}}
3. The topic is general, casual or a one-off question that needs no project: {{"action":"none"}}"""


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


def best_project_for_text(text: str, db: Database) -> Tuple[Optional[str], float, str]:
    """Deterministic heuristic scoring used for instant 'auto' assignment."""
    projects = db.projects()
    if not projects:
        return None, 0.0, ""
    best_name = None
    best_score = 0.0
    best_reason = ""
    for name in projects:
        profile = _project_profile(name, db)
        score = _score_by_overlap(text, profile)
        reason = f"Overlap {score:.2f} with project '{name}'"
        if score > best_score:
            best_score = score
            best_name = name
            best_reason = reason
    if best_score == 0:
        return None, 0.0, ""
    return best_name, round(best_score, 3), best_reason


def judge_with_llm(messages, projects: dict[str, str], db: Database, llm_cfg, model_id: str):
    """One LLM call deciding match / new named project / none.

    Returns ('project', name), ('new', slug) or ('none', ''). Raises on any
    transport failure so the caller can stay silent; malformed answers count
    as 'none'.
    """
    from .llm import LLMClient

    history = transcript(messages)
    if not history:
        raise ValueError("no conversation text")
    lines = []
    for name in sorted(projects):
        profile = _project_profile(name, db)
        summary = re.sub(r"\s+", " ", profile["text"]).strip()[:240]
        lines.append(f"- {name}: {summary}")
    prompt = [{"role": "system", "content": PROMPT.format(
                   projects="\n".join(lines) or "(none yet)", transcript=history)}]
    client = LLMClient(llm_cfg)
    answer: list[str] = []
    try:
        for kind, payload in client.stream_chat(prompt, None, model=model_id, max_tokens=120):
            if kind == "content" and payload:
                answer.append(str(payload))
                if len("".join(answer)) >= 400:
                    break
    finally:
        client.close()
    raw = "".join(answer)
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return "none", ""
    try:
        verdict = json.loads(raw[start:end + 1])
    except ValueError:
        return "none", ""
    if not isinstance(verdict, dict):
        return "none", ""
    action = str(verdict.get("action") or "").strip().lower()
    if action == "match":
        name = str(verdict.get("project") or "").strip().lower()
        if name in projects:  # never invent a match outside the real list
            return "project", name
        return "none", ""
    if action == "new":
        name = clean_new_name(str(verdict.get("name") or ""), projects)
        if name:
            return "new", name
    return "none", ""


def clean_new_name(raw: str, existing) -> str:
    """Validate a model-proposed project name; '' when unusable."""
    name = re.sub(r"[^a-z0-9._-]+", "-", str(raw).strip().lower()).strip("-._")
    name = re.sub(r"[._-]{2,}", "-", name)[:63].strip("-._")
    if not name or name in RESERVED_NAMES or not PROJECT_NAME_RE.fullmatch(name):
        return ""
    if name in existing:
        return ""
    return name
