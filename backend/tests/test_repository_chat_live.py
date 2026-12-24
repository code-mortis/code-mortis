import asyncio
import json
import struct
from threading import Event
from types import SimpleNamespace
from uuid import uuid4
from zlib import crc32

import httpx
import pytest
from botocore.credentials import Credentials
from fastapi import HTTPException
from mortis_engine import llm_http
from starlette.requests import Request as BrowserRequest

from code_mortis.code_graph import service as graphs
from code_mortis.core.analysis import EXECUTION_LIMITS
from code_mortis.core.db import transaction
from code_mortis.core.security import credential_prefix_end
from code_mortis.integrations import chat_bedrock, llm
from code_mortis.models import Job
from code_mortis.repository_chat import live
from code_mortis.schemas.inference import Message, Request


class Redact:
    def __call__(self, text):
        return text.replace("private phrase", "[redacted]")

    def preview_end(self, text):
        return credential_prefix_end(text, ["private phrase"])


def test_live_preview_excludes_raw_artifacts_reasoning_and_split_secrets():
    redact = Redact()
    assert live.message_preview('{"message":"Working on the implem', redact) == "Working on the"
    assert live.message_preview('{"message":"Reading private ', redact) == "Reading"
    assert "private" not in live.message_preview('{"message":"Reading private phrase and more', redact)
    assert live.message_preview('{"reasoning":"internal text', redact) == ""
    assert live.message_preview('{"artifacts":[{"content":"unfinished', redact) == ""
    assert live.message_preview('{"message":"A completed note","artifacts":[', redact) == "A completed note"


def test_first_safe_preview_arrives_immediately_after_phase_change(monkeypatch):
    now = [10.0]
    saved = []
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(live, "preview_cache", lambda: SimpleNamespace(
        set=lambda key, state, *, ex: saved.append((key, json.loads(state), ex))))
    progress = live.ChatProgress("job", 2, Redact())
    progress.phase("answering")
    progress.on_text('{"message":"The')
    progress.on_text('{"message":"The source contains a queue",')
    assert saved == [
        (live.key("job", 2), {"phase": "answering", "text": ""}, 300),
        (live.key("job", 2), {"phase": "answering", "text": "The source contains a queue"}, 300),
    ]
    progress.on_text('{"message":"The source contains a queue and')
    assert len(saved) == 2
    now[0] += 0.2
    progress.on_text('{"message":"The source contains a queue and worker",')
    assert saved[-1][1]["text"] == "The source contains a queue and worker"


def test_a_provider_limit_shows_the_next_attempt_until_the_wait_ends(monkeypatch):
    saved = []
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: 10.0, time=lambda: 1000.0))
    monkeypatch.setattr(live, "preview_cache", lambda: SimpleNamespace(
        set=lambda key, state, *, ex: saved.append((key, json.loads(state), ex))))
    progress = live.ChatProgress("job", 2, Redact())
    progress.limited(900)
    progress.limited(0)
    # The notice must outlive the longest wait.
    assert saved == [
        (live.key("job", 2), {"phase": "answering", "text": "", "retry_at": 1900}, 1200),
        (live.key("job", 2), {"phase": "answering", "text": ""}, 300),
    ]


def test_preview_keeps_shown_text_and_never_raises(monkeypatch):
    now = [10.0]
    saved = []
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(live, "preview_cache", lambda: SimpleNamespace(set=lambda key, state, *, ex: saved.append(json.loads(state))))
    progress = live.ChatProgress("job", 1, Redact())
    progress.on_text('{"message":"A long answer",')
    now[0] += 1
    progress.on_text('{"message":"' + "x" * 12001)
    assert progress.state["text"] == "A long answer" and len(saved) == 1
    now[0] += 1
    monkeypatch.setattr(live, "message_preview", lambda *args: 1 / 0)
    progress.on_text('{"message":"More')
    assert progress.state["text"] == "A long answer"


def test_events_refresh_access_and_close_without_sending_later_text(monkeypatch):
    now = [10.0]
    calls = []

    async def sleep(seconds):
        now[0] += 3

    async def disconnected():
        return False

    request = SimpleNamespace(is_disconnected=disconnected)
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(live, "asyncio", SimpleNamespace(sleep=sleep))

    def load(req, repository_id, chat_id, turn_id, *, fresh):
        assert req is request and (repository_id, chat_id, turn_id) == (22, "c1", "t1")
        calls.append(fresh)
        if fresh:
            raise HTTPException(403, "Repository access was revoked.")
        return "progress", {"phase": "answering", "text": "The selected revision"}

    monkeypatch.setattr(live, "snapshot", load)

    async def read():
        initial = ("progress", {"phase": "researching", "text": ""})
        return [frame async for frame in live.events(request, 22, "c1", "t1", initial)]

    assert asyncio.run(read()) == [
        'event: progress\ndata: {"phase": "researching", "text": ""}\n\n',
        'event: progress\ndata: {"phase": "answering", "text": "The selected revision"}\n\n',
        "event: unavailable\ndata: {}\n\n",
    ]
    assert calls == [False, True]


def test_chat_events_reconnect_to_current_attempt_and_end(seed, github_stub, client, monkeypatch):
    monkeypatch.setattr(graphs, "default_head", lambda *a, **k: "a" * 40)
    chat = str(uuid4())
    path = "/api/v1/repositories/22/chats/" + chat
    response = client.post(path + "/turns", json={"question": "How does this work?", "request_id": str(uuid4())})
    job_id = response.json()["id"]
    with transaction() as db:
        job = db.get(Job, job_id)
        job.status, job.attempts = "running", 2
    live.preview_cache().set(live.key(job_id, 1), json.dumps({"phase": "answering", "text": "stale preview"}), ex=20)
    publisher = live.ChatProgress(job_id, 2, Redact())
    publisher.phase("answering")
    publisher.on_text('{"message":"The current revision contains a queue",')
    route = path + "/turns/" + job_id + "/events"
    request = BrowserRequest({"type": "http", "method": "GET", "headers": [(b"cookie", b"cm_session=session")]})
    initial = live.snapshot(request, 22, chat, job_id, fresh=True)
    assert initial == ("progress", {"phase": "answering", "text": "The current revision contains a queue"})
    with transaction() as db:
        db.get(Job, job_id).status = "cancelled"
    finished = client.get(route)
    assert finished.status_code == 200 and finished.headers["content-type"].startswith("text/event-stream")
    assert "event: end" in finished.text and "stale preview" not in finished.text
    assert client.get(route, headers={"authorization": "Bearer token"}).status_code == 401


def event(name, data):
    def header(key, value):
        return bytes([len(key)]) + key.encode() + b"\x07" + struct.pack(">H", len(value)) + value.encode()
    headers = header(":message-type", "event") + header(":event-type", name)
    payload = json.dumps(data).encode()
    prelude = struct.pack(">II", len(headers) + len(payload) + 16, len(headers))
    body = prelude + struct.pack(">I", crc32(prelude)) + headers + payload
    return body + struct.pack(">I", crc32(body))


def test_bedrock_stream_emits_text_before_the_final_packet():
    seen = []

    class Wire(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield event("messageStart", {"role": "assistant"})
            first = event("contentBlockDelta", {"delta": {"text": "one"}})
            yield first[:9]
            yield first[9:]
            assert seen == ["one"]
            yield event("contentBlockDelta", {"delta": {"reasoningContent": {"text": "private"}}})
            yield event("contentBlockDelta", {"delta": {"text": " two"}})
            assert seen == ["one", "one two"]
            yield event("contentBlockStop", {"contentBlockIndex": 0})
            yield event("messageStop", {"stopReason": "end_turn"})
            yield event("metadata", {"usage": {"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}})

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=Wire(), headers={"content-type": "application/vnd.amazon.eventstream"})
        )) as client:
            adapter = chat_bedrock.ConverseStreamClient(client, "", seen.append)
            return await adapter.send(client.build_request("POST", "https://example.com/model/test/converse",
                                      headers={"Authorization": "Bearer key"}, content=b"{}"), stream=True)

    assert asyncio.run(call()).json() == {"output": {"message": {"role": "assistant", "content": [{"text": "one two"}]}},
                                         "stopReason": "end_turn", "usage": {"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}}


@pytest.mark.parametrize("tail", [
    event("messageStop", {"stopReason": "end_turn"})[:-2],
    event("messageStop", {"stopReason": "end_turn"}),
    event("messageStop", {"stopReason": "end_turn"}) + event("metadata", {}),
    event("messageStop", {"stopReason": "end_turn"}) + event("metadata", {"usage": {"outputTokens": 2}}),
])
def test_bedrock_truncated_stream_keeps_usage_unknown(tail):
    async def call():
        partial = event("messageStart", {"role": "assistant"}) + tail
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
            200, content=partial, headers={"content-type": "application/vnd.amazon.eventstream"}))) as client:
            adapter = chat_bedrock.ConverseStreamClient(client, "", lambda _: None)
            await adapter.send(client.build_request("POST", "https://example.com/model/test/converse"), stream=True)

    with pytest.raises(llm_http.InferenceError) as failed:
        asyncio.run(call())
    assert failed.value.consumption_unknown and not failed.value.retryable


def test_bedrock_signing_timeout_is_unspent(monkeypatch):
    started, release = Event(), Event()
    sign = chat_bedrock.stream_request

    def slow_sign(*args):
        started.set()
        assert release.wait(5)
        return sign(*args)

    monkeypatch.setattr(chat_bedrock, "stream_request", slow_sign)
    monkeypatch.setattr(chat_bedrock.llm_bedrock, "safe_endpoint", lambda url: url)
    connection = {"kind": "api", "protocol": "anthropic-bedrock", "model": "selected-id",
                  "base_url": "https://example.com", "options": {"aws_region": "us-east-1"}}
    request = Request(messages=[Message(role="user", content="Test signing")], max_output_tokens=128)

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("Unexpected HTTP send"))) as client:
            try:
                await chat_bedrock.send(connection, {"api_key": "fixture"}, llm._engine_request(request),
                    client=llm._EngineClient(client), on_text=lambda _: None, stopped=lambda: False, timeout=0.5)
            finally:
                release.set()

    with pytest.raises(llm_http.InferenceError) as failed:
        asyncio.run(call())
    assert started.is_set() and failed.value.code == "timeout" and not failed.value.consumption_unknown


def test_bedrock_stream_signs_the_final_path(monkeypatch):
    from threading import Lock

    from botocore.auth import SigV4Auth

    credentials = Credentials("ACCESS", "SECRET")
    monkeypatch.setattr(chat_bedrock.llm_bedrock, "aws_session", lambda _: (SimpleNamespace(get_credentials=lambda: credentials), Lock()))
    paths = []
    original = SigV4Auth.add_auth

    def capture(self, request):
        paths.append(request.url)
        return original(self, request)

    monkeypatch.setattr(SigV4Auth, "add_auth", capture)
    old_auth = "AWS4-HMAC-SHA256 Credential=KEY/20261128/us-east-1/bedrock/aws4_request, Signature=old"
    request = httpx.Request("POST", "https://example.com/model/profile%2Fmy-model/converse", content=b"{}",
                            headers={"Authorization": old_auth})
    signed = chat_bedrock.stream_request(request, "")
    assert paths == [str(signed.url)] and paths[0].endswith("/converse-stream")
    assert signed.url.raw_path == b"/model/profile%2Fmy-model/converse-stream"
    assert "Credential=ACCESS/" in signed.headers["authorization"]
    assert "Signature=" in signed.headers["authorization"]
    assert signed.headers["authorization"] != old_auth
    assert signed.extensions is request.extensions


def test_bedrock_stream_reuses_mortis_structured_validation(monkeypatch):
    monkeypatch.setattr("code_mortis.core.security.settings", lambda: SimpleNamespace(
        allow_private_endpoints=False, trusted_endpoint_hosts=""))
    monkeypatch.setattr(llm, "safe_endpoint", lambda url: url)
    monkeypatch.setattr(chat_bedrock.llm_bedrock, "safe_endpoint", lambda url: url)
    seen, requests = [], []
    wire = b"".join([
        event("messageStart", {"role": "assistant"}),
        event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": '{"message":"one'}}),
        event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": ' two"}'}}),
        event("contentBlockStop", {"contentBlockIndex": 0}),
        event("messageStop", {"stopReason": "end_turn"}),
        event("metadata", {"usage": {"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}}),
    ])

    def provider(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer fixture"
        assert request.headers["accept"] == chat_bedrock.STREAM_TYPE
        body = json.loads(request.content)
        assert body["inferenceConfig"]["maxTokens"] == 512
        assert body["outputConfig"]["textFormat"]["type"] == "json_schema"
        return httpx.Response(200, content=wire, headers={
            "content-type": "Application/Vnd.Amazon.Eventstream; charset=utf-8",
            "x-amzn-requestid": "fixture-response",
        })

    async def call():
        connection = {"kind": "api", "protocol": "anthropic-bedrock", "model": "selected-id",
                      "base_url": "https://example.com", "options": {"aws_region": "us-east-1"},
                      "execution_limits": EXECUTION_LIMITS}
        schema = {"type": "object", "properties": {"message": {"type": "string"}},
                  "required": ["message"], "additionalProperties": False}
        task = Request(messages=[Message(role="user", content="inspect the code")],
                       output_schema=schema, max_output_tokens=512)
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            return await llm.send(connection, {"api_key": "fixture"}, task, client=client,
                                  timeout=2, on_text=seen.append)

    result = asyncio.run(call())
    assert [str(req.url) for req in requests] == ["https://example.com/model/selected-id/converse-stream"]
    assert seen == ['{"message":"one', '{"message":"one two"}']
    assert result.output == {"message": "one two"} and result.usage.total_tokens == 5
    assert result.request_id == "fixture-response"
