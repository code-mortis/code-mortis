from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_activity import visible_repos

from code_mortis import jobs
from code_mortis.core import organizations
from code_mortis.core.db import now, transaction
from code_mortis.core.security import digest
from code_mortis.main import app
from code_mortis.models import (
    ActivityReadReceipt,
    AnalysisAttempt,
    AnalysisPlan,
    AnalysisTask,
    Installation,
    Job,
    LoginSession,
    Membership,
    OrganizationSettings,
    OrganizationUsageAlert,
    User,
)

SETTINGS = "/api/v1/organizations/team/settings"


@pytest.fixture
def organization(seed):
    with transaction() as db:
        db.get(Installation, 10).account_id = 77


def attempt(db, identity, *, state="known", usage=None, reserved=0, started_at=None):
    """One engine attempt on repository 22, the smallest record that budgets count."""
    db.add(Job(id=f"job-{identity}", kind="review", status="done", payload={}))
    db.flush()
    db.add(AnalysisPlan(id=f"plan-{identity}", job_id=f"job-{identity}", repository_id=22, snapshot={}))
    db.flush()
    db.add(AnalysisTask(id=f"task-{identity}", plan_id=f"plan-{identity}", key="analysis", stage="analysis",
                        input_hash="0" * 64, scope=[], dependencies=[]))
    db.flush()
    db.add(AnalysisAttempt(task_id=f"task-{identity}", number=1, job_attempt=1, lease_until=now(),
                           status="done", reserved_tokens=reserved, usage_tokens=usage, usage_state=state,
                           started_at=started_at or now()))


def test_monthly_usage_counts_known_and_unknown_attempts_in_the_current_month(organization):
    start = organizations.month_start(now())
    with transaction() as db:
        attempt(db, "known", usage=1200, reserved=5000)
        attempt(db, "unknown", state="unknown", reserved=800)
        attempt(db, "inflight", state="reserved", reserved=9000)
        attempt(db, "last-month", usage=99999, started_at=start - timedelta(seconds=1))
    with transaction() as db:
        assert organizations.monthly_usage(db, [77], start) == {77: 2000}
        assert organizations.monthly_usage(db, [88], start) == {}


def test_month_start_uses_calendar_months_in_utc():
    local = datetime(2026, 12, 1, 1, 30, tzinfo=UTC) + timedelta(hours=-3)  # 22:30 on November 30, UTC-3
    assert organizations.month_start(local) == datetime(2026, 11, 1, tzinfo=UTC)


def test_settings_save_the_cap_and_report_current_usage(organization, client):
    with transaction() as db:
        attempt(db, "used", usage=4000)
    body = {"monthly_token_cap": 10000, "expected_updated_at": None}
    saved = client.put(SETTINGS, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["monthly_token_cap"] == 10000
    assert saved.json()["usage"] == {"month": organizations.month_start(now()).date().isoformat(), "tokens": 4000}
    assert client.put(SETTINGS, json={**body, "monthly_token_cap": 10,
                                      "expected_updated_at": saved.json()["updated_at"]}).status_code == 422
    cleared = client.put(SETTINGS, json={"monthly_token_cap": None, "expected_updated_at": saved.json()["updated_at"]})
    assert cleared.status_code == 200 and cleared.json()["monthly_token_cap"] is None


def test_periodic_check_records_each_threshold_once_per_month(organization):
    with transaction() as db:
        db.add(OrganizationSettings(account_id=77, monthly_token_cap=10000))
        db.add(OrganizationSettings(account_id=88))  # No cap: never warned.
        attempt(db, "first", usage=7999)
    jobs.check_organization_budgets()
    with transaction() as db:
        assert db.scalars(select(OrganizationUsageAlert)).all() == []
        attempt(db, "second", usage=1)
    jobs.check_organization_budgets()
    jobs.check_organization_budgets()
    with transaction() as db:
        assert [(row.threshold, row.tokens) for row in db.scalars(select(OrganizationUsageAlert))] == [(80, 8000)]
        attempt(db, "third", usage=3000)
    with transaction() as db:
        assert organizations.record_budget_alerts(db, now()) == 1
        assert organizations.record_budget_alerts(db, now()) == 0
        assert sorted(row.threshold for row in db.scalars(select(OrganizationUsageAlert))) == [80, 100]


def test_budget_warnings_reach_administrators_in_the_inbox(organization, client, github_stub, monkeypatch):
    visible_repos(monkeypatch)
    with transaction() as db:
        db.add(OrganizationSettings(account_id=77, monthly_token_cap=1000))
        attempt(db, "over", usage=1500)
        db.add_all([User(id=8, login="reader", activity_started_at=now() - timedelta(seconds=1)),
                    Membership(github_id=8, login="reader", role="member")])
        db.flush()
        db.add(LoginSession(token_hash=digest("reader-session"), user_id=8, csrf="reader",
                            expires_at=now() + timedelta(days=1)))
    jobs.check_organization_budgets()
    feed = client.get("/api/v1/activity").json()
    budget = [row for row in feed["updates"] if row["kind"] == "budget"]
    assert [(row["title"], row["repository"], row["href"], row["status"], row["unread"]) for row in budget] == [
        ("Monthly token budget reached", "team", "/organizations/team/settings?tab=budget", "warning", True),
        ("Monthly token budget 80% used", "team", "/organizations/team/settings?tab=budget", "warning", True),
    ]
    assert feed["unread_count"] == 2
    first = budget[0]
    read = client.post("/api/v1/activity/read", json={"mode": "one", "kind": "budget", "id": first["id"],
                                                      "finished_at": first["finished_at"]})
    assert read.status_code == 204
    assert client.get("/api/v1/activity").json()["unread_count"] == 1
    with TestClient(app) as member:
        member.cookies.set("cm_session", "reader-session")
        member.headers["x-csrf-token"] = "reader"
        assert all(row["kind"] != "budget" for row in member.get("/api/v1/activity").json()["updates"])
        assert member.post("/api/v1/activity/read", json={"mode": "one", "kind": "budget", "id": first["id"]}).status_code == 204
    with transaction() as db:
        readers = db.scalars(select(ActivityReadReceipt.user_id).where(ActivityReadReceipt.kind == "budget")).all()
        assert readers == [7]
