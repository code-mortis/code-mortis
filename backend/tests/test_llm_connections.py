"""Direct connection probes and durable job fencing, with synthetic provider HTTP."""

import asyncio
import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from code_mortis.integrations import llm, llm_http
from code_mortis.schemas.inference import Message, Request, Response, ToolCall, Usage


@pytest.fixture(autouse=True)
def mock_probe_endpoint_resolution(monkeypatch):
    monkeypatch.setattr(llm, "safe_endpoint", lambda url: url)
    monkeypatch.setattr(llm.engine_http, "safe_endpoint", lambda url: url)


def configuration(protocol="openai-responses"):
    return {"id": "connection", "kind": "api", "provider": "opencode", "model": "exact-model",
            "protocol": protocol, "base_url": "https://opencode.ai/zen/go/v1",
            "options": {"timeout_sec": 120}}


@pytest.mark.parametrize("extra,expected", [
    ({"thinking": {"type": "enabled", "budget_tokens": 4096}}, 5120),
    ({"thinking.type": "enabled", "thinking.budget_tokens": 4096}, 5120),
    ({"thinking": {"type": "enabled", "budget_tokens": 4096}, "max_tokens": 8192}, 8192),
])
def test_probe_preserves_configured_reasoning_and_output_budgets(extra, expected):
    connection, calls = configuration("anthropic"), []
    connection["options"]["extra_body"] = extra

    async def handler(wire):
        body = json.loads(wire.content)
        assert body["max_tokens"] == expected and body["thinking"]["budget_tokens"] == 4096
        calls.append(body)
        return httpx.Response(200, json=probe_payload("anthropic", len(calls)))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await llm.check_connection(connection, {}, client=client)

    asyncio.run(run())
    assert len(calls) == 2


def probe_payload(protocol, turn, *, incorrect=None):
    tool = {"id": "call-probe", "name": "mortis_probe", "arguments": {"value": 17}}
    content = "MORTIS_PROBE_OK" if turn == 2 else "Call the synthetic probe"
    call = turn == 1
    if incorrect == "no_tool":
        call = False
    elif incorrect == "wrong_ack":
        content = "It appears connected"
    elif incorrect == "extra_tool":
        call = True
    if protocol == "openai-responses":
        output = [{"type": "function_call", "call_id": tool["id"], "name": tool["name"],
                   "arguments": json.dumps(tool["arguments"])}] if call else [{
                       "type": "message", "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": content}]}]
        if turn == 1 and call:
            output.insert(0, {"type": "reasoning", "id": "reasoning-probe", "summary": [],
                              "encrypted_content": "opaque-reasoning-state"})
        return {"id": f"response-{turn}", "status": "completed", "output": output,
                "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}}
    if protocol == "openai":
        message = {"role": "assistant", "content": content, "reasoning_content": "reasoning-state"}
        if call:
            message["tool_calls"] = [{"id": tool["id"], "type": "function", "function": {
                "name": tool["name"], "arguments": json.dumps(tool["arguments"])}}]
        return {"id": f"response-{turn}", "choices": [{"message": message,
            "finish_reason": "tool_calls" if call else "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}
    blocks = [{"type": "thinking", "thinking": "reasoning-state", "signature": "opaque-signature"},
              {"type": "tool_use", "id": tool["id"], "name": tool["name"], "input": tool["arguments"]}] if call else [{
                  "type": "text", "text": content}]
    return {"id": f"response-{turn}", "type": "message", "role": "assistant", "content": blocks,
            "stop_reason": "tool_use" if call else "end_turn",
            "usage": {"input_tokens": 20, "output_tokens": 10}}


@pytest.mark.parametrize("protocol", ["openai", "openai-responses", "anthropic"])
def test_probe_accepts_auto_only_tools_and_replays_provider_state(monkeypatch, protocol):
    calls, sends = [], []
    original = llm.send

    async def sent(connection, credentials, request, **kwargs):
        sends.append((kwargs["client"], request.session_id, kwargs["timeout"]))
        return await original(connection, credentials, request, **kwargs)

    async def handler(wire):
        body = json.loads(wire.content)
        assert body["model"] == "exact-model"
        assert body["tool_choice"] == ({"type": "auto"} if protocol == "anthropic" else "auto")
        assert wire.headers["x-opencode-session"] == sends[-1][1]
        calls.append(body)
        if len(calls) == 2:
            if protocol == "openai-responses":
                assert body["input"][1:3] == probe_payload(protocol, 1)["output"]
                assert any(row.get("type") == "function_call_output" and row["output"] == '{"result":"MORTIS_PROBE_OK"}' for row in body["input"])
            elif protocol == "openai":
                assert body["messages"][1]["reasoning_content"] == "reasoning-state"
                assert body["messages"][2]["tool_call_id"] == "call-probe"
            else:
                assert body["messages"][1]["content"] == probe_payload(protocol, 1)["content"]
                assert body["messages"][2]["content"][0]["tool_use_id"] == "call-probe"
        return httpx.Response(200, json=probe_payload(protocol, len(calls)))

    monkeypatch.setattr(llm, "send", sent)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
            first, second = await llm.check_connection(configuration(protocol), {"api_key": "synthetic-key"}, client=client)
            assert first.usage.total_tokens == second.usage.total_tokens == 30
            assert second.content == "MORTIS_PROBE_OK"

    asyncio.run(run())
    assert len(calls) == 2
    assert sends[0][0] is sends[1][0]
    assert sends[0][1] == sends[1][1]
    assert 0 < sends[1][2] <= sends[0][2] <= 120


@pytest.mark.parametrize("incorrect,expected_calls", [("no_tool", 1), ("wrong_ack", 2), ("extra_tool", 2)])
def test_probe_rejects_reachability_text_and_unconfirmed_tool_result(incorrect, expected_calls):
    calls = []

    async def handler(wire):
        calls.append(wire)
        turn = len(calls)
        wrong = incorrect if turn == (1 if incorrect == "no_tool" else 2) else None
        return httpx.Response(200, json=probe_payload("openai-responses", turn, incorrect=wrong))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(llm_http.InferenceError) as caught:
                await llm.check_connection(configuration(), {}, client=client)
            assert caught.value.code == "tool_round_trip"
            assert caught.value.usage.total_tokens == 30

    asyncio.run(run())
    assert len(calls) == expected_calls


@pytest.mark.parametrize("reasoning", [{"effort": "medium"}, {"vendor.setting": "fixture"}, "fixture-mode"])
def test_probe_matches_workflow_validation_for_custom_provider_settings(reasoning, monkeypatch):
    connection = configuration("openai")
    connection["options"]["extra_body"] = {"reasoning": reasoning}
    request = Request(messages=[Message(role="user", content="Fixture")], max_output_tokens=2048)
    workflow = {**connection, "execution_limits": llm.analysis.EXECUTION_LIMITS}
    try:
        llm.reservation(workflow, request)
    except ValueError as exc:
        workflow_error = str(exc)
    else:
        workflow_error = None

    sent_connections, calls = [], []
    send = llm.engine_gateway.send

    async def engine_send(selected, *args, **kwargs):
        sent_connections.append(selected)
        return await send(selected, *args, **kwargs)

    monkeypatch.setattr(llm.engine_gateway, "send", engine_send)

    async def handler(wire):
        calls.append(wire)
        return httpx.Response(200, json=probe_payload("openai", len(calls)))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
            if workflow_error is None:
                await llm.check_connection(connection, {}, client=client)
            else:
                with pytest.raises(llm_http.InferenceError) as caught:
                    await llm.check_connection(connection, {}, client=client)
                assert str(caught.value) == workflow_error
                assert caught.value.code == "request_validation"
                assert not caught.value.consumption_unknown

    asyncio.run(run())
    assert len(sent_connections) == len(calls) == (2 if workflow_error is None else 0)
    assert connection["options"]["extra_body"] == {"reasoning": reasoning}


def test_probe_roundtrips_share_one_wall_deadline(monkeypatch):
    timestamp, seen = [100.0], []
    monkeypatch.setattr(llm, "time", SimpleNamespace(monotonic=lambda: timestamp[0]))

    async def sent(connection, credentials, request, **kwargs):
        seen.append(kwargs["timeout"])
        timestamp[0] += 80
        if len(seen) == 1:
            return Response(tool_calls=[ToolCall(id="probe-call", name="mortis_probe", arguments={"value": 17})],
                            finish_reason="tool_calls", usage=Usage(total_tokens=12))
        return Response(content="MORTIS_PROBE_OK", usage=Usage(total_tokens=12))

    monkeypatch.setattr(llm, "send", sent)
    asyncio.run(llm.check_connection(configuration(), {}, client=object()))
    assert seen == [120, 40]


@pytest.mark.parametrize("fail", [False, True])
def test_sync_probe_reserves_capacity_and_closes_one_client(monkeypatch, fail):
    events, calls = [], []

    @contextmanager
    def reserve(identity, run_key, **kwargs):
        assert identity == "connection" and run_key.startswith("test:")
        assert kwargs["lease_seconds"] == 900
        events.append("admitted")
        try:
            yield
        finally:
            events.append("released")

    async def handler(wire):
        assert events == ["admitted"]
        calls.append(wire)
        if fail:
            return httpx.Response(401, text="synthetic-private-provider-body")
        return httpx.Response(200, json=probe_payload("openai-responses", len(calls)))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    monkeypatch.setattr(llm, "http_client", lambda: client)
    monkeypatch.setattr(llm.inference_admission, "reserve_connection", reserve)
    if fail:
        with pytest.raises(llm_http.InferenceError, match="credentials"):
            llm.test_connection(configuration(), {})
    else:
        assert llm.test_connection(configuration(), {}) == "Connected. Model completed a tool-call round trip."
    assert client.is_closed
    assert events == ["admitted", "released"]
    assert len(calls) == (1 if fail else 2)


def queued_job():
    from code_mortis.core.db import transaction
    from code_mortis.models import Job

    with transaction() as db:
        job = Job(kind="test_connection", payload={"connection_id": "connection"})
        db.add(job)
        db.flush()
        return job.id


def test_job_uses_workflow_transport(seed, monkeypatch):
    from sqlalchemy import select

    from code_mortis import jobs
    from code_mortis.core.db import transaction
    from code_mortis.models import Connection, InferenceAdmission, Job

    calls = []
    async def handler(wire):
        calls.append(wire)
        assert wire.headers["authorization"] == "Bearer provider-secret"
        assert json.loads(wire.content)["model"] == "test-model"
        return httpx.Response(200, json=probe_payload("openai", len(calls)))

    monkeypatch.setattr(llm, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    identity = queued_job()
    jobs.execute_job(identity)
    jobs.execute_job(identity)
    with transaction() as db:
        job, connection = db.get(Job, identity), db.get(Connection, "connection")
        assert job.status == "done" and job.attempts == 1 and job.error is None
        assert connection.last_test == "Connected. Model completed a tool-call round trip."
        assert connection.tested_at is not None
        assert not list(db.scalars(select(InferenceAdmission).where(InferenceAdmission.status == "active")))
    assert len(calls) == 2


@pytest.mark.parametrize(("options", "seconds"), [({}, 240), ({"timeout_sec": 900}, 1020)])
def test_a_dead_connection_test_frees_its_chat_slot_soon(seed, monkeypatch, options, seconds):
    from code_mortis import jobs
    from code_mortis.core.db import now, transaction
    from code_mortis.models import Connection, Job

    leases = []

    def probe(*args, **kwargs):
        with transaction() as db:
            leases.append((db.get(Job, identity).lease_until - now()).total_seconds())
        return "Connected."

    monkeypatch.setattr(llm, "test_connection", probe)
    with transaction() as db:
        db.get(Connection, "connection").options = options
    identity = queued_job()
    jobs.execute_job(identity)
    assert len(leases) == 1 and seconds - 30 < leases[0] <= seconds


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("change", ["model", "secret"])
def test_job_old_probe_cannot_overwrite_edited_connection(seed, monkeypatch, failure, change):
    from code_mortis import jobs
    from code_mortis.core.db import now, transaction
    from code_mortis.core.security import seal
    from code_mortis.models import Connection, Job

    stamp = now()

    def probe(snapshot, credentials, **kwargs):
        with transaction() as db:
            current = db.get(Connection, "connection")
            if change == "model":
                current.model = "new-model"
            else:
                current.secret = seal('{"api_key":"replacement-key","extra_headers":{}}')
            current.last_test, current.tested_at = "New configuration passed", stamp
        if failure:
            raise llm_http.InferenceError("authentication", "The old credentials were denied.", consumption_unknown=False)
        return "Old configuration passed"

    monkeypatch.setattr(llm, "test_connection", probe)
    identity = queued_job()
    jobs.execute_job(identity)
    with transaction() as db:
        assert db.get(Job, identity).status == ("failed" if failure else "done")
        current = db.get(Connection, "connection")
        assert current.last_test == "New configuration passed"
        assert current.tested_at == stamp


@pytest.mark.parametrize("failure", [False, True])
def test_job_stale_attempt_cannot_settle_connection_test(seed, monkeypatch, failure):
    from code_mortis import jobs
    from code_mortis.core.db import now, transaction
    from code_mortis.models import Connection, Job

    identity = queued_job()

    def probe(*args, **kwargs):
        with transaction() as db:
            job = db.get(Job, identity)
            job.attempts, job.status, job.lease_until = 2, "running", now() + timedelta(minutes=5)
            current = db.get(Connection, "connection")
            current.last_test = "New attempt passed"
        if failure:
            raise llm_http.InferenceError("authentication", "Old attempt failed.", consumption_unknown=False)
        return "Old attempt passed"

    monkeypatch.setattr(llm, "test_connection", probe)
    jobs.execute_job(identity)
    with transaction() as db:
        job = db.get(Job, identity)
        assert job.status == "running" and job.attempts == 2
        assert db.get(Connection, "connection").last_test == "New attempt passed"


@pytest.mark.parametrize("exception,safe_message", [
    (RuntimeError("provider-secret private-response-body"), "The server could not finish this operation."),
    (llm_http.InferenceError("authentication", "The provider denied the connection credentials.", consumption_unknown=False),
     "The provider denied the connection credentials."),
])
def test_job_failure_is_terminal_and_does_not_expose_provider_body(seed, monkeypatch, exception, safe_message):
    from code_mortis import jobs
    from code_mortis.core.db import transaction
    from code_mortis.models import Connection, Job

    def fail(*args, **kwargs):
        raise exception

    monkeypatch.setattr(llm, "test_connection", fail)
    identity = queued_job()
    jobs.execute_job(identity)
    with transaction() as db:
        job, current = db.get(Job, identity), db.get(Connection, "connection")
        assert job.status == "failed" and job.attempts == 1 and job.lease_until is None
        assert safe_message in job.error and safe_message in current.last_test
        assert "provider-secret" not in job.error + current.last_test
        assert "private-response-body" not in job.error + current.last_test


@pytest.mark.parametrize("change", ["model", "secret", "attempt"])
def test_connection_probe_revalidates_immediate_changes_without_poll_cache(seed, monkeypatch, change):
    from code_mortis import jobs
    from code_mortis.core.db import transaction
    from code_mortis.core.security import seal
    from code_mortis.models import Connection, Job

    observed = []
    identity = queued_job()

    def probe(snapshot, credentials, *, stopped):
        observed.append(stopped())
        with transaction() as db:
            if change == "attempt":
                db.get(Job, identity).attempts += 1
            elif change == "model":
                db.get(Connection, "connection").model = "replacement-model"
            else:
                db.get(Connection, "connection").secret = seal('{"api_key":"replacement-key","extra_headers":{}}')
        observed.append(stopped())
        raise llm_http.InferenceError("cancelled", "The probe configuration changed.", consumption_unknown=False)

    monkeypatch.setattr(llm, "test_connection", probe)
    jobs.execute_job(identity)
    assert observed == [False, True]
    with transaction() as db:
        assert db.get(Connection, "connection").last_test is None
