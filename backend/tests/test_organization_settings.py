import pytest
from sqlalchemy import select
from test_installations import remote as remote  # pytest fixture

from code_mortis import jobs
from code_mortis.core import organizations
from code_mortis.core.db import now, transaction
from code_mortis.integrations import github
from code_mortis.models import Connection, Installation, Membership, OrganizationSettings, Repository
from code_mortis.schemas.common import RepoSettings

SETTINGS = "/api/v1/organizations/team/settings"
TEMPLATE = {
    "connection_id": "connection",
    "review": {"model": " gpt-template ", "automatic": False, "include_bot_prs": True, "auto_resolve": False,
               "effort": "high", "review_sensitivity": "broad", "second_pass": "candidates", "language": "Spanish"},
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
                   "effort": "medium", "review_sensitivity": "balanced", "second_pass": "candidates",
                   "language": "English"},
        "scan": {"effort": "high", "concurrency": 4, "exclusions": ""},
        "chat": {"enabled": True},
        "context": {"exclusions": "", "background": ""},
        "monthly_token_cap": None,
        "usage": {"month": organizations.month_start(now()).date().isoformat(), "tokens": 0},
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


@pytest.mark.parametrize("review, expected", [
    (None, "candidates"),  # No organization template.
    ({}, "candidates"),  # A template saved before the setting existed.
    ({"second_pass": "off"}, "off"),
])
def test_new_repositories_run_the_second_pass_by_default(remote, review, expected):
    remote["repositories"].append({"id": 23, "full_name": "owner/new", "private": True})
    with transaction() as db:
        if review is not None:
            db.add(OrganizationSettings(account_id=7, review=review))
    jobs.sync_repositories(10)
    with transaction() as db:
        repo = db.get(Repository, 23)
        assert repo.settings["second_pass"] == expected
        repo.settings = {**repo.settings, "second_pass": "all"}
    jobs.sync_repositories(10)
    with transaction() as db:
        # A later sync keeps the saved value.
        assert db.get(Repository, 23).settings["second_pass"] == "all"
        # An existing repository saved without a value keeps one pass.
        existing = db.get(Repository, 22)
        assert "second_pass" not in existing.settings
        assert RepoSettings.for_execution(existing.settings)["second_pass"] == "off"


def test_apply_previews_and_overwrites_existing_repositories_with_write_access(organization, client, github_stub, monkeypatch):
    with transaction() as db:
        db.add(Repository(id=23, installation_id=10, full_name="team/locked", enabled=False))
        db.add(Repository(id=24, installation_id=10, full_name="team/secret", enabled=False))
    updated_at = save(client).json()["updated_at"]

    def authorize(db, user, full_name, write=False, **kwargs):
        if full_name == "team/secret":
            raise github.GitHubError(404, "Not Found")
        if full_name == "team/locked" and write:
            raise github.GitHubError(403, "This action requires repository write access.")
        return {"id": {"team/project": 22, "team/locked": 23}[full_name], "permissions": {"pull": True, "push": not write or full_name != "team/locked"}}
    monkeypatch.setattr(github, "authorize_repo", authorize)

    preview = client.post(f"{SETTINGS}/apply", json={"dry_run": True, "expected_updated_at": updated_at})
    assert preview.status_code == 200, preview.text
    rows = {row["full_name"]: row for row in preview.json()["repositories"]}
    assert set(rows) == {"team/project", "team/locked"}  # Unreadable repositories stay unnamed.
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
                                                     "repository_ids": [22, 23, 24]})
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied"] is True
    with transaction() as db:
        repo = db.get(Repository, 22)
        assert repo.enabled and repo.settings["effort"] == "high" and repo.settings["model"] == "gpt-template"
        assert repo.settings["second_pass"] == "candidates"
        assert repo.settings["timeout_seconds"] == 900  # Fields outside the template keep their values.
        assert repo.scan_settings["exclusions"] == "fixtures/**" and repo.chat_settings["enabled"] is False
        assert db.get(Repository, 23).settings == {} and db.get(Repository, 24).settings == {}


def test_apply_requires_saved_settings_without_reporting_a_false_conflict(organization, client, github_stub):
    response = client.post(f"{SETTINGS}/apply", json={"dry_run": True, "expected_updated_at": None})
    assert response.status_code == 422 and "Save organization settings" in response.json()["detail"]
    stale = client.post(f"{SETTINGS}/apply", json={"dry_run": True, "expected_updated_at": "2026-01-01T00:00:00Z"})
    assert stale.status_code == 409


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


CONTEXT = {"exclusions": "vendor-src/**\nlegacy/**", "background": "Acme services use Python 3.13 and FastAPI."}


def test_context_adds_to_repository_policy_runs_and_chat_evidence(organization, client, github_stub, monkeypatch):
    from code_mortis.code_graph import service as graphs
    from code_mortis.code_graph import store
    from code_mortis.core import file_policy
    from code_mortis.models import PullRequest, User
    from code_mortis.reviews import service as reviews

    refreshed = []
    monkeypatch.setattr(graphs, "schedule_refresh", lambda db, repository_id, **kwargs: refreshed.append(repository_id))
    with transaction() as db:
        repo = db.get(Repository, 22)
        repo.settings = {**repo.settings, "exclusions": "fixtures/**", "background": "Payments owns refunds."}
    saved = save(client, {**TEMPLATE, "context": CONTEXT})
    assert saved.status_code == 200, saved.text
    assert saved.json()["context"] == CONTEXT
    assert refreshed == [22]
    with transaction() as db:
        repo = db.get(Repository, 22)
        assert repo.organization_context == CONTEXT
        assert repo.settings["exclusions"] == "fixtures/**"  # The repository's own value is unchanged.
        assert store.policy(repo)["exclusions"] == ["fixtures/**", "legacy/**", "vendor-src/**"]
        effective = file_policy.effective_settings(repo)
        assert effective["background"] == f"{CONTEXT['background']}\n\nPayments owns refunds."
        run = reviews.create_run(db, db.get(PullRequest, "pr"), repo, "manual", db.get(User, 7))
        settings = run.config["settings"]
        assert file_policy.policy(settings)["exclusions"] == ["fixtures/**", "legacy/**", "vendor-src/**"]
        assert settings["background"].startswith(CONTEXT["background"])

    monkeypatch.setattr(github, "visible_repositories", lambda db, user: [db.get(Repository, 22)])
    listed = client.get("/api/v1/repositories").json()[0]
    assert listed["organization_context"] == CONTEXT and listed["settings"]["exclusions"] == "fixtures/**"

    # Saving the same context again leaves graphs alone; clearing it removes the copy.
    updated_at = saved.json()["updated_at"]
    unchanged = save(client, {**TEMPLATE, "context": CONTEXT}, updated_at)
    assert unchanged.status_code == 200 and refreshed == [22]
    cleared = save(client, {**TEMPLATE, "context": {"exclusions": "", "background": ""}}, unchanged.json()["updated_at"])
    assert cleared.status_code == 200 and refreshed == [22, 22]
    with transaction() as db:
        repo = db.get(Repository, 22)
        assert repo.organization_context == {} and store.policy(repo)["exclusions"] == ["fixtures/**"]


def test_context_rejects_inclusion_overrides_and_full_bounds_still_merge(organization, client, monkeypatch):
    from code_mortis.code_graph import service as graphs
    from code_mortis.code_graph import store

    monkeypatch.setattr(graphs, "schedule_refresh", lambda *args, **kwargs: None)
    rejected = save(client, {**TEMPLATE, "context": {"exclusions": "!src/**", "background": ""}})
    assert rejected.status_code == 422
    longest = ",".join(f"o{index:04d}/**" for index in range(444))[:4000].rstrip(",")
    assert save(client, {**TEMPLATE, "context": {"exclusions": longest, "background": ""}}).status_code == 200
    with transaction() as db:
        repo = db.get(Repository, 22)
        repo.settings = {**repo.settings, "exclusions": longest.replace("o", "r")}
        assert len(store.policy(repo)["exclusions"]) > 800


def test_sync_gives_transferred_repositories_their_new_organization_context(remote, client):
    with transaction() as db:
        db.add(OrganizationSettings(account_id=7, exclusions="generated-docs/**", background="Owner context."))
        db.get(Repository, 22).organization_context = {"exclusions": "old/**", "background": "Old org."}
    jobs.sync_repositories(10)
    with transaction() as db:
        assert db.get(Repository, 22).organization_context == {
            "exclusions": "generated-docs/**", "background": "Owner context."}


def test_single_sources_keep_their_pattern_bound_while_merged_policy_accepts_both():
    from code_mortis.core import file_policy

    source = "a" * 4001
    with pytest.raises(ValueError, match="at most 4,000 characters"):
        file_policy.patterns(source)
    merged = "\n".join(["o" * 4000, "r" * 4000])
    assert len(file_policy.policy({"exclusions": merged})["exclusions"]) == 2
    with pytest.raises(ValueError, match="at most 8,001 characters"):
        file_policy.policy({"exclusions": merged + "xx"})
