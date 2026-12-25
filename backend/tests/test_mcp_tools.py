"""Tool behavior with seeded data; transport and authorization are tested separately."""

import asyncio
import json

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from code_mortis.mcp import tools as mcp_tools
from code_mortis.mcp.tools import (
    CreateIssueInput,
    FindingScopedInput,
    FindingStatusInput,
    ReportInput,
    RunScopedInput,
    StartReviewInput,
    TriageInput,
    UpdateRepositoryInput,
)

CALLS = []
TEST_USER_ID = 7


def fake_invoke_tool(domain, scope, name, arguments, callback, *, request_key=None, approval=False):
    from code_mortis.core.db import transaction
    from code_mortis.models import User

    CALLS.append({"domain": domain, "scope": scope, "name": name,
                  "request_key": request_key, "approval": approval})
    with transaction() as db:
        user = db.get(User, TEST_USER_ID)
        result = callback(db, user)
    return result.model_dump(mode="json") if hasattr(result, "model_dump") else result


@pytest.fixture(autouse=True)
def stub_invoke_tool(monkeypatch):
    monkeypatch.setattr(mcp_tools, "invoke_tool", fake_invoke_tool)


@pytest.fixture(autouse=True)
def stub_github(monkeypatch, seed):
    from sqlalchemy import select

    from code_mortis.integrations import github
    from code_mortis.models import Repository

    monkeypatch.setattr(
        github, "authorize_repo", lambda db, user, full_name, *args, **kwargs: {"id": db.scalar(select(Repository.id).where(Repository.full_name == full_name)) if db is not None else 22, "permissions": {"pull": True, "push": True}})
    monkeypatch.setattr(
        github, "visible_repositories",
        lambda db, user: list(db.scalars(select(Repository).where(Repository.active.is_(True)))))
    monkeypatch.setattr(github, "installation_token", lambda *args, **kwargs: "installation-token")
    monkeypatch.setattr(github, "user_token", lambda *args, **kwargs: "user-token")
    CALLS.clear()


def seed_security_finding(seed):
    from code_mortis.core.db import transaction
    from code_mortis.models import SecurityFinding, SecurityScan
    from code_mortis.security_scans.engine import secure_digest

    material = "synthetic-secret-material"
    with transaction() as db:
        scan = SecurityScan(repository_id=seed["repo"].id, actor_id=7, connection_id="connection",
                            request_key="scan-key", branch="main", head_sha="a" * 40, config={})
        db.add(scan)
        db.flush()
        finding = SecurityFinding(
            repository_id=seed["repo"].id, fingerprint="fp-1", kind="secret", severity="high",
            title="Exposed key", path="app.py", first_scan_id=scan.id, last_scan_id=scan.id,
            evidence={"kind": "secret", "source_sha": "a" * 40, "rule_id": "fixture",
                      "match_offset": 0, "match_bytes": len(material),
                      "identity": secure_digest("fixture\0" + material)},
            version=0)
        db.add(finding)
        db.flush()
        return {"scan_id": scan.id, "finding_id": finding.id, "material": material}


def test_catalog_registers_each_group_once():
    from mcp.server import MCPServer

    server = MCPServer(name="unified")
    mcp_tools.register_tools(server)
    tools = asyncio.run(server.list_tools())
    entries = [entry for catalog in mcp_tools.TOOL_CATALOGS.values() for entry in catalog]
    names = {tool.name for tool in tools}
    assert len(names) == len(tools) == len(entries)
    assert names == {entry[1] for entry in entries}
    assert {"reviews_start_review", "security_start_scan", "code_get_source", "management_get_instance_settings"} <= names
    assert not any("proxy" in name or "openapi" in name for name in names)


def test_catalog_meta_scopes_match_prefixes():
    from mcp.server import MCPServer

    server = MCPServer(name="catalog-meta")
    mcp_tools.register_tools(server)
    tools = asyncio.run(server.list_tools())
    by_name = {tool.name: tool for tool in tools}
    assert len(by_name) == len(tools)
    for tool in tools:
        scope = (tool.meta or {}).get("scope")
        assert scope, tool.name
        assert scope.split(":")[0] in {"reviews", "security", "instance", "connections", "code"}, tool.name
        if tool.name.startswith("reviews_"):
            assert scope.startswith("reviews:"), tool.name
        if tool.name.startswith("management_"):
            assert scope in {"instance:manage", "connections:manage"}, tool.name
    read_tools = [name for _, name, _, _, read_only in mcp_tools.REVIEW_TOOLS if read_only]
    read_tools += [name for _, name, _, _, read_only in mcp_tools.SECURITY_TOOLS if read_only]
    read_tools += [name for _, name, _, _, read_only in mcp_tools.MANAGEMENT_TOOLS if read_only]
    for name in read_tools:
        assert by_name[name].annotations and by_name[name].annotations.read_only_hint is True


def test_unregistered_tool_has_no_permissions():
    assert mcp_tools.tool_group_and_scope("unregistered") is None


def test_list_pull_requests_returns_seeded_pr(seed):
    from code_mortis.schemas.common import InboxFilters

    result = mcp_tools.reviews_list_pull_requests(InboxFilters())
    assert result["total"] >= 1
    assert any(item["id"] == "pr" for page in result["groups"] for item in page["items"])


def test_update_connection_preserves_credentials_and_target(seed):
    from code_mortis.core.db import transaction
    from code_mortis.core.security import unseal
    from code_mortis.models import Connection

    with transaction() as db:
        secret = json.loads(unseal(db.get(Connection, "connection").secret))
    result = mcp_tools.management_update_connection(mcp_tools.UpdateConnectionInput(
        connection_id="connection", name="Renamed connection", provider="openai", protocol="openai",
        model="updated-model", base_url="https://example.com/v1", request_key="update-connection-key"))
    assert result["id"] == "connection"
    assert result["name"] == "Renamed connection"
    assert result["model"] == "updated-model"
    with transaction() as db:
        assert json.loads(unseal(db.get(Connection, "connection").secret)) == secret
    assert CALLS[-1] == {"domain": "management", "scope": "connections:manage",
        "name": "management_update_connection", "request_key": "update-connection-key", "approval": True}


def test_run_and_finding_not_found(seed):
    with pytest.raises(HTTPException):
        mcp_tools.reviews_get_run(RunScopedInput(run_id="missing"))
    with pytest.raises(HTTPException):
        mcp_tools.reviews_get_finding(FindingScopedInput(finding_id="missing"))


def test_review_repository_results_omit_other_groups_settings(seed):
    repo_id = seed["repo"].id
    listed = mcp_tools.reviews_list_repositories()
    assert [item["id"] for item in listed] == [repo_id]
    updated = mcp_tools.reviews_update_repository_config(UpdateRepositoryInput(
        repository_id=repo_id, enabled=False, request_key="update-review-settings-key"))
    for result in [listed[0], updated]:
        assert "settings" in result
        assert not {"security", "scan_settings", "code_graph_enabled", "code_graph_limits"} & result.keys()


def test_management_personal_connection_grants_obey_repository_selection(seed, monkeypatch):
    from code_mortis.core.db import transaction
    from code_mortis.integrations import github
    from code_mortis.models import Connection, ConnectionGrant, Repository

    selected = seed["repo"].id
    unselected = 23
    with transaction() as db:
        db.add(Repository(id=unselected, installation_id=10, full_name="team/other", enabled=True))
        db.add(Connection(id="personal", name="Personal", provider="openai", kind="codex", owner_id=TEST_USER_ID,
                          protocol="openai", model="test", base_url="", secret="sealed"))
        db.flush()
        db.add_all([ConnectionGrant(connection_id="personal", repository_id=repo_id)
                    for repo_id in (selected, unselected)])

    def scoped_invoke_tool(domain, scope, name, arguments, callback, **kwargs):
        def restricted(db, user):
            user.mcp_repository_ids = frozenset({selected})
            return callback(db, user)

        return fake_invoke_tool(domain, scope, name, arguments, restricted, **kwargs)

    monkeypatch.setattr(mcp_tools, "invoke_tool", scoped_invoke_tool)
    monkeypatch.setattr(github, "visible_repositories", lambda db, user: [
        db.get(Repository, repository_id) for repository_id in user.mcp_repository_ids
    ])
    assert mcp_tools.management_list_connection_grants(mcp_tools.ConnectionRef(connection_id="personal")) == [
        {"repository_id": selected, "automatic": False},
    ]
    with pytest.raises(HTTPException, match="not selected"):
        mcp_tools.management_revoke_repository_access(mcp_tools.RevokeAccessInput(
            connection_id="personal", repository_id=unselected, request_key="scope-check-denied"))
    assert mcp_tools.management_revoke_repository_access(mcp_tools.RevokeAccessInput(
        connection_id="personal", repository_id=selected, request_key="scope-check-allowed")) == {"ok": True}
    with transaction() as db:
        assert db.get(ConnectionGrant, ("personal", selected)) is None
        assert db.get(ConnectionGrant, ("personal", unselected)) is not None


def test_dismiss_requires_reason():
    with pytest.raises(ValidationError):
        FindingStatusInput(finding_id="x", status="dismissed", reason="  ")


def test_triage_updates_state_and_rejects_stale_version(seed):
    ids = seed_security_finding(seed)
    result = mcp_tools.security_triage_finding(
        TriageInput(finding_id=ids["finding_id"], state="false_positive",
                    reason="test fixture decision", version=0,
                    request_key="triage-key-12345678"))
    assert result["state"] == "false_positive"
    assert result["version"] == 1
    with pytest.raises(HTTPException):
        mcp_tools.security_triage_finding(
            TriageInput(finding_id=ids["finding_id"], state="open",
                        reason="stale write", version=0, request_key="triage-key-87654321"))
    assert CALLS[-1]["scope"] == "security:write"
    assert CALLS[-1]["request_key"] == "triage-key-87654321"


def test_triage_redacts_connection_secret(seed):
    from sqlalchemy import select

    from code_mortis.core.db import transaction
    from code_mortis.models import SecurityActivity

    ids = seed_security_finding(seed)
    mcp_tools.security_triage_finding(
        TriageInput(finding_id=ids["finding_id"], state="accepted_risk",
                    reason=f'key provider-secret and {ids["material"]} leaked here', version=0,
                    request_key="redact-key-12345678"))
    with transaction() as db:
        rows = db.scalars(select(SecurityActivity).where(
            SecurityActivity.finding_id == ids["finding_id"],
            SecurityActivity.action == "finding_triaged")).all()
        assert rows, "triage must preserve an audit trail"
        for row in rows:
            assert "provider-secret" not in str(row.detail)
            assert ids["material"] not in str(row.detail)
            assert "leaked here" in str(row.detail)


def test_create_issue_rejects_credential_material(seed, monkeypatch):
    from code_mortis.integrations import github

    monkeypatch.setattr(
        github, "authorize_repo",
        lambda *args, **kwargs: {"permissions": {"pull": True, "push": True}, "private": False})
    ids = seed_security_finding(seed)
    with pytest.raises(ValueError, match="credential"):
        mcp_tools.security_create_issue(CreateIssueInput(
            finding_id=ids["finding_id"], title="Leak", body="contains provider-secret",
            version=0, public=True, request_key="issue-key-12345678"))
    assert CALLS[-1]["approval"] is True

    result = mcp_tools.security_preview_issue(FindingScopedInput(finding_id=ids["finding_id"]))
    assert result["public"] is True
    assert result["version"] == 0


def test_admin_gates_preserved(seed):
    from code_mortis.core.db import transaction
    from code_mortis.models import Membership, User

    global TEST_USER_ID
    with transaction() as db:
        db.add(User(id=8, login="member", role="member"))
        db.add(Membership(github_id=8, login="member", role="member"))
    TEST_USER_ID = 8
    try:
        with pytest.raises(HTTPException):
            mcp_tools.reviews_update_repository_config(
                UpdateRepositoryInput(repository_id=22, request_key="admin-key-12345678"))
        with pytest.raises(HTTPException):
            mcp_tools.management_get_instance_settings()
    finally:
        TEST_USER_ID = 7
    result = mcp_tools.management_get_instance_settings()
    assert result["public_url"]
    assert result["members"]


def test_report_is_bounded(seed):
    from code_mortis.core.db import transaction
    from code_mortis.models import SecurityScan

    ids = seed_security_finding(seed)
    with transaction() as db:
        scan = db.get(SecurityScan, ids["scan_id"])
        scan.report = {"findings": [{"title": "x" * 1000, "path": f"file-{i}.py"} for i in range(2000)]}
    result = mcp_tools.security_get_report(ReportInput(scan_id=ids["scan_id"], format="json"))
    assert result["truncated"] is True
    assert len(result["content"]) <= mcp_tools.REPORT_MAX_CHARS


def test_start_review_uses_request_key(seed, monkeypatch):
    from code_mortis.integrations import github

    monkeypatch.setattr(github, "request", lambda *args, **kwargs: {
        "number": 3, "title": "Fix retry logic", "user": {"login": "owner"},
        "html_url": "https://github.com/team/project/pull/3", "state": "open",
        "head": {"sha": "a" * 40, "ref": "fix/retries", "repo": {"id": 22}},
        "base": {"sha": "b" * 40}})
    result = mcp_tools.reviews_start_review(
        StartReviewInput(pr_id="pr", connection_id="connection", request_key="review-key-12345678"))
    assert result["pr_id"] == "pr"
    assert result["status"] in {"queued", "running"}
    assert CALLS[-1]["request_key"] == "review-key-12345678"


def test_a_connection_created_without_a_key_waits_for_the_administrator(seed, client):
    body = {"name": "From MCP", "provider": "openai", "protocol": "openai", "model": "test-model",
            "base_url": "https://api.openai.com/v1"}
    created = mcp_tools.management_create_connection(mcp_tools.ManagementConnectionInput(**body, request_key="create-connection-one"))
    assert created["has_key"] is False and "No API key" in created["last_test"]
    path = f"/api/v1/connections/{created['id']}"
    assert client.put(path, json=body).status_code == 422
    completed = client.put(path, json={**body, "api_key": "added-in-browser"})
    assert completed.status_code == 200 and completed.json()["has_key"] and completed.json()["last_test"] is None


def test_security_findings_reject_an_ordering_of_the_other_list(seed):
    scan_id = seed_security_finding(seed)["scan_id"]
    listing = mcp_tools.SecurityFindingsInput
    for params in ({"repository_id": 22, "ordering": "position"}, {"scan_id": scan_id, "ordering": "created_at"}):
        with pytest.raises(HTTPException) as error:
            mcp_tools.security_list_findings(listing(**params))
        assert error.value.status_code == 422 and "-severity" in error.value.detail
    assert mcp_tools.security_list_findings(listing(repository_id=22, ordering="created_at"))["total"] == 1
    assert "items" in mcp_tools.security_list_findings(listing(scan_id=scan_id, ordering="position"))
