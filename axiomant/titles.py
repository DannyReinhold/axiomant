"""Chat titles that name the topic instead of quoting the first message.

The interval and the model (each chat's own, or a specific one from the
catalog) are set under [titles]. Titling sends only user and assistant text,
never tool output, attachments or media. It runs on its own connection after
a turn and never changes the chat's answer or error. A manual rename wins.
"""

from __future__ import annotations

import re
from dataclasses import replace

MAX_TITLE_CHARS = 80
TRANSCRIPT_CHARS = 6000

PROMPT = (
    "Name the topic of this conversation. Reply with the title only: no quotes, "
    "no trailing punctuation and at most {limit} characters. Use plain words from "
    "the user's language.\n\nConversation:"
)


def clean(text, limit=MAX_TITLE_CHARS):
    """One short usable title, or '' for code, tables or empty replies."""
    if '`' in text or '|' in text:
        return ""
    lines = [re.sub(r"^\s*[#*>\-•\d.):]+|[*_\s]+$", "", line.strip()) for line in str(text).splitlines()]
    title = " ".join(line for line in lines if line)
    title = title.split("\n")[0].strip().strip("\"'`“”‘’").rstrip(".:;,!? ")
    return title[:limit].rstrip()


def transcript(messages):
    """Conversation text only: no tools, attachments or thinking."""
    from .screenshot_tool import content_to_text

    parts = []
    # Search the whole history before applying the character cap. Long
    # tool-only stretches must not hide the actual conversation and make the
    # optional title/project helper fail with an empty prompt.
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = {"user": "User", "assistant": "Assistant"}.get(message.get("role"))
        if not role:
            continue
        text = content_to_text(message.get("content")).strip()
        if text:
            parts.append(f"{role}: {text}")
    return "\n".join(parts)[-TRANSCRIPT_CHARS:]


class TitleGenerator:
    """Runs after each turn on its own connection; failures never affect the chat."""

    def __init__(self, ws):
        # Reads the live configuration, so /config changes apply right away.
        self.ws = ws

    @property
    def cfg(self):
        return self.ws.cfg

    def client(self):
        """Connection settings and model id for one title (None: the chat's own model)."""
        base = self.cfg.llm
        if not (base.model or "").strip():
            raise ValueError("Select the chat's own model before naming its titles")
        if not self.cfg.titles.model:
            return None, None
        try:
            from .catalog import missing_key_warning, resolve_model
            from .web_controls import model_config
            spec = resolve_model(self.cfg.catalog, self.cfg.titles.model)
        except ValueError as exc:
            raise ValueError(f"titles.model is unavailable: {exc}") from exc
        if spec.enabled is False or missing_key_warning(spec):
            raise ValueError(f"Title model {spec.id} cannot be used here")
        # The catalog id travels with this server's endpoint and credentials.
        if spec.base_url == (base.base_url or ""):
            return replace(base, temperature=None), spec.id
        cfg = model_config(base, spec.id).llm
        return replace(cfg, api_key=cfg.api_key or base.api_key, temperature=None), spec.id

    def generate(self, messages):
        """Return a clean title, or '' when no usable title can be produced."""
        from .llm import LLMClient

        history = transcript(messages)
        if not history:
            return ""
        prompt = [{"role": "system", "content": PROMPT.format(limit=MAX_TITLE_CHARS)},
                  {"role": "user", "content": history}]
        llm, model = self.client()
        if model is None:
            llm = replace(self.cfg.llm, temperature=None)
            model = self.cfg.llm.model
        answer: list[str] = []
        client = LLMClient(llm)
        try:
            for kind, payload in client.stream_chat(prompt, None, model=model, max_tokens=120):
                if kind == "content" and payload:
                    answer.append(str(payload))
                    if len("".join(answer)) >= 240:
                        break
        finally:
            client.close()
        return clean("".join(answer))


def due(mode, db, chat_id):
    """True when the exchange that just finished makes the title overdue.

    record_turn() counts afterwards, so the count here includes that exchange.
    """
    if mode == "never":
        return False
    turns = db.chat_row(chat_id)["turns"] + 1
    if not db.title_fallback(chat_id):
        return False  # A renamed chat keeps its title forever.
    return turns == 1 if mode == "first" else turns % int(mode) == 0 and turns > 1
