import pytest
from sqlalchemy import select
from test_installations import remote as remote  # pytest fixture

from code_mortis import jobs
from code_mortis.core.db import transaction
from code_mortis.integrations import github
from code_mortis.models import Connection, Installation, Membership, OrganizationSettings, Repository

SETTINGS = "/api/v1/organizations/team/settings"
TEMPLATE = {
    "connection_id": "connection",
    "review": {"model": " gpt-template ", "automatic": False, "include_bot_prs": True, "auto_resolve": False,
               "effort": "high", "review_sensitivity": "broad", "language": "Spanish"},
    "scan": {"effort": "low", "concurrency": 2, "exclusions": "fixtures/**"},
    "chat": {"enabled": False},
}


@pytest.fixture
def organization(seed):
    with transaction() as db:
        db.get(Installation, 10).account_id = 77


def save(client, body=TEMPLATE, expected=None):
    return client.put(SETTINGS, json={**body, "expected_updated_at": expected})


def test_settings_default_to_new_repository_values_and_save_with_a_concurrency_fence(organization, client):
    initial = client.get(SETTINGS)
    assert initial.status_code == 200, initial.text
    assert initial.json() == {
        "account": "team", "connection_id": None, "updated_at": None,
        "review": {"model": "", "automatic": True, "include_bot_prs": False, "auto_resolve": False,
                   "effort": "medium", "review_sensitivity": "balanced", "language": "English"},
        "scan": {"effort": "high", "concurrency": 4, "exclusions": ""},
        "chat": {"enabled": True},
    }
    saved = save(client)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["review"]["model"] == "gpt-template" and body["updated_at"]
    assert save(client).status_code == 409
    again = save(client, {**TEMPLATE, "chat": {"enabled": True}}, body["updated_at"])
    assert again.status_code == 200 and again.json()["chat"] == {"enabled": True}


@pytest.mark.parametrize("change, message", [
    ({"connection_id": None}, "connection before choosing a model"),
    ({"connection_id": "missing"}, "shared API connection"),
    ({"scan": {**TEMPLATE["scan"], "exclusions": "!keep/**"}}, None),
])
def test_settings_reject_invalid_templates(organization, client, change, message):
    response = save(client, {**TEMPLATE, **change})
    assert response.status_code == 422
    if message:
        assert message in response.json()["detail"]
    with transaction() as db:
        assert db.get(OrganizationSettings, 77) is None


def test_new_repositories_copy_the_template_and_stay_disabled(remote, client):
    remote["repositories"].append({"id": 23, "full_name": "owner/new", "private": True})
    with transaction() as db:
        db.add(OrganizationSettings(account_id=7, connection_id="connection", review=TEMPLATE["review"] | {"model": "gpt-template"},
                                    scan=TEMPLATE["scan"], chat=TEMPLATE["chat"]))
    jobs.sync_repositories(10)
    with transaction() as db:
        repo = db.get(Repository, 23)
        assert not repo.enabled and repo.connection_id == "connection"
        # Values equal to the repository defaults stay implicit, like a repository saved without them.
        expected = {key: value for key, value in (TEMPLATE["review"] | {"model": "gpt-template"}).items()
                    if key != "auto_resolve"}
        assert repo.settings == expected
        assert repo.scan_settings == TEMPLATE["scan"] and repo.chat_settings == {"enabled": False}
        existing = db.get(Repository, 22)
        assert "effort" not in existing.settings and existing.chat_settings != {"enabled": False}


def test_apply_previews_and_overwrites_existing_repositories_with_write_access(organization, client, github_stub, monkeypatch):
    with transaction() as db:
        db.add(Repository(id=23, installation_id=10, full_name="team/locked", enabled=False))
    updated_at = save(client).json()["updated_at"]

    def authorize(db, user, full_name, write=False, **kwargs):
        if full_name == "team/locked":
            raise github.GitHubError(403, "This action requires repository write access.")
        return {"id": 22, "permissions": {"pull": True, "push": True}}
    monkeypatch.setattr(github, "authorize_repo", authorize)

    preview = client.post(f"{SETTINGS}/apply", json={"dry_run": True, "expected_updated_at": updated_at})
    assert preview.status_code == 200, preview.text
    rows = {row["full_name"]: row for row in preview.json()["repositories"]}
    assert rows["team/locked"]["skipped_reason"] and rows["team/locked"]["changes"] == []
    changes = {change["field"]: change for change in rows["team/project"]["changes"]}
    assert changes["settings.effort"] == {"field": "settings.effort", "before": "medium", "after": "high"}
    assert changes["chat_settings.enabled"]["after"] is False
    assert "connection_id" not in changes  # The repository already uses the template connection.
    with transaction() as db:
        assert db.get(Repository, 22).settings.get("effort") != "high"

    assert client.post(f"{SETTINGS}/apply", json={"dry_run": False, "expected_updated_at": None,
                                                  "repository_ids": [22]}).status_code == 409
    applied = client.post(f"{SETTINGS}/apply", json={"dry_run": False, "expected_updated_at": updated_at,
                                                     "repository_ids": [22, 23]})
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied"] is True
    with transaction() as db:
        repo = db.get(Repository, 22)
        assert repo.enabled and repo.settings["effort"] == "high" and repo.settings["model"] == "gpt-template"
        assert repo.settings["timeout_seconds"] == 900  # Fields outside the template keep their values.
        assert repo.scan_settings["exclusions"] == "fixtures/**" and repo.chat_settings["enabled"] is False
        assert db.get(Repository, 23).settings == {}


def test_apply_refuses_to_leave_an_enabled_repository_without_a_model(organization, client, github_stub):
    with transaction() as db:
        db.add(Connection(id="blank", name="Blank", provider="openai", protocol="openai", model="",
                          base_url="https://example.com/v1", secret=db.get(Connection, "connection").secret))
    updated_at = save(client, {**TEMPLATE, "connection_id": "blank",
                               "review": {**TEMPLATE["review"], "model": ""}}).json()["updated_at"]
    response = client.post(f"{SETTINGS}/apply", json={"dry_run": False, "expected_updated_at": updated_at,
                                                      "repository_ids": [22]})
    assert response.status_code == 422 and "needs a model" in response.json()["detail"]
    with transaction() as db:
        assert db.get(Repository, 22).connection_id == "connection"


def test_connections_used_by_organization_defaults_cannot_be_deleted(organization, client):
    with transaction() as db:
        db.add(Connection(id="spare", name="Spare", provider="openai", protocol="openai", model="m",
                          base_url="https://example.com/v1", secret=db.get(Connection, "connection").secret))
    assert save(client, {**TEMPLATE, "connection_id": "spare"}).status_code == 200
    response = client.delete("/api/v1/connections/spare")
    assert response.status_code == 409 and "organization defaults" in response.json()["detail"]


@pytest.mark.parametrize("case", ["member", "unknown"])
def test_settings_require_admin_and_an_active_account(organization, client, case):
    path = SETTINGS
    if case == "member":
        with transaction() as db:
            db.get(Membership, 7).role = "member"
    else:
        path = "/api/v1/organizations/nobody/settings"
    expected = 403 if case == "member" else 404
    assert client.get(path).status_code == expected
    assert client.put(path, json={**TEMPLATE, "expected_updated_at": None}).status_code == expected
    assert client.post(f"{path}/apply", json={"dry_run": True, "expected_updated_at": None}).status_code == expected
    with transaction() as db:
        assert db.scalars(select(OrganizationSettings)).all() == []
