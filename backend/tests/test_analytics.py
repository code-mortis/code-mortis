from datetime import UTC, datetime, timedelta

import pytest

from code_mortis.core.db import transaction
from code_mortis.integrations import github
from code_mortis.models import (
    Finding,
    FindingVerification,
    Job,
    Occurrence,
    PullRequest,
    Repository,
    ReviewCandidate,
    ReviewRun,
)
from code_mortis.reviews.analytics import amount, ordered, recorded_usage, usage_records, usage_totals

AT = datetime(2026, 10, 10, 12, tzinfo=UTC)
QUERY = "?from_at=2026-10-01T00:00:00Z&to_at=2026-11-01T00:00:00Z&timezone=UTC"


@pytest.fixture(autouse=True)
def permissions(seed, monkeypatch):
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: [{"id": 22}])


def run(db, identity="run", pr="pr", **values):
    row = ReviewRun(**{
        "id": identity, "pr_id": pr, "dedup_key": identity, "trigger": "manual", "status": "completed",
        "head_sha": "a" * 40, "base_sha": "b" * 40, "created_at": AT,
        "started_at": AT, "finished_at": AT + timedelta(seconds=60), "stages": {},
        "config": {"pipeline_version": 2, "assessment_policy": "v1", "connection": {"model": "model-a"}, "settings": {"effort": "high"}},
        "report": {"summary": {"total_tokens": 100}, "manifest": {"coverage": {
            "selected": [{"item_id": "a", "path": "a.py"}, {"item_id": "b", "path": "b.py"}],
            "completed": [{"item_id": "a", "path": "a.py"}], "reused": [{"item_id": "b", "path": "b.py"}],
            "failed": [], "waived": [],
        }}}, "summary": {"status": "completed", "tokens": 17}, **values,
    })
    db.add(row)
    db.flush()
    return row


def finding(db, identity="finding", **values):
    row = Finding(**{
        "id": identity, "pr_id": "pr", "fingerprint": identity, "last_seen_run_id": "run",
        "path": "a.py", "content": "Example finding", "severity": "high", "category": "bug",
        "start_line": 1, "end_line": 1, "created_at": AT, **values,
    })
    db.add(row)
    db.flush()
    return row


def get(client, view="overview", query=QUERY):
    response = client.get("/api/v1/analytics/" + view + query)
    assert response.status_code == 200, response.text
    return response.json()


def run_total(client, identity="run"):
    response = client.get(f"/api/v1/runs/{identity}")
    assert response.status_code == 200, response.text
    return response.json()["total_tokens"]


def test_distinct_prs_findings_and_current_resolution(client):
    with transaction() as db:
        run(db)
        run(db, "again", status="partial")
        run(db, "failure", status="failed")
        finding(db, status="resolved")
        finding(db, "pending", desired_status="resolved", category="custom category", severity="critical")
        finding(db, "dismissed", status="dismissed")
        finding(db, "old", status="resolved", created_at=AT - timedelta(days=40))
    result = get(client)
    assert (result["reviewed_prs"], result["findings"], result["resolved"]) == (1, 3, 1)
    assert sum(point["runs"] for point in result["trend"]) == 3
    assert sum(point["findings"] for point in result["trend"]) == 3
    assert result["repositories"][0]["reviewed_prs"] == 1
    with transaction() as db:
        db.get(Finding, "finding").status = "open"
    assert get(client)["resolved"] == 0


@pytest.mark.parametrize("state", ["open", "merged", "closed"])
def test_all_pr_states_and_ignored_history(client, state):
    with transaction() as db:
        pr = db.get(PullRequest, "pr")
        pr.state, pr.ignored = state, True
        db.get(Repository, 22).enabled = False
        run(db)
        finding(db)
    assert get(client)["findings"] == 1
    assert get(client, "reviews")["contributors"] == [{"key": "owner", "count": 1}]


@pytest.mark.parametrize("view", ["overview", "findings", "reviews", "usage"])
def test_repository_permissions_and_empty_scope(client, monkeypatch, view):
    with transaction() as db:
        run(db)
        finding(db)
    assert client.get("/api/v1/analytics/" + view + QUERY + "&repo=999").status_code == 404
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: [])
    result = get(client, view)
    assert result["scope"]["repositories"] == []
    assert "Example finding" not in str(result)
    assert client.get("/api/v1/analytics/" + view + QUERY + "&repo=22").status_code == 404


def test_every_aggregate_excludes_other_repositories(client):
    with transaction() as db:
        run(db)
        finding(db)
        db.add(Repository(id=23, installation_id=10, full_name="private/secret"))
        db.flush()
        db.add(PullRequest(id="hidden", repository_id=23, number=4, title="Private", author="secret-author",
                           url="https://github.com/private/secret/pull/4", head_sha="c" * 40, base_sha="b" * 40))
        db.flush()
        run(db, "hidden-run", "hidden", config={"connection": {"model": "secret-model"}})
        finding(db, "hidden-finding", pr_id="hidden", last_seen_run_id="hidden-run", category="secret-category")
    for view in ["overview", "findings", "reviews", "usage"]:
        result = get(client, view)
        assert "secret" not in str(result)
        assert client.get("/api/v1/analytics/" + view + QUERY + "&repo=23").status_code == 404
    assert get(client)["findings"] == 1
    assert get(client, "usage")["total"]["tokens"] == 117


def test_finding_filters_apply_to_every_breakdown(client, monkeypatch):
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: [{"id": 22}, {"id": 23}])
    with transaction() as db:
        run(db)
        finding(db, category="custom", severity="critical", status="resolved")
        finding(db, "other", category="performance", created_at=AT + timedelta(days=1))
        db.add(Repository(id=23, installation_id=10, full_name="team/second"))
        db.flush()
        db.add(PullRequest(id="second-pr", repository_id=23, number=1, title="Another PR", author="owner",
                           url="https://github.com/team/second/pull/1", head_sha="a" * 40, base_sha="b" * 40))
        db.flush()
        run(db, "second-run", "second-pr")
        finding(db, "second-finding", pr_id="second-pr", last_seen_run_id="second-run",
                category="custom", severity="critical", status="resolved")

    unfiltered = get(client, "findings")
    assert (unfiltered["total"], unfiltered["unfiltered_total"]) == (3, 3)
    assert {row["date"]: row["findings"] for row in unfiltered["trend"] if row["findings"]} == {
        "2026-10-10": 2, "2026-10-11": 1,
    }
    result = get(client, "findings", QUERY + "&category=custom&severity=critical&status=resolved")
    assert (result["total"], result["unfiltered_total"]) == (2, 3)
    assert result["category_options"] == ["custom", "performance"]
    assert result["categories"] == [{"key": "custom", "count": 2}]
    assert sum(row["count"] for row in result["severities"]) == 2
    assert {row["key"]: row["count"] for row in result["statuses"]} == {"open": 0, "resolved": 2, "dismissed": 0}
    assert {row["date"]: row["findings"] for row in result["trend"] if row["findings"]} == {"2026-10-10": 2}
    scoped = get(client, "findings", QUERY + "&repo=23&category=performance")
    assert (scoped["total"], scoped["unfiltered_total"], scoped["category_options"]) == (0, 1, ["custom"])
    assert {row["id"]: (row["findings"], row["resolved"]) for row in get(client)["repositories"]} == {
        22: (2, 1), 23: (1, 1),
    }


def test_category_variants_share_one_key_and_saved_values_stay_unchanged(client):
    with transaction() as db:
        run(db)
        finding(db, "lower", category="correctness")
        finding(db, "title", category="Correctness", status="resolved")
        finding(db, "spaced", category="Data  Integrity ")
        finding(db, "snake", category="data_integrity")
        finding(db, "other", category="performance")

    overview = get(client)
    assert {row["key"]: row["count"] for row in overview["categories"]} == {
        "correctness": 2, "data integrity": 2, "performance": 1,
    }
    filtered = get(client, "findings", QUERY + "&category=CORRECTNESS")
    assert (filtered["total"], filtered["unfiltered_total"]) == (2, 5)
    assert filtered["categories"] == [{"key": "correctness", "count": 2}]
    assert filtered["category_options"] == ["correctness", "data integrity", "performance"]
    assert {row["key"]: row["count"] for row in filtered["statuses"]} == {"open": 1, "resolved": 1, "dismissed": 0}
    assert get(client, "findings", QUERY + "&category=Data_Integrity")["total"] == 2
    with transaction() as db:
        assert (db.get(Finding, "title").category, db.get(Finding, "spaced").category) == ("Correctness", "Data  Integrity ")


def test_timezone_dst_and_exclusive_end(client):
    start = datetime(2026, 3, 8, 5, tzinfo=UTC)
    end = datetime(2026, 3, 9, 4, tzinfo=UTC)
    with transaction() as db:
        run(db, created_at=start)
        finding(db, created_at=end - timedelta(seconds=1))
        finding(db, "at-end", created_at=end)
    result = get(client, query="?from_at=2026-03-08T05:00:00Z&to_at=2026-03-09T04:00:00Z&timezone=America/New_York")
    assert result["findings"] == 1
    assert [(point["date"], point["runs"], point["findings"]) for point in result["trend"]] == [("2026-03-08", 1, 1)]


@pytest.mark.parametrize("query", [
    "?timezone=../UTC", "?timezone=Nowhere", "?from_at=2026-10-01", "?repo=-1",
    "?from_at=2026-11-01T00:00:00Z&to_at=2026-10-01T00:00:00Z",
    "?all_time=true&from_at=2026-10-01T00:00:00Z",
])
def test_invalid_filters(client, query):
    assert client.get("/api/v1/analytics/overview" + query).status_code == 422


def test_all_time_and_adaptive_buckets(client):
    with transaction() as db:
        run(db, created_at=AT - timedelta(days=800))
    result = get(client, query="?all_time=true&to_at=2026-11-01T00:00:00Z")
    assert result["scope"]["bucket"] == "month"
    assert sum(point["runs"] for point in result["trend"]) == 1
    result = get(client, query="?from_at=2026-01-01T00:00:00Z&to_at=2026-11-01T00:00:00Z")
    assert result["scope"]["bucket"] == "week"


def test_usage_retries_models_and_no_stage_double_count(client, github_stub):
    with transaction() as db:
        review = run(db, stages={"ocr": {"status": "completed", "tokens": 999999}})
        db.add(ReviewCandidate(
            id="candidate", run_id=review.id, position=0, snapshot={}, status="completed", usage={"tokens": 20},
            result={"verdict": "rejected"}, attempts=[{"status": "failed", "usage": {"tokens": 3}}],
        ))
        db.add(Job(id="retry", kind="generate_summary", available_at=AT, payload={
            "run_id": "run", "previous_summary": {"status": "failed", "tokens": 5},
            "config": {"connection": {"model": "model-b"}, "settings": {"effort": "low"}},
        }))
    result = get(client, "usage")
    assert result["total"]["tokens"] == 145
    assert result["total"]["mean_per_run"] == 145
    assert result["total"]["mean_per_reviewed_pr"] == 145
    models = {row["key"]: row["usage"]["tokens"] for row in result["models"]}
    assert models == {"model-a": 128, "model-b": 17}
    assert sum(point["tokens"] or 0 for point in result["trend"]) == 145
    assert get(client)["usage"]["tokens"] == 145
    assert run_total(client) == 145


def test_usage_records_for_large_run_scope():
    template = {
        "pr_id": "pr", "status": "completed", "started_at": AT, "pipeline": 2,
        "model": "model-a", "effort": "high", "tokens": 0, "summary_status": None, "summary_retry": None,
        "finding_merge": None,
    }
    # Simulate all-time results without needing to persist thousands of irrelevant runs.
    runs = [dict(template, id=f"historical-{index}") for index in range(32_767)]
    runs.append(dict(template, id="run", tokens=100, finding_merge={"tokens": 7, "errors": []}))
    with transaction() as db:
        run(db)
        run(db, "outside")
        db.add(ReviewCandidate(
            run_id="run", position=0, snapshot={}, status="completed", usage={"tokens": 20},
            attempts=[{"status": "failed", "usage": {"tokens": 3}}],
        ))
        db.add(ReviewCandidate(run_id="outside", position=0, snapshot={}, usage={"tokens": 500}))
        db.flush()
        totals = usage_totals(usage_records(db, runs))

    assert (totals.total_runs, totals.known_reports, totals.tokens) == (32_768, 32_771, 130)


def test_partial_usage_excludes_incomplete_samples_and_reservations(client, github_stub):
    with transaction() as db:
        run(db)
        run(db, "incomplete", report={"summary": {"total_tokens": None}}, summary={})
        db.add(ReviewCandidate(run_id="incomplete", position=0, snapshot={}, status="failed", usage={"reserved_tokens": 2000}))
    total = get(client, "usage")["total"]
    assert (total["tokens"], total["missing_reports"], total["complete_runs"]) == (117, 2, 1)
    assert total["mean_per_run"] == 117
    assert total["reviewed_pr_samples"] == 0
    assert total["mean_per_reviewed_pr"] is None
    assert run_total(client, "incomplete") is None


@pytest.mark.parametrize("timestamps", [True, False])
def test_summary_retry_models_ignore_mutable_dispatch_times(client, timestamps):
    with transaction() as db:
        run(db, progress={"summary_retry": "latest"})
        for identity, days, tokens, model, available in [
            ("first", 0, 5, "model-b", AT + timedelta(days=10)),
            ("latest", 1, 7, "model-c", AT + timedelta(days=1)),
        ]:
            previous = {"tokens": tokens}
            if timestamps:
                previous["inference_started_at"] = (AT + timedelta(days=days)).isoformat()
            db.add(Job(id=identity, kind="generate_summary", available_at=available, payload={
                "run_id": "run", "previous_summary": previous,
                "config": {"connection": {"model": model}, "settings": {"effort": "low"}},
            }))
    result = get(client, "usage")
    assert result["total"]["tokens"] == 129
    models = {row["key"]: row["usage"]["tokens"] for row in result["models"]}
    assert models == ({"model-a": 105, "model-b": 7, "model-c": 17} if timestamps
                      else {"model-a": 100, "Not recorded": 12, "model-c": 17})


def test_verification_consumption_and_zero_are_counted_once(client, github_stub):
    with transaction() as db:
        run(db, report={"summary": {"total_tokens": 0}}, summary={"status": "skipped", "tokens": 0},
            stages={"verification": {"tokens": 9999}})
        finding(db)
        db.add(Occurrence(id="occurrence", run_id="run", finding_id="finding", snapshot={}))
        db.flush()
        db.add(FindingVerification(finding_id="finding", run_id="run", occurrence_id="occurrence",
                                   head_sha="a" * 40, finding_version=1, status="completed", verdict="fixed",
                                   usage={"tokens": 12, "reserved_tokens": 3000, "context_bytes": 999}))
        db.add(ReviewCandidate(run_id="run", position=0, snapshot={}, status="completed", usage={}))
    result = get(client, "usage")
    assert result["total"]["tokens"] == 12
    assert result["total"]["missing_reports"] == 0
    assert result["total"]["complete_runs"] == 1
    assert {row["key"]: row["usage"]["tokens"] for row in result["stages"]} == {
        "review": 0, "assessment": 0, "verification": 12, "summary": 0,
    }
    assert run_total(client) == 12


@pytest.mark.parametrize("pipeline", [None, 2])
@pytest.mark.parametrize("tokens", [0, None, -1, True, "10"])
def test_run_total_preserves_zero_and_unknown_usage(client, github_stub, pipeline, tokens):
    with transaction() as db:
        run(db, config={"pipeline_version": pipeline}, report={"summary": {"total_tokens": tokens}},
            summary={"status": "not_applicable"})
    assert run_total(client) == (0 if type(tokens) is int and tokens == 0 else None)


@pytest.mark.parametrize("pipeline,expected", [(None, None), (2, 137)])
def test_run_total_keeps_legacy_interrupted_usage_unknown(client, github_stub, pipeline, expected):
    with transaction() as db:
        run(db, config={"pipeline_version": pipeline})
        db.add(ReviewCandidate(run_id="run", position=0, snapshot={}, status="failed", usage={"tokens": 20}))
    assert run_total(client) == expected


@pytest.mark.parametrize("value", [None, True, -1, "10", 1.5])
def test_invalid_token_values_are_unknown(value):
    assert amount(value) is None


def test_zero_and_legacy_usage():
    assert amount(0) == 0
    assert recorded_usage({}, "failed", False, True) == 0
    assert recorded_usage({"tokens": 200000}, "failed", False, True) is None
    assert recorded_usage({"tokens": 20}, "completed", True, True) == 20
    assert recorded_usage({"context_bytes": 500}, "completed", True, False) is None


def test_review_coverage_assessments_and_duration(client):
    with transaction() as db:
        run(db)
        run(db, "legacy", config={}, report={}, finished_at=AT + timedelta(seconds=120))
        for index, (status, result, linked, new) in enumerate([
            ("completed", {}, True, True), ("completed", {}, True, False), ("completed", {}, True, False),
            ("completed", {"verdict": "rejected"}, False, False),
            ("failed", None, False, False), ("queued", None, False, False),
        ]):
            if index == 0:
                finding(db)
            db.add(ReviewCandidate(run_id="run", position=index, snapshot={}, status=status, result=result,
                                   finding_id="finding" if linked else None, is_new=new,
                                   duplicate_of="finding" if index == 1 else None))
    result = get(client, "reviews")
    assert result["median_duration_seconds"] == 90
    assert result["duration_samples"] == 2
    assert dict((row["key"], row["count"]) for row in result["coverage"]) == {
        "selected": 2, "completed": 1, "reused": 1, "failed": 0, "waived": 0,
    }
    assert result["coverage_missing_runs"] == 1
    assert result["assessment_missing_runs"] == 1
    assert {row["key"]: row["count"] for row in result["assessments"]} == dict.fromkeys(
        ("new", "merged", "repeated", "rejected", "withheld", "pending"), 1)


@pytest.mark.parametrize(("durations", "expected"), [([], None), ([0], 0), ([60, 120, 360], 180)])
def test_mean_review_duration_uses_only_valid_finished_samples(client, durations, expected):
    with transaction() as db:
        for index, seconds in enumerate(durations):
            run(db, str(index), finished_at=AT + timedelta(seconds=seconds))
        run(db, "untimed", started_at=None, finished_at=None)
        run(db, "negative", finished_at=AT - timedelta(seconds=1))
        run(db, "active", status="running")
    result = get(client, "reviews")
    assert result["mean_duration_seconds"] == expected
    assert result["duration_samples"] == len(durations)


def test_ordering_changes_breakdowns_on_server_and_keeps_trends_chronological(client):
    with transaction() as db:
        run(db)
        for index in range(4):
            finding(db, f"ordered-{index}", category="security" if index else "bug", severity="high" if index else "low")
    for view in ("overview", "findings", "reviews", "usage"):
        named = get(client, view, QUERY + "&ordering=-key")
        counted = get(client, view, QUERY + "&ordering=-count")
        rows = named["categories"] if view in {"overview", "findings"} else named["outcomes"] if view == "reviews" else named["models"]
        assert [row["key"] for row in rows] == sorted([row["key"] for row in rows], reverse=True)
        assert [point["date"] for point in named.get("trend", [])] == [point["date"] for point in counted.get("trend", [])]
        assert client.get("/api/v1/analytics/" + view + QUERY + "&ordering=invalid").status_code == 422
    assert [row["count"] for row in get(client, "findings", QUERY + "&ordering=-count")["categories"]] == [3, 1]


@pytest.mark.parametrize("ordering, expected", [("count", [0, 10, None]), ("-count", [10, 0, None])])
def test_ordering_keeps_unknown_usage_after_reported_values(ordering, expected):
    rows = [{"key": "missing", "count": None}, {"key": "known", "count": 10}, {"key": "zero", "count": 0}]
    result = ordered(rows, ordering, key=lambda row: row["key"], count=lambda row: row["count"])
    assert [row["count"] for row in result] == expected
