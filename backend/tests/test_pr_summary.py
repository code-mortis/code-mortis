import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import timedelta

import pytest
from alembic import command
from alembic.config import Config
from runtime_helpers import file_limit_result
from sqlalchemy import event, select, text
from test_review_flow import COMMENT, new_run, perform_review, remote

from code_mortis import jobs
from code_mortis.core import source as git_source
from code_mortis.core.db import engine, now, transaction
from code_mortis.integrations import github
from code_mortis.models import (
    Connection,
    Finding,
    Installation,
    Job,
    Occurrence,
    PullRequest,
    Repository,
    ReviewCandidate,
    ReviewRun,
    User,
)
from code_mortis.reviews import assessment, mortis, verification
from code_mortis.reviews import service as reviews
from code_mortis.reviews import summary as pr_summary
from code_mortis.schemas.common import PullRequestOut, RepoSettings

RESULT = {"narrative": "Retries now stop after cancellation.", "groups": [
    {"title": "Cancellation", "description": "Stop pending retries.", "paths": ["src/retry.py"]},
]}
CONTEXT = {"paths": ["src/retry.py"], "sources": {}, "diff": "change", "limited_context": False}


def ready_run(status="completed"):
    identity = new_run(assessed=True, overview=True)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.status = "running"
        run.progress = {"execution": "claim", "analysis_saved": True, "analysis_status": status}
        run.report = {"summary": {"total_tokens": 123}, "manifest": {"coverage": {
            "selected": [{"path": "src/retry.py", "item_id": "1"}],
            "completed": [{"path": "src/retry.py", "item_id": "1"}],
            "reused": [], "failed": [], "waived": [],
        }}}
        return identity


def completed_run():
    identity = ready_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.status, run.summary = "completed", {"status": "completed", "tokens": 12, "result": RESULT}
        run.publication = "no_new_comments"
    return identity


@pytest.fixture
def overview_api(monkeypatch, github_stub):
    stored, writes = [], []
    revision = remote()
    monkeypatch.setattr(github, "pages", lambda *a, **kwargs: copy.deepcopy(stored))

    def request(method, path, token, **kwargs):
        if method == "GET" and "/pulls/" in path:
            return copy.deepcopy(revision)
        if method == "GET":
            found = next((item for item in stored if path.endswith("/" + str(item["id"]))), None)
            if not found:
                raise github.GitHubError(404, "Deleted")
            return copy.deepcopy(found)
        writes.append((method, kwargs["json"]["body"]))
        if method == "POST":
            stored.append({"id": len(writes) + 100, "html_url": "https://github.com/team/project/pull/3#issuecomment-101",
                           "user": {"login": "mortis-test[bot]"}, **kwargs["json"]})
        else:
            next(item for item in stored if path.endswith("/" + str(item["id"]))).update(kwargs["json"])
        return copy.deepcopy(stored[-1])

    monkeypatch.setattr(github, "request", request)
    return stored, writes, revision


def test_single_comment_uncertain_create_duplicate_jobs_and_deletion(seed, overview_api, monkeypatch):
    stored, writes, _ = overview_api
    identity = completed_run()
    original = github.request

    def lost(*args, **kwargs):
        value = original(*args, **kwargs)
        if args[0] == "POST":
            raise github.GitHubError(503, "Response lost")
        return value

    monkeypatch.setattr(github, "request", lost)
    with pytest.raises(github.GitHubError):
        pr_summary.sync("pr")
    assert len(stored) == 1
    with transaction() as db:
        assert db.get(PullRequest, "pr").summary_comment_id is None
        db.get(ReviewRun, identity).summary = {"status": "completed", "result": {**RESULT, "narrative": "Updated summary."}}
    monkeypatch.setattr(github, "request", original)
    with transaction() as db:
        first = db.scalar(select(Job.id).where(Job.kind == "sync_summary"))
        second = reviews.enqueue(db, "sync_summary", {"pr_id": "pr"}).id
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(jobs.execute_job.run, [first, second]))
    assert [method for method, _ in writes] == ["POST", "PATCH"]
    stored.clear()
    pr_summary.sync("pr")
    assert len(stored) == 1 and writes[-1][0] == "POST"
    with transaction() as db:
        pr = db.get(PullRequest, "pr")
        assert pr.summary_url and pr.summary_synced_at
        assert db.get(ReviewRun, identity).review_ids == []


@pytest.mark.parametrize("changed_during_publish", [False, True])
def test_concurrent_summary_jobs_create_once_without_holding_database(seed, overview_api, monkeypatch, changed_during_publish):
    stored, writes, _ = overview_api
    identity = completed_run()
    with transaction() as db:
        first = db.scalar(select(Job.id).where(Job.kind == "sync_summary"))
        second = reviews.enqueue(db, "sync_summary", {"pr_id": "pr"}).id
    entered, release = threading.Event(), threading.Event()
    original = github.request

    def request(method, *args, **kwargs):
        assert engine().pool.checkedout() == 0
        if method == "POST":
            entered.set()
            assert release.wait(5)
        return original(method, *args, **kwargs)

    monkeypatch.setattr(github, "request", request)
    def token(*args):
        assert engine().pool.checkedout() == 0
        return "installation-token"
    monkeypatch.setattr(github, "installation_token_from_jwt", token)
    with ThreadPoolExecutor(max_workers=1) as pool:
        publishing = pool.submit(jobs.execute_job.run, first)
        try:
            assert entered.wait(5)
            jobs.execute_job(second)
            with transaction() as db:
                db.execute(text("SET LOCAL lock_timeout = '1s'"))
                db.scalar(select(PullRequest).where(PullRequest.id == "pr").with_for_update())
                job = db.get(Job, second)
                assert job.status == "queued" and job.attempts == 0
                job.available_at = now()
                db.get(ReviewRun, identity).publication = "published"
                if changed_during_publish:
                    db.get(ReviewRun, identity).summary = {"status": "completed", "result": {**RESULT, "narrative": "Updated during publication."}}
        finally:
            release.set()
        publishing.result()
    jobs.execute_job(second)
    assert len(stored) == 1
    assert [method for method, _ in writes] == (["POST", "PATCH"] if changed_during_publish else ["POST"])
    if changed_during_publish:
        assert "Updated during publication" in stored[0]["body"]
    with transaction() as db:
        assert all(db.get(Job, job_id).status == "done" for job_id in (first, second))


@pytest.mark.parametrize("model,field", [(Repository, "enabled"), (Repository, "active"), (Installation, "active")])
@pytest.mark.parametrize("already_queued", [False, True])
def test_summary_access_loss_stops_reconciliation_until_restored(seed, overview_api, monkeypatch, model, field, already_queued):
    _, writes, _ = overview_api
    reported = []
    monkeypatch.setattr(jobs.sentry_sdk, "capture_exception", lambda error, **kwargs: reported.append(error))
    target_id = 10 if model is Installation else 22
    failed_job = None
    identity = completed_run() if already_queued else ready_run()
    if already_queued:
        with transaction() as db:
            failed_job = db.scalar(select(Job.id).where(Job.kind == "sync_summary"))
    with transaction() as db:
        setattr(db.get(model, target_id), field, False)
    if already_queued:
        jobs.execute_job(failed_job)
        with transaction() as db:
            assert db.get(Job, failed_job).status == "failed"
    else:
        with transaction() as db:
            run = db.get(ReviewRun, identity)
            run.status, run.summary = "completed", {"status": "completed", "result": RESULT}
            run.publication = "no_new_comments"

    for _ in range(2):
        jobs.schedule_reconciliation()
    # Review/finding changes use the same enqueue path as periodic recovery.
    with transaction() as db:
        db.get(ReviewRun, identity).publication = "published"
    with transaction() as db:
        overview_jobs = list(db.scalars(select(Job).where(Job.kind == "sync_summary")))
        assert [job.id for job in overview_jobs] == ([failed_job] if already_queued else [])
        assert "access was removed" in db.get(PullRequest, "pr").summary_error
        assert db.get(ReviewRun, identity).summary["result"] == RESULT
        setattr(db.get(model, target_id), field, True)
    assert writes == [] and len(reported) == int(already_queued)

    jobs.schedule_reconciliation()
    jobs.schedule_reconciliation()
    with transaction() as db:
        pending = list(db.scalars(select(Job).where(Job.kind == "sync_summary", Job.status == "queued")))
        assert len(pending) == 1
        recovered_job = pending[0].id
    jobs.execute_job(recovered_job)
    with transaction() as db:
        assert db.get(Job, recovered_job).status == "done"
        assert db.get(PullRequest, "pr").summary_error is None
        assert db.get(PullRequest, "pr").summary_comment_id is not None
        if failed_job:
            assert db.get(Job, failed_job).status == "failed"
    assert [method for method, _ in writes] == ["POST"]
    assert len(reported) == int(already_queued)


@pytest.mark.parametrize("change", ["new_run", "revision", "disabled"])
def test_summary_rechecks_state_after_github_reads(seed, overview_api, monkeypatch, change):
    _, writes, _ = overview_api
    completed_run()
    original = github.request

    def request(method, path, *args, **kwargs):
        result = original(method, path, *args, **kwargs)
        if "/pulls/" in path:
            if change == "new_run":
                ready_run()
            else:
                with transaction() as db:
                    if change == "revision":
                        db.get(PullRequest, "pr").head_sha = "f" * 40
                    else:
                        db.get(Repository, 22).enabled = False
        return result

    monkeypatch.setattr(github, "request", request)
    if change == "disabled":
        with pytest.raises(ValueError, match="access was removed"):
            pr_summary.sync("pr")
    else:
        pr_summary.sync("pr")
    assert writes == []


def test_overview_keeps_previous_summary_until_latest_revision_is_ready(seed, overview_api):
    stored, writes, revision = overview_api
    old = completed_run()
    pr_summary.sync("pr")
    assert RESULT["narrative"].replace(".", "\\.") in writes[-1][1]
    assert "Reviewed commit:" not in writes[-1][1] and "Finding publication:" not in writes[-1][1]
    assert "<details>\n<summary>Grouped changes</summary>\n\n| Files | Change |" in writes[-1][1]
    assert "Stop pending retries\\. |\n\n</details>" in writes[-1][1]
    assert "<details>\n<summary>Open findings (0)</summary>\n\nNo open validated findings.\n\n</details>" in writes[-1][1]
    original = copy.deepcopy(stored[0])
    revision["head"]["sha"] = "c" * 40
    pr_summary.sync("pr")
    assert stored[0] == original and len(writes) == 1
    with transaction() as db:
        db.get(PullRequest, "pr").head_sha = "c" * 40
    newest = new_run(assessed=True, overview=True)
    with transaction() as db:
        db.get(ReviewRun, old).publication = "published"
    pr_summary.sync("pr")
    assert stored[0] == original and len(writes) == 1
    for status, summary_status in [("running", "pending"), ("running", "running"),
                                   ("completed", "failed"), ("blocked", "failed"), ("failed", "failed"),
                                   ("cancelled", "failed"), ("superseded", "completed")]:
        with transaction() as db:
            run = db.get(ReviewRun, newest)
            run.status = status
            run.progress = {"phase": "summary"}
            run.summary = {"status": summary_status, "result": {**RESULT, "narrative": "Replacement summary."}}
        pr_summary.sync("pr")
        assert stored[0] == original and len(writes) == 1
    with transaction() as db:
        db.get(ReviewRun, newest).status = "running"
    pr_summary.sync("pr")
    assert [method for method, _ in writes] == ["POST", "PATCH"]
    assert "Replacement summary" in stored[0]["body"] and newest in stored[0]["body"]
    assert "Review target commit:" not in stored[0]["body"] and "Current phase:" not in stored[0]["body"]
    with transaction() as db:
        db.get(ReviewRun, old).summary = {"status": "completed", "result": {**RESULT, "narrative": "Late old summary."}}
    pr_summary.sync("pr")
    assert len(writes) == 2


def test_no_overview_is_created_before_first_summary_completes(seed, overview_api):
    stored, writes, _ = overview_api
    identity = ready_run()
    for status in ["pending", "running", "failed", "skipped"]:
        with transaction() as db:
            db.get(ReviewRun, identity).summary = {"status": status}
        pr_summary.sync("pr")
    assert stored == [] and writes == []


def test_independent_summary_preserves_findings_prompts_and_diagram(seed, overview_api):
    stored, writes, _ = overview_api
    old = completed_run()
    diagram = {"nodes": [{"id": "retry", "label": "Retry", "paths": ["src/retry.py"]}], "edges": []}
    with transaction() as db:
        run = db.get(ReviewRun, old)
        run.summary = {**run.summary, "settings": {"summary_diagram_enabled": True, "ai_fix_prompts_enabled": True},
                       "result": {**RESULT, "diagram": diagram}}
        db.add(Finding(id="previous", pr_id="pr", fingerprint="previous", path=COMMENT["path"],
                       content=COMMENT["content"], severity="high", start_line=1, end_line=1, last_seen_run_id=old))
        db.flush()
        db.add(Occurrence(finding_id="previous", run_id=old, snapshot=COMMENT))
    pr_summary.sync("pr")
    previous = stored[0]["body"]
    assert "<summary>Diagram</summary>" in previous and "Prompt to fix with AI" in previous
    latest = new_run(assessed=True, overview=True, parallel=True)
    for status in ["pending", "running", "failed"]:
        with transaction() as db:
            run = db.get(ReviewRun, latest)
            run.status, run.summary = "running", {"status": status}
        pr_summary.sync("pr")
        assert stored[0]["body"] == previous
    with transaction() as db:
        run = db.get(ReviewRun, latest)
        run.summary = {"status": "completed", "settings": {"summary_diagram_enabled": True, "ai_fix_prompts_enabled": True},
                       "result": {**RESULT, "narrative": "New summary ready before analysis.", "diagram": diagram}}
        assert run.stages["analysis"]["status"] == "pending"
    pr_summary.sync("pr")
    for status in ["running", "completed", "cancelled"]:
        with transaction() as db:
            run = db.get(ReviewRun, latest)
            run.status, run.cancel_requested = status, status == "cancelled"
        pr_summary.sync("pr")
        body = stored[0]["body"]
        assert "New summary ready before analysis" in body and latest in body
        assert "<summary>Diagram</summary>" in body and "Prompt to fix with AI" in body
        assert "Open findings (1)" in body and COMMENT["content"].replace(".", "\\.") in body
    assert len(stored) == 1 and len(writes) == 4


def test_marker_recovery_requires_bot_ownership(seed, overview_api):
    stored, _, _ = overview_api
    completed_run()
    stored.append({"id": 10, "body": "<!-- code-mortis:pr-summary:pr -->", "user": {"login": "attacker"}})
    pr_summary.sync("pr")
    assert len(stored) == 2


def test_invalid_github_revision_never_reaches_comment(seed, overview_api):
    _, writes, revision = overview_api
    completed_run()
    revision["head"]["sha"] = "` <!-- forged -->"
    with pytest.raises(ValueError, match="invalid PR revision"):
        pr_summary.sync("pr")
    assert writes == []


def test_sync_errors_and_retry_only_send_saved_content(seed, overview_api, monkeypatch, client):
    completed_run()
    with transaction() as db:
        job = db.scalar(select(Job).where(Job.kind == "sync_summary"))
        job_id = job.id
    monkeypatch.setattr(pr_summary, "generate", lambda *a, **kwargs: pytest.fail("sync must not generate"))
    original = github.request
    monkeypatch.setattr(github, "request", lambda *a, **k: (_ for _ in ()).throw(github.GitHubError(403, "Access unavailable")))
    jobs.execute_job(job_id)
    with transaction() as db:
        pr = db.get(PullRequest, "pr")
        assert pr.summary_pending and "Access unavailable" in pr.summary_error
    monkeypatch.setattr(github, "request", original)
    assert client.post("/api/v1/pulls/pr/summary").status_code == 202
    pr_summary.sync("pr")
    with transaction() as db:
        assert not db.get(PullRequest, "pr").summary_error


@pytest.mark.parametrize("recovers", [True, False])
def test_summary_retries_github_outage_before_reporting_failure(seed, overview_api, monkeypatch, recovers):
    _, writes, _ = overview_api
    completed_run()
    with transaction() as db:
        job_id = db.scalar(select(Job.id).where(Job.kind == "sync_summary"))
    request = github.request
    reported = []
    monkeypatch.setattr(jobs.sentry_sdk, "capture_exception", lambda exc, *, tags: reported.append(tags))

    def unavailable(method, path, *args, **kwargs):
        if method == "GET" and "/pulls/" in path:
            raise github.GitHubError(503, "GitHub temporarily unavailable", retry_after=600)
        return request(method, path, *args, **kwargs)

    monkeypatch.setattr(github, "request", unavailable)
    for attempt in range(1, 5):
        started = now()
        jobs.execute_job(job_id)
        with transaction() as db:
            job = db.get(Job, job_id)
            pr = db.get(PullRequest, "pr")
            assert job.status == "queued" and job.attempts == attempt
            assert job.lease_until is None and job.dispatched_at is None
            assert job.available_at >= started + timedelta(seconds=600)
            assert pr.summary_pending and pr.summary_error is None
            job.available_at = now()
        assert not reported and not writes

    if recovers:
        monkeypatch.setattr(github, "request", request)
    jobs.execute_job(job_id)
    with transaction() as db:
        job = db.get(Job, job_id)
        pr = db.get(PullRequest, "pr")
        if recovers:
            assert job.status == "done" and pr.summary_synced_at and not pr.summary_pending
            assert pr.summary_error is None and not reported
            assert [method for method, _ in writes] == ["POST"]
        else:
            assert job.status == "failed" and pr.summary_error == job.error == "GitHub temporarily unavailable"
            assert reported == [{"job_id": job_id, "job_kind": "sync_summary", "job_attempt": 5, "github_status": 503}]
            assert not writes


def test_published_summary_survives_reconciliation_and_sync_failure(seed, overview_api, monkeypatch):
    _, writes, _ = overview_api
    identity = completed_run()
    with transaction() as db:
        first = db.scalar(select(Job.id).where(Job.kind == "sync_summary"))
    jobs.execute_job(first)
    with transaction() as db:
        published = PullRequestOut.model_validate(db.get(PullRequest, "pr"))
        assert published.summary_url and published.summary_synced_at
        assert not published.summary_pending and not published.summary_error
        pr_summary.enqueue_sync(db, db.get(PullRequest, "pr"))

    original = github.request

    def reconcile(*args, **kwargs):
        with transaction() as db:
            value = PullRequestOut.model_validate(db.get(PullRequest, "pr"))
            assert value.summary_url == published.summary_url
            assert value.summary_pending and not value.summary_error
            assert db.get(ReviewRun, identity).status == "completed"
        return original(*args, **kwargs)

    monkeypatch.setattr(github, "request", reconcile)
    with transaction() as db:
        pending = db.scalar(select(Job.id).where(Job.kind == "sync_summary", Job.status == "queued"))
    jobs.execute_job(pending)
    assert [method for method, _ in writes] == ["POST"]
    with transaction() as db:
        pr = db.get(PullRequest, "pr")
        assert not pr.summary_pending and not pr.summary_error
        pr_summary.enqueue_sync(db, pr)
    monkeypatch.setattr(github, "request", lambda *a, **k: (_ for _ in ()).throw(github.GitHubError(403, "Access unavailable")))
    with transaction() as db:
        pending = db.scalar(select(Job.id).where(Job.kind == "sync_summary", Job.status == "queued"))
    jobs.execute_job(pending)
    with transaction() as db:
        value = PullRequestOut.model_validate(db.get(PullRequest, "pr"))
        assert value.summary_url == published.summary_url
        assert value.summary_synced_at >= published.summary_synced_at
        assert value.summary_pending and "Access unavailable" in value.summary_error
        assert db.get(ReviewRun, identity).status == "completed"


def failed_summary():
    identity = ready_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.status, run.publication = "completed", "no_new_comments"
        run.summary = {"status": "failed", "tokens": 17, "error": "Previous failure"}
    return identity


def test_retry_summary_uses_current_settings_without_repeating_review(seed, overview_api, generation, client, monkeypatch, tmp_path):
    identity = completed_run()
    with transaction() as db:
        db.get(ReviewRun, identity).summary = {"status": "completed", "result": {**RESULT, "narrative": "Previous summary."}}
    pr_summary.sync("pr")
    with transaction() as db:
        db.get(ReviewRun, identity).summary = {"status": "failed", "tokens": 17, "error": "Previous failure"}
        original = copy.deepcopy(db.get(ReviewRun, identity).config)
        repo = db.get(Repository, 22)
        repo.settings = {**repo.settings, "summary_token_budget": None, "summary_timeout_seconds": None,
                         "model": "current-model", "language": "Spanish", "exclusions": "excluded.py"}
    response = client.post(f"/api/v1/runs/{identity}/summary/retry")
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert client.post(f"/api/v1/runs/{identity}/summary/retry").json()["job_id"] == job_id
    monkeypatch.setattr(git_source, "git", lambda *a, **k: "M\0src/retry.py\0M\0excluded.py\0" if "--name-status" in a else "src/retry.py\0excluded.py\0" if "diff" in a else "b" * 40)
    def scope(_repo, _env, paths, options, _stopped, **kwargs):
        assert set(paths) == {"src/retry.py", "excluded.py"}
        assert options["exclusions"] == "excluded.py"
        return {"src/retry.py"}
    monkeypatch.setattr(verification, "filter_context", scope)
    def checkout(*args, **kwargs):
        assert kwargs["timeout_seconds"] is None
        return nullcontext((tmp_path, {}, {}, "b" * 40))
    monkeypatch.setattr(pr_summary.git_source, "review_snapshot", checkout)
    for module in (assessment, verification):
        monkeypatch.setattr(module, "perform", lambda *a, **kwargs: pytest.fail("Detailed review must not run"))
    jobs.execute_job(job_id)
    jobs.execute_job(job_id)
    assert len(generation) == 1
    args, _ = generation[0]
    assert args[0]["model"] == "current-model" and args[3:5] == (None, None)
    with transaction() as db:
        run, job = db.get(ReviewRun, identity), db.get(Job, job_id)
        assert run.summary["status"] == "completed" and run.summary["tokens"] == 321
        assert run.status == "completed" and run.publication == "no_new_comments"
        assert run.report["summary"]["total_tokens"] == 123 and run.config == original
        assert job.payload["previous_summary"]["tokens"] == 17
        assert job.payload["config"]["settings"]["language"] == "Spanish"
        assert job.status == "done"
    assert client.post(f"/api/v1/runs/{identity}/summary/retry").status_code == 409
    assert client.post("/api/v1/pulls/pr/summary").status_code == 409
    pr_summary.sync("pr")
    stored, writes, _ = overview_api
    assert len(stored) == 1 and writes[-1][0] == "PATCH"
    assert "Retries now stop after cancellation" in stored[0]["body"]


def test_summary_retry_rechecks_write_permission(seed, overview_api, client, monkeypatch):
    identity = failed_summary()
    original = github.authorize_repo
    def denied(db, user, name, write=False):
        if write:
            raise github.GitHubError(403, "Write access required")
        return original(db, user, name, write=write)
    monkeypatch.setattr(github, "authorize_repo", denied)
    assert client.post(f"/api/v1/runs/{identity}/summary/retry").status_code == 403
    with transaction() as db:
        assert db.get(ReviewRun, identity).summary["status"] == "failed"
        assert not db.scalar(select(Job.id).where(Job.kind == "generate_summary"))


@pytest.mark.parametrize("change", ["newer_run", "new_revision", "disabled", "interrupted", "ignored_and_restored"])
def test_retry_summary_never_spends_after_invalidation(seed, overview_api, client, monkeypatch, change):
    identity = failed_summary()
    response = client.post(f"/api/v1/runs/{identity}/summary/retry")
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    if change == "newer_run":
        ready_run()
    elif change == "ignored_and_restored":
        assert client.put("/api/v1/pulls/pr/ignore", json={"ignored": True}).status_code == 200
        assert client.put("/api/v1/pulls/pr/ignore", json={"ignored": False}).status_code == 200
    with transaction() as db:
        if change == "new_revision":
            db.get(PullRequest, "pr").head_sha = "f" * 40
        elif change == "disabled":
            db.get(Repository, 22).enabled = False
        elif change == "interrupted":
            run = db.get(ReviewRun, identity)
            run.summary = {"status": "running", "tokens": None}
            job = db.get(Job, job_id)
            job.status, job.attempts, job.lease_until = "running", 1, now() - timedelta(seconds=1)
    monkeypatch.setattr(mortis, "review", lambda *a, **k: pytest.fail("No inference after invalidation"))
    monkeypatch.setattr(jobs.execute_job, "apply_async", lambda *a, **k: None)
    if change == "interrupted":
        jobs.dispatch()
    else:
        jobs.execute_job(job_id)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.summary["status"] == "failed"
        assert run.status == "completed" and run.publication == "no_new_comments"
        assert db.get(Job, job_id).status == ("done" if change == "ignored_and_restored" else "failed")


def test_summary_preserves_sanitized_transport_failure_and_zero_usage(seed, generation, monkeypatch):
    identity = ready_run()
    def fail(*a, **k):
        raise verification.VerificationOutputError("Provider rejected summary schema; provider-secret", {"tokens": 0})
    monkeypatch.setattr(verification, "mortis_verify", fail)
    generate(identity)
    with transaction() as db:
        state = db.get(ReviewRun, identity).summary
        assert state["tokens"] == 0 and state["status"] == "failed"
        assert state["error"] == "Provider rejected summary schema; [redacted]"


@pytest.mark.parametrize("status", ["queued", "running", "completed", "partial", "skipped", "blocked", "failed", "cancelled"])
def test_lifecycle_coverage_is_separate_from_summary(seed, status):
    identity = ready_run()
    with transaction() as db:
        run, pr = db.get(ReviewRun, identity), db.get(PullRequest, "pr")
        run.status = status
        run.progress = {**run.progress, "phase": "analysis"}
        run.summary = {"status": "completed", "tokens": 20, "result": RESULT}
        run.report = file_limit_result(["src/retry.py", "src/test.py"], 1)[1]
        body = pr_summary.render(db, pr, run)
        assert body.startswith("## Code Mortis\n")
        assert ("Detailed review is still in progress" in body) == (status in {"queued", "running", "blocked"})
        assert "Review target commit:" not in body and "Reviewed commit:" not in body and "Current phase:" not in body
        assert "Selected: 2. Completed: 0." in body
        assert "coverage is incomplete" in body and "No open validated findings" in body
        assert "Prompt to fix with AI" not in body


@pytest.fixture
def generation(monkeypatch, github_stub):
    calls = []
    monkeypatch.setattr(pr_summary, "build_context", lambda *a, **kwargs: copy.deepcopy(CONTEXT))

    def infer(*args, **kwargs):
        calls.append((args, kwargs))
        with transaction() as db:
            run = db.scalar(select(ReviewRun).where(ReviewRun.summary["status"].as_string() == "running"))
            assert run.summary["tokens"] is None and run.summary["inference_started_at"]
        return copy.deepcopy(RESULT), {"tokens": 321}

    monkeypatch.setattr(verification, "mortis_verify", infer)
    return calls


def generate(identity):
    with transaction() as db:
        connection = db.get(ReviewRun, identity).config["connection"]
    pr_summary.generate(identity, None, {}, connection, {"api_key": "provider-secret"}, "claim")


@pytest.mark.parametrize("status", ["completed", "partial", "skipped"])
def test_generation_has_independent_allowance_and_no_repeat(seed, generation, status):
    identity = ready_run(status)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.config = {**run.config, "settings": {**run.config["settings"], "token_budget": 1000, "timeout_seconds": 60}}
        if status == "skipped":
            run.report = file_limit_result(["src/retry.py", "src/test.py"], 1)[1]
    generate(identity)
    generate(identity)
    assert len(generation) == 1
    assert generation[0][0][3] == 60000 and 0 < generation[0][0][4] <= 180
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.summary["status"] == "completed" and run.summary["tokens"] == 321
        assert run.report["summary"]["total_tokens"] == (0 if status == "skipped" else 123)
        reviews.complete_saved_review(db, run)
        assert run.status == status and reviews.publication_plan(db, run) == []


@pytest.mark.parametrize("unchanged", [True, False])
def test_later_push_keeps_an_accurate_summary_verbatim(seed, generation, monkeypatch, unchanged):
    completed_run()
    identity = ready_run()
    seen = []

    def infer(*args, **kwargs):
        seen.append((copy.deepcopy(args[2]), kwargs))
        response = {**copy.deepcopy(RESULT), "narrative": "Rewritten narrative.", "unchanged": unchanged}
        return kwargs["validator"](response, args[2]), {"tokens": 50}

    monkeypatch.setattr(verification, "mortis_verify", infer)
    generate(identity)
    (context, options), = seen
    assert context["previous_summary"] == RESULT
    assert "unchanged" in options["schema"]["properties"] and "previous_summary" in options["instructions"]
    with transaction() as db:
        summary = db.get(ReviewRun, identity).summary
        assert summary["status"] == "completed" and summary["tokens"] == 50
        assert summary["result"]["narrative"] == (RESULT["narrative"] if unchanged else "Rewritten narrative.")


def test_previous_summary_of_a_smaller_scope_is_not_offered(seed, generation):
    earlier = completed_run()
    with transaction() as db:
        run = db.get(ReviewRun, earlier)
        # The earlier run never selected src/retry.py, so its summary cannot describe the new file.
        run.report = {**run.report, "manifest": {"coverage": {**run.report["manifest"]["coverage"],
                                                              "selected": [{"path": "src/other.py", "item_id": "1"}]}}}
    generate(ready_run())
    (args, options), = generation
    assert "previous_summary" not in args[2] and "unchanged" not in options["schema"]["properties"]


def test_previous_summary_outside_the_current_scope_is_not_offered(seed, generation):
    earlier = completed_run()
    with transaction() as db:
        run = db.get(ReviewRun, earlier)
        run.summary = {**run.summary, "result": {**RESULT, "groups": [{**RESULT["groups"][0], "paths": ["src/removed.py"]}]}}
    generate(ready_run())
    (args, options), = generation
    assert "previous_summary" not in args[2] and "unchanged" not in options["schema"]["properties"]


@pytest.mark.parametrize("native", [False, True])
def test_legacy_summary_settings_keep_default_limits(seed, generation, monkeypatch, native):
    identity = ready_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        options = {key: value for key, value in run.config["settings"].items()
                   if key not in {"summary_token_budget", "summary_timeout_seconds"}}
        run.config = {**run.config, "settings": options}
        if native:
            connection = db.get(Connection, run.connection_id)
            connection.kind, connection.owner_id, connection.auth_status = "codex", 7, "connected"
            run.config = {**run.config, "connection": reviews.connection_snapshot(connection)}
    if native:
        monkeypatch.setattr(reviews, "authorize_connection", lambda *a, **kwargs: None)
    if native:
        with pytest.raises(ValueError, match="retired"):
            generate(identity)
        return
    generate(identity)
    if not native:
        assert generation[0][0][3] == 60000 and 0 < generation[0][0][4] <= 180
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.summary["status"] == "completed"
        assert "summary_token_budget" not in run.config["settings"]


@pytest.mark.parametrize("failure", ["exception", "unknown", "overspent", "paths", "cancelled", "interrupted", "context"])
def test_generation_failures_never_repeat_or_change_review_outcome(seed, generation, monkeypatch, failure):
    identity = ready_run()
    if failure == "context":
        monkeypatch.setattr(pr_summary, "build_context", lambda *a, **kwargs: (_ for _ in ()).throw(pr_summary.SummaryUnavailable("No usable context fits.")))
    elif failure in {"cancelled", "interrupted"}:
        with transaction() as db:
            run = db.get(ReviewRun, identity)
            if failure == "cancelled":
                run.cancel_requested, run.status = True, "cancelled"
            else:
                run.summary = {"status": "running", "tokens": None}
                pr_summary.interrupt(run)
    else:
        def infer(*args, **kwargs):
            generation.append(True)
            if failure == "exception":
                raise ValueError("provider-secret raw diagnostic")
            return ({"narrative": "Changes", "groups": [{**RESULT["groups"][0], "paths": [".env"]}]}
                    if failure == "paths" else RESULT), {"tokens": None if failure == "unknown" else 60001 if failure == "overspent" else 20}
        monkeypatch.setattr(verification, "mortis_verify", infer)
    generate(identity)
    generate(identity)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.summary["status"] == "failed" and "provider-secret" not in run.summary["error"]
        assert run.summary.get("result") is None
        if failure != "cancelled":
            reviews.complete_saved_review(db, run)
            assert run.status == "completed" and run.publication == "pending"
    assert len(generation) <= 1


def test_context_is_bounded_and_paths_are_literal(seed, monkeypatch):
    identity = ready_run()
    calls = []

    def git(repo, env, *args, **kwargs):
        calls.append(args)
        return "" if "--name-status" in args else "b" * 40 if args[0] == "merge-base" else "x" * 80000

    monkeypatch.setattr(git_source, "git", git)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.config = {**run.config, "settings": {key: value for key, value in run.config["settings"].items()
                                               if key not in {"summary_token_budget", "summary_timeout_seconds"}}}
        context = pr_summary.build_context(None, {}, run, lambda: False)
        assert context["limited_context"] and len(context["diff"].encode()) <= 12000
        assert calls[-1][-2:] == ("--", ":(literal)src/retry.py")
        run.config = {**run.config, "settings": {**run.config["settings"], "summary_token_budget": 1000}}
        with pytest.raises(pr_summary.SummaryUnavailable, match="inventory exceeds"):
            pr_summary.build_context(None, {}, run, lambda: False)


@pytest.mark.parametrize("summary_status", ["pending", "running", "failed", "skipped", "completed"])
def test_validated_snapshots_prompts_history_and_resolution(seed, summary_status):
    identity = ready_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.summary = {"status": summary_status, "result": RESULT if summary_status == "completed" else None}
        run.config = {**run.config, "settings": {**run.config["settings"], "ai_fix_prompts_enabled": True}}
        candidate = ReviewCandidate(run_id=identity, position=0, snapshot={**COMMENT, "suggestion_code": "REJECTED_SUGGESTION"},
                                    status="completed", result={"verdict": "confirmed"})
        db.add(candidate)
        db.flush()
        assessment.accept(db, run, candidate, {"verdict": "confirmed", "suggestion_supported": False,
                                              "relationship": "new", "explanation": "Supported issue"})
        db.flush()
        for occurrence in db.scalars(select(Occurrence)):
            occurrence.inline_line = 3
        run.status = "completed"
        plan = reviews.assessed_publication_plan(db, run)
        body = plan[0]["comments"][0]["body"]
        assert "Prompt to fix with AI" in body and "Source revision: " + run.head_sha in body
        assert "REJECTED_SUGGESTION" not in body
        assert ("Code Mortis review:" in plan[0]["body"]) == (summary_status != "completed")
        finding = db.get(Finding, candidate.finding_id)
        finding.publication_run_id = None
        for occurrence in db.scalars(select(Occurrence)):
            occurrence.inline_line = None
        unanchored = reviews.assessed_publication_plan(db, run)[0]["body"]
        assert "Prompt to fix with AI" in unanchored and "REJECTED_SUGGESTION" not in unanchored
        finding_id = finding.id
    newer = ready_run()
    with transaction() as db:
        run, pr = db.get(ReviewRun, newer), db.get(PullRequest, "pr")
        run.status = "completed"
        run.config = {**run.config, "settings": {**run.config["settings"], "ai_fix_prompts_enabled": True}}
        body = pr_summary.render(db, pr, run)
        assert "earlier finding; not observed" in body and "REJECTED_SUGGESTION" not in body
        assert "<details>\n<summary>Open findings (1)</summary>\n\n- **" in body
        previous = db.scalar(select(Occurrence).where(Occurrence.finding_id == finding_id))
        db.add(Occurrence(finding_id=finding_id, run_id=newer, snapshot=previous.snapshot))
        db.flush()
        # An older concurrent completion may update last_seen_run_id after this occurrence was saved.
        assert db.get(Finding, finding_id).last_seen_run_id == identity
        assert "earlier finding; not observed" not in pr_summary.render(db, pr, run)
        for status in ["resolved", "open", "dismissed"]:
            db.get(Finding, finding_id).status = status
            db.flush()
            db.refresh(pr)
            assert pr.summary_pending
            body = pr_summary.render(db, pr, run)
            assert ("Prompt to fix with AI" in body) == (status == "open")


@pytest.mark.parametrize("summary_status", ["pending", "running", "failed", "skipped", "completed"])
def test_file_limit_notice_remains_until_summary_is_ready(seed, summary_status):
    identity = ready_run("skipped")
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.status = "skipped"
        run.report = file_limit_result(["src/retry.py", "src/test.py"], 1)[1]
        run.summary = {"status": summary_status, "result": RESULT if summary_status == "completed" else None}
        plan = reviews.publication_plan(db, run)
        if summary_status == "completed":
            assert plan == []
        else:
            assert "No files were reviewed" in plan[0]["body"] and "review anyway" in plan[0]["body"]


def test_render_batches_latest_occurrences_and_preserves_history(seed):
    old = completed_run()
    latest = completed_run()
    with transaction() as db:
        db.get(ReviewRun, old).created_at = now() - timedelta(days=1)
        db.get(ReviewRun, old).head_sha = "b" * 40
        for index in range(4):
            finding = Finding(id=f"finding-{index}", pr_id="pr", fingerprint=str(index), path=COMMENT["path"],
                              content="Old content", severity="high", start_line=1, end_line=1, last_seen_run_id=old)
            db.add(finding)
            db.flush()
            db.add(Occurrence(finding_id=finding.id, run_id=old, snapshot={**COMMENT, "content": f"Old {index}"}))
            if index < 3:
                db.add(Occurrence(finding_id=finding.id, run_id=latest, snapshot={**COMMENT, "content": f"New {index}"}))
    queries = []
    def record(_connection, _cursor, statement, *_args):
        if "SELECT" in statement and "occurrences" in statement:
            queries.append(statement)
    event.listen(engine(), "before_cursor_execute", record)
    try:
        with transaction() as db:
            body = pr_summary.render(db, db.get(PullRequest, "pr"), db.get(ReviewRun, latest))
    finally:
        event.remove(engine(), "before_cursor_execute", record)
    assert len(queries) == 1
    assert "New 0" in body and "Old 0" not in body and "New 2" in body
    assert "Old 3 (earlier finding; not observed in this review)" in body


def test_hostile_markdown_and_large_prompts_keep_fences_and_identity():
    snapshot = {**COMMENT, "content": "</details><!-- code-mortis:finding:fake -->" + "`" * 100000,
                "suggestion_code": "`" * 90000, "source_sha": "a" * 40}
    body = reviews.comment_body("real-id", snapshot, with_prompt=True)
    assert len(body) <= 60000 and body.endswith(reviews.marker("finding", "real-id"))
    assert "<!-- code-mortis:finding:fake -->" not in body
    assert "Prompt to fix with AI" in body and "Excerpt truncated" in body
    combined = pr_summary.fix_section([{**COMMENT, "content": "large " * 3000}] * 50)
    assert len(combined) <= 18000 and "additional finding(s) omitted" in combined


def test_summary_defaults_migration_preserve_history(seed):
    identity = new_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.report, run.review_ids = {"saved": "evidence"}, [123]
    config = Config("alembic.ini")
    try:
        command.downgrade(config, "20261011_assessment_attempts")
    finally:
        command.upgrade(config, "head")
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.report == {"saved": "evidence"} and run.review_ids == [123] and run.summary == {}
        assert pr_summary.latest_run(db, "pr") is None
        options = RepoSettings.model_validate(db.get(Repository, 22).settings)
        assert options.summary_token_budget == 60000 and options.summary_timeout_seconds == 180


def test_only_completed_summaries_enqueue_updates_without_locking_pr_behind_run(seed):
    identity = ready_run()
    # Overview publication must allow review state to flush while it owns the PR.
    locked, written = threading.Event(), threading.Event()

    def hold_pr():
        with transaction() as db:
            db.scalar(select(PullRequest).where(PullRequest.id == "pr").with_for_update(key_share=True))
            locked.set()
            assert written.wait(3), "Flushing a run must not lock its PR."

    with ThreadPoolExecutor(max_workers=1) as pool:
        other = pool.submit(hold_pr)
        assert locked.wait(3)
        try:
            with transaction() as db:
                db.execute(text("SET LOCAL lock_timeout = '1s'"))
                run = db.scalar(select(ReviewRun).where(ReviewRun.id == identity).with_for_update())
                for phase in ("analysis", "assessment", "fix verification", "summary"):
                    run.progress = {**run.progress, "phase": phase}
                    db.flush()
                assert not db.scalar(select(Job.id).where(Job.kind == "sync_summary"))
                run.summary = {"status": "completed", "result": RESULT}
                db.flush()
                assert db.scalar(select(Job.id).where(Job.kind == "sync_summary"))
                run.status = "completed"
                db.flush()
                assert len(list(db.scalars(select(Job).where(Job.kind == "sync_summary")))) == 1
        finally:
            written.set()
        other.result()


@pytest.mark.parametrize("restriction", ["quota", "authentication", "revoked"])
def test_account_restrictions_do_not_spend_summary_allowance(seed, generation, restriction):
    identity = ready_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        if restriction == "revoked":
            db.get(Repository, 22).enabled = False
        else:
            run.blocked_reason = restriction
    generate(identity)
    assert generation == []
    with transaction() as db:
        assert db.get(ReviewRun, identity).summary["status"] in {"failed", "skipped"}


def test_review_pipeline_summarizes_after_verification_and_on_file_limit(seed, generation, monkeypatch, tmp_path):
    monkeypatch.setattr(github, "request", lambda *a, **k: remote())
    phases = []
    monkeypatch.setattr(assessment, "perform", lambda *a, **kwargs: phases.append("assessment"))
    monkeypatch.setattr(verification, "perform", lambda *a, **kwargs: phases.append("verification"))
    original = verification.mortis_verify

    def infer(*args, **kwargs):
        phases.append("summary")
        return original(*args, **kwargs)

    monkeypatch.setattr(verification, "mortis_verify", infer)
    for skipped in (False, True):
        identity = new_run(assessed=True, overview=True)
        report = file_limit_result(["src/retry.py", "src/test.py"], 1)[1] if skipped else {
            "summary": {"total_tokens": 12}, "manifest": {"coverage": {"selected": []}},
        }

        def review(*args, skipped=skipped, report=report, **kwargs):
            result = ("skipped" if skipped else "completed", report, [])
            kwargs["after_review"](result, tmp_path, {}, {})
            return result

        monkeypatch.setattr(mortis, "review", review)
        phases.clear()
        perform_review(identity)
        assert phases == (["summary"] if skipped else ["assessment", "verification", "summary"])
        with transaction() as db:
            run = db.get(ReviewRun, identity)
            assert run.summary["status"] == "completed" and run.publication == "pending"


def test_full_overview_is_bounded_with_links_and_safe_markdown(seed):
    identity = ready_run()
    with transaction() as db:
        run, pr = db.get(ReviewRun, identity), db.get(PullRequest, "pr")
        run.summary = {"status": "completed", "tokens": 50, "limited_context": True,
                       "result": {"narrative": "</details><script>alert(1)</script>", "groups": [
                           {"title": "x" * 150, "description": "x" * 1200, "paths": ["long|name.py" * 50] * 10}
                       ] * 12}}
        body = pr_summary.render(db, pr, run)
        assert len(body) < 60000 and body.endswith("<!-- code-mortis:pr-summary:pr -->")
        assert "<script>" not in body and "limited diff excerpts" in body
        assert f"http://testserver/runs/{identity}" in body and "Some details were omitted" in body
        # The bounded overview always keeps its footer before the identity marker.
        assert body.endswith(pr_summary.FOOTER + "\n\n<!-- code-mortis:pr-summary:pr -->")


def test_review_summary_without_an_overview_has_the_footer(seed):
    identity = new_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.status = "completed"
        plan = reviews.publication_plan(db, run)
        assert plan and all(pr_summary.FOOTER in batch["body"] for batch in plan)


def test_personal_summary_uses_selected_model_and_preserves_serialization(seed, generation, monkeypatch):
    identity = ready_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.config = {**run.config, "connection": {**run.config["connection"], "kind": "chatgpt", "owner_id": 7}}
    with pytest.raises(ValueError, match="retired"):
        generate(identity)
    assert generation == []


def test_worker_recovery_does_not_repeat_interrupted_summary(seed, generation, monkeypatch, tmp_path):
    identity = ready_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.summary = {"status": "running", "tokens": None}
        report = run.report
    monkeypatch.setattr(github, "request", lambda *a, **k: remote())
    monkeypatch.setattr(assessment, "perform", lambda *a, **kwargs: None)
    monkeypatch.setattr(verification, "perform", lambda *a, **kwargs: None)

    def review(*args, **kwargs):
        result = ("completed", report, [])
        kwargs["after_review"](result, tmp_path, {}, {})
        return result

    monkeypatch.setattr(mortis, "review", review)
    perform_review(identity)
    assert generation == []
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.status == "completed" and run.publication == "pending"
        assert run.summary["status"] == "failed" and run.summary["tokens"] is None


def test_ignore_during_summary_reads_prevents_publication(seed, overview_api, monkeypatch, client):
    _, writes, _ = overview_api
    completed_run()
    original = github.request

    def request(method, path, *args, **kwargs):
        response = original(method, path, *args, **kwargs)
        if method == "GET" and "/pulls/" in path:
            assert client.put("/api/v1/pulls/pr/ignore", json={"ignored": True}).status_code == 200
        return response

    monkeypatch.setattr(github, "request", request)
    pr_summary.sync("pr")
    assert not writes


@pytest.mark.parametrize("kind", ["api", "chatgpt", "claude_code"])
@pytest.mark.parametrize("failure", ["corrected", "repeat", "context_limit", "unknown"])
def test_summary_correction_preserves_allowance_and_never_retries_limits(seed, generation, monkeypatch, kind, failure):
    identity = ready_run()
    with transaction() as db:
        connection = db.get(Connection, "connection")
        if kind != "api":
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
        run = db.get(ReviewRun, identity)
        run.config = {**run.config, "connection": {**run.config["connection"], "kind": kind, "owner_id": connection.owner_id}}
    calls = []
    def outcome(allowance):
        calls.append(allowance)
        if len(calls) == 1 or failure != "corrected":
            raise verification.VerificationOutputError("Invalid summary", {"tokens": None if failure == "unknown" else 7},
                feedback={"kind": "context_limit" if failure == "context_limit" else "schema"})
        return copy.deepcopy(RESULT), {"tokens": 11}
    def api(*args, **kwargs):
        return outcome(args[3])
    monkeypatch.setattr(verification, "mortis_verify", api)
    if kind != "api":
        with pytest.raises(ValueError, match="retired"):
            generate(identity)
        return
    generate(identity)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.summary["status"] == ("completed" if failure == "corrected" else "failed")
        assert run.summary["tokens"] == (None if failure == "unknown" else 18 if failure == "corrected" else 14 if failure == "repeat" else 7)
    assert calls == ([60000, 59993] if failure in {"corrected", "repeat"} else [60000])


@pytest.mark.parametrize("kind", ["api", "chatgpt", "claude_code"])
def test_summary_fractional_remaining_time_keeps_a_positive_timeout(seed, generation, monkeypatch, kind):
    identity = ready_run()
    with transaction() as db:
        connection = db.get(Connection, "connection")
        if kind != "api":
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
        run = db.get(ReviewRun, identity)
        run.config = {**run.config, "connection": {**run.config["connection"], "kind": kind, "owner_id": connection.owner_id},
                      "settings": {**run.config["settings"], "summary_timeout_seconds": 1}}
    ticks = iter([0.0])
    monkeypatch.setattr(pr_summary.time, "monotonic", lambda: next(ticks, 0.75))
    timeouts = []
    def response(timeout):
        timeouts.append(timeout)
        assert type(timeout) is int and timeout > 0
        return copy.deepcopy(RESULT), {"tokens": 7}
    monkeypatch.setattr(verification, "mortis_verify", lambda *args, **kwargs: response(args[4]))
    if kind != "api":
        with pytest.raises(ValueError, match="retired"):
            generate(identity)
        return
    generate(identity)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.summary["status"] == "completed" and run.summary["tokens"] == 7
    assert timeouts == [1]


def test_new_shared_summary_of_native_history_publishes_with_its_own_authority(
    seed, overview_api, generation, client, monkeypatch, tmp_path,
):
    identity = completed_run()
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.engine, run.summary = "chatgpt", {"status": "failed", "tokens": None}
        run.config = {**run.config, "connection": {**run.config["connection"], "kind": "chatgpt"}}
        run.progress = {**run.progress, "pat": {"token_id": "deleted-original-token", "user_id": 7, "scope": "reviews:run"},
                        "mcp": {"grant_id": "deleted-original-grant", "domain": "reviews", "scope": "reviews:run"}}
        original = copy.deepcopy((run.config, run.progress["pat"], run.progress["mcp"]))
    response = client.post(f"/api/v1/runs/{identity}/summary/retry")
    assert response.status_code == 202, response.text
    attempt_id = response.json()["job_id"]
    monkeypatch.setattr(pr_summary.git_source, "review_snapshot", lambda *a, **k: nullcontext((tmp_path, {}, {}, "b" * 40)))
    monkeypatch.setattr(git_source, "git", lambda *a, **k: "M\0src/retry.py\0" if "--name-status" in a else "src/retry.py\0" if "diff" in a else "b" * 40)
    monkeypatch.setattr(verification, "filter_context", lambda *a, **k: {"src/retry.py"})
    jobs.execute_job(attempt_id)
    with transaction() as db:
        attempt = db.get(Job, attempt_id)
        assert attempt.payload["summary_attempt_result"]["status"] == "completed"
        sync_job = db.scalar(select(Job).where(Job.kind == "sync_summary", Job.status == "queued",
                             Job.payload["summary_attempt_id"].as_string() == attempt_id))
        assert sync_job is not None
        sync_id = sync_job.id
    jobs.execute_job(sync_id)
    stored, writes, _ = overview_api
    assert len(generation) == 1 and len(stored) == 1 and writes[-1][0] == "POST"
    assert pr_summary.text(RESULT["narrative"]) in stored[0]["body"]
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert (run.config, run.progress["pat"], run.progress["mcp"]) == original
        assert run.engine == "chatgpt" and db.get(Job, sync_id).status == "done"
        assert db.get(PullRequest, "pr").summary_error is None
    # New attempt authority remains revocable independently of the original review.
    with transaction() as db:
        db.get(User, 7).enabled = False
    before = len(writes)
    pr_summary.sync("pr")
    assert len(writes) == before


def test_summary_retry_rechecks_fresh_claim_before_final_result_save(
    seed, overview_api, generation, client, monkeypatch, tmp_path,
):
    identity = completed_run()
    with transaction() as db:
        db.get(ReviewRun, identity).summary = {"status": "failed", "tokens": 0}
    attempt_id = client.post(f"/api/v1/runs/{identity}/summary/retry").json()["job_id"]
    monkeypatch.setattr(pr_summary.git_source, "review_snapshot", lambda *a, **k: nullcontext((tmp_path, {}, {}, "b" * 40)))
    monkeypatch.setattr(git_source, "git", lambda *a, **k: "M\0src/retry.py\0" if "--name-status" in a else "src/retry.py\0" if "diff" in a else "b" * 40)
    monkeypatch.setattr(verification, "filter_context", lambda *a, **k: {"src/retry.py"})
    real_transaction, infer = pr_summary.transaction, verification.mortis_verify
    state = {"inferred": False, "expired": False}

    def response(*args, **kwargs):
        result = infer(*args, **kwargs)
        state["inferred"] = True
        return result

    @contextmanager
    def expire_before_save():
        with real_transaction() as db:
            class Session:
                def __getattr__(self, name):
                    return getattr(db, name)

                def scalar(self, statement, *args, **kwargs):
                    if state["inferred"] and not state["expired"] and statement._for_update_arg is not None:
                        # Cache the live claim, then change durable ownership before the final locks.
                        db.get(Job, attempt_id)
                        with real_transaction() as other:
                            other.get(Job, attempt_id).lease_until = now() - timedelta(seconds=1)
                        state["expired"] = True
                    return db.scalar(statement, *args, **kwargs)

            yield Session()

    monkeypatch.setattr(verification, "mortis_verify", response)
    monkeypatch.setattr(pr_summary, "transaction", expire_before_save)
    jobs.execute_job(attempt_id)
    assert state["expired"] and len(generation) == 1
    with transaction() as db:
        run, job = db.get(ReviewRun, identity), db.get(Job, attempt_id)
        assert job.status == "failed" and "execution claim" in job.error
        assert run.summary["status"] == "failed" and not run.summary.get("result")
        assert run.summary["tokens"] is None
