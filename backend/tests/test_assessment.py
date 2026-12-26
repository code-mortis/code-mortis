"""Candidate gating, canonical identity, and publication recovery across review engines."""

import asyncio
import copy
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from mortis_engine.review import assessment as engine_assessment
from mortis_engine.review import assessment_policy
from mortis_engine.review import verification as engine_verification
from mortis_engine.review.evidence import SELECTION_INSTRUCTIONS
from mortis_engine.review.policy import REVIEW_SCOPE_POLICY
from runtime_helpers import route_engine_requests
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from test_review_flow import COMMENT, new_run, perform_review, remote

from code_mortis import jobs
from code_mortis.api.routers import members as members_routes
from code_mortis.core import workflow_inference
from code_mortis.core.analysis import ImmutableTaskError
from code_mortis.core.db import now, transaction
from code_mortis.core.errors import ReviewStopped
from code_mortis.core.security import seal
from code_mortis.integrations import github
from code_mortis.models import (
    AnalysisAttempt,
    AnalysisPlan,
    AnalysisTask,
    Connection,
    Finding,
    Job,
    Membership,
    Occurrence,
    PullRequest,
    Repository,
    ReviewCandidate,
    ReviewRun,
    User,
)
from code_mortis.reviews import assessment, checks, mortis, verification
from code_mortis.reviews import pipeline as review_pipeline
from code_mortis.reviews import service as reviews
from code_mortis.schemas.common import RepoSettings

SOURCE = "\n" * 6 + "while True:\n    retry()\n    logger.error(api_key)"


def instructions(options, version=assessment.ASSESSMENT_CONTRACT):
    """The text of an assessment request: the Engine instructions, then the App reporting-scope sentence."""
    return (assessment_policy.instructions(options, {}, version=version) + SELECTION_INSTRUCTIONS
            + (assessment.SCOPE_INSTRUCTIONS if "review_sensitivity" in options else ""))


def verdict(context, **changes):
    previous = context["history"]
    return {
        "verdict": "confirmed", "relationship": "duplicate" if previous else "new",
        "finding_id": previous[0]["id"] if previous else None,
        "explanation": "Retry never terminates when the destination fails.",
        "cause": "An unbounded loop", "trigger": "A failing destination", "consequence": "The worker cannot finish",
        "history_explanation": "Same retry defect despite different wording." if previous else "",
        "contradicts_prior": False, "changed_conditions": "", "suggestion_supported": False,
        "evidence": [{"revision": "current", "path": context["finding"]["path"],
                      "start_line": 7, "end_line": 7, "quote": "while True:"}],
        **changes,
    }


@pytest.fixture
def pipeline(seed, github_stub, monkeypatch):
    monkeypatch.setattr(review_pipeline.git_source, "review_snapshot",
        lambda *a, **k: nullcontext((Path("/tmp/repo"), {}, {}, "b" * 40)))
    state = {"comments": [copy.deepcopy(COMMENT)], "calls": 0, "reviews": [], "head": "a" * 40,
             "allowances": [], "native_sizes": [], "native_ids": [], "analysis_calls": 0, "instructions": [], "rounds": []}
    calls_lock = Lock()

    def request(method, path, token, **kwargs):
        if method == "GET":
            data = remote(state["head"])
            data.update(state=state.get("pr_state", "open"), merged=state.get("merged", False))
            data["base"]["sha"] = state.get("base", data["base"]["sha"])
            return data
        item = {"id": len(state["reviews"]) + 1, "body": kwargs["json"]["body"],
                "user": {"login": "mortis-test[bot]"}, "comments": kwargs["json"]["comments"]}
        state["reviews"].append(item)
        if state.get("lost_response"):
            state["lost_response"] = False
            raise github.GitHubError(503, "Response lost")
        return item

    def context(repo, env, run, snapshot, previous, stopped):
        anchor = snapshot.get("existing_code", "").strip()
        def related(item):
            return (item["snapshot"]["path"] == snapshot["path"]
                    or (anchor and anchor == item["snapshot"].get("existing_code", "").strip()))
        state["context"] = {"finding": snapshot, "head_sha": run.head_sha, "original_sha": run.head_sha,
                            "review_sensitivity": run.config["settings"].get("review_sensitivity"),
                            "sources": {"current": {snapshot["path"]: SOURCE}}, "diff": "-retry()\n+while True:",
                            "history": [item for item in previous["findings"] if related(item)],
                            "prior_candidates": [item for item in previous["prior_candidates"] if related(item)]}
        return state["context"]

    def response(context):
        with calls_lock:
            state["calls"] += 1
        if state.get("during_assessment"):
            state["during_assessment"]()
        if state.get("failure"):
            raise state["failure"]
        return state["respond"](context) if "respond" in state else verdict(context, **state.get("decision", {}))

    def assess(*args, **kwargs):
        state["allowances"].append(args[3])
        state["instructions"].append(kwargs["instructions"])
        state["rounds"].append(kwargs.get("round"))
        # The Engine validates the result and asks once more for a result that it rejects.
        return response(args[2]), {"tokens": 25}


    def engine(*args, **kwargs):
        if not kwargs.get("saved_review"):
            state["analysis_calls"] += 1
        comments = [{**item, "source_sha": state["head"]} for item in state["comments"]]
        result = kwargs.get("saved_review") or ("completed", {
            "summary": {"total_tokens": state.get("tokens", 100)},
            "limits": {"context_bytes": state.get("context_bytes", 0)},
        }, comments)
        kwargs["after_review"](result, Path("/tmp/repo"), {}, {})
        return result

    monkeypatch.setattr(github, "request", request)
    monkeypatch.setattr(github, "pages", lambda *a, **kwargs: copy.deepcopy(state["reviews"]))
    monkeypatch.setattr(mortis, "review", engine)
    monkeypatch.setattr(engine_assessment, "build_context", context)
    route_engine_requests(monkeypatch, assess, lambda context: state["merge"](context) if "merge" in state else (
        {"groups": []}, {"tokens": 0}))
    state["assess"] = assess
    return state


def run_and_publish():
    identity = new_run(assessed=True)
    perform_review(identity)
    reviews.publish_run(identity)
    return identity


@pytest.mark.parametrize("kind", ["api"])
@pytest.mark.parametrize("sensitivity", [None, "low_noise", "balanced", "broad"])
def test_assessment_uses_saved_sensitivity_on_retry(pipeline, client, kind, sensitivity):
    with transaction() as db:
        repo = db.get(Repository, 22)
        repo.settings = {"review_sensitivity": sensitivity or "balanced"}
        if kind != "api":
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
            connection.secret = seal("{}")
    identity = new_run(assessed=True)
    if sensitivity is None:
        with transaction() as db:
            run = db.get(ReviewRun, identity)
            run.config = {**run.config, "settings": {key: value for key, value in run.config["settings"].items()
                                                    if key != "review_sensitivity"}}
    pipeline["failure"] = verification.VerificationOutputError("Temporary failure", {"tokens": 25})
    perform_review(identity)
    reviews.publish_run(identity)
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert candidate.status == "failed"
        candidate_id = candidate.id
        saved = copy.deepcopy(db.get(ReviewRun, identity).config)
        db.get(Repository, 22).settings = {"review_sensitivity": "broad" if sensitivity != "broad" else "low_noise"}
    pipeline.pop("failure")
    response = client.post(f"/api/v1/runs/{identity}/candidates/{candidate_id}/retry")
    assert response.status_code == 202, response.text
    perform_review(identity)
    refuted = sensitivity == "low_noise"
    assert len(pipeline["instructions"]) == 2 + refuted
    assert pipeline["instructions"][0] == pipeline["instructions"][1]
    if refuted:
        refute_text = assessment_policy.refutation(saved["settings"], {"verdict": "confirmed"})
        assert pipeline["instructions"][2].replace(refute_text, "") == pipeline["instructions"][0]
    assert pipeline["instructions"][0] == instructions(saved["settings"])
    if sensitivity is not None:
        assert "return rejected and explain" in pipeline["instructions"][0]
    with transaction() as db:
        assert db.get(ReviewRun, identity).config == saved
        assert db.get(ReviewCandidate, candidate_id).result["verdict"] == "confirmed"


@pytest.mark.parametrize("contract", [assessment_policy.ASSESSMENT_POLICY, None])
@pytest.mark.parametrize("refutation", ["rejected", "confirmed"])
def test_low_noise_confirmation_must_survive_refutation(pipeline, contract, refutation):
    with transaction() as db:
        db.get(Repository, 22).settings = {"review_sensitivity": "low_noise"}
    identity = new_run(assessed=True)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.config["assessment_contract"] == assessment_policy.ASSESSMENT_POLICY
        if contract is None:  # Runs saved before the contract keep the earlier evidence bar and never refute.
            run.config = {key: value for key, value in run.config.items() if key != "assessment_contract"}
    refute_text = assessment_policy.refutation({"review_sensitivity": "low_noise"}, {"verdict": "confirmed"})
    pipeline["respond"] = lambda context: verdict(
        context, verdict=refutation if refute_text in pipeline["instructions"][-1] else "confirmed")
    perform_review(identity)
    legacy = instructions({"review_sensitivity": "low_noise"}, assessment_policy.LEGACY_ASSESSMENT_POLICY)
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        if contract is None:
            assert pipeline["rounds"] == [0] and pipeline["instructions"] == [legacy]
            assert candidate.result["verdict"] == "confirmed" and candidate.usage["tokens"] == 25
        else:
            assert pipeline["rounds"] == [0, "0:refute"]
            assert pipeline["instructions"][0] != legacy
            assert pipeline["instructions"][1].replace(refute_text, "") == pipeline["instructions"][0]
            assert candidate.result["verdict"] == refutation and candidate.usage["tokens"] == 50


def test_sensitivity_change_reassesses_confirmations_without_resolving_findings(pipeline):
    first = run_and_publish()
    with transaction() as db:
        original = db.scalar(select(Finding))
        finding_id, status = original.id, original.status
        first_config = copy.deepcopy(db.get(ReviewRun, first).config)
    run_and_publish()
    assert pipeline["calls"] == 1
    with transaction() as db:
        db.get(Repository, 22).settings = {"review_sensitivity": "low_noise"}
    pipeline["decision"] = {"verdict": "rejected", "explanation": "Excluded by the Low noise reporting policy."}
    third = run_and_publish()
    assert pipeline["calls"] == 2
    with transaction() as db:
        assert db.get(Finding, finding_id).status == status
        assert db.get(ReviewRun, first).config == first_config
        candidate = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == third))
        assert candidate.result["verdict"] == "rejected" and "policy" in candidate.result["explanation"]


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("kind", ["api"])
def test_retry_assesses_one_candidate_and_preserves_history_and_publication(pipeline, client, kind, merged):
    if kind != "api":
        with transaction() as db:
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
            connection.options = {"prompt_token_ceiling": 200000}
            connection.secret = seal("{}")
        pipeline["prompt_token_ceiling"] = 200000
    pipeline["comments"] += [{**COMMENT, "path": "src/failed.py"}, {**COMMENT, "path": "src/uncertain.py"}]

    def initial(context):
        path = context["finding"]["path"]
        return verdict(context, **({"evidence": [{"revision": "current", "path": path,
            "start_line": 7, "end_line": 7, "quote": "invented"}]} if path.endswith("failed.py") else {
            "verdict": "uncertain", "relationship": "uncertain", "finding_id": None,
        } if path.endswith("uncertain.py") else {}))

    pipeline["respond"] = initial
    identity = run_and_publish()
    with transaction() as db:
        candidates = list(db.scalars(select(ReviewCandidate).where(ReviewCandidate.run_id == identity)
                                    .order_by(ReviewCandidate.position)))
        target = candidates[1]
        target_id, original_usage, original_error = target.id, target.usage, target.error
        untouched = [(item.id, item.status, item.result, item.usage) for item in [candidates[0], candidates[2]]]
        run = db.get(ReviewRun, identity)
        original_plan = copy.deepcopy(run.publication_plan)
        original_report, original_finished = run.report, run.finished_at
        publication_jobs = db.scalar(select(func.count()).select_from(Job).where(Job.kind == "publish"))
        run.started_at -= timedelta(days=1)
        db.get(Repository, 22).connection_id = None
    assert len(pipeline["reviews"]) == 1
    if merged:
        pipeline.update(pr_state="closed", merged=True)
    path = f"/api/v1/runs/{identity}/candidates/{target_id}"
    response = client.post(path + "/retry")
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    assert response.json()["assessment_only"] is merged
    assert response.json()["attempts"][0]["error"] == original_error
    assert "context" not in response.json()["attempts"][0]
    assert client.post(path + "/retry").status_code == 409
    calls, native_ids = pipeline["calls"], list(pipeline["native_ids"])
    pipeline["respond"] = lambda context: verdict(context, relationship="new", finding_id=None,
                                                 cause="Different reachable defect")
    perform_review(identity)
    reviews.publish_run(identity)
    reviews.publish_run(identity)
    assert pipeline["analysis_calls"] == 1
    assert pipeline["calls"] == calls + 1
    if kind == "api":
        assert pipeline["allowances"][-1] == 199800
    assert len(pipeline["reviews"]) == (1 if merged else 2)
    if kind != "api":
        assert pipeline["native_ids"][-1] not in native_ids
    with transaction() as db:
        target = db.get(ReviewCandidate, target_id)
        assert target.status == "completed" and bool(target.finding_id) is not merged
        assert target.assessment_only is merged
        assert target.attempts[0]["usage"] == original_usage
        assert target.attempts[0]["context"] and target.attempts[0]["finished_at"]
        assert [(db.get(ReviewCandidate, key).id, db.get(ReviewCandidate, key).status,
                 db.get(ReviewCandidate, key).result, db.get(ReviewCandidate, key).usage)
                for key, *_ in untouched] == untouched
        run = db.get(ReviewRun, identity)
        assert run.connection_id == "connection" and run.config["connection"]["id"] == "connection"
        assert run.report == original_report and run.finished_at == original_finished
        assert run.publication_plan[:len(original_plan)] == original_plan
        assert run.publication == "published"
        assert db.scalar(select(Job).where(Job.kind == "review", Job.payload["run_id"].as_string() == identity))
        if merged:
            assert run.publication_plan == original_plan
            assert db.scalar(select(func.count()).select_from(Job).where(Job.kind == "publish")) == publication_jobs
            assert db.scalar(select(func.count()).select_from(Finding)) == 1
            assert db.scalar(select(func.count()).select_from(Occurrence)) == 1
            payload = checks.check_payload(run, 1)
            assert payload["conclusion"] == "success"
            assert payload["output"]["title"] == "Assessment complete at original commit"
            assert payload["completed_at"] == run.progress["assessment_retry"]["finished_at"]
            assert "without creating findings" in payload["output"]["summary"]
            # A merge that failed in the original review leaves the stage partial, but this retry is not incomplete.
            run.stages = {**run.stages, "assessment": {**run.stages.get("assessment", {}), "status": "partial"}}
            run.progress = {**run.progress, "finding_merge": {"tokens": 7, "errors": ["failed"]}}
            retried = checks.check_payload(run, 1)
            assert (retried["conclusion"], retried["output"]["title"]) == (payload["conclusion"], payload["output"]["title"])
            assert assessment.merge_warning(run) in retried["output"]["summary"]
    assert client.get(path).json()["assessment_only"] is merged


@pytest.mark.parametrize("decision", ["uncertain", "rejected"])
def test_completed_withheld_assessment_cannot_be_retried(pipeline, client, decision):
    pipeline["decision"] = {"verdict": decision, "relationship": "uncertain", "finding_id": None}
    identity = run_and_publish()
    with transaction() as db:
        candidate_id = db.scalar(select(ReviewCandidate.id))
    path = f"/api/v1/runs/{identity}/candidates/{candidate_id}"
    assert client.get(path).json()["retryable"] is False
    assert client.post(path + "/retry").status_code == 409
    with transaction() as db:
        candidate = db.get(ReviewCandidate, candidate_id)
        assert candidate.attempts == [] and candidate.result["verdict"] == decision


@pytest.mark.parametrize("changed", [False, True])
def test_assessment_retry_asks_github_without_a_lock_and_checks_the_review_again(pipeline, client, monkeypatch, changed):
    pipeline["decision"] = {"evidence": [{"revision": "current", "path": COMMENT["path"],
        "start_line": 7, "end_line": 7, "quote": "invented"}]}
    identity = run_and_publish()
    with transaction() as db:
        candidate_id = db.scalar(select(ReviewCandidate.id))
    answer, asked = github.request, []

    def slow_answer(method, path, *args, **kwargs):
        if "/pulls/" in path:
            asked.append(path)
            with transaction() as db:
                run = db.scalar(select(ReviewRun).where(ReviewRun.id == identity).with_for_update(nowait=True))
                db.scalar(select(PullRequest).where(PullRequest.id == run.pr_id).with_for_update(nowait=True))
                if changed:
                    db.get(ReviewCandidate, candidate_id).status = "queued"
        return answer(method, path, *args, **kwargs)

    monkeypatch.setattr(github, "request", slow_answer)
    response = client.post(f"/api/v1/runs/{identity}/candidates/{candidate_id}/retry")
    assert asked and response.status_code == (409 if changed else 202), response.text
    with transaction() as db:
        assert db.get(ReviewRun, identity).status == ("completed" if changed else "queued")


@pytest.mark.parametrize("merged", [False, True])
def test_assessment_retry_waits_for_previous_worker_to_release_its_claim(pipeline, client, merged):
    pipeline["decision"] = {"evidence": [{"revision": "current", "path": COMMENT["path"],
        "start_line": 7, "end_line": 7, "quote": "invented"}]}
    identity = run_and_publish()
    with transaction() as db:
        candidate_id = db.scalar(select(ReviewCandidate.id))
        previous = reviews.enqueue(db, "review", {"run_id": identity})
        previous.status, previous.attempts, previous.lease_until = "running", 1, now() + timedelta(minutes=5)
        previous_id = previous.id
        run = db.get(ReviewRun, identity)
        run.progress = {**run.progress, "execution": f"{previous.id}:1"}
    pipeline.update(pr_state="closed" if merged else "open", merged=merged, decision={})
    assert client.post(f"/api/v1/runs/{identity}/candidates/{candidate_id}/retry").status_code == 202
    with transaction() as db:
        retry_id = db.scalar(select(Job.id).where(Job.kind == "review", Job.status == "queued", Job.id != previous_id))
    calls = pipeline["calls"]
    jobs.execute_job(retry_id)
    with transaction() as db:
        assert db.get(Job, retry_id).status == "queued"
        assert db.get(Job, retry_id).attempts == 0
        assert db.get(ReviewRun, identity).status == "queued"
        assert "started_at" not in db.get(ReviewRun, identity).progress["assessment_retry"]
        assert db.get(ReviewCandidate, candidate_id).status == "queued"
        assert pipeline["calls"] == calls
        db.get(Job, previous_id).status = "done"
        db.get(Job, retry_id).available_at = now()
    jobs.execute_job(retry_id)
    with transaction() as db:
        assert db.get(Job, retry_id).status == "done"
        assert db.get(ReviewCandidate, candidate_id).status == "completed"
        assert pipeline["calls"] == calls + 1
        assert pipeline["analysis_calls"] == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_history_conflict_retry_reuses_analysis_and_preserves_attempt(pipeline, client, legacy):
    pipeline["comments"] += [{**COMMENT, "path": "unrelated.py"}]
    pipeline["decision"] = {"verdict": "uncertain", "relationship": "uncertain", "finding_id": None}
    identity = run_and_publish()
    with transaction() as db:
        candidates = list(db.scalars(select(ReviewCandidate).order_by(ReviewCandidate.position)))
        candidate, untouched = candidates
        candidate.status, candidate.result = "skipped", None
        candidate.failure_reason = None if legacy else "history_changed"
        candidate.error = ("The pull request or finding history changed during assessment; this proposed finding was withheld from GitHub. Check the latest review."
                           if legacy else str(assessment.HistoryChanged()))
        candidate_id, usage, context, error = candidate.id, candidate.usage, candidate.context, candidate.error
        untouched_state = (untouched.status, untouched.result, untouched.usage)
        run = db.get(ReviewRun, identity)
        run.config = {**run.config, "pipeline_version": 2}
        run.stages = {stage: {"status": "completed", "tokens": 0} for stage in ("ocr", "assessment", "verification", "summary")}
        run.stages["assessment"] = {"status": "partial", "tokens": 50}
        run.progress = {**run.progress, "pipeline_finalized": True, "assessment_deferred": True}
    path = f"/api/v1/runs/{identity}/candidates/{candidate_id}"
    assert client.get(path).json()["retryable"]
    response = client.post(path + "/retry")
    assert response.status_code == 202, response.text
    assert response.json()["failure_reason"] is None
    assert client.post(path + "/retry").status_code == 409
    perform_review(identity)
    reviews.publish_run(identity)
    reviews.publish_run(identity)
    with transaction() as db:
        candidate = db.get(ReviewCandidate, candidate_id)
        assert candidate.status == "completed" and candidate.failure_reason is None
        assert candidate.attempts[0]["usage"] == usage
        assert candidate.attempts[0]["context"] == context
        assert candidate.attempts[0]["error"] == error
        other = db.scalar(select(ReviewCandidate).where(ReviewCandidate.id != candidate_id))
        assert (other.status, other.result, other.usage) == untouched_state
        run = db.get(ReviewRun, identity)
        assert run.stages["assessment"]["status"] == "completed"
        assert run.stages["assessment"]["tokens"] == 75
        assert checks.check_payload(run, 0)["conclusion"] == "success"
    assert pipeline["analysis_calls"] == 1 and pipeline["calls"] == 3
    assert pipeline["reviews"] == []


@pytest.mark.parametrize("status,reason,error", [
    ("skipped", None, "The run was cancelled."),
    ("skipped", None, "Assessment exceeded the time limit."),
    ("skipped", None, "Access to the repository or AI connection changed."),
    ("queued", "history_changed", str(assessment.HistoryChanged())),
    ("running", "history_changed", str(assessment.HistoryChanged())),
    ("completed", "history_changed", str(assessment.HistoryChanged())),
])
def test_only_terminal_history_conflicts_are_retryable(pipeline, client, status, reason, error):
    pipeline["decision"] = {"verdict": "uncertain", "relationship": "uncertain", "finding_id": None}
    identity = run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate))
        row.status, row.failure_reason, row.error, row.result = status, reason, error, None
        candidate_id = row.id
    path = f"/api/v1/runs/{identity}/candidates/{candidate_id}"
    assert not client.get(path).json()["retryable"]
    assert client.post(path + "/retry").status_code == 409


@pytest.mark.parametrize("outcome", ["uncertain", "rejected", "failed", "skipped"])
def test_check_distinguishes_withheld_decisions_from_processing_errors(pipeline, outcome):
    pipeline["decision"] = {"verdict": "uncertain", "relationship": "uncertain", "finding_id": None}
    identity = run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate))
        if outcome in {"failed", "skipped"}:
            row.status, row.result = outcome, None
        else:
            row.result = {**row.result, "verdict": outcome}
        db.flush()
        run = db.get(ReviewRun, identity)
        assessment.record_summary(db, run)
        payload = checks.check_payload(run, 0)
        assert payload["conclusion"] == ("neutral" if outcome in {"failed", "skipped"} else "success")
        if outcome in {"failed", "skipped"}:
            assert payload["output"]["title"] == "Assessment incomplete"
            assert "retry eligible assessments" in payload["output"]["summary"]


@pytest.mark.parametrize("decision", ["confirmed", "uncertain", "rejected"])
def test_merged_retry_keeps_existing_finding_state_and_survives_sync(pipeline, client, monkeypatch, decision):
    original = run_and_publish()
    pipeline["comments"][0]["content"] = "Rephrased proposed issue."
    pipeline["decision"] = {"evidence": [{"revision": "current", "path": COMMENT["path"],
        "start_line": 7, "end_line": 7, "quote": "invented"}]}
    identity = new_run(assessed=True, parallel=True)
    perform_review(identity)
    # These focused fixtures do not execute asynchronous summary/verification jobs.
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.status = "completed"
        run.stages = {**run.stages, "verification": {"status": "skipped", "tokens": 0}, "summary": {"status": "skipped", "tokens": 0}}
    reviews.publish_run(identity)
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        # The candidate may have been deferred behind verification, so start from the saved conflict.
        row.status, row.result, row.error, row.failure_reason = "skipped", None, str(assessment.HistoryChanged()), "history_changed"
        candidate_id = row.id
        finding = db.scalar(select(Finding))
        finding.status, finding.desired_status = "dismissed", None
        before = (finding.id, finding.last_seen_run_id, finding.sync_version, finding.status, finding.desired_status)
        assert finding.last_seen_run_id == original
    pipeline.update(pr_state="closed", merged=True)
    path = f"/api/v1/runs/{identity}/candidates/{candidate_id}"
    assert client.post(path + "/retry").status_code == 202
    pipeline["decision"] = {"verdict": decision}

    def concurrent_sync():
        with transaction() as db:
            data = github.request("GET", "/pull", "token")
            data.update(title="Merged PR", html_url="https://github.com/acme/repo/pull/1", user={"login": "owner"})
            pr = reviews.upsert_pr(db, db.get(Repository, 22), data)
            assert pr.state == "merged"
            assert not db.get(ReviewRun, identity).cancel_requested
        # A late finalizer must not take over this targeted retry.
        from code_mortis.reviews import pipeline as stages
        stages.finalize(identity)

    pipeline["during_assessment"] = concurrent_sync
    def unexpected(*a, **k):
        pytest.fail("Historical retry must not execute summary or verification")
    monkeypatch.setattr(verification, "perform", unexpected)
    monkeypatch.setattr(reviews.pr_summary, "generate", unexpected)
    calls, published = pipeline["analysis_calls"], len(pipeline["reviews"])
    perform_review(identity)
    reviews.publish_run(identity)
    with transaction() as db:
        row = db.get(ReviewCandidate, candidate_id)
        assert row.status == "completed" and row.result["verdict"] == decision
        assert row.assessment_only and row.finding_id is None
        if decision == "confirmed":
            assert row.result["relationship"] == "duplicate" and row.result["finding_id"] == before[0]
        finding = db.get(Finding, before[0])
        assert (finding.id, finding.last_seen_run_id, finding.sync_version, finding.status, finding.desired_status) == before
        assert db.scalar(select(func.count()).select_from(Occurrence)) == 1
        run = db.get(ReviewRun, identity)
        assert run.status == run.stages["assessment"]["status"] == "completed"
        assert checks.check_payload(run, 0)["conclusion"] == "success"
        # Even a stale publication delivery with pending state is fenced before remote access.
        run.publication = "pending"
    monkeypatch.setattr(github, "request", unexpected)
    monkeypatch.setattr(github, "pages", unexpected)
    reviews.publish_run(identity)
    assert pipeline["analysis_calls"] == calls and len(pipeline["reviews"]) == published


@pytest.mark.parametrize("change", ["closed_unmerged", "head", "base", "permission", "cancel", "ignored"])
def test_merged_retry_revalidates_target_and_access_at_execution(pipeline, client, monkeypatch, change):
    pipeline["decision"] = {"evidence": [{"revision": "current", "path": COMMENT["path"],
        "start_line": 7, "end_line": 7, "quote": "invented"}]}
    identity = run_and_publish()
    with transaction() as db:
        candidate_id = db.scalar(select(ReviewCandidate.id))
    pipeline.update(pr_state="closed", merged=True)
    assert client.post(f"/api/v1/runs/{identity}/candidates/{candidate_id}/retry").status_code == 202
    calls = pipeline["calls"]
    if change == "closed_unmerged":
        pipeline["merged"] = False
    elif change == "head":
        pipeline["head"] = "c" * 40
    elif change == "base":
        pipeline["base"] = "c" * 40
    elif change == "permission":
        monkeypatch.setattr(github, "authorize_repo", lambda *a, **k: (_ for _ in ()).throw(github.GitHubError(403, "Denied")))
    else:
        with transaction() as db:
            if change == "cancel":
                reviews.cancel_review(db, db.get(ReviewRun, identity))
            else:
                db.get(PullRequest, "pr").ignored = True
    with transaction() as db:
        job_id = db.scalar(select(Job.id).where(Job.kind == "review", Job.payload["run_id"].as_string() == identity))
    jobs.execute_job(job_id)
    assert pipeline["calls"] == calls and pipeline["reviews"] == []
    with transaction() as db:
        assert db.get(ReviewCandidate, candidate_id).result is None


@pytest.mark.parametrize("merged,published", [(False, True), (True, True), (True, False)])
@pytest.mark.parametrize("stop", ["cancel_queued", "cancel_running", "sync_queued", "sync_running", "remote", "worker",
                                 "connection_queued", "installation_queued", "member_queued"])
def test_stopped_assessment_retry_finishes_stage_and_preserves_historical_publication(pipeline, client, monkeypatch, merged, published, stop):
    from code_mortis.api.routers import subscriptions
    from code_mortis.integrations import installations
    from code_mortis.reviews import pipeline as stages

    pipeline["comments"] += [{**COMMENT, "path": "src/failed.py"}]
    pipeline["respond"] = lambda context: verdict(context, **({"evidence": [{"revision": "current",
        "path": "src/failed.py", "start_line": 7, "end_line": 7, "quote": "invented"}]}
        if context["finding"]["path"] == "src/failed.py" else {"verdict": "uncertain", "relationship": "uncertain"} if not published else {}))
    identity = new_run(assessed=True, parallel=True)
    perform_review(identity)
    with transaction() as db:
        # This fixture only executes OCR/assessment; finish the independent summary stage.
        stages.update(db.get(ReviewRun, identity), "summary", "skipped", tokens=0)
    stages.finalize(identity)
    reviews.publish_run(identity)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.status == "completed" and run.publication == ("published" if published else "no_new_comments")
        original = (run.publication, run.finished_at, run.report, run.publication_plan, run.review_ids)
        other_stages = {key: value for key, value in run.stages.items() if key != "assessment"}
        candidate_id = db.scalar(select(ReviewCandidate.id).where(ReviewCandidate.status == "failed"))
    pipeline.update(pr_state="closed" if merged else "open", merged=merged)
    assert client.post(f"/api/v1/runs/{identity}/candidates/{candidate_id}/retry").status_code == 202
    retried_at = now()

    def interrupt():
        if stop.startswith("cancel"):
            assert client.post(f"/api/v1/runs/{identity}/cancel").status_code == 200
        elif stop.startswith("connection"):
            with transaction() as db:
                subscriptions.cancel_connection_runs(db, "connection")
        elif stop.startswith("installation"):
            with transaction() as db:
                installations.deactivate_repositories(db, [db.get(Repository, 22)], "Installation removed.")
        elif stop.startswith("member"):
            with transaction() as db:
                admin = User(id=8, login="admin", role="admin", access_token="token")
                db.add_all([admin, Membership(github_id=8, login="admin", role="admin")])
                db.flush()
                members_routes.remove_member(7, db, admin)
        else:
            with transaction() as db:
                data = github.request("GET", "/pull", "token")
                data["head"]["sha"] = "c" * 40
                reviews.upsert_pr(db, db.get(Repository, 22), data)

    if stop.endswith("queued"):
        interrupt()
    elif stop.endswith("running"):
        pipeline["during_assessment"] = interrupt
    elif stop == "remote":
        pipeline["head"] = "c" * 40
    else:
        monkeypatch.setattr(mortis, "review", lambda *a, **k: (_ for _ in ()).throw(ReviewStopped("Stopped during checkout")))
    perform_review(identity)
    stages.finalize(identity)
    reviews.publish_run(identity)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        candidate = db.get(ReviewCandidate, candidate_id)
        assert run.status == ("superseded" if stop.startswith("sync") or stop in {"remote", "worker"} else "cancelled")
        assert candidate.status == "skipped" and candidate.result is None
        assert run.stages["assessment"]["status"] == "cancelled"
        assert run.stages["assessment"]["finished_at"]
        assert {key: value for key, value in run.stages.items() if key != "assessment"} == other_stages
        assert (run.report, run.publication_plan, run.review_ids) == original[2:]
        payload = checks.check_payload(run, int(published))
        assert payload["status"] == "completed" and payload["conclusion"] == "cancelled"
        if merged:
            assert (run.publication, run.finished_at) == original[:2]
            assert payload["output"]["title"] == "Assessment cancelled or superseded"
            assert payload["completed_at"] == run.progress["assessment_retry"]["finished_at"]
            assert payload["completed_at"] >= retried_at.isoformat()
        assert db.scalar(select(func.count()).select_from(Finding)) == int(published)
        assert db.scalar(select(func.count()).select_from(Occurrence)) == int(published)
    assert len(pipeline["reviews"]) == int(published)


def test_assessment_conflict_migration_preserves_existing_candidates(pipeline):
    pipeline["decision"] = {"verdict": "uncertain", "relationship": "uncertain", "finding_id": None}
    run_and_publish()
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate))
        identity, snapshot, result, context = candidate.id, candidate.snapshot, candidate.result, candidate.context
    config = Config("alembic.ini")
    command.downgrade(config, "20261022_installation_removal")
    command.upgrade(config, "head")
    with transaction() as db:
        candidate = db.get(ReviewCandidate, identity)
        assert (candidate.snapshot, candidate.result, candidate.context) == (snapshot, result, context)
        assert candidate.failure_reason is None


def test_assessment_attempt_migration_preserves_existing_candidates(pipeline):
    pipeline["decision"] = {"verdict": "uncertain", "relationship": "uncertain", "finding_id": None}
    run_and_publish()
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate))
        identity, snapshot, result = candidate.id, candidate.snapshot, candidate.result
    config = Config("alembic.ini")
    command.downgrade(config, "20261010_installation_accounts")
    command.upgrade(config, "head")
    with transaction() as db:
        candidate = db.get(ReviewCandidate, identity)
        assert candidate.snapshot == snapshot and candidate.result == result
        assert candidate.attempts == []


def test_manual_assessment_retry_cannot_resume_a_retired_automatic_run(pipeline, client):
    with transaction() as db:
        run = reviews.create_run(db, db.get(PullRequest, "pr"), db.get(Repository, 22), "automatic")
        run.config = {key: value for key, value in run.config.items() if key != "pipeline_version"}
        run.stages = {}
        db.flush()
        identity = run.id
    pipeline["failure"] = verification.VerificationOutputError("Previous assessment failure", {"tokens": 25})
    perform_review(identity)
    reviews.publish_run(identity)
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate))
        candidate_id, before = candidate.id, copy.deepcopy((candidate.snapshot, candidate.usage, candidate.attempts))
        connection = db.get(Connection, "connection")
        connection.kind, connection.owner_id, connection.auth_status = "chatgpt", 7, "disconnected"
        run = db.get(ReviewRun, identity)
        run.engine, run.owner_id = "chatgpt", 7
        run.config = {**run.config, "connection": {**run.config["connection"], "kind": "chatgpt", "owner_id": 7}}
    calls = pipeline["calls"]
    response = client.post(f"/api/v1/runs/{identity}/candidates/{candidate_id}/retry")
    assert response.status_code == 410 and "retired" in response.json()["detail"]
    with transaction() as db:
        candidate = db.get(ReviewCandidate, candidate_id)
        assert (candidate.snapshot, candidate.usage, candidate.attempts) == before
        assert db.get(ReviewRun, identity).trigger == "automatic"
    assert pipeline["calls"] == calls and not pipeline["native_ids"]


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("change", ["commit", "base", "closed", "connection", "budget", "unknown_usage", "permission"])
def test_assessment_retry_rejects_unsafe_or_unfunded_execution(pipeline, client, monkeypatch, change, conflict, merged):
    pipeline["decision"] = {"evidence": [{"revision": "current", "path": COMMENT["path"],
        "start_line": 7, "end_line": 7, "quote": "invented"}]}
    identity = run_and_publish()
    if merged:
        pipeline.update(pr_state="closed", merged=True)
    with transaction() as db:
        candidate_id = db.scalar(select(ReviewCandidate.id))
        if conflict:
            candidate = db.get(ReviewCandidate, candidate_id)
            candidate.status, candidate.failure_reason, candidate.error = "skipped", "history_changed", str(assessment.HistoryChanged())
        run = db.get(ReviewRun, identity)
        if change == "connection":
            db.get(Connection, "connection").base_url = "https://changed.example.com"
        elif change == "budget":
            run.report = {"summary": {"total_tokens": run.config["settings"]["token_budget"]}}
        elif change == "unknown_usage":
            db.get(ReviewCandidate, candidate_id).usage = {"tokens": None}
    if change == "commit":
        pipeline["head"] = "c" * 40
    elif change == "base":
        pipeline["base"] = "c" * 40
    elif change == "closed":
        pipeline.update(pr_state="closed", merged=False)
    if change == "permission":
        monkeypatch.setattr(github, "authorize_repo", lambda *a, **k: (_ for _ in ()).throw(github.GitHubError(403, "Denied")))
    response = client.post(f"/api/v1/runs/{identity}/candidates/{candidate_id}/retry")
    assert response.status_code in {403, 409}, response.text
    with transaction() as db:
        assert db.get(ReviewCandidate, candidate_id).status == ("skipped" if conflict else "failed")
        assert db.get(ReviewCandidate, candidate_id).attempts == []


def test_rephrasing_and_multiple_candidates_reuse_one_finding(pipeline, client):
    pipeline["comments"] += [{**COMMENT, "content": "Unbounded retries can hang the worker.", "category": "performance"}]
    first = run_and_publish()
    pipeline["head"] = "c" * 40
    with transaction() as db:
        db.get(PullRequest, "pr").head_sha = pipeline["head"]
    pipeline["comments"] = [{**COMMENT, "content": "Retry loop has no exit condition.", "start_line": 17, "end_line": 17}]
    second = run_and_publish()
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Finding)) == 1
        assert db.scalar(select(func.count()).select_from(Occurrence)) == 2
        assert db.get(ReviewRun, second).publication == "no_new_comments"
        assert assessment.summary(db, db.get(ReviewRun, first)).new_findings == 1
        assert assessment.summary(db, db.get(ReviewRun, first)).repeated_observations == 1
    assert len(pipeline["reviews"]) == 1
    first_detail = client.get(f"/api/v1/runs/{first}").json()
    assert len(first_detail["occurrences"]) == 1
    assert first_detail["occurrences"][0]["is_new"] is True
    detail = client.get(f"/api/v1/runs/{second}").json()
    assert detail["assessment"]["repeated_observations"] == 1
    assert detail["occurrences"][0]["is_new"] is False
    assert detail["occurrences"][0]["current_status"] == "open"
    assert "candidates" not in detail
    assert client.get(f"/api/v1/runs/{second}/candidates").json()["items"][0]["finding_id"]


@pytest.mark.parametrize("status", ["resolved", "dismissed"])
def test_closed_finding_is_never_reopened_or_reposted(pipeline, client, status):
    identity = run_and_publish()
    with transaction() as db:
        db.scalar(select(Finding)).status = status
    pipeline["comments"][0]["content"] = "Same retry loop problem, reworded."
    run_and_publish()
    with transaction() as db:
        assert db.scalar(select(Finding)).status == status
        assert db.scalar(select(func.count()).select_from(Finding)) == 1
    assert len(pipeline["reviews"]) == 1
    occurrence = client.get(f"/api/v1/runs/{identity}").json()["occurrences"][0]
    assert occurrence["is_new"] is True
    assert occurrence["current_status"] == status
    with transaction() as db:
        latest = db.scalar(select(ReviewRun).order_by(ReviewRun.created_at.desc()).limit(1)).id
    repeated = client.get(f"/api/v1/runs/{latest}").json()["occurrences"][0]
    assert repeated["is_new"] is False
    assert repeated["current_status"] == status


def test_legacy_run_occurrence_does_not_guess_new_or_repeat(pipeline, client):
    identity = new_run()
    perform_review(identity)
    occurrence = client.get(f"/api/v1/runs/{identity}").json()["occurrences"][0]
    assert occurrence["is_new"] is None
    assert occurrence["current_status"] == "open"


def test_distinct_defects_on_same_code_can_both_publish(pipeline):
    run_and_publish()
    pipeline["comments"][0]["content"] = "The loop also exposes secrets in its error handler."
    pipeline["decision"] = {"relationship": "new", "finding_id": None,
                            "cause": "Logging credentials", "consequence": "Credential disclosure",
                            "evidence": [{"revision": "current", "path": COMMENT["path"],
                                          "start_line": 9, "end_line": 9, "quote": "    logger.error(api_key)"}],
                            "history_explanation": "Credential disclosure is distinct from nontermination."}
    run_and_publish()
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Finding)) == 2
    assert len(pipeline["reviews"]) == 2


@pytest.mark.parametrize("decision", [
    {"verdict": "uncertain"}, {"verdict": "rejected"}, {"evidence": []},
    {"trigger": ""}, {"contradicts_prior": True, "changed_conditions": ""},
    {"relationship": "uncertain"},
    {"evidence": [{"revision": "current", "path": "src/retry.py", "start_line": 7, "end_line": 7, "quote": "invented"}]},
    {"verdict": "rejected", "evidence": [{"revision": "current", "path": "evidence.py", "start_line": 1,
                                        "end_line": 1, "quote": "# Code Mortis verification evidence"}]},
])
def test_unsupported_candidates_never_become_findings(pipeline, decision):
    pipeline["decision"] = decision
    identity = run_and_publish()
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Finding)) == 0
        run = db.get(ReviewRun, identity)
        counts = assessment.summary(db, run)
        rejected = decision == {"verdict": "rejected"}
        assert counts.rejected_candidates == int(rejected)
        assert counts.withheld_candidates == int(not rejected)
        assert run.publication == "no_new_comments"
        assert checks.check_payload(run, 0)["conclusion"] == ("neutral" if counts.failed or counts.skipped else "success")
    assert pipeline["reviews"] == []


def test_summary_separates_rejected_and_withheld_candidates(seed, github_stub, client):
    identity = new_run(assessed=True)
    with transaction() as db:
        for index in range(10):
            finding_id = None
            if index < 3:
                finding = Finding(pr_id="pr", fingerprint=str(index), path=COMMENT["path"],
                                  content=COMMENT["content"], start_line=7, end_line=7,
                                  last_seen_run_id=identity)
                db.add(finding)
                db.flush()
                finding_id = finding.id
            decision = "confirmed" if index < 3 else "rejected" if index < 8 else "uncertain"
            db.add(ReviewCandidate(
                run_id=identity, position=index, snapshot=COMMENT,
                status="failed" if index == 9 else "completed",
                result=None if index == 9 else {"verdict": decision},
                finding_id=finding_id, is_new=index < 3,
            ))
        db.flush()
        assessment.record_summary(db, db.get(ReviewRun, identity))
    response = client.get(f"/api/v1/runs/{identity}")
    assert response.status_code == 200
    assert response.json()["assessment"] == {
        "candidates": 10, "new_findings": 3, "merged_duplicates": 0, "repeated_observations": 0,
        "rejected_candidates": 5, "withheld_candidates": 2, "pending": 0,
        "incomplete": 2, "failed": 1, "skipped": 0, "published_comments": 0,
        "progress": {"completed": 9, "failed": 1, "skipped": 0},
    }
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.status, run.publication = "completed", "published"
        payload = checks.check_payload(run, 3)
        assert (payload["status"], payload["conclusion"]) == ("completed", "neutral")
        assert payload["output"]["title"] == "Assessment incomplete"
        assert "Not supported candidates: 5. Withheld candidates: 2." in payload["output"]["summary"]
        run.progress = {**run.progress, "verification": {"uncertain": 1}}
        payload = checks.check_payload(run, 3)
        assert payload["conclusion"] == "neutral"
        assert payload["output"]["title"] == "Assessment incomplete"


def test_bad_suggestion_is_preserved_as_input_but_not_published(pipeline):
    pipeline["comments"][0]["suggestion_code"] = "unrelated replacement"
    run_and_publish()
    with transaction() as db:
        assert db.scalar(select(ReviewCandidate)).snapshot["suggestion_code"] == "unrelated replacement"
        assert db.scalar(select(Occurrence)).snapshot["suggestion_code"] == ""
    assert "unrelated replacement" not in pipeline["reviews"][0]["comments"][0]["body"]


def test_summary_findings_and_unknown_writes_publish_only_once(pipeline):
    pipeline["comments"][0]["inline_line"] = None
    pipeline["lost_response"] = True
    identity = new_run(assessed=True)
    perform_review(identity)
    with pytest.raises(github.GitHubError):
        reviews.publish_run(identity)
    with transaction() as db:
        saved = copy.deepcopy(db.get(ReviewRun, identity).publication_plan)
    reviews.publish_run(identity)
    pipeline["comments"][0]["content"] = "The same hang occurs on retry."
    run_and_publish()
    with transaction() as db:
        finding = db.scalar(select(Finding))
        assert finding.published_review_id == 1
        assert db.get(ReviewRun, identity).publication_plan == saved
        assert assessment.summary(db, db.get(ReviewRun, identity)).published_comments == 1
        assert reviews.marker("finding", finding.id) in pipeline["reviews"][0]["body"]
    assert len(pipeline["reviews"]) == 1


@pytest.mark.parametrize("reason", ["budget", "timeout", "provider"])
def test_incomplete_assessment_withholds_and_preserves_usage(pipeline, reason):
    if reason == "budget":
        pipeline["tokens"] = 200000
    else:
        pipeline["failure"] = TimeoutError("Timeout") if reason == "timeout" else ValueError("Unknown consumption")
    identity = run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate))
        assert row.status == "failed" and row.finding_id is None
        assert row.usage["tokens"] == (0 if reason == "budget" else 199900)
        assert assessment.summary(db, db.get(ReviewRun, identity)).incomplete == 1
    assert not pipeline["reviews"]


@pytest.mark.parametrize("tokens,reason", [
    (5232697, "Token budget exhausted: 5,232,697 / 5,000,000 tokens used or reserved."),
    (None, "Token usage is unavailable or invalid; remaining budget cannot be verified against the 5,000,000-token limit."),
])
def test_assessment_reports_exhausted_or_unknown_usage(pipeline, tokens, reason):
    pipeline["tokens"] = tokens
    identity = new_run(assessed=True)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.config = {**run.config, "settings": {**run.config["settings"], "token_budget": 5000000}}
    perform_review(identity)
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate))
        assert row.error == reason + " Assessment stopped."
        assert row.status == "failed" and row.finding_id is None and row.usage == {"tokens": 0}
    assert pipeline["calls"] == 0


def test_preflight_skip_retains_its_status_and_zero_usage(pipeline):
    pipeline["failure"] = verification.VerificationOutputError("Evidence exceeds scope", {"tokens": 0}, "skipped")
    run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate))
        assert row.status == "skipped" and row.usage == {"tokens": 0} and row.finding_id is None
    assert not pipeline["reviews"]


@pytest.mark.parametrize("publication", ["failed", "publishing", "partially_published"])
def test_unacknowledged_owner_keeps_frozen_plan_until_retry(pipeline, publication):
    first = new_run(assessed=True)
    perform_review(first)
    with transaction() as db:
        run = db.get(ReviewRun, first)
        run.publication_plan = reviews.publication_plan(db, run)
        saved_plan = copy.deepcopy(run.publication_plan)
        run.publication = publication
    second = run_and_publish()
    assert not pipeline["reviews"]
    reviews.publish_run(first)
    with transaction() as db:
        assert db.get(ReviewRun, second).publication == "no_new_comments"
        assert db.get(ReviewRun, first).publication_plan == saved_plan
        assert db.scalar(select(Finding)).published_review_id == 1
    assert len(pipeline["reviews"]) == 1


@pytest.mark.parametrize("sent", [False, True])
def test_github_decides_what_an_interrupted_publication_sent(pipeline, sent):
    first = new_run(assessed=True)
    perform_review(first)
    if sent:
        pipeline["lost_response"] = True
        with pytest.raises(github.GitHubError):
            reviews.publish_run(first)
    else:
        with transaction() as db:
            run = db.get(ReviewRun, first)
            run.publication_plan, run.publication = reviews.publication_plan(db, run), "publishing"
    pipeline["head"] = "c" * 40
    reviews.publish_run(first)
    with transaction() as db:
        run = db.get(ReviewRun, first)
        assert (run.publication, run.review_ids) == (("partially_published", [1]) if sent else ("not_applicable", []))
        assert run.publication_error == "The PR changed or closed; remaining comments were not published."
    pipeline["head"] = "a" * 40
    run_and_publish()  # A later review sends the finding only if GitHub does not have it.
    assert len(pipeline["reviews"]) == 1


def test_concurrent_history_change_invalidates_new_identity(pipeline):
    def change():
        with transaction() as db:
            run = db.scalar(select(ReviewRun))
            finding = Finding(id="concurrent", pr_id="pr", fingerprint="other", path=COMMENT["path"],
                              content=COMMENT["content"], severity="high", category="bug", start_line=7,
                              end_line=7, last_seen_run_id=run.id)
            db.add(finding)
            db.flush()
            db.add(Occurrence(run_id=run.id, finding_id=finding.id, snapshot=COMMENT))
    pipeline["during_assessment"] = change
    run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate))
        assert row.status == "skipped" and "history changed during assessment" in row.error
        assert row.failure_reason == "history_changed"
        assert db.scalar(select(func.count()).select_from(Finding)) == 1
    assert not pipeline["reviews"]


@pytest.mark.parametrize("kind", ["chatgpt", "claude_code"])
@pytest.mark.parametrize("budget", [200000, None])
@pytest.mark.parametrize("used", [0, 200000])
def test_retired_native_clients_cannot_start_assessment(pipeline, monkeypatch, kind, budget, used):
    with transaction() as db:
        connection = db.get(Connection, "connection")
        connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
        db.get(Repository, 22).settings = {"token_budget": budget}
    pipeline["tokens"] = used
    with pytest.raises(ValueError, match="retired"):
        new_run(assessed=True)
    assert pipeline["calls"] == pipeline["analysis_calls"] == 0
    assert not pipeline["reviews"]
    with transaction() as db:
        assert not db.scalar(select(ReviewRun))
        assert not db.scalar(select(ReviewCandidate))


@pytest.mark.parametrize("kind", ["chatgpt", "claude_code"])
@pytest.mark.parametrize("known", [False, True])
def test_retired_native_assessment_retry_preserves_usage_and_history(pipeline, monkeypatch, client, kind, known):
    pipeline["failure"] = verification.VerificationOutputError("Historical assessment failure", {"tokens": 25 if known else None})
    identity = run_and_publish()
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        candidate_id = candidate.id
        candidate.usage = {"tokens": 25 if known else None}
        before = copy.deepcopy((candidate.snapshot, candidate.status, candidate.usage, candidate.attempts))
        connection = db.get(Connection, "connection")
        connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
        run = db.get(ReviewRun, identity)
        run.engine, run.owner_id = kind, 7
        run.config = {**run.config, "connection": {**run.config["connection"], "kind": kind, "owner_id": 7}}
    calls = pipeline["calls"]
    response = client.post(f"/api/v1/runs/{identity}/candidates/{candidate_id}/retry")
    assert response.status_code == 410 and "retired" in response.json()["detail"]
    with transaction() as db:
        candidate = db.get(ReviewCandidate, candidate_id)
        assert (candidate.snapshot, candidate.status, candidate.usage, candidate.attempts) == before
        assert candidate.usage == {"tokens": 25 if known else None}
    assert pipeline["calls"] == calls and not pipeline["native_ids"]


def test_prior_candidates_are_not_finding_identities(pipeline):
    pipeline["decision"] = {"verdict": "rejected"}
    first = run_and_publish()
    second = run_and_publish()
    context = pipeline["context"]
    prior_id = context["prior_candidates"][0]["id"]
    assert context["history"] == []
    schema = engine_assessment.output_schema(context)
    assert schema["properties"]["finding_id"]["anyOf"] == [{"type": "null"}]
    assert schema["properties"]["relationship"]["enum"] == ["new", "uncertain"]
    for finding_id in (prior_id, "invented"):
        with pytest.raises(verification.ResultValidationError, match="unavailable finding"):
            engine_assessment.validate_result(verdict(context, verdict="rejected", relationship="duplicate",
                                                finding_id=finding_id), context)
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Finding)) == 0
        assert db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == second)).result["verdict"] == "rejected"
        assert db.get(ReviewRun, first).publication == "no_new_comments"
    assert pipeline["reviews"] == []


def test_response_schema_allows_only_established_history_ids():
    context = {"finding": COMMENT, "head_sha": "a" * 40, "history": [{"id": "finding"}],
               "prior_candidates": [{"id": "candidate"}], "sources": {"current": {COMMENT["path"]: SOURCE}}}
    schema = engine_assessment.output_schema(context)
    assert schema["properties"]["finding_id"]["anyOf"] == [{"type": "string", "enum": ["finding"]}, {"type": "null"}]
    assert "duplicate" in schema["properties"]["relationship"]["enum"]
    assert engine_assessment.validate_result(verdict(context), context)["finding_id"] == "finding"


@pytest.mark.parametrize("change", [
    {}, {"path": "missing.py"}, {"revision": "original"}, {"end_line": 100}, {"end_line": 6},
    {"quote": 'while True:\n\tretry("pending")'}, {"quote": 'while True:\\n    retry("pending")'},
    {"quote": 'while true:\n    retry("pending")'}, {"start_line": 8, "end_line": 9},
    {"quote": 'while True:\n    retry("ready")'}, {"quote": 'while True:\n    retry(\\"pending\\")'},
])
def test_assessment_citations_remain_verbatim_and_bound_to_source(change):
    context = {"finding": COMMENT, "head_sha": "a" * 40, "history": [],
               "sources": {"current": {COMMENT["path"]: SOURCE.replace("retry()", 'retry("pending")')}}}
    citation = {"revision": "current", "path": COMMENT["path"], "start_line": 7, "end_line": 8,
                "quote": 'while True:\n    retry("pending")', **change}
    raw = verdict(context, evidence=[citation])
    if not change:
        assert engine_assessment.validate_result(raw, context)["evidence"] == [citation]
    else:
        with pytest.raises(verification.ResultValidationError) as caught:
            engine_assessment.validate_result(raw, context)
        assert caught.value.feedback["field"] == "evidence[0]"
        assert caught.value.feedback["path"] == citation["path"]


def test_invalid_later_citation_is_identified_before_response_truncation():
    context = {"finding": COMMENT, "head_sha": "a" * 40, "history": [],
               "sources": {"current": {COMMENT["path"]: SOURCE}}}
    raw = verdict(context, explanation="x" * 10000)
    raw["evidence"].append({**raw["evidence"][0], "start_line": 9, "end_line": 9, "quote": "invented"})
    with pytest.raises(verification.ResultValidationError) as caught:
        engine_assessment.validate_result(raw, context)
    assert caught.value.feedback == {"field": "evidence[1]", "revision": "current", "path": COMMENT["path"],
                                     "start_line": 9, "end_line": 9,
                                     "reason": "quote is not verbatim text within the cited source lines"}
    assert "evidence[1]" in str(caught.value) and COMMENT["path"] in str(caught.value)


@pytest.mark.parametrize("kind", ["api"])
@pytest.mark.parametrize("failure", ["identity", "citation", "citation_format"])
@pytest.mark.parametrize("repeat", [False, True])
def test_one_correction_uses_same_evidence_and_accounts_for_both_attempts(pipeline, kind, failure, repeat):
    pipeline["decision"] = {"verdict": "rejected"}
    run_and_publish()
    if kind != "api":
        with transaction() as db:
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    pipeline["calls"] = 0
    pipeline["allowances"].clear()
    contexts = []
    def respond(context):
        contexts.append(copy.deepcopy(context))
        raw = verdict(context, verdict="rejected", required_paths=[],
                      history_explanation="Same prior rejected proposal, without an established finding.")
        if len(contexts) == 1 or repeat:
            if failure == "identity":
                raw.update(relationship="duplicate", finding_id=context["prior_candidates"][0]["id"])
            elif failure == "citation_format":
                raw["evidence"][0]["start_line"] = 0
            else:
                raw["evidence"].append({**raw["evidence"][0], "quote": "invented"})
        return raw
    pipeline["respond"] = respond
    identity = run_and_publish()
    assert len(contexts) == 2
    assert contexts[0]["sources"] == contexts[1]["sources"]
    assert contexts[0]["diff"] == contexts[1]["diff"]
    # The Engine repeats the request once and names the rejected field in it; the evidence does not change.
    assert contexts[0] == contexts[1] and "validation_feedback" not in contexts[0]
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status == ("failed" if repeat else "completed")
        assert row.result is None if repeat else row.result["verdict"] == "rejected"
        assert row.finding_id is None and db.scalar(select(func.count()).select_from(Finding)) == 0
        assert row.usage == {"tokens": 50}
        assert row.context["sources"] == contexts[0]["sources"]
    assert pipeline["allowances"][1] == pipeline["allowances"][0] - 25
    if kind != "api":
        assert len(set(pipeline["native_ids"])) == 2
        assert pipeline["native_sizes"][1] > pipeline["native_sizes"][0]
    assert pipeline["reviews"] == []


@pytest.mark.parametrize("kind", ["api"])
@pytest.mark.parametrize("sequence", ["expand_correct", "correct_expand_fail", "expand_expand_fail"])
def test_each_of_three_passes_gets_one_correction(pipeline, monkeypatch, kind, sequence):
    if kind != "api":
        with transaction() as db:
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    def expand(repo, env, run, context, paths, stopped):
        context["sources"]["current"][paths[0]] = "dependency = 1\n"
    monkeypatch.setattr(engine_assessment, "expand_context", expand)
    def respond(context):
        index = pipeline["calls"] - 1
        action = {"expand_correct": ["expand", "invalid", "valid"],
                  "correct_expand_fail": ["invalid", "expand", "invalid", "invalid"],
                  "expand_expand_fail": ["expand", "expand", "invalid", "invalid"]}[sequence][index]
        raw = verdict(context, verdict="rejected" if action == "valid" else "uncertain", required_paths=[])
        if action == "expand":
            raw["required_paths"] = [f"helper{index}.py"]
        elif action == "invalid":
            raw["evidence"][0]["quote"] = "invented"
        return raw
    pipeline["respond"] = respond
    identity = run_and_publish()
    # The Engine asks once more for a result that it rejects; a second rejected result ends the assessment.
    assert pipeline["calls"] == (3 if sequence == "expand_correct" else 4)
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status == ("completed" if sequence == "expand_correct" else "failed")
        assert row.usage == {"tokens": 25 * pipeline["calls"]}
        assert row.finding_id is None
    assert pipeline["reviews"] == []


@pytest.mark.parametrize("kind", ["api"])
@pytest.mark.parametrize("stop", ["cancel", "commit", "permission", "provider", "budget"])
def test_correction_never_bypasses_execution_guards(pipeline, kind, stop):
    with transaction() as db:
        if kind != "api":
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
        if stop == "budget":
            db.get(Repository, 22).settings = {"token_budget": 1000}
    def respond(context):
        if stop == "provider":
            raise ValueError("Provider authentication failed")
        with transaction() as db:
            run = db.scalar(select(ReviewRun).where(ReviewRun.status == "running"))
            if stop == "cancel":
                run.cancel_requested = True
            elif stop == "commit":
                db.get(PullRequest, "pr").head_sha = "c" * 40
            elif stop == "permission":
                db.get(User, 7).enabled = False
        return verdict(context, evidence=[{"revision": "current", "path": COMMENT["path"],
                                          "start_line": 7, "end_line": 7, "quote": "invented"}])
    pipeline["respond"] = respond
    if stop == "budget":
        pipeline["tokens"] = 975
    identity = run_and_publish()
    assert pipeline["calls"] == 1
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status in {"failed", "skipped"} and row.finding_id is None
        assert row.usage == {"tokens": 25 if stop != "provider" else 200000 - 100}
        assert db.scalar(select(func.count()).select_from(Finding)) == 0
    assert pipeline["reviews"] == []


@pytest.mark.parametrize("budget", [None, 1000])
def test_unknown_api_usage_cannot_trigger_correction(pipeline, monkeypatch, budget):
    with transaction() as db:
        db.get(Repository, 22).settings = {"token_budget": budget}
    calls = []
    def api(*args, **kwargs):
        calls.append(args[3])
        raise verification.VerificationOutputError("Unknown usage", {"tokens": None},
                                                   feedback={"field": "finding_id", "reason": "invalid"})
    route_engine_requests(monkeypatch, api)
    identity = run_and_publish()
    assert len(calls) == 1
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status == "failed" and row.usage == {"tokens": None}
    assert pipeline["reviews"] == []


@pytest.mark.parametrize("kind", ["api"])
def test_correction_does_not_reset_the_deadline(pipeline, monkeypatch, kind):
    if kind != "api":
        with transaction() as db:
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    clock = [now()]
    monkeypatch.setattr(assessment, "now", lambda: clock[0])
    def respond(context):
        clock[0] += timedelta(hours=1)
        return verdict(context, relationship="duplicate", finding_id="unavailable")
    pipeline["respond"] = respond
    identity = run_and_publish()
    assert pipeline["calls"] == 1
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status == "skipped" and row.finding_id is None
        assert row.usage == {"tokens": 25}
    assert pipeline["reviews"] == []


def test_interrupted_assessment_never_gets_a_fresh_allowance(pipeline, monkeypatch):
    pipeline["failure"] = SystemExit("Worker terminated")
    identity = new_run(assessed=True)
    with pytest.raises(SystemExit):
        perform_review(identity)
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate))
        assert candidate.status == "running" and candidate.usage == {"tokens": 199900}
    del pipeline["failure"]
    def unknown_attempt(*args, **kwargs):
        raise verification.VerificationOutputError("The durable attempt has unknown usage; further inference is blocked.", {"tokens": None})
    route_engine_requests(monkeypatch, unknown_attempt)
    perform_review(identity)
    reviews.publish_run(identity)
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate))
        assert candidate.status == "failed" and candidate.usage == {"tokens": None}
    assert pipeline["calls"] == 1 and not pipeline["reviews"]


@pytest.mark.parametrize("change", ["head", "permission", "disabled", "finding_state", "connection"])
def test_stale_or_unauthorized_decisions_are_withheld(pipeline, monkeypatch, change):
    if change == "finding_state":
        run_and_publish()
        pipeline["comments"][0]["content"] = "Reworded retry defect."

    def changed():
        with transaction() as db:
            if change == "head":
                db.get(PullRequest, "pr").head_sha = "c" * 40
            elif change == "disabled":
                db.get(Repository, 22).enabled = False
            elif change == "finding_state":
                db.scalar(select(Finding)).status = "dismissed"
            elif change == "connection":
                db.get(Connection, "connection").base_url = "https://changed.example/v1"
        if change == "permission":
            def denied(*args, **kwargs):
                raise github.GitHubError(403, "Access revoked")
            monkeypatch.setattr(github, "authorize_repo", denied)

    pipeline["during_assessment"] = changed
    identity = new_run(assessed=True)
    perform_review(identity)
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert candidate.status == "skipped" and candidate.finding_id is None
        assert assessment.summary(db, db.get(ReviewRun, identity)).incomplete == 1


def test_concurrent_assessments_serialize_canonical_assignment(pipeline):
    first = new_run(assessed=True)
    with transaction() as db:
        db.get(Repository, 22).settings = {"language": "Spanish"}
    second = new_run(assessed=True)
    barrier = Barrier(2)
    pipeline["during_assessment"] = lambda: barrier.wait(timeout=10)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(perform_review, [first, second]))
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Finding)) == 1
        # The review that saved last assessed again with the finding of the other one.
        assert list(db.scalars(select(ReviewCandidate.status))) == ["completed", "completed"]
        assert sorted(db.scalars(select(ReviewCandidate.is_new))) == [False, True]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(reviews.publish_run, [first, second]))
    assert len(pipeline["reviews"]) == 1


def test_concurrent_publication_claims_allow_one_comment(pipeline):
    first = new_run(assessed=True)
    perform_review(first)
    second = new_run(assessed=True)
    perform_review(second)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(reviews.publish_run, [first, second, first]))
    assert len(pipeline["reviews"]) == 1
    with transaction() as db:
        finding = db.scalar(select(Finding))
        assert finding.published_review_id == 1
        assert db.get(ReviewRun, finding.publication_run_id).publication_plan


def test_context_tracks_renames_and_preserves_literal_case(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "--quiet")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    source = 'def Retry():\n    while True:\n        send("CaseSensitive")\n'
    (repo / "old.py").write_text(source)
    (repo / "helper.py").write_text('def send(value):\n    return value == "CaseSensitive"\n')
    git("add", ".")
    git("commit", "--quiet", "-m", "original")
    original_sha = git("rev-parse", "HEAD")
    git("mv", "old.py", "new.py")
    (repo / "unrelated.py").write_text("# unrelated change\n" * 20000)
    (repo / "caller.py").write_text("from new import Retry\nRetry()\n")
    git("add", ".")
    git("commit", "--quiet", "-m", "rename")
    head = git("rev-parse", "HEAD")
    monkeypatch.setattr(engine_verification, "filter_context", lambda repo, env, sources, options, stopped, **kwargs: set(sources))
    run = SimpleNamespace(base_sha=original_sha, head_sha=head, config={"settings": RepoSettings().model_dump()})
    previous = {"findings": [{"id": "original", "sha": original_sha, "fingerprint": "legacy",
                              "snapshot": {**COMMENT, "path": "old.py"}}], "prior_candidates": []}
    context = engine_assessment.build_context(repo, {}, run, {**COMMENT, "path": "new.py", "source_sha": head}, previous, lambda: False)
    assert context["history"][0]["id"] == "original"
    assert context["sources"] == {"current": {"new.py": source}}
    assert "CaseSensitive" in context["sources"]["current"]["new.py"]
    assert "unrelated.py" in context["changed_paths"]
    assert "unrelated change" not in verification.evidence_bundle(context)
    assert "caller.py" not in context["diff"]
    engine_assessment.expand_context(repo, {}, run, context, ["helper.py", "caller.py"], lambda: False)
    assert context["sources"]["current"]["helper.py"] == (repo / "helper.py").read_text()
    assert context["sources"]["current"]["caller.py"] == (repo / "caller.py").read_text()
    assert "caller.py" in context["diff"]
    assert "unrelated change" not in verification.evidence_bundle(context)
    previous["findings"] = [
        {"id": "moved-block", "sha": head, "fingerprint": "legacy", "snapshot": {**COMMENT, "path": "another.py"}},
        {"id": "different-literal", "sha": head, "fingerprint": "legacy2",
         "snapshot": {**COMMENT, "path": "another.py", "existing_code": COMMENT["existing_code"].upper()}},
    ]
    context = engine_assessment.build_context(repo, {}, run, {**COMMENT, "path": "new.py", "source_sha": head}, previous, lambda: False)
    assert [item["id"] for item in context["history"]] == ["moved-block", "different-literal"]
    # The second finding is connected through the first finding's path, despite its distinct literal.
    assert engine_assessment.related_history(repo, {}, head, {**COMMENT, "path": "new.py"},
        {"findings": previous["findings"][1:], "prior_candidates": []}, lambda: False)[0] == []
    previous["prior_candidates"], previous["findings"] = previous["findings"], []
    monkeypatch.setattr(engine_verification, "filter_context", lambda repo, env, sources, options, stopped, **kwargs: set(sources) - {"another.py"})
    with pytest.raises(ValueError, match="history is excluded"):
        engine_assessment.build_context(repo, {}, run, {**COMMENT, "path": "new.py", "source_sha": head}, previous, lambda: False)


@pytest.mark.parametrize("kind", ["api"])
def test_assessment_requests_only_needed_context_and_accounts_for_every_pass(pipeline, monkeypatch, kind):
    if kind != "api":
        with transaction() as db:
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    calls, allowances, identities = [], [], []
    def expand(repo, env, run, context, paths, stopped):
        assert paths == ["helper.py"]
        context["sources"]["current"]["helper.py"] = "def retry(): return False\n"
    monkeypatch.setattr(engine_assessment, "expand_context", expand)
    def respond(context):
        calls.append(copy.deepcopy(context))
        if len(calls) == 1:
            return verdict(context, verdict="uncertain", required_paths=["helper.py"])
        assert context["sources"]["current"]["helper.py"] == "def retry(): return False\n"
        return verdict(context, required_paths=[])
    def api(*args, **kwargs):
        allowances.append(args[3])
        return respond(args[2]), {"tokens": 25}
    route_engine_requests(monkeypatch, api)
    run_and_publish()
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate))
        assert candidate.status == "completed"
        assert "helper.py" in candidate.context["sources"]["current"]
        assert "required_paths" not in candidate.result
        assert candidate.usage == {"tokens": 50}
    assert len(calls) == 2 and len(pipeline["reviews"]) == 1
    assert allowances[1] == allowances[0] - 25
    if kind != "api":
        assert len(set(identities)) == 2


@pytest.mark.parametrize("kind", ["api"])
@pytest.mark.parametrize("outcome", ["corrected", "unavailable", "repeated"])
@pytest.mark.parametrize("parallel", [False, True])
def test_missing_requested_source_can_be_corrected_without_losing_usage(pipeline, monkeypatch, kind, outcome, parallel):
    if kind != "api":
        with transaction() as db:
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    missing, available = "frontend/tsconfig.app.json", "frontend/tsconfig.json"
    sources = {available: '{"compilerOptions":{"strict":true}}', "frontend/private.json": "excluded",
               "frontend/linked.json": "symlink", "elsewhere/unrelated.json": "unrelated"}
    monkeypatch.setattr(engine_verification, "filter_context", lambda _r, _e, paths, *a, **kwargs: set(paths) - {"frontend/private.json"})
    blobs = {path: f"{index:040x}" for index, path in enumerate(sources)}
    def git(repo, env, *args, stopped, **kwargs):
        assert not stopped()
        if args[0] == "ls-tree":
            paths = sources if "-r" in args else [args[-1]] if args[-1] in sources else []
            return "".join(f"{'120000' if path.endswith('linked.json') else '100644'} blob {blobs[path]}"
                           + (f" {len(sources[path])}" if "-l" in args else "") + f"\t{path}\0" for path in paths)
        if args[0] == "cat-file":
            return next(sources[path] for path, blob in blobs.items() if blob == args[2])
        assert args[0] == "diff"
        return ""
    monkeypatch.setattr(engine_verification.git_source, "git", git)
    def respond(context):
        if pipeline["calls"] == 1:
            return verdict(context, verdict="uncertain", required_paths=[missing])
        if outcome == "corrected" and pipeline["calls"] == 3:
            assert context["sources"]["current"][available] == sources[available]
            return verdict(context, verdict="rejected", required_paths=[])
        feedback = context["validation_feedback"]
        assert feedback["field"] == "required_paths" and feedback["path"] == missing
        assert feedback["available_paths"] == [available]
        assert missing not in context["sources"]["current"]
        return verdict(context, verdict="uncertain", required_paths=
                       [available] if outcome == "corrected" else [missing] if outcome == "repeated" else [])
    pipeline["respond"] = respond
    identity = new_run(assessed=True, parallel=parallel)
    perform_review(identity)
    reviews.publish_run(identity)
    expected_calls = 2 if outcome == "unavailable" else 3
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status == "completed" and row.error is None and row.finding_id is None
        assert row.result["verdict"] == ("rejected" if outcome == "corrected" else "uncertain")
        assert row.usage == {"tokens": 25 * expected_calls}
    assert pipeline["calls"] == expected_calls and pipeline["analysis_calls"] == 1
    assert pipeline["allowances"] == [pipeline["allowances"][0] - 25 * index for index in range(expected_calls)]
    assert not pipeline["reviews"]


@pytest.mark.parametrize("kind", ["api"])
@pytest.mark.parametrize("outcome", ["uncertain", "rejected", "repeated"])
@pytest.mark.parametrize("request_pass", [1, 2])
def test_excluded_requested_evidence_is_feedback_not_an_execution_failure(pipeline, monkeypatch, kind, outcome, request_pass):
    if kind != "api":
        with transaction() as db:
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    excluded = "collections/code-mortis/api/repositories/pull-requests.yml"
    allowed = "collections/code-mortis/scripts/auth.js"
    reads = []
    monkeypatch.setattr(engine_verification, "filter_context", lambda _r, _e, paths, *a, **kwargs: set(paths) - {excluded})
    def read(repo, env, sha, path, stopped):
        assert path != excluded
        reads.append(path)
        return "guard = True\n"
    monkeypatch.setattr(engine_verification, "read_source", read)
    monkeypatch.setattr(engine_verification.git_source, "git", lambda *a, **kw: "")
    def respond(context):
        step = pipeline["calls"]
        if step < request_pass:
            return verdict(context, verdict="uncertain", required_paths=["collections/code-mortis/README.md"])
        if step == request_pass:
            return verdict(context, verdict="uncertain", required_paths=[excluded, allowed])
        assert context["excluded_paths"] == [excluded]
        assert context["sources"]["current"][allowed] == "guard = True\n"
        assert excluded not in context["sources"]["current"]
        feedback = context["validation_feedback"]
        assert feedback["field"] == "required_paths" and feedback["required_paths"] == [excluded]
        assert "excluded or unsupported" in feedback["reason"]
        return verdict(context, verdict="rejected" if outcome == "rejected" else "uncertain",
                       explanation="The permitted source disproves the claim." if outcome == "rejected" else
                                   "Necessary evidence is excluded by review scope; the claim remains uncertain.",
                       required_paths=[excluded] if outcome == "repeated" else [])
    pipeline["respond"] = respond
    identity = new_run(assessed=True, parallel=True)
    perform_review(identity)
    reviews.publish_run(identity)
    expected_calls = 3 if outcome == "repeated" else request_pass + 1
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status == "completed" and row.error is None and row.finding_id is None
        assert row.result["verdict"] == ("rejected" if outcome == "rejected" else "uncertain")
        assert row.usage == {"tokens": 25 * expected_calls}
        counts = assessment.summary(db, db.get(ReviewRun, identity))
        assert counts.failed == 0 and counts.incomplete == int(outcome != "rejected")
    assert reads == (["collections/code-mortis/README.md"] if request_pass == 2 else []) + [allowed]
    assert pipeline["calls"] == expected_calls and not pipeline["reviews"]
    assert pipeline["allowances"] == [pipeline["allowances"][0] - 25 * index for index in range(expected_calls)]


@pytest.mark.parametrize("failure", ["limit", "unknown_usage", "scope_check", "round_limit"])
def test_followup_failure_never_publishes_or_reuses_spent_allowance(pipeline, monkeypatch, failure):
    calls = []
    def expand(repo, env, run, context, paths, stopped):
        if failure == "scope_check":
            raise ValueError("The review engine could not check which evidence files are excluded")
        context["sources"]["current"][paths[0]] = "dependency = 1\n"
    monkeypatch.setattr(engine_assessment, "expand_context", expand)
    def api(*args, **kwargs):
        calls.append(args[3])
        if len(calls) > 1 and failure == "limit":
            raise verification.VerificationOutputError("OCR limit: 47,110 tokens", {"tokens": 0}, "skipped")
        if len(calls) > 1 and failure == "unknown_usage":
            raise ValueError("Provider failed; consumption is unknown")
        return verdict(args[2], verdict="uncertain", required_paths=[f"helper{len(calls)}.py"]), {"tokens": 25}
    route_engine_requests(monkeypatch, api)
    run_and_publish()
    assert not pipeline["reviews"]
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate))
        assert candidate.finding_id is None
        if failure == "round_limit":
            assert len(calls) == 3 and candidate.result["verdict"] == "uncertain"
            assert candidate.usage == {"tokens": 75}
        else:
            assert candidate.status in {"failed", "skipped"}
            assert candidate.usage == {"tokens": calls[0] if failure == "unknown_usage" else 25}


@pytest.mark.parametrize("path", ["", "x" * 2001, "../secret.py", "/etc/passwd", ".git/config"])
def test_evidence_requests_reject_unsafe_paths(path):
    context = {"finding": COMMENT, "history": [], "sources": {"current": {COMMENT["path"]: SOURCE}}}
    with pytest.raises(ValueError):
        engine_assessment.validate_response(verdict(context, verdict="uncertain", required_paths=[path]), context)


def test_requested_context_keeps_scope_and_reports_byte_limit(tmp_path, monkeypatch):
    run = SimpleNamespace(base_sha="a" * 40, head_sha="b" * 40, config={"settings": RepoSettings().model_dump()})
    context = {"sources": {"current": {}}, "diff": ""}
    monkeypatch.setattr(engine_verification, "filter_context", lambda *args, **kwargs: set())
    monkeypatch.setattr(engine_verification, "read_source", lambda *args, **kwargs: pytest.fail("Excluded source read"))
    with pytest.raises(ValueError, match="excluded.*secret.py"):
        engine_assessment.expand_context(tmp_path, {}, run, context, ["secret.py"], lambda: False)
    engine_assessment.check_context_size({"sources": {"current": {"main.py": "x" * 5000}}})
    engine_assessment.check_context_size({"sources": {"current": {"main.py": "x" * 5000}}})
    with pytest.raises(ValueError, match="limit is 1,500,000 bytes.*not truncated"):
        engine_assessment.check_context_size({"sources": {"current": {"main.py": "x" * 1500000}}})


def test_exact_repeat_requires_previously_requested_evidence():
    context = {"finding": COMMENT, "head_sha": "a" * 40, "history": [],
               "sources": {"current": {COMMENT["path"]: SOURCE}}}
    previous = verdict(context, evidence=[{"revision": "current", "path": "helper.py", "start_line": 1,
                                         "end_line": 1, "quote": "while True: retry()"}])
    context["history"] = [{"id": "existing", "sha": context["head_sha"], "snapshot": COMMENT, "assessment": previous}]
    assert engine_assessment.exact_repeat(context) is None
    context["sources"]["current"]["helper.py"] = "while True: retry()\n"
    assert engine_assessment.exact_repeat(context)["relationship"] == "duplicate"


@pytest.mark.parametrize("current,previous", [(None, None), ("balanced", "balanced"),
                                             ("low_noise", "broad"), ("balanced", None), (None, "balanced")])
def test_exact_repeat_requires_matching_review_sensitivity(current, previous):
    context = {"finding": COMMENT, "head_sha": "a" * 40, "history": [],
               "sources": {"current": {COMMENT["path"]: SOURCE}}, "review_sensitivity": current}
    context["history"] = [{"id": "existing", "sha": context["head_sha"], "snapshot": COMMENT,
                           "assessment": verdict(context), "review_sensitivity": previous}]
    assert (engine_assessment.exact_repeat(context) is not None) == (current == previous)


def test_revocation_between_evidence_passes_stops_before_another_call(pipeline, monkeypatch):
    pipeline["decision"] = {"verdict": "uncertain", "required_paths": ["helper.py"]}
    def expand(*args):
        with transaction() as db:
            db.get(Repository, 22).enabled = False
    monkeypatch.setattr(engine_assessment, "expand_context", expand)
    run_and_publish()
    assert pipeline["calls"] == 1 and not pipeline["reviews"]
    with transaction() as db:
        candidate = db.scalar(select(ReviewCandidate))
        assert candidate.status == "skipped" and candidate.usage == {"tokens": 25}


@pytest.mark.parametrize("comment", json.loads((Path(__file__).parent / "fixtures/pr15_candidates.json").read_text()),
                         ids=lambda comment: str(comment["id"]))
def test_pr15_claim_patterns_need_current_evidence(pipeline, comment):
    content = comment["body"].split("\n\n")[1]
    pipeline["comments"][0].update(content=content, path=comment["path"],
                                   start_line=comment["original_line"], end_line=comment["original_line"])
    pipeline["decision"] = {"verdict": "uncertain", "evidence": [],
                            "explanation": "The supplied source does not establish this claim."}
    run_and_publish()
    with transaction() as db:
        assert db.scalar(select(ReviewCandidate)).snapshot["content"] == content
        assert db.scalar(select(func.count()).select_from(Finding)) == 0
    assert not pipeline["reviews"]


def test_supported_distinct_regression_can_reverse_prior_advice(pipeline):
    run_and_publish()
    pipeline["comments"][0]["content"] = "A new error handler exposes credentials."
    pipeline["decision"] = {"relationship": "new", "finding_id": None, "contradicts_prior": True,
                            "changed_conditions": "The new error path sends credentials to logs.",
                            "history_explanation": "Retry termination does not address credential disclosure.",
                            "cause": "Logging credentials", "consequence": "Credential disclosure",
                            "evidence": [{"revision": "current", "path": COMMENT["path"],
                                          "start_line": 9, "end_line": 9, "quote": "    logger.error(api_key)"}]}
    run_and_publish()
    assert len(pipeline["reviews"]) == 2


@pytest.mark.parametrize("publication", ["pending", "failed", "publishing", "partially_published", "published"])
def test_legacy_summary_publication_is_adopted_without_changing_its_plan(pipeline, publication):
    pipeline["comments"][0]["inline_line"] = None
    old = new_run()
    perform_review(old)
    with transaction() as db:
        run = db.get(ReviewRun, old)
        run.publication_plan = reviews.publication_plan(db, run)
        saved = copy.deepcopy(run.publication_plan)
        fingerprint = db.scalar(select(Finding)).fingerprint
        if publication != "published":
            run.publication = publication
    if publication == "published":
        reviews.publish_run(old)
    current = run_and_publish()
    if publication != "published":
        reviews.publish_run(old)
    with transaction() as db:
        assert db.get(ReviewRun, old).publication_plan == saved
        assert db.get(ReviewRun, current).publication == "no_new_comments"
        assert db.scalar(select(Finding)).fingerprint == fingerprint
        assert db.scalar(select(Finding)).publication_run_id == old
        assert db.scalar(select(Finding)).published_review_id == 1
    assert len(pipeline["reviews"]) == 1


def test_publication_rechecks_permissions_after_assessment(pipeline, monkeypatch):
    identity = new_run(assessed=True)
    perform_review(identity)

    def revoked(*args, **kwargs):
        raise github.GitHubError(403, "Permission revoked")
    monkeypatch.setattr(github, "authorize_repo", revoked)
    with pytest.raises(github.GitHubError):
        reviews.publish_run(identity)
    assert not pipeline["reviews"]


def test_saved_native_publication_needs_github_access_without_runner_or_connection(pipeline, monkeypatch):
    identity = new_run(assessed=True)
    perform_review(identity)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        run.connection_id, run.engine, run.owner_id = None, "chatgpt", 7
        run.config = {**run.config, "connection": {**run.config["connection"], "kind": "chatgpt", "owner_id": 7}}
    reviews.publish_run(identity)
    assert len(pipeline["reviews"]) == 1
    with transaction() as db:
        assert db.get(ReviewRun, identity).publication == "published"


def test_additive_migration_keeps_legacy_identity_occurrences_and_frozen_plan(pipeline):
    identity = new_run()
    perform_review(identity)
    reviews.publish_run(identity)
    with transaction() as db:
        finding = db.scalar(select(Finding))
        before = (finding.id, finding.fingerprint, finding.content, finding.status,
                  db.scalar(select(Occurrence)).snapshot, db.get(ReviewRun, identity).publication_plan)
    config = Config("alembic.ini")
    try:
        command.downgrade(config, "20261008_pull_creation_time")
    finally:
        command.upgrade(config, "head")
    with transaction() as db:
        finding = db.scalar(select(Finding))
        after = (finding.id, finding.fingerprint, finding.content, finding.status,
                 db.scalar(select(Occurrence)).snapshot, db.get(ReviewRun, identity).publication_plan)
        assert before == after
        assert assessment.summary(db, db.get(ReviewRun, identity)) is None
        assert db.scalar(select(func.count()).select_from(ReviewCandidate)) == 0
        assert finding.publication_run_id is None and finding.published_review_id is None


def test_summary_batch_counts_one_published_comment(pipeline):
    pipeline["comments"] = [
        {**COMMENT, "inline_line": None},
        {**COMMENT, "inline_line": None, "content": "Credentials enter the error log."},
    ]
    pipeline["decision"] = {"relationship": "new", "finding_id": None,
                            "history_explanation": "Credential disclosure is separate from nontermination."}
    identity = run_and_publish()
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Finding)) == 2
        assert assessment.summary(db, db.get(ReviewRun, identity)).published_comments == 1
    assert len(pipeline["reviews"]) == 1


def independent_comments(count):
    return [{**COMMENT, "path": f"file_{index}.py", "existing_code": f"retry_{index}()",
             "content": f"Retry defect {index}"} for index in range(count)]


@pytest.mark.parametrize("concurrency,budget,kind,expected", [
    (1, None, "api", 1), (2, None, "api", 2), (4, None, "api", 4),
    (4, 1000, "api", 1),
    (None, None, "api", 1),
])
def test_assessment_concurrency_uses_saved_limits_and_preserves_model(pipeline, monkeypatch, concurrency, budget, kind, expected):
    pipeline["comments"] = independent_comments(8)
    with transaction() as db:
        db.get(Repository, 22).settings = {"concurrency": concurrency or 2, "token_budget": budget}
        connection = db.get(Connection, "connection")
        if kind != "api":
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    identity = new_run(assessed=True)
    if concurrency is None:
        with transaction() as db:
            run = db.get(ReviewRun, identity)
            options = {key: value for key, value in run.config["settings"].items() if key != "concurrency"}
            run.config = {**run.config, "settings": options}
    barrier, lock = Barrier(expected), Lock()
    active, peak, leases = 0, 0, []


    def respond(context):
        nonlocal active, peak
        with transaction() as db:
            candidate = db.scalar(select(ReviewCandidate).where(
                ReviewCandidate.run_id == identity,
                ReviewCandidate.snapshot["path"].as_string() == context["finding"]["path"],
            ))
            assert candidate.status == "running" and candidate.context["sources"] == context["sources"]
            assert candidate.usage["tokens"] is None if budget is None else candidate.usage["tokens"] > 0
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            barrier.wait(timeout=10)
            return verdict(context, required_paths=[])
        finally:
            with lock:
                active -= 1

    original = pipeline["assess"]
    def api(*args, **kwargs):
        assert args[0]["model"] == "test-model" and args[0]["id"] == "connection"
        assert kwargs["instructions"] == instructions(
            {"review_sensitivity": args[2]["review_sensitivity"], "_review_scope_policy": REVIEW_SCOPE_POLICY})
        assert kwargs["stage"] == "assessment" and kwargs["claim"]
        return original(*args, **kwargs)
    route_engine_requests(monkeypatch, api)
    pipeline["respond"] = respond
    perform_review(identity)
    reviews.publish_run(identity)
    assert peak == expected and pipeline["calls"] == 8
    assert leases == []
    assert pipeline["allowances"] == ([None] * 8 if budget is None else [900 - 25 * index for index in range(8)])
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Finding)) == 8
        rows = list(db.scalars(select(ReviewCandidate).order_by(ReviewCandidate.position)))
        assert all(row.status == "completed" and row.usage == {"tokens": 25} for row in rows)


def merge_run(pipeline, comments, *, budget=None, legacy=False):
    pipeline["comments"] = comments
    with transaction() as db:
        db.get(Repository, 22).settings = {"concurrency": 4, "assessment_token_budget": budget}
    identity = new_run(assessed=True, parallel=True)
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        review_pipeline.update(run, "verification", "skipped", tokens=0)
        if legacy:
            run.config = {**run.config, "settings": {key: value for key, value in run.config["settings"].items()
                                                    if key not in {"_assessment_order_policy", "_finding_merge_policy"}}}
    perform_review(identity)
    return identity


def candidate_rows(db, identity):
    return list(db.scalars(select(ReviewCandidate).where(ReviewCandidate.run_id == identity).order_by(ReviewCandidate.position)))


@pytest.mark.parametrize("budget", [None, 200_000])
def test_related_candidates_run_together_and_duplicates_merge_into_the_most_severe(pipeline, client, budget):
    other = {**COMMENT, "path": "other.py", "content": "Separate defect"}
    comments = [{**COMMENT, "severity": "medium"}, {**COMMENT, "content": "Reworded finding", "severity": "high"},
                {**COMMENT, "content": "Distinct defect", "severity": "low"}, other]
    barrier, merges = Barrier(4), []

    def respond(context):
        barrier.wait(timeout=10)  # All four run at once, also the three on the same lines.
        assert not context["history"] and not context["prior_candidates"]
        return verdict(context, relationship="new", finding_id=None)

    def merge(context):
        merges.append([item["content"] for item in context["findings"]])
        return {"groups": [{"ids": ["F1", "F2"]}]}, {"tokens": 7}

    pipeline.update(respond=respond, merge=merge)
    identity = merge_run(pipeline, comments, budget=budget)
    assert merges == [[item["content"] for item in comments[:3]]]
    with transaction() as db:
        run, rows = db.get(ReviewRun, identity), candidate_rows(db, identity)
        assert [(row.is_new, bool(row.duplicate_of)) for row in rows] == [(False, True), (True, False), (True, False), (True, False)]
        assert rows[0].duplicate_of == rows[0].finding_id == rows[1].finding_id
        assert db.scalar(select(func.count()).select_from(Finding)) == 3
        assert db.get(Finding, rows[1].finding_id).content == "Reworded finding"
        assert db.scalar(select(func.count()).select_from(Occurrence)) == 3
        assert run.stages["assessment"]["status"] == "completed" and run.stages["assessment"]["tokens"] == 4 * 25 + 7
        counts = assessment.summary(db, run)
        assert (counts.new_findings, counts.merged_duplicates, counts.repeated_observations) == (3, 1, 0)
        assert assessment.remaining_budget(db, run) == (None if budget is None else budget - 107, True)
    page = client.get(f"/api/v1/runs/{identity}/candidates?outcome=merged").json()
    assert page["total"] == page["outcome_counts"]["merged"] == 1
    assert page["items"][0]["duplicate_of"] == page["items"][0]["finding_id"]


@pytest.mark.parametrize("failure, tokens", [("invalid", 50 + 2 * 7), ("unknown", None), ("known", 50 + 7)])
def test_a_failed_duplicate_merge_keeps_every_finding_and_the_stage_is_partial(pipeline, failure, tokens):
    def merge(context):
        if failure == "invalid":
            return {"groups": [{"ids": ["F1", "F9"]}]}, {"tokens": 7}
        raise verification.VerificationOutputError("The merge request failed.", {"tokens": 7 if failure == "known" else None})

    pipeline.update(merge=merge, decision={"relationship": "new", "finding_id": None})
    identity = merge_run(pipeline, [COMMENT, {**COMMENT, "content": "Reworded finding"}])
    with transaction() as db:
        run, rows = db.get(ReviewRun, identity), candidate_rows(db, identity)
        assert all(row.status == "completed" and row.is_new and row.duplicate_of is None for row in rows)
        assert db.scalar(select(func.count()).select_from(Finding)) == 2
        stage = run.stages["assessment"]
        assert stage["status"] == "partial" and "could not be merged" in stage["error"] and stage["tokens"] == tokens
        # GitHub gets the real reason: every proposed finding was assessed, and none can be retried.
        warning = assessment.merge_warning(run)
        run.status, run.publication = "completed", "published"
        payload = checks.check_payload(run, 2)
        assert (payload["conclusion"], payload["output"]["title"]) == ("neutral", "Review complete")
        assert warning in payload["output"]["summary"] and "retry eligible" not in payload["output"]["summary"]
        assert warning in reviews.assessed_publication_plan(db, run)[0]["body"]


def test_exact_repeats_and_earlier_findings_need_no_merge_request(pipeline):
    pipeline.update(merge=lambda context: pytest.fail("no request"), decision={"relationship": "new", "finding_id": None})
    first = merge_run(pipeline, [COMMENT, dict(COMMENT)])
    with transaction() as db:
        rows = candidate_rows(db, first)
        assert rows[0].is_new and rows[1].duplicate_of == rows[0].finding_id
        assert db.scalar(select(func.count()).select_from(Finding)) == 1
        db.get(ReviewRun, first).status = "completed"
    del pipeline["decision"]  # Both candidates now repeat the saved finding.
    second = merge_run(pipeline, [{**COMMENT, "content": "Reworded"}, {**COMMENT, "content": "Reworded again"}])
    with transaction() as db:
        rows = candidate_rows(db, second)
        assert all(row.finding_id and not row.is_new and row.duplicate_of is None for row in rows)
        assert db.scalar(select(func.count()).select_from(Finding)) == 1
        assert assessment.summary(db, db.get(ReviewRun, second)).repeated_observations == 2


def test_later_history_shows_the_assessment_of_the_kept_candidate(pipeline):
    pipeline.update(
        merge=lambda context: ({"groups": [{"ids": ["F1", "F2"]}]}, {"tokens": 7}),
        respond=lambda context: verdict(context, relationship="new", finding_id=None,
                                        explanation="Explains " + context["finding"]["content"]))
    identity = merge_run(pipeline, [{**COMMENT, "content": "kept", "severity": "high"},
                                    {**COMMENT, "content": "merged", "severity": "low"}])
    with transaction() as db:
        item, = assessment.history(db, db.get(ReviewRun, identity))[0]["findings"]
        assert item["snapshot"]["content"] == "kept" and item["assessment"]["explanation"] == "Explains kept"


@pytest.mark.parametrize("in_flight", [False, True])
def test_merge_usage_includes_requests_that_only_the_durable_attempts_hold(pipeline, in_flight):
    """For example a merge request that was cancelled in flight, or the requests of a round before a history change."""
    def attempt(db, run_id, stage, tokens):
        key = f"{run_id}-{stage}-{tokens}"
        db.add(Job(id=key[-36:], kind="review", payload={}, status="done"))
        db.flush()
        db.add(AnalysisPlan(id=key[-64:], job_id=key[-36:], repository_id=22, run_id=run_id, snapshot={}))
        db.flush()
        db.add(AnalysisTask(id=key[-64:], plan_id=key[-64:], key=key, stage=stage, input_hash="f" * 64, scope=[], dependencies=[]))
        db.flush()
        db.add(AnalysisAttempt(task_id=key[-64:], number=1, job_attempt=1, lease_until=now(), reserved_tokens=tokens,
                               usage_tokens=tokens, usage_state="known"))

    def merge(context):
        with transaction() as db:
            run = db.scalar(select(ReviewRun).where(ReviewRun.id != other))
            attempt(db, run.id, "assessment", 50 + 900)
            attempt(db, run.id, "analysis", 3000)  # Another stage and another review never count.
            attempt(db, other, "assessment", 5000)
            if in_flight:
                attempt(db, run.id, "assessment", 60)
                db.flush()
                row = db.scalar(select(AnalysisAttempt).where(AnalysisAttempt.reserved_tokens == 60))
                row.usage_state, row.usage_tokens = "reserved", None
        return {"groups": []}, {"tokens": 7}

    other = new_run(assessed=True)
    with transaction() as db:
        db.get(ReviewRun, other).status = "completed"
    pipeline.update(merge=merge, decision={"relationship": "new", "finding_id": None})
    identity = merge_run(pipeline, [COMMENT, {**COMMENT, "content": "Reworded finding"}])
    with transaction() as db:
        run = db.get(ReviewRun, identity)
        assert run.progress["finding_merge"]["tokens"] == (None if in_flight else 900)
        assert run.stages["assessment"]["tokens"] == (None if in_flight else 950)


def test_github_answers_before_the_assessment_takes_its_locks(pipeline, monkeypatch):
    """A slow GitHub answer must not block the other workers, a cancellation or a new review of the PR."""
    blocked, asked, authorize = [], [], github.authorize_repo

    def probe(*args, **kwargs):
        asked.append(1)
        try:
            with transaction() as other:
                other.execute(text("SET LOCAL lock_timeout = '2s'"))
                other.scalar(select(PullRequest.id).with_for_update())
                other.scalar(select(ReviewRun.id).with_for_update())
        except OperationalError as exc:
            blocked.append(str(exc.orig))
        return authorize(*args, **kwargs)

    def respond(context):  # The merge request and the save still have to ask GitHub.
        monkeypatch.setattr(github, "authorize_repo", probe)
        return verdict(context, relationship="new", finding_id=None)

    pipeline.update(respond=respond, merge=lambda context: ({"groups": []}, {"tokens": 7}))
    identity = merge_run(pipeline, [COMMENT, {**COMMENT, "content": "Reworded finding"}])
    assert len(asked) >= 2 and not blocked
    with transaction() as db:
        assert all(row.is_new for row in candidate_rows(db, identity))


def test_a_stop_during_the_merge_accepts_no_result(pipeline):
    def merge(context):
        raise ReviewStopped("The grant expired.")

    pipeline.update(merge=merge, decision={"relationship": "new", "finding_id": None})
    identity = merge_run(pipeline, [COMMENT, {**COMMENT, "content": "Reworded finding"}])
    with transaction() as db:
        rows = candidate_rows(db, identity)
        assert all((row.status, row.error, row.result) == ("skipped", "The grant expired.", None) for row in rows)
        assert db.scalar(select(func.count()).select_from(Finding)) == 0
        assert assessment.merge_warning(db.get(ReviewRun, identity)) is None  # Nothing was saved without the merge.


@pytest.mark.parametrize("change", ["cancel", "claim", "member"])
def test_a_change_while_github_answers_stops_the_assessment(pipeline, monkeypatch, change):
    authorize, both, merges = github.authorize_repo, Barrier(2), []

    def change_after_answer():
        def changed(*args, **kwargs):
            answer = authorize(*args, **kwargs)
            with transaction() as db:
                run = db.scalar(select(ReviewRun).with_for_update())
                if change == "cancel":
                    run.cancel_requested = True
                elif change == "claim":
                    run.progress = {**run.progress, "execution": "replacement:1"}
                elif member := db.get(Membership, 7):
                    db.delete(member)
            return answer

        monkeypatch.setattr(github, "authorize_repo", changed)

    def respond(context):
        both.wait(timeout=10)
        if change != "member":
            change_after_answer()  # The next question to GitHub belongs to the merge request.
        return verdict(context, relationship="new", finding_id=None)

    def merge(context):
        merges.append(context)
        if change == "member":
            change_after_answer()  # The next question belongs to the save.
        return {"groups": []}, {"tokens": 7}

    pipeline.update(respond=respond, merge=merge)
    identity = merge_run(pipeline, [COMMENT, {**COMMENT, "content": "Reworded finding"}])
    assert len(merges) == (change == "member")  # No request after a cancellation or a takeover.
    with transaction() as db:
        run, rows = db.get(ReviewRun, identity), candidate_rows(db, identity)
        assert db.scalar(select(func.count()).select_from(Finding)) == 0
        assert {row.status for row in rows} == {"running" if change == "claim" else "skipped"}
        assert (run.progress["execution"] == "replacement:1") is (change == "claim")


@pytest.mark.parametrize("status, failures, waited, error", [
    (502, 1, [5], None), (502, 9, [5, 30], assessment.GITHUB_UNAVAILABLE), (429, 9, [5, 30], assessment.GITHUB_UNAVAILABLE),
    (404, 9, [], assessment.ACCESS_CHANGED)])
def test_a_github_outage_while_saving_is_not_a_revocation(pipeline, monkeypatch, status, failures, waited, error):
    waits, authorize = [], github.authorize_repo
    monkeypatch.setattr(assessment.time, "sleep", waits.append)

    def merge(context):  # The save follows the merge.
        left = [failures]

        def outage(*args, **kwargs):
            left[0] -= 1
            if left[0] >= 0:
                raise github.GitHubError(status, "Refused")
            return authorize(*args, **kwargs)

        monkeypatch.setattr(github, "authorize_repo", outage)
        return {"groups": []}, {"tokens": 7}

    pipeline.update(merge=merge, decision={"relationship": "new", "finding_id": None})
    identity = merge_run(pipeline, [COMMENT, {**COMMENT, "content": "Reworded finding"}])
    with transaction() as db:
        assert {(row.status, row.error) for row in candidate_rows(db, identity)} == {("skipped" if error else "completed", error)}
        assert db.scalar(select(func.count()).select_from(Finding)) == (0 if error else 2)
    assert waits == waited


def test_a_request_with_a_changed_input_becomes_a_new_task(monkeypatch):
    calls = []

    def execute(*args, task_key, prepared, claim, stopped, **options):
        assert (prepared, claim, stopped) == (("new", None), "job:1", check)
        calls.append(task_key)
        if task_key == "assess-1:0":
            raise ImmutableTaskError("changed")
        return "answer", {"tokens": 1}

    monkeypatch.setattr(workflow_inference, "execute", execute)
    monkeypatch.setattr(assessment.llm, "input_fingerprint", lambda request: "f" + request)
    def check():
        return False

    session = assessment.AssessmentSession({}, {}, claim="job:1", stopped=check)
    assert asyncio.run(session.send("assessment", "assess-1:0", "new", client=None, timeout_at=float("inf"),
                                    token_budget=None, stopped=check, accept=None)) == "answer"
    assert calls == ["assess-1:0", "assess-1:0:fnew"]


@pytest.mark.parametrize("decision", ["duplicate", "rejected", "contradictory"])
def test_a_run_saved_before_the_upgrade_assesses_one_candidate_at_a_time(pipeline, decision):
    seen = []

    def respond(context):
        seen.append((len(context["history"]), len(context["prior_candidates"])))
        if decision == "rejected":
            return verdict(context, verdict="rejected", history_explanation="Same rejected proposal" if len(seen) > 1 else "")
        if decision == "contradictory" and len(seen) > 1:
            return verdict(context, relationship="new", finding_id=None, contradicts_prior=True)
        return verdict(context)

    pipeline.update(respond=respond, merge=lambda context: pytest.fail("no request"))
    identity = merge_run(pipeline, [COMMENT, {**COMMENT, "content": "Reworded finding"}], legacy=True)
    # The second candidate gets the outcome of the first: a finding, or a rejected proposal.
    assert [history for history, _ in seen] == ([0, 0] if decision == "rejected" else [0, 1])
    assert seen[0][1] == 0 and (decision != "rejected" or seen[1][1] == 1)
    with transaction() as db:
        rows = candidate_rows(db, identity)
        assert all(row.duplicate_of is None for row in rows)
        assert rows[1].result["verdict"] == {"duplicate": "confirmed", "rejected": "rejected", "contradictory": "uncertain"}[decision]
        assert bool(rows[0].finding_id) is (decision != "rejected")
        assert rows[1].finding_id == (rows[0].finding_id if decision == "duplicate" else None)
        assert assessment.summary(db, db.get(ReviewRun, identity)).repeated_observations == (decision == "duplicate")


@pytest.mark.parametrize("change", ["history", "head", "base", "closed", "permission", "connection", "disabled", "cancel", "claim", "deadline"])
def test_parallel_batch_revalidates_history_and_execution(pipeline, monkeypatch, change):
    pipeline["comments"] = independent_comments(3)
    with transaction() as db:
        db.get(Repository, 22).settings = {"concurrency": 2, "token_budget": None, "timeout_seconds": 900}
    identity = new_run(assessed=True)
    barrier, changed = Barrier(2), Event()
    clock = [now()]
    monkeypatch.setattr(assessment, "now", lambda: clock[0])
    calls, histories = [], []
    def api(*args, **kwargs):
        context = args[2]
        path = context["finding"]["path"]
        calls.append(path)
        histories.append((path, [item["snapshot"]["content"] for item in context["history"]]))
        if path in {"file_0.py", "file_1.py"}:
            barrier.wait(timeout=10)
            if path == "file_0.py":
                with transaction() as db:
                    run = db.get(ReviewRun, identity)
                    pr = db.get(PullRequest, run.pr_id)
                    if changed.is_set():
                        pass  # The second round assesses with the new history.
                    elif change == "history":
                        finding = Finding(id="external", pr_id=run.pr_id, fingerprint="external",
                                          path="file_0.py", content="External finding", severity="high",
                                          category="bug", start_line=7, end_line=7, last_seen_run_id=identity)
                        db.add(finding)
                        db.flush()
                        db.add(Occurrence(run_id=identity, finding_id=finding.id,
                                          snapshot={**COMMENT, "path": "file_0.py"}))
                    elif change == "head":
                        pr.head_sha = "c" * 40
                    elif change == "base":
                        pr.base_sha = "d" * 40
                    elif change == "closed":
                        pr.state = "closed"
                    elif change == "permission":
                        db.get(User, 7).enabled = False
                    elif change == "connection":
                        db.get(Connection, "connection").base_url = "https://changed.example/v1"
                    elif change == "disabled":
                        db.get(Repository, 22).enabled = False
                    elif change == "cancel":
                        run.cancel_requested = True
                    elif change == "claim":
                        run.progress = {**run.progress, "execution": "replacement"}
                    elif change == "deadline":
                        clock[0] += timedelta(seconds=1000)
                changed.set()
            else:
                assert changed.wait(timeout=10)
        return verdict(context, required_paths=[]), {"tokens": 25}
    route_engine_requests(monkeypatch, api)
    perform_review(identity)
    with transaction() as db:
        rows = list(db.scalars(select(ReviewCandidate).order_by(ReviewCandidate.position)))
        if change == "claim":
            assert all(row.status == "running" and row.usage == {"tokens": None} for row in rows[:2])
            assert rows[2].status == "queued"
        elif change == "deadline":
            # The candidates that finished keep their result; only the one that could not start is withheld.
            assert [row.status for row in rows] == ["completed", "completed", "skipped"]
        elif change == "history":
            # The second round assesses with the new finding, so the related candidate repeats it.
            assert [history for path, history in histories if path == "file_0.py"] == [[], [COMMENT["content"]]]
            assert all(row.status == "completed" and row.usage == {"tokens": 25} for row in rows)
            assert [row.is_new for row in rows] == [False, True, True] and rows[0].finding_id == "external"
        else:
            assert all(row.status == "skipped" and row.usage == {"tokens": 25} for row in rows[:2])
            assert rows[2].status in {"skipped", "failed"} and all(row.finding_id is None for row in rows)
        assert db.scalar(select(func.count()).select_from(Finding)) == {"history": 3, "deadline": 2}.get(change, 0)
    assert len(calls) == (6 if change == "history" else 2)
    assert pipeline["reviews"] == []


def test_parallel_cancellation_stops_active_calls_before_cleanup(pipeline, monkeypatch):
    pipeline["comments"] = independent_comments(4)
    with transaction() as db:
        db.get(Repository, 22).settings = {"concurrency": 2, "token_budget": None}
    identity = new_run(assessed=True)
    barrier, lock, cancelled = Barrier(2), Lock(), Event()
    active, started = 0, []
    def api(*args, **kwargs):
        nonlocal active
        with lock:
            active += 1
            started.append(args[2]["finding"]["path"])
        try:
            barrier.wait(timeout=10)
            if args[2]["finding"]["path"] == "file_0.py":
                with transaction() as db:
                    db.get(ReviewRun, identity).cancel_requested = True
                cancelled.set()
            assert cancelled.wait(timeout=10)
            assert args[5]()
            raise ReviewStopped("Cancelled")
        finally:
            with lock:
                active -= 1
    route_engine_requests(monkeypatch, api)
    perform_review(identity)
    assert len(started) == 2 and active == 0
    with transaction() as db:
        rows = list(db.scalars(select(ReviewCandidate).order_by(ReviewCandidate.position)))
        assert all(row.status == "skipped" and row.finding_id is None for row in rows)
        assert all(row.usage == {"tokens": None} for row in rows[:2])
        assert all(row.usage == {"tokens": 0} for row in rows[2:])
        assert db.scalar(select(func.count()).select_from(Finding)) == 0
    assert not pipeline["reviews"]


def test_parallel_worker_failure_joins_peers_and_never_replays_unknown_usage(pipeline, monkeypatch):
    pipeline["comments"] = independent_comments(2)
    with transaction() as db:
        db.get(Repository, 22).settings = {"concurrency": 2, "token_budget": None}
    identity = new_run(assessed=True)
    barrier, stopped = Barrier(2), Event()
    calls = []
    def api(*args, **kwargs):
        calls.append(args[2]["finding"]["path"])
        barrier.wait(timeout=10)
        if args[2]["finding"]["path"] == "file_1.py":
            raise SystemExit("Worker terminated")
        for _ in range(500):
            if args[5]():
                stopped.set()
                raise ReviewStopped("Peer stopped")
            stopped.wait(0.01)
    route_engine_requests(monkeypatch, api)
    with pytest.raises(SystemExit, match="Worker terminated"):
        perform_review(identity)
    assert stopped.is_set(), "The peer was not stopped"
    with transaction() as db:
        rows = list(db.scalars(select(ReviewCandidate)))
        assert all(row.status == "running" and row.usage == {"tokens": None} for row in rows)
    def unknown_attempt(*args, **kwargs):
        raise verification.VerificationOutputError("The durable attempt has unknown usage; further inference is blocked.", {"tokens": None})
    route_engine_requests(monkeypatch, unknown_attempt)
    perform_review(identity)
    with transaction() as db:
        rows = list(db.scalars(select(ReviewCandidate)))
        assert all(row.status == "failed" and row.usage == {"tokens": None} for row in rows)
        assert db.scalar(select(func.count()).select_from(Finding)) == 0
    assert len(calls) == 2


@pytest.mark.parametrize("failure", ["citation", "identity", "expand", "scope_check", "unknown", "invalid_twice", "three_passes"])
def test_parallel_quality_checks_and_every_pass_usage_are_preserved(pipeline, monkeypatch, failure):
    pipeline["comments"] = independent_comments(2)
    with transaction() as db:
        db.get(Repository, 22).settings = {"concurrency": 2, "token_budget": None}
    counts, lock, barrier = {}, Lock(), Barrier(2)
    def expand(repo, env, run, context, paths, stopped):
        assert paths in (["helper1.py"], ["helper2.py"]) if failure == "three_passes" else paths == ["helper.py"]
        if failure == "scope_check":
            raise ValueError("The review engine could not check which evidence files are excluded")
        context["sources"]["current"][paths[0]] = "dependency = 1\n"
    def api(*args, **kwargs):
        context = args[2]
        path = context["finding"]["path"]
        with lock:
            counts[path] = counts.get(path, 0) + 1
            attempt = counts[path]
        if attempt == 1:
            barrier.wait(timeout=10)
        raw = verdict(context, required_paths=[])
        if path == "file_0.py":
            if attempt == 1 or failure in {"invalid_twice", "three_passes"}:
                if failure == "unknown":
                    raise verification.VerificationOutputError("Unknown usage", {"tokens": None},
                                                               feedback={"field": "evidence[0]"})
                if failure in {"citation", "invalid_twice"}:
                    raw["evidence"][0]["quote"] = "invented"
                elif failure == "identity":
                    raw.update(relationship="duplicate", finding_id="not-a-finding")
                elif failure in {"expand", "scope_check", "three_passes"}:
                    raw.update(verdict="uncertain", required_paths=[f"helper{attempt}.py" if failure == "three_passes" else "helper.py"])
            elif failure == "expand":
                assert context["sources"]["current"]["helper.py"] == "dependency = 1\n"
        return raw, {"tokens": 25}
    monkeypatch.setattr(engine_assessment, "expand_context", expand)
    route_engine_requests(monkeypatch, api)
    identity = run_and_publish()
    with transaction() as db:
        rows = list(db.scalars(select(ReviewCandidate).order_by(ReviewCandidate.position)))
        assert rows[1].status == "completed" and rows[1].usage == {"tokens": 25}
        withheld = failure in {"scope_check", "unknown", "invalid_twice", "three_passes"}
        assert rows[0].status == ("failed" if failure in {"scope_check", "unknown", "invalid_twice"} else "completed")
        assert rows[0].usage == {"tokens": None if failure == "unknown" else 25 if failure == "scope_check" else 75 if failure == "three_passes" else 50}
        assert assessment.summary(db, db.get(ReviewRun, identity)).new_findings == (1 if withheld else 2)
        if failure == "three_passes":
            assert rows[0].result["verdict"] == "uncertain"
        if failure == "expand":
            assert rows[0].context["sources"]["current"]["helper.py"] == "dependency = 1\n"
    assert counts == {"file_0.py": 1 if failure in {"scope_check", "unknown"} else 3 if failure == "three_passes" else 2, "file_1.py": 1}


@pytest.mark.parametrize("outcome", ["completed", "failed", "skipped"])
def test_parallel_response_progress_precedes_atomic_batch_acceptance(pipeline, monkeypatch, outcome):
    from time import monotonic, sleep

    pipeline["comments"] = independent_comments(2)
    with transaction() as db:
        db.get(Repository, 22).settings = {"concurrency": 2, "token_budget": None}
    identity = new_run(assessed=True)
    started, release = Event(), Event()
    build_context = engine_assessment.build_context

    def context_for(repo_path, env, run, comment, previous, stopped):
        if outcome == "failed" and comment["path"] == "file_0.py":
            raise ValueError("Candidate context was unavailable.")
        return build_context(repo_path, env, run, comment, previous, stopped)

    def api(*args, **kwargs):
        context = args[2]
        if context["finding"]["path"] == "file_1.py":
            started.set()
            assert release.wait(10)
        elif outcome == "skipped":
            raise ReviewStopped("Candidate could not continue.")
        return verdict(context, required_paths=[]), {"tokens": 25}

    monkeypatch.setattr(engine_assessment, "build_context", context_for)
    route_engine_requests(monkeypatch, api)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(perform_review, identity)
        try:
            assert started.wait(10)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                with transaction() as db:
                    run = db.get(ReviewRun, identity)
                    counts = assessment.summary(db, run)
                    rows = list(db.scalars(select(ReviewCandidate).where(ReviewCandidate.run_id == identity).order_by(ReviewCandidate.position)))
                    if getattr(counts.progress, outcome) == 1:
                        assert counts.progress.model_dump() == {status: int(status == outcome) for status in assessment.ASSESSMENT_OUTCOMES}
                        assert counts.pending == 2 and counts.failed == counts.skipped == 0
                        assert all(row.status in {"queued", "running"} and row.result is None and row.finding_id is None for row in rows)
                        assert rows[0].progress_phase == ("validating" if outcome == "completed" else None)
                        assert rows[0].usage["tokens"] == (0 if outcome == "failed" else None)
                        assert run.progress["assessment_revision"] >= 2
                        assert "progress" not in run.progress["assessment"]
                        assert db.scalar(select(func.count()).select_from(Finding)) == 0
                        staged = SimpleNamespace(id=run.id, config={**run.config, "pipeline_version": 2},
                            status=run.status, cancel_requested=False, progress=run.progress,
                            stages={"assessment": {"status": "running", "execution": "different-attempt"}},
                            publication_plan=run.publication_plan)
                        assert getattr(assessment.summary(db, staged).progress, outcome) == 0
                        staged.stages["assessment"]["execution"] = run.progress["execution"]
                        assert getattr(assessment.summary(db, staged).progress, outcome) == 1
                        staged.cancel_requested = True
                        assert getattr(assessment.summary(db, staged).progress, outcome) == 0
                        break
                sleep(0.01)
            else:
                pytest.fail("The completed response was not exposed before its peer finished")
            assert pipeline["reviews"] == []
        finally:
            release.set()
        future.result(timeout=10)
    with transaction() as db:
        counts = assessment.summary(db, db.get(ReviewRun, identity))
        rows = list(db.scalars(select(ReviewCandidate).where(ReviewCandidate.run_id == identity).order_by(ReviewCandidate.position)))
        assert [row.status for row in rows] == [outcome, "completed"]
        assert all(row.progress_phase is None and "assessment_progress" not in row.usage for row in rows)
        assert rows[1].usage == {"tokens": 25}
        assert counts.progress.model_dump() == {"completed": 1 + int(outcome == "completed"),
            "failed": int(outcome == "failed"), "skipped": int(outcome == "skipped")}


@pytest.mark.parametrize("kind", ["api"])
@pytest.mark.parametrize("repeat", [False, True])
def test_repeated_supplied_evidence_is_feedback_until_the_third_pass(pipeline, kind, repeat):
    if kind != "api":
        with transaction() as db:
            connection = db.get(Connection, "connection")
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    def respond(context):
        if pipeline["calls"] == 1 or repeat:
            return verdict(context, verdict="uncertain", required_paths=[COMMENT["path"]])
        assert context["validation_feedback"]["kind"] == "evidence"
        return verdict(context)
    pipeline["respond"] = respond
    identity = run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        # A third request for supplied evidence ends as uncertain; nothing is published for it.
        assert row.status == "completed" and row.result["verdict"] == ("uncertain" if repeat else "confirmed")
        assert row.usage == {"tokens": 25 * pipeline["calls"]}
    assert pipeline["calls"] == (3 if repeat else 2)
    assert len(pipeline["reviews"]) == int(not repeat)


def test_context_limit_is_not_a_correctable_assessment_failure(pipeline):
    pipeline["failure"] = verification.VerificationOutputError("Necessary history exceeds prompt limit", {"tokens": 0},
        "skipped", feedback={"kind": "context_limit"})
    identity = run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status == "skipped" and row.usage == {"tokens": 0}
    assert pipeline["calls"] == 1 and not pipeline["reviews"]


@pytest.mark.parametrize("kind", ["api"])
def test_assessment_validates_against_redacted_request_context(pipeline, monkeypatch, kind):
    credential = "synthetic-credential"
    with transaction() as db:
        connection = db.get(Connection, "connection")
        connection.secret = seal(json.dumps({"api_key": credential}))
        if kind != "api":
            connection.kind, connection.owner_id, connection.auth_status = kind, 7, "connected"
    build = engine_assessment.build_context
    def context(*args):
        supplied = build(*args)
        path = supplied["finding"]["path"]
        supplied["sources"]["current"][path] = SOURCE.replace("while True:", f"while True: # {credential}")
        return supplied
    monkeypatch.setattr(engine_assessment, "build_context", context)
    calls = []
    def respond(supplied):
        quote = supplied["sources"]["current"][supplied["finding"]["path"]].splitlines()[6]
        assert credential not in quote and "[redacted]" in quote
        calls.append(quote)
        return verdict(supplied, evidence=[{"revision": "current", "path": supplied["finding"]["path"],
            "start_line": 7, "end_line": 7, "quote": quote}])
    pipeline["respond"] = respond
    identity = run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == identity))
        assert row.status == "completed" and row.result["verdict"] == "confirmed"
        assert row.usage == {"tokens": 25} and "[redacted]" in row.result["evidence"][0]["quote"]
    assert len(calls) == 1 and len(pipeline["reviews"]) == 1
    assert credential in pipeline["context"]["sources"]["current"][COMMENT["path"]]
    repeated = run_and_publish()
    with transaction() as db:
        row = db.scalar(select(ReviewCandidate).where(ReviewCandidate.run_id == repeated))
        assert row.status == "completed" and row.result["relationship"] == "duplicate"
        assert row.usage == {"tokens": 0}
    assert len(calls) == 1 and len(pipeline["reviews"]) == 1
