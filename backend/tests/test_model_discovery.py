import json
import os
from types import SimpleNamespace

import httpx
import pytest
from mortis_engine import discovery
from sqlalchemy import select

from code_mortis.api.routers import connections
from code_mortis.core.config import settings
from code_mortis.core.db import transaction
from code_mortis.core.security import seal, unseal
from code_mortis.integrations import model_discovery
from code_mortis.models import (
    Connection,
    Membership,
    ReviewRun,
)
from code_mortis.schemas.common import ModelDiscoveryInput


def provider(monkeypatch, handler):
    factory = httpx.Client
    monkeypatch.setattr(model_discovery, "safe_endpoint", lambda url: url.rstrip("/"))
    monkeypatch.setattr(discovery, "safe_endpoint", lambda url: url.rstrip("/"))

    def client(*, transport, trust_env, **kwargs):
        # Discovery connects only to the validated address and ignores proxy variables.
        assert isinstance(transport, discovery.PinnedHTTPTransport) and trust_env is False
        return factory(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(discovery.httpx, "Client", client)


def draft(**kwargs):
    return {"provider": "openai", "protocol": "openai", "base_url": "https://example.com/v1", **kwargs}


def test_draft_and_saved_models_use_each_connections_credentials_without_saving(seed, client, monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200, json={"data": [{"id": "first", "name": "First model"}, {"id": "first"}, {"id": "second"}]}
        )

    provider(monkeypatch, respond)
    result = client.post(
        "/api/v1/connections/models", json=draft(api_key="draft-secret", extra_headers={"X-Test": "custom"})
    )
    assert result.status_code == 200 and result.json()["status"] == "ready"
    assert [row["id"] for row in result.json()["models"]] == ["first", "second"]
    assert (
        calls[-1].headers["authorization"] == "Bearer draft-secret"
        and calls[-1].headers["x-test"] == "custom"
    )
    assert str(calls[-1].url) == "https://example.com/v1/models"
    result = client.get("/api/v1/connections/connection/models")
    assert (
        result.json()["source"] == "provider"
        and calls[-1].headers["authorization"] == "Bearer provider-secret"
    )
    with transaction() as db:
        assert len(db.scalars(select(Connection)).all()) == 1
        row = db.get(Connection, "connection")
        assert row.model == "test-model" and row.last_test is None
        db.add(
            Connection(
                id="second",
                name="Second",
                provider="openai",
                protocol="openai",
                model="other",
                base_url="https://other.example/v1",
                secret=seal('{"api_key":"second-secret"}'),
            )
        )
    client.get("/api/v1/connections/second/models")
    assert (
        calls[-1].url.host == "other.example" and calls[-1].headers["authorization"] == "Bearer second-secret"
    )
    assert "secret" not in result.text


def test_edited_endpoint_cannot_receive_stored_key_or_headers(seed, client, monkeypatch):
    calls = []
    provider(monkeypatch, lambda request: calls.append(request) or httpx.Response(200, json={"data": []}))
    with transaction() as db:
        db.get(Connection, "connection").secret = seal(
            json.dumps({"api_key": "saved-key", "extra_headers": {"X-Private": "saved-header"}})
        )
    same = draft(connection_id="connection")
    assert client.post("/api/v1/connections/models", json=same).json()["status"] == "ready"
    assert calls[-1].headers["x-private"] == "saved-header"
    changed = {**same, "base_url": "https://different.example/v1"}
    assert client.post("/api/v1/connections/models", json=changed).status_code == 422
    assert (
        client.post("/api/v1/connections/models", json={**changed, "api_key": "replacement"}).status_code
        == 422
    )
    assert len(calls) == 1
    assert (
        client.post(
            "/api/v1/connections/models", json={**changed, "api_key": "replacement", "extra_headers": {}}
        ).json()["status"]
        == "ready"
    )
    assert "x-private" not in calls[-1].headers and calls[-1].headers["authorization"] == "Bearer replacement"
    assert client.post("/api/v1/connections/models", json={**same, "protocol": "anthropic-bedrock", "base_url": ""}).json()["status"] == "unsupported"
    assert len(calls) == 2


@pytest.mark.parametrize(
    "protocol,base,path,cursor",
    [
        ("anthropic", "https://example.com", "/v1/models", "after_id"),
        ("anthropic", "https://example.com/v1", "/v1/models", "after_id"),
        ("openai-responses", "https://example.com/v1", "/v1/models", "after"),
    ],
)
def test_paginated_provider_models(monkeypatch, protocol, base, path, cursor):
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.path == path
        if protocol == "anthropic":
            assert request.headers["x-api-key"] == "key"
            assert request.headers["anthropic-version"] == "2023-06-01"
        if len(calls) == 1:
            return httpx.Response(
                200, json={"data": [{"id": "a", "display_name": "Model A"}], "has_more": True, "last_id": "a"}
            )
        assert request.url.params[cursor] == "a"
        return httpx.Response(200, json={"data": [{"id": "b"}], "has_more": False})

    provider(monkeypatch, respond)
    result = model_discovery.api_models(
        ModelDiscoveryInput(**draft(protocol=protocol, base_url=base)), {"api_key": "key"}
    )
    assert [row.id for row in result.models] == ["a", "b"] and result.models[0].name == "Model A"


@pytest.mark.parametrize(
    "case,status",
    [
        ("timeout", "unavailable"),
        ("malformed", "unavailable"),
        ("oversized", "unavailable"),
        ("cursor", "unavailable"),
        ("bad-entry", "unavailable"),
        (302, "unavailable"),
        (401, "disconnected"),
        (403, "disconnected"),
        (404, "unsupported"),
        (405, "unsupported"),
        (429, "unavailable"),
        (500, "unavailable"),
    ],
)
def test_discovery_failures_are_bounded_and_do_not_echo_secrets(monkeypatch, case, status):
    calls = []

    def respond(request):
        calls.append(request)
        if case == "timeout":
            raise httpx.ReadTimeout("private-secret")
        if case == "oversized":
            return httpx.Response(200, content=b"x" * (discovery.MAX_BYTES + 1))
        if case == "malformed":
            return httpx.Response(200, content=b"private-secret")
        if case == "bad-entry":
            return httpx.Response(200, json={"data": [{"id": {"secret": "private-secret"}}]})
        if case == "cursor":
            return httpx.Response(200, json={"data": [], "has_more": True, "last_id": "same"})
        return httpx.Response(
            case, headers={"Location": "https://other.example/models"}, text="private-secret"
        )

    provider(monkeypatch, respond)
    result = model_discovery.api_models(ModelDiscoveryInput(**draft()), {"api_key": "private-secret"})
    assert result.status == status and not result.models
    assert "private-secret" not in result.model_dump_json() and len(calls) <= 2


def test_missing_key_bedrock_custom_auth_and_endpoint_validation(monkeypatch):
    calls = []
    provider(monkeypatch, lambda request: calls.append(request) or httpx.Response(200, json={"data": []}))
    assert model_discovery.api_models(ModelDiscoveryInput(**draft()), {}).status == "disconnected"
    assert (
        model_discovery.api_models(
            ModelDiscoveryInput(**draft(protocol="anthropic-bedrock", base_url="")), {}
        ).status
        == "unsupported"
    )
    assert not calls
    body = ModelDiscoveryInput(**draft(options={"auth_header": "X-Token"}))
    assert model_discovery.api_models(body, {"api_key": "custom"}).status == "ready"
    assert calls[-1].headers["x-token"] == "custom" and "authorization" not in calls[-1].headers
    monkeypatch.setattr(
        model_discovery, "safe_endpoint", lambda url: (_ for _ in ()).throw(ValueError("Private endpoint"))
    )
    with pytest.raises(ValueError, match="Private endpoint"):
        model_discovery.api_models(body, {"api_key": "custom"})
    assert len(calls) == 1


@pytest.mark.parametrize(
    "base_url,detail",
    [
        ("not-a-url", "Enter a complete provider URL starting with https:// or http://."),
        (
            "https://user:private-secret@example.com/v1",
            "Provider URLs cannot contain credentials, query parameters, or fragments",
        ),
    ],
)
def test_invalid_draft_endpoint_returns_validation_error(seed, client, monkeypatch, base_url, detail):
    monkeypatch.setattr(
        discovery.httpx, "Client", lambda **kwargs: pytest.fail("Invalid endpoints must not be called")
    )
    result = client.post("/api/v1/connections/models", json=draft(base_url=base_url, api_key="private-key"))
    assert result.status_code == 422
    assert result.json() == {"detail": detail}


@pytest.mark.parametrize("kind", ["chatgpt", "claude_code"])
def test_model_visibility_drafts_and_retired_auth(seed, client, github_stub, monkeypatch, kind):
    with transaction() as db:
        db.add(Connection(id="personal", name="Historical", kind=kind, owner_id=7,
                          provider="openai", protocol="native", model="", base_url="", secret=seal("{}")))
    monkeypatch.setattr(model_discovery, "api_models", lambda *a, **k: pytest.fail("Retired discovery must not call a provider"))
    assert client.get("/api/v1/connections/personal/models").status_code == 410
    assert client.get("/api/v1/connections/personal/models?repository_id=22").status_code == 410
    with transaction() as db:
        db.get(Membership, 7).role = "member"
    assert client.post("/api/v1/connections/models", json=draft(api_key="secret")).status_code == 403
    assert client.get("/api/v1/connections/missing/models").status_code == 404


def test_retired_setup_cannot_create_connections_or_runs(
    seed, client, github_stub, monkeypatch
):
    from test_review_flow import remote

    from code_mortis.integrations import github

    monkeypatch.setattr(github, "request", lambda *args, **kwargs: remote())
    assert client.post("/api/v1/connections", json={"name": "Personal", "kind": "chatgpt"}).status_code == 422
    with transaction() as db:
        db.add(Connection(id="personal", name="Historical", kind="chatgpt", owner_id=7,
                          provider="openai", protocol="native", model="old-model", base_url="", secret=seal("{}")))
    assert client.put("/api/v1/repositories/22", json={"enabled": True, "connection_id": "personal", "settings": {"model": "override"}}).status_code == 422
    assert client.post("/api/v1/pulls/pr/runs", json={"connection_id": "personal"}).status_code == 422
    with transaction() as db:
        assert not list(db.scalars(select(ReviewRun)))
    assert client.post("/api/v1/connections", json={"name": "API", **draft(), "api_key": "key"}).status_code == 422


def test_discovery_shares_the_dotenv_endpoint_policy_with_the_engine_transport(monkeypatch):
    for name in ("CM_ALLOW_PRIVATE_ENDPOINTS", "CM_TRUSTED_ENDPOINT_HOSTS"):
        monkeypatch.setenv(name, "")  # Restores the original environment after the test.
        monkeypatch.delenv(name)
    monkeypatch.setattr(settings(), "allow_private_endpoints", True)
    monkeypatch.setattr(settings(), "trusted_endpoint_hosts", "llm.internal")
    provider(monkeypatch, lambda request: httpx.Response(200, json={"data": [{"id": "local"}]}))
    connection = SimpleNamespace(protocol="openai", base_url="http://localhost:4000/v1", options={})
    assert [model.id for model in model_discovery.api_models(connection, {"api_key": "placeholder"}).models] == ["local"]
    assert os.environ["CM_ALLOW_PRIVATE_ENDPOINTS"] == "true"
    assert os.environ["CM_TRUSTED_ENDPOINT_HOSTS"] == "llm.internal"


@pytest.mark.parametrize("headers", [{"  ": "value"}, {"X-A": "one", "x-a ": "two"}])
def test_extra_header_names_cannot_be_empty_or_repeated_after_trimming(headers):
    with pytest.raises(ValueError, match="must not be empty or repeat"):
        ModelDiscoveryInput(**draft(extra_headers=headers))


def test_saved_key_does_not_follow_a_connection_to_another_endpoint(seed, client, monkeypatch):
    monkeypatch.setattr(connections, "safe_endpoint", lambda url: url)
    with transaction() as db:
        db.get(Connection, "connection").secret = seal(
            json.dumps({"api_key": "saved-key", "extra_headers": {"X-Private": "saved-header"}}))
    path = "/api/v1/connections/connection"

    def saved():
        with transaction() as db:
            row = db.get(Connection, "connection")
            return row.base_url, json.loads(unseal(row.secret))

    before = saved()
    body = {**draft(), "name": "Shared", "model": "test-model", "base_url": before[0]}
    assert client.put(path, json={**body, "name": "Renamed"}).status_code == 200
    assert saved() == before
    moved = {**body, "base_url": "https://different.example/v1"}
    for change in ({}, {"api_key": "replacement"}, {"extra_headers": {}}):
        assert client.put(path, json={**moved, **change}).status_code == 422
    assert saved() == before
    assert client.put(path, json={**moved, "api_key": "replacement", "extra_headers": {}}).status_code == 200
    assert saved() == ("https://different.example/v1", {"api_key": "replacement", "extra_headers": {}})
    assert client.put(path, json={**body, "protocol": "anthropic-bedrock"}).status_code == 200
    assert saved() == ("", {"api_key": "", "extra_headers": {}})
