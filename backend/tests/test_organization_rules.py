import pytest
from sqlalchemy import select

from code_mortis.core.db import transaction
from code_mortis.integrations import github
from code_mortis.models import CustomReviewRule, Installation, Membership, Repository
from code_mortis.reviews import planning, rules

ORG_RULES = "/api/v1/organizations/TEAM/review-rules"


def rule(name, instructions, glob="", active=True):
    return {"name": name, "instructions": instructions, "glob": glob, "active": active}


def update(client, expected, operation, **fields):
    return client.put(ORG_RULES, json={"expected_rules": expected, "change": {"operation": operation, **fields}})


@pytest.fixture
def organization(seed):
    with transaction() as db:
        db.get(Installation, 10).account_id = 77


def test_organization_rules_crud_with_concurrency_and_glob_only_targets(organization, client, github_stub, monkeypatch):
    listed = client.get(ORG_RULES)
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"account": "team", "rules": []}

    added = update(client, [], "add", rule={**rule("Logging", "Never log tokens."), "globs": ["**/*.py"]})
    assert added.status_code == 200, added.text
    records = added.json()
    assert records[0]["name"] == "Logging" and records[0]["globs"] == ["**/*.py"]
    assert update(client, [], "delete", index=0).status_code == 409

    with_files = update(client, records, "add", rule={**rule("Pinned", "Check it."), "files": ["main.py"]})
    assert with_files.status_code == 422 and "glob patterns" in with_files.json()["detail"]

    inactive = update(client, records, "edit", index=0, rule={**rule("Logging", "Never log tokens."),
                                                               "globs": ["**/*.py"], "active": False})
    assert inactive.status_code == 200 and inactive.json()[0]["active"] is False
    assert update(client, inactive.json(), "edit", index=3, rule=rule("Missing", "None.")).status_code == 422
    deleted = update(client, inactive.json(), "delete", index=0)
    assert deleted.status_code == 200 and deleted.json() == []
    with transaction() as db:
        assert db.scalars(select(CustomReviewRule)).all() == []


def test_effective_rules_order_scopes_and_ignore_other_organizations(organization, client, github_stub, monkeypatch):
    with transaction() as db:
        db.add(Installation(id=11, account="other", account_id=88))
        db.add_all([
            CustomReviewRule(scope="repository", repository_id=22, position=0, definition=rule("Repo", "Repository rule")),
            CustomReviewRule(scope="organization", account_id=77, position=0, definition=rule("Org", "Organization rule")),
            CustomReviewRule(scope="organization", account_id=77, position=1,
                             definition=rule("Paused", "Inactive organization rule", active=False)),
            CustomReviewRule(scope="organization", account_id=88, position=0, definition=rule("Other", "Other rule")),
            CustomReviewRule(scope="workspace", position=0, definition=rule("Workspace", "Workspace rule")),
        ])
    with transaction() as db:
        records, sources = rules.effective(db, 22)
        assert [item.name for item in records] == ["Workspace", "Org", "Paused", "Repo"]
        assert sources == ["workspace", "organization", "organization", "repository"]
        drafted, draft_sources = rules.effective(db, 22, repository_draft=[])
        assert [item.name for item in drafted] == ["Workspace", "Org", "Paused"]
        assert draft_sources == ["workspace", "organization", "organization"]
    execution = [item.for_execution() for item in records]
    _, matches = planning.resolve_rules("main.py", {"layers": [{"rules": []}, {"rules": []}]}, execution, sources=sources)
    assert [(match["source"], match["name"]) for match in matches] == [
        ("mortis", "Mortis built-in rule"), ("workspace", "Workspace"), ("organization", "Org"), ("repository", "Repo"),
    ]

    monkeypatch.setattr(github, "visible_repositories", lambda db, user: [db.get(Repository, 22)])
    assert client.get("/api/v1/repositories").json()[0]["organization_rule_count"] == 1


def test_organization_rules_survive_reinstall_under_the_same_account(organization, client, github_stub):
    assert update(client, [], "add", rule=rule("Logging", "Never log tokens.")).status_code == 200
    with transaction() as db:
        db.get(Installation, 10).active = False
        db.add(Installation(id=12, account="team-renamed", account_id=77))
        db.get(Repository, 22).installation_id = 12
    with transaction() as db:
        assert [item.name for item in rules.effective(db, 22)[0]] == ["Logging"]
    assert client.get(ORG_RULES).status_code == 404
    renamed = client.get("/api/v1/organizations/team-renamed/review-rules")
    assert renamed.status_code == 200 and [item["name"] for item in renamed.json()["rules"]] == ["Logging"]


@pytest.mark.parametrize("case", ["member", "unknown", "inactive", "no_account", "invalid"])
def test_organization_rules_require_admin_and_an_active_account(organization, client, github_stub, case):
    path = ORG_RULES
    with transaction() as db:
        if case == "member":
            db.get(Membership, 7).role = "member"
        elif case == "inactive":
            db.get(Installation, 10).active = False
        elif case == "no_account":
            db.get(Installation, 10).account_id = None
    if case == "unknown":
        path = "/api/v1/organizations/nobody/review-rules"
    elif case == "invalid":
        path = "/api/v1/organizations/-bad-/review-rules"
    expected = {"member": 403, "invalid": 422}.get(case, 404)
    assert client.get(path).status_code == expected
    body = {"expected_rules": [], "change": {"operation": "add", "rule": rule("Denied", "Denied.")}}
    assert client.put(path, json=body).status_code == expected
    with transaction() as db:
        assert db.scalars(select(CustomReviewRule)).all() == []
