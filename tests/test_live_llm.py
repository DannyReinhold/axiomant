"""Opt-in smoke tests against a real OpenAI-compatible endpoint.

This file is intentionally separate from the offline CI suite. Invoke it
explicitly with a real or local endpoint, for example:
    AXIOMANT_TEST_BASE_URL=http://localhost:8081/v1 \
    AXIOMANT_TEST_MODEL=qwen4-35b-a3b-ud-iq4_xs \
    AXIOMANT_RUN_LIVE_TESTS=1 \
    .venv/Scripts/python -m pytest tests/test_live_llm.py -v
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BASE_URL = os.environ.get("AXIOMANT_TEST_BASE_URL")
MODEL = os.environ.get("AXIOMANT_TEST_MODEL")
API_KEY = os.environ.get("AXIOMANT_TEST_API_KEY", "test")
RUN_LIVE = os.environ.get("AXIOMANT_RUN_LIVE_TESTS") == "1" and bool(BASE_URL)
pytestmark = pytest.mark.skipif(
    not RUN_LIVE, reason="set AXIOMANT_RUN_LIVE_TESTS=1 and AXIOMANT_TEST_BASE_URL"
)


def test_stream_chat_simple():
    from axiomant.config import LLMConfig
    from axiomant.llm import LLMClient

    cfg = LLMConfig(base_url=BASE_URL, model=MODEL, api_key=API_KEY)
    client = LLMClient(cfg)
    kinds = []
    text = ""
    try:
        for kind, payload in client.stream_chat(
            [{"role": "user", "content": "Reply with exactly the word: pong"}]
        ):
            kinds.append(kind)
            if kind == "content":
                text += payload
    finally:
        client.close()
    assert "content" in kinds
    assert text.strip().lower().count("pong") >= 1


def test_tool_calling_round_trip():
    from axiomant.config import LLMConfig
    from axiomant.llm import LLMClient
    from axiomant.shell_tool import build_tool_schema, tool_name

    cfg = LLMConfig(base_url=BASE_URL, model=MODEL, api_key=API_KEY)
    client = LLMClient(cfg)
    messages = [
        {"role": "system", "content": "You have tools. Use them when needed."},
        {"role": "user", "content": "Run a non-interactive shell command: echo hello-from-tool"},
    ]
    calls = None
    try:
        for kind, payload in client.stream_chat(
            messages, [build_tool_schema(tool_name(""))]
        ):
            if kind == "tool_calls":
                calls = payload
    finally:
        client.close()
    assert calls, "model did not call any tool"
    assert calls[0]["function"]["name"]
