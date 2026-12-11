"""Offline checks for native streamed inference on the selected Mortis connection."""

import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from code_mortis.core.analysis import EXECUTION_LIMITS
from code_mortis.integrations import chat_stream, llm
from code_mortis.schemas.inference import Message, Request

SCHEMA = {
    "type": "object", "properties": {"message": {"type": "string"}},
    "required": ["message"], "additionalProperties": False,
}
TEXT = '{"message":"Héllo"}'
FIRST, SECOND = '{"message":"Hé', 'llo"}'
ENCODED_FIRST = json.dumps(FIRST, ensure_ascii=False)[1:-1].encode()


def sse(value):
    encoded = value.encode() if isinstance(value, str) else json.dumps(value, ensure_ascii=False).encode()
    return b"data: " + encoded + b"\r\n\r\n"


def openai_chunks(*, with_usage=True):
    def event(content, reason=None):
        return {"id": "chat-1", "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": reason}]}
    events = [event(FIRST), event(SECOND), event(None, "stop")]
    if with_usage:
        events.append({"id": "chat-1", "choices": [], "usage": {
            "prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12,
        }})
    return [*events, "[DONE]"]


def response_chunks(*, status="completed"):
    final = {"id": "response-1", "status": status, "output": [
        {"type": "message", "status": "completed", "content": [{"type": "output_text", "text": TEXT}]},
    ], "usage": {"input_tokens": 8, "output_tokens": 4, "total_tokens": 12}}
    if status == "incomplete":
        final["incomplete_details"] = {"reason": "max_output_tokens"}
    return [
        {"type": "response.created"},
        {"type": "response.output_text.delta", "delta": FIRST},
        {"type": "response.output_text.delta", "delta": SECOND},
        {"type": f"response.{status}", "response": final},
    ]


def message_chunks():
    return [
        {"type": "message_start", "message": {"id": "message-1", "role": "assistant", "content": [],
         "usage": {"input_tokens": 5, "cache_read_input_tokens": 3, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hidden"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": FIRST}},
        {"type": "ping"},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": SECOND}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}},
        {"type": "message_stop"},
    ]


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks, after_first=lambda: None):
        self.chunks = chunks
        self.closed = False
        self.after_first = after_first

    async def __aiter__(self):
        # One-byte chunks split UTF-8 sequences and boundary CRLFs across packets.
        yield b": connection ping\r\n\r\n"
        first_text = True
        for chunk in self.chunks:
            for value in chunk:
                yield bytes((value,))
            if first_text and ENCODED_FIRST in chunk:
                first_text = False
                pending = self.after_first()
                if pending is not None:
                    await pending

    async def aclose(self):
        self.closed = True


def invoke(protocol, handler, callback, *, stopped=lambda: False):
    connection = {"kind": "api", "protocol": protocol, "model": "selected-model",
                  "base_url": "https://provider.example/v1", "options": {},
                  "execution_limits": EXECUTION_LIMITS}
    request = Request(messages=[Message(role="user", content="inspect the repository")],
                      output_schema=SCHEMA, max_output_tokens=512)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
            return await llm.send(connection, {"api_key": "fixture-key"}, request, client=client,
                                  timeout=2, stopped=stopped, on_text=callback)

    return asyncio.run(run())


@pytest.fixture(autouse=True)
def fake_endpoint_resolution(monkeypatch):
    from mortis_engine import llm_http as engine_http

    monkeypatch.setattr("code_mortis.core.security.settings", lambda: SimpleNamespace(
        allow_private_endpoints=False, trusted_endpoint_hosts=""))
    monkeypatch.setattr(llm, "safe_endpoint", lambda value: value)
    monkeypatch.setattr(engine_http, "safe_endpoint", lambda value: value)


@pytest.mark.parametrize(("protocol", "chunks", "suffix", "credential"), [
    ("openai", openai_chunks, "/chat/completions", "authorization"),
    ("openai-responses", response_chunks, "/responses", "authorization"),
    ("anthropic", message_chunks, "/messages", "x-api-key"),
])
def test_native_stream_delivers_text_before_the_provider_finishes(protocol, chunks, suffix, credential):
    seen = []
    requests = []

    def after_first():
        assert seen == [FIRST]

    provider = ChunkStream([sse(event) for event in chunks()], after_first)

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        assert request.url == "https://provider.example/v1" + suffix
        assert "fixture-key" in request.headers[credential]
        assert body["model"] == "selected-model" and body["stream"] is True
        assert request.headers["accept"] == "text/event-stream, application/json"
        assert request.headers["content-length"] == str(len(request.content))
        if protocol == "openai":
            assert body["stream_options"]["include_usage"] is True
        return httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8",
                                            "x-request-id": "request-42"}, stream=provider)

    result = invoke(protocol, handler, seen.append)
    assert seen == [FIRST, TEXT] and len(requests) == 1
    assert result.output == {"message": "Héllo"} and result.usage.total_tokens == 12
    assert result.request_id == "request-42" and provider.closed


def test_anthropic_stream_recovers_when_the_schema_grammar_is_too_large(monkeypatch):
    from mortis_engine import llm_http as engine_http

    monkeypatch.setattr(engine_http, "_UNCOMPILABLE", {})
    seen, bodies = [], []
    provider = ChunkStream([sse(event) for event in message_chunks()])

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "output_config" in body:
            return httpx.Response(400, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": "The compiled grammar is too large, which would cause performance issues."}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=provider)

    result = invoke("anthropic", handler, seen.append)
    assert result.output == {"message": "Héllo"} and seen == [FIRST, TEXT]
    constrained, unconstrained = bodies
    assert constrained["stream"] is unconstrained["stream"] is True
    assert "output_config" not in unconstrained and '"required":["message"]' in unconstrained["system"]


def test_incomplete_stream_keeps_unknown_usage_and_never_retries():
    seen, calls = [], []
    provider = ChunkStream([sse(event) for event in openai_chunks(with_usage=False)[:-1]])

    def handler(request):
        calls.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=provider)

    with pytest.raises(llm.InferenceError) as failed:
        invoke("openai", handler, seen.append)
    assert failed.value.code == "partial_stream" and failed.value.consumption_unknown
    assert not failed.value.retryable and len(calls) == 1 and provider.closed
    assert seen == [FIRST, TEXT]


def test_anthropic_progress_usage_is_not_final_usage():
    provider = ChunkStream([sse(event) for event in message_chunks()[:6]])
    with pytest.raises(llm.InferenceError) as failed:
        invoke("anthropic", lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
               stream=provider), lambda _: None)
    assert failed.value.code == "partial_stream" and failed.value.usage.total_tokens is None
    assert failed.value.consumption_unknown and provider.closed


def test_complete_stream_with_no_usage_preserves_unknown():
    provider = ChunkStream([sse(event) for event in openai_chunks(with_usage=False)])
    result = invoke("openai", lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                    stream=provider), lambda _: None)
    assert result.output == {"message": "Héllo"} and result.usage.total_tokens is None


def test_incomplete_terminal_response_keeps_reported_usage():
    provider = ChunkStream([sse(event) for event in response_chunks(status="incomplete")])
    with pytest.raises(llm.InferenceError) as failed:
        invoke("openai-responses", lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                stream=provider), lambda _: None)
    assert failed.value.code == "output_limit" and failed.value.usage.total_tokens == 12


def test_cancel_closes_the_socket_with_unknown_consumption():
    cancelled = threading.Event()

    async def pause():
        await asyncio.sleep(5)

    provider = ChunkStream([sse(event) for event in openai_chunks()], pause)
    with pytest.raises(llm.InferenceError) as failed:
        invoke("openai", lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
               stream=provider), lambda _: cancelled.set(), stopped=cancelled.is_set)
    assert failed.value.code == "cancelled" and failed.value.consumption_unknown and provider.closed


@pytest.mark.parametrize(("chunk", "code"), [
    (b"data: {\"choices\": [] , \"choices\": []}\n\n", "invalid_response"),
    (b"data: " + b"x" * 257 + b"\n\n", "response_limit"),
])
def test_invalid_stream_event_is_rejected_and_closed(monkeypatch, chunk, code):
    monkeypatch.setattr(chat_stream, "MAX_EVENT_BYTES", 256)
    provider = ChunkStream([chunk])
    with pytest.raises(llm.InferenceError) as failed:
        invoke("openai", lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
               stream=provider), lambda _: None)
    assert failed.value.code == code and failed.value.consumption_unknown and provider.closed


def test_provider_can_return_buffered_json_without_a_second_call():
    requests, seen = [], []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"id": "chat-1",
            "choices": [{"message": {"content": TEXT}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}})

    result = invoke("openai", handler, seen.append)
    assert result.output == {"message": "Héllo"} and result.usage.total_tokens == 12
    assert len(requests) == 1 and seen == []


def test_stream_preserves_the_application_endpoint_gate(monkeypatch):
    def forbidden(_):
        raise ValueError("Unavailable under the provider endpoint policy")

    monkeypatch.setattr(llm, "safe_endpoint", forbidden)
    with pytest.raises(llm.InferenceError) as failed:
        invoke("openai", lambda _: pytest.fail("The forbidden destination was contacted"), lambda _: None)
    assert failed.value.code == "endpoint_policy" and not failed.value.consumption_unknown


def test_stream_never_follows_provider_redirects():
    requests = []

    def handler(request):
        requests.append(request.url)
        return httpx.Response(307, headers={"location": "https://other.example/v1/chat/completions"})

    with pytest.raises(llm.InferenceError) as failed:
        invoke("openai", handler, lambda _: None)
    assert failed.value.code == "redirect" and not failed.value.consumption_unknown
    assert requests == [httpx.URL("https://provider.example/v1/chat/completions")]
