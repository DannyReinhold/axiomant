"""Tests for the narrow OpenAI Responses API compatibility transport."""
from types import SimpleNamespace

import pytest

from axiomant.config import LLMConfig
from axiomant.llm import LLMClient, LLMError
from axiomant.responses import (
    is_responses_api_conflict,
    responses_kwargs,
    responses_tools,
    stream_responses,
)

from test_regressions import RESPONSES_API_CONFLICT_ERROR


CHAT_TOOL = {
    "type": "function",
    "function": {
        "name": "lookup",
        "description": "Look up a value",
        "parameters": {"type": "object", "properties": {"key": {"type": "string"}}},
    },
}


def test_conflict_classifier_requires_explicit_responses_recommendation():
    assert is_responses_api_conflict(RESPONSES_API_CONFLICT_ERROR)
    assert not is_responses_api_conflict("API error 400: invalid api key")
    assert not is_responses_api_conflict(
        "reasoning conflicts with temperature; omit temperature"
    )


def test_request_conversion_preserves_history_images_tools_and_reasoning():
    messages = [
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": [
            {"type": "text", "text": "Inspect this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ]},
        {"role": "assistant", "content": "I will check.", "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "lookup", "arguments": '{"key":"x"}'},
        }]},
        {"role": "tool", "tool_call_id": "call_1", "content": "found"},
    ]
    cfg = LLMConfig(
        model="reasoning-model", temperature=1.0, max_tokens=123,
        extra_body={"reasoning_effort": "high", "top_p": 0.9},
    )
    kwargs = responses_kwargs(cfg, messages, [CHAT_TOOL], None, None)

    assert kwargs["instructions"] == "Be concise."
    assert kwargs["temperature"] == 1.0
    assert kwargs["max_output_tokens"] == 123
    assert kwargs["store"] is False
    assert kwargs["reasoning"] == {"effort": "high"}
    assert kwargs["extra_body"] == {"top_p": 0.9}
    assert kwargs["tools"] == [{
        "type": "function", "name": "lookup", "description": "Look up a value",
        "parameters": CHAT_TOOL["function"]["parameters"],
    }]
    user = kwargs["input"][0]
    assert user["content"][0] == {"type": "input_text", "text": "Inspect this"}
    assert user["content"][1] == {
        "type": "input_image", "image_url": "data:image/png;base64,AA=="
    }
    assert kwargs["input"][1]["content"] == [
        {"type": "output_text", "text": "I will check."}
    ]
    assert kwargs["input"][2] == {
        "type": "function_call", "call_id": "call_1", "name": "lookup",
        "arguments": '{"key":"x"}',
    }
    assert kwargs["input"][3] == {
        "type": "function_call_output", "call_id": "call_1", "output": "found"
    }
    # Conversion must not mutate the caller's reusable tool schema.
    assert "name" not in CHAT_TOOL
    assert CHAT_TOOL["function"]["name"] == "lookup"


def test_already_flat_function_schema_is_accepted_without_mutation():
    flat = {"type": "function", "name": "noop", "parameters": {"type": "object"}}
    converted = responses_tools([flat])
    assert converted == [flat]
    assert converted[0] is not flat


def test_stream_translation_emits_text_reasoning_usage_and_done():
    events = [
        {"type": "response.reasoning_summary_text.delta", "delta": "think"},
        {"type": "response.output_text.delta", "delta": "hello "},
        {"type": "response.output_text.delta", "delta": "world"},
        {"type": "response.completed", "response": {
            "status": "completed",
            "usage": {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13},
        }},
    ]
    translated = list(stream_responses(iter(events)))
    assert ("thinking", "think") in translated
    assert ("content", "hello ") in translated
    assert ("content", "world") in translated
    assert ("usage", {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}) in translated
    assert translated[-1] == ("done", "stop")


def test_stream_translation_assembles_function_call_without_duplicate_arguments():
    events = [
        {"type": "response.output_item.added", "output_index": 0, "item": {
            "type": "function_call", "id": "fc_1", "call_id": "call_1",
            "name": "lookup", "arguments": "",
        }},
        {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"key":'},
        {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '"x"}'},
        {"type": "response.output_item.done", "output_index": 0, "item": {
            "type": "function_call", "id": "fc_1", "call_id": "call_1",
            "name": "lookup", "arguments": '{"key":"x"}',
        }},
        {"type": "response.completed", "response": {"status": "completed"}},
    ]
    translated = list(stream_responses(iter(events)))
    calls = next(payload for kind, payload in translated if kind == "tool_calls")
    assert calls == [{
        "id": "call_1", "type": "function",
        "function": {"name": "lookup", "arguments": '{"key":"x"}'},
    }]
    assert translated[-1] == ("done", "tool_calls")


def _client_with_endpoints(completions, responses):
    client = LLMClient.__new__(LLMClient)
    client.cfg = LLMConfig(
        base_url="https://api.openai.com/v1", model="gpt-6.3-astra",
        temperature=1.0, max_tokens=32,
    )
    client._omit_temperature = False
    client._use_responses_api = False
    client._compatibility_key = None
    client._openai = SimpleNamespace(
        APIConnectionError=type("APIConnectionError", (Exception,), {}),
        AuthenticationError=type("AuthenticationError", (Exception,), {}),
        NotFoundError=type("NotFoundError", (Exception,), {}),
        APIStatusError=type("APIStatusError", (Exception,), {}),
    )
    client._client = SimpleNamespace(
        chat=SimpleNamespace(completions=completions), responses=responses,
    )
    return client


class Endpoint:
    def __init__(self, error=None, events=()):
        self.error = error
        self.events = events
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise RuntimeError(self.error)
        return iter(self.events)


def test_specific_conflict_falls_back_to_responses_and_remembers_it():
    completions = Endpoint(RESPONSES_API_CONFLICT_ERROR)
    responses = Endpoint(events=[
        {"type": "response.output_text.delta", "delta": "OK"},
        {"type": "response.completed", "response": {"status": "completed"}},
    ])
    client = _client_with_endpoints(completions, responses)

    events = list(client.stream_chat([{"role": "user", "content": "x"}], [CHAT_TOOL]))
    assert events[0][0] == "notice"
    assert "/v1/responses" in events[0][1]
    assert ("content", "OK") in events
    assert len(completions.calls) == 1
    assert len(responses.calls) == 1
    assert responses.calls[0]["tools"][0]["name"] == "lookup"
    assert responses.calls[0]["temperature"] == 1.0

    # The next turn goes straight to the known-compatible endpoint.
    list(client.stream_chat([{"role": "user", "content": "next"}], [CHAT_TOOL]))
    assert len(completions.calls) == 1
    assert len(responses.calls) == 2


def test_unrelated_400_does_not_switch_transport_or_drop_tools():
    completions = Endpoint("API error 400: invalid api key")
    responses = Endpoint()
    client = _client_with_endpoints(completions, responses)
    with pytest.raises(LLMError, match="invalid api key"):
        list(client.stream_chat([{"role": "user", "content": "x"}], [CHAT_TOOL]))
    assert len(completions.calls) == 1
    assert responses.calls == []
    assert client._use_responses_api is False


def test_response_conflict_without_tools_is_not_retried():
    completions = Endpoint(RESPONSES_API_CONFLICT_ERROR)
    responses = Endpoint()
    client = _client_with_endpoints(completions, responses)
    with pytest.raises(LLMError):
        list(client.stream_chat([{"role": "user", "content": "x"}]))
    assert responses.calls == []


def test_responses_compatibility_is_scoped_to_endpoint_and_model():
    completions = Endpoint()
    original_create = completions.create

    def create(**kwargs):
        if kwargs.get("model") == "gpt-6.3-astra" and not completions.calls:
            completions.error = RESPONSES_API_CONFLICT_ERROR
        else:
            completions.error = None
        return original_create(**kwargs)

    completions.create = create
    responses = Endpoint(events=[
        {"type": "response.completed", "response": {"status": "completed"}},
    ])
    client = _client_with_endpoints(completions, responses)
    messages = [{"role": "user", "content": "x"}]

    list(client.stream_chat(messages, [CHAT_TOOL]))
    assert client._compatibility_key == (
        "https://api.openai.com/v1", "gpt-6.3-astra"
    )

    # A summarization override must not inherit Astra's transport choice.
    list(client.stream_chat(messages, None, model="summary-model"))
    assert len(completions.calls) == 2
    assert len(responses.calls) == 1

    client.cfg.base_url = "https://openrouter.ai/api/v1"
    list(client.stream_chat(messages, None))
    assert len(completions.calls) == 3
    assert len(responses.calls) == 1


def test_stream_translation_preserves_incomplete_finish_reason_for_tool_calls():
    events = [
        {"type": "response.output_item.added", "output_index": 0, "item": {
            "type": "function_call", "call_id": "cut", "name": "lookup", "arguments": "",
        }},
        {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"key":'},
        {"type": "response.incomplete", "response": {
            "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
        }},
    ]
    translated = list(stream_responses(iter(events)))
    assert ("tool_calls", [{
        "id": "cut", "type": "function",
        "function": {"name": "lookup", "arguments": '{"key":'},
    }]) in translated
    assert translated[-1] == ("done", "incomplete")
