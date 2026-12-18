"""Smoke test against a live OpenAI-compatible endpoint (optional).

Runs only when AXIOMANT_TEST_BASE_URL is set, e.g.:
    AXIOMANT_TEST_BASE_URL=http://localhost:8081/v1 \
    AXIOMANT_TEST_MODEL=qwen4-35b-a3b-ud-iq4_xs \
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


@pytest.mark.skipif(not BASE_URL, reason="AXIOMANT_TEST_BASE_URL not set")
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


@pytest.mark.skipif(not BASE_URL, reason="AXIOMANT_TEST_BASE_URL not set")
def test_tool_calling_round_trip():
    from axiomant.config import LLMConfig
    from axiomant.llm import LLMClient
    from axiomant.powershell_tool import TOOL_SCHEMA
    from axiomant.powershell_tool import format_for_model, run_powershell

    cfg = LLMConfig(base_url=BASE_URL, model=MODEL, api_key=API_KEY)
    client = LLMClient(cfg)
    messages = [
        {"role": "system", "content": "You have tools. Use them when needed."},
        {"role": "user", "content": "Run the PowerShell command: echo hello-from-tool"},
    ]
    calls = None
    try:
        for kind, payload in client.stream_chat(messages, [TOOL_SCHEMA]):
            if kind == "tool_calls":
                calls = payload
    finally:
        client.close()
    assert calls, "model did not call any tool"
    assert any(c["function"]["name"] == "powershell" for c in calls)
    # actually run it, like the agent would
    if sys.platform == "win32":
        result = run_powershell("echo hello-from-tool")
        assert "hello-from-tool" in result["stdout"]
        assert "hello-from-tool" in format_for_model(result)