"""Public errors explain recovery without returning submitted secrets."""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from code_mortis.api.routers import connections
from code_mortis.core import errors
from code_mortis.core.db import transaction
from code_mortis.core.security import unseal
from code_mortis.integrations import github, llm
from code_mortis.main import app
from code_mortis.models import Connection
from code_mortis.reviews.service import connection_snapshot
from code_mortis.schemas.inference import Message, Request


@pytest.mark.parametrize("field,value,message", [
    ("token_budget", 5000001, "Settings / token budget: Enter a value no greater than 5,000,000."),
    ("timeout_seconds", 2, "Settings / Timeout (seconds): Enter a value of at least 60."),
    ("language", "   ", "Settings / language: Use at least 1 character."),
    ("max_files", 1.5, "Settings / max files: Enter a whole number."),
])
def test_validation_names_the_field_and_constraint(seed, github_stub, client, field, value, message):
    response = client.put("/api/v1/repositories/22", json={"enabled": False, "settings": {field: value}})
    assert response.status_code == 422
    assert response.json()["detail"] == message
    assert "None" not in response.json()["detail"] and "body." not in response.json()["detail"]


def test_validation_does_not_repeat_secrets_in_unknown_fields_or_invalid_json(seed, client):
    secret = "private-provider-key"
    response = client.post("/api/v1/connections", json={secret: secret})
    assert response.status_code == 422 and secret not in response.text
    assert "unsupported field" in response.json()["detail"]
    response = client.post("/api/v1/connections", content='{"api_key":"' + secret + '",', headers={"content-type": "application/json"})
    assert response.status_code == 422 and secret not in response.text
    assert response.json()["detail"] == "The request contains invalid JSON. Check quotes, commas, and braces."


def test_unexpected_api_error_has_a_safe_message_and_request_reference(seed, client, monkeypatch):
    def failed(*args):
        raise RuntimeError("private-provider-key")

    monkeypatch.setattr(github, "visible_repositories", failed)
    with TestClient(app, raise_server_exceptions=False) as browser:
        browser.cookies.update(client.cookies)
        response = browser.get("/api/v1/repositories")
    assert response.status_code == 500
    assert "private-provider-key" not in response.text
    assert "Code Mortis could not complete this request" in response.json()["detail"]
    assert response.headers["x-request-id"] in response.json()["detail"]
    assert response.headers["cache-control"] == "no-store"


def test_connection_rejects_short_secrets_and_invalid_prompt_caching(seed, client, monkeypatch):
    monkeypatch.setattr(connections, "safe_endpoint", lambda url: url)
    body = {"name": "Local", "provider": "custom", "protocol": "anthropic", "model": "local",
            "base_url": "https://example.com/v1", "api_key": "12345678"}
    for secret, change in (("x7k9q2z", {"api_key": "x7k9q2z"}), ("x7k9q2z", {"api_key": "x7k9q2z "}),
                           ("m4v8t1p", {"extra_headers": {"X-Mode": "m4v8t1p"}})):
        short = client.post("/api/v1/connections", json={**body, **change})
        assert short.status_code == 422 and "at least 8 characters" in short.json()["detail"]
        assert secret not in short.text
    for value in ("no", 1):
        invalid = client.post("/api/v1/connections", json={**body, "options": {"prompt_caching": value}})
        assert invalid.status_code == 422 and "prompt_caching must be true or false" in invalid.json()["detail"]
        assert body["api_key"] not in invalid.text
    saved = client.post("/api/v1/connections", json={
        **body, "api_key": " 12345678 ", "extra_headers": {" X-Mode ": " 87654321 "}, "options": {"prompt_caching": False}})
    assert saved.status_code == 201, saved.text
    assert saved.json()["options"] == {"prompt_caching": False}
    with transaction() as db:
        # Redaction searches for the saved text, so it must not keep the spaces.
        assert json.loads(unseal(db.get(Connection, saved.json()["id"]).secret)) == {
            "api_key": "12345678", "extra_headers": {"X-Mode": "87654321"}}


def test_prompt_caching_option_reaches_the_engine_request(seed, client, monkeypatch):
    for module in (connections, llm, llm.engine_http):
        monkeypatch.setattr(module, "safe_endpoint", lambda url: url)
    sent = []

    def provider(wire):
        sent.append(json.loads(wire.content))
        return httpx.Response(200, json={
            "id": "response", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "Done"}],
            "stop_reason": "end_turn", "usage": {"input_tokens": 20, "output_tokens": 10}})

    async def send(connection):
        request = Request(messages=[Message(role="user", content="Check")], instructions="trusted", max_output_tokens=64)
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            await llm.send(connection, {"api_key": "12345678"}, request, client=http)

    cached = [{"type": "text", "text": "trusted", "cache_control": {"type": "ephemeral"}}]
    for options, system in (({}, cached), ({"prompt_caching": True}, cached), ({"prompt_caching": False}, "trusted")):
        saved = client.post("/api/v1/connections", json={
            "name": "Claude", "provider": "anthropic", "protocol": "anthropic", "model": "claude",
            "base_url": "https://example.com/v1", "api_key": "12345678", "options": options})
        with transaction() as db:
            connection = connection_snapshot(db.get(Connection, saved.json()["id"]), workflow=True)
        asyncio.run(send(connection))
        assert sent[-1]["system"] == system


def test_a_stop_check_runs_once_per_interval_until_it_reports_a_stop(monkeypatch):
    clock, answers, calls = [0.0], [False], []
    monkeypatch.setattr(errors.time, "monotonic", lambda: clock[0])
    stopped = errors.spaced(lambda: (calls.append(clock[0]), answers[0])[1])
    assert not any(stopped() for _ in range(1000)) and calls == [0.0]
    clock[0] = 1.0
    assert not any(stopped() for _ in range(1000)) and calls == [0.0, 1.0]
    answers[0] = True
    clock[0] = 2.0
    assert stopped() and stopped() and calls == [0.0, 1.0, 2.0, 2.0]

    def cancelled():
        raise errors.ReviewStopped("Cancelled")
    with pytest.raises(errors.ReviewStopped):
        errors.spaced(cancelled)()
