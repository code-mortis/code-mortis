import asyncio
import inspect
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from threading import Event, get_ident

import pytest
from fastapi import HTTPException
from runtime_helpers import (
    answer_scan,
    edit_connection,
    perform_security,
    scan_citations,
    scan_metadata,
    scan_proposal,
    scan_repository,
    use_scan_repository,
)
from sqlalchemy import event, select

from code_mortis import jobs
from code_mortis.api_tokens import provenance as pat_provenance
from code_mortis.core.db import engine, now, transaction, uid
from code_mortis.core.security import digest
from code_mortis.integrations import github, llm
from code_mortis.models import (
    Connection,
    ConnectionGrant,
    Job,
    Membership,
    Repository,
    SecurityActivity,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
    User,
)
from code_mortis.schemas.security import SecurityScanInput
from code_mortis.security_scans import engine as security_engine
from code_mortis.security_scans import issues as security_issues
from code_mortis.security_scans import service as security

SHA = "a" * 40
OLD = "b" * 40
SCAN_CITATIONS = json.loads((Path(__file__).parent / "fixtures/security_citation_failures.json").read_text())["cases"]
DEPENDENCY_ADVISORY = json.loads((Path(__file__).parent / "fixtures/security_dependency_advisory.json").read_text())


@pytest.mark.parametrize("state, expected", [("false_positive", "completed"), ("open", "partial")])
def test_missing_historical_secret_commit_does_not_abort_current_analysis(seed, github_stub, monkeypatch, tmp_path, state, expected):
    credential = "synthetic-old-雪-credential"
    root, (head,) = scan_repository(tmp_path, {"app.py": "prefix " + credential + "\nsafe\n"})
    use_scan_repository(monkeypatch, root, head)
    calls = answer_scan(monkeypatch, lambda task, request: {"findings": [], "required_paths": []})
    with transaction() as db:
        earlier = saved_scan(db, seed, status="completed")
        # The commit of the earlier finding is not in the repository.
        finding_id = saved_finding(db, seed, earlier, kind="secret", state=state, match_offset=0,
            match_bytes=len(credential.encode()), rule_id="fixture", identity=security_engine.secure_digest("fixture\0" + credential)).id
        scan_id = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(connection_id="connection", request_key=uid())).id
    perform_security(scan_id, "audit:1")
    with transaction() as db:
        scan = db.get(SecurityScan, scan_id)
        assert scan.status == expected, scan.error
        assert calls and scan.progress["tokens"] == 1
        assert all(credential not in message.content for _, request in calls for message in request.messages)
        assert db.get(SecurityFinding, finding_id).state == state


@pytest.mark.parametrize("tokens", [123, None])
def test_freshness_refresh_serializes_with_checkpoint(seed, security_github, monkeypatch, tokens):
    with transaction() as db:
        scan = saved_scan(db, seed)
        scan.progress = {**scan.progress, "execution": "worker:1"}
        scan_id = scan.id
    loaded, recorded = Event(), Event()
    real_transaction = security.transaction
    refresh_thread = get_ident()

    @contextmanager
    def interleaved_transaction():
        with real_transaction() as db:
            if get_ident() != refresh_thread:
                yield db
                return
            class Session:
                def __getattr__(self, name):
                    return getattr(db, name)

                def get(self, model, identity):
                    row = db.get(model, identity)
                    if model is SecurityScan:
                        loaded.set()
                        assert recorded.wait(5)
                    return row

                def scalar(self, statement):
                    # Pause before a locking read so the completed checkpoint is visible.
                    if statement._for_update_arg is not None:
                        loaded.set()
                        assert recorded.wait(5)
                    return db.scalar(statement)
            yield Session()

    def checkpoint():
        assert loaded.wait(5)
        security.checkpoint(scan_id, "analysis:app.py", "completed", tokens=tokens, result={"findings": []})
        recorded.set()

    monkeypatch.setattr(security, "transaction", interleaved_transaction)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(checkpoint)
        security.refresh_repository(seed["repo"].id)
        future.result()
    with real_transaction() as db:
        scan = db.get(SecurityScan, scan_id)
        assert scan.progress["tasks"]["analysis:app.py"]["tokens"] == tokens
        assert scan.progress["tasks"]["analysis:app.py"]["status"] == "completed"
        assert scan.progress["execution"] == "worker:1"


def test_older_freshness_refresh_cannot_replace_newer_completion(seed, security_github, monkeypatch):
    with transaction() as db:
        scan = saved_scan(db, seed)
        scan_id = scan.id
    newer = {**freshness(), "checked_at": (now() + timedelta(seconds=5)).isoformat()}

    def head(*args):
        with transaction() as db:
            row = db.get(SecurityScan, scan_id)
            row.progress = {**row.progress, "freshness": newer, "tokens": None}
            row.status = "completed"
        return freshness("c" * 40)

    monkeypatch.setattr(security, "branch_head", head)
    security.refresh_repository(seed["repo"].id)
    with transaction() as db:
        row = db.get(SecurityScan, scan_id)
        assert row.status == "completed" and row.progress["tokens"] is None
        assert row.progress["freshness"] == newer


@pytest.mark.parametrize("cancel", [False, True])
def test_live_scan_counts_each_checkpoint_before_its_batch_settles(seed, github_stub, monkeypatch, tmp_path, cancel):
    root, (head,) = scan_repository(tmp_path, {"fast.py": "safe\n", "slow.py": "safe\n"})
    use_scan_repository(monkeypatch, root, head)
    slow_started, fast_saved, release = Event(), Event(), Event()

    async def answer(task, request):
        if '"assigned_path": "slow.py"' in request.messages[0].content:
            slow_started.set()
            assert await asyncio.to_thread(release.wait, 10)
        return {"findings": [], "required_paths": []}

    original_checkpoint = security.checkpoint

    def checkpoint(scan_id, key, state, **values):
        task = original_checkpoint(scan_id, key, state, **values)
        if (key, state) == ("analysis:fast.py", "completed"):
            fast_saved.set()
            assert release.wait(10)
        return task

    answer_scan(monkeypatch, answer, tokens=12)
    monkeypatch.setattr(security, "checkpoint", checkpoint)
    with transaction() as db:
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid(), concurrency=2)).id
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(perform_security, identity, "test:1")
        try:
            assert slow_started.wait(10) and fast_saved.wait(10)
            with transaction() as db:
                scan = db.get(SecurityScan, identity)
                public = security.public_scan(scan)
                assert public.stages["analysis"]["completed"] == public.progress["work"]["analysis_completed"] == 1
                if cancel:
                    security.cancel(db, scan)
                    public = security.public_scan(scan)
                    assert public.stages["analysis"] == {**scan.stages["analysis"], "status": "cancelled", "completed": 1}
        finally:
            release.set()
        worker.result(timeout=10)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == ("cancelled" if cancel else "completed"), scan.error
        assert security.public_scan(scan).stages["analysis"]["completed"] == (1 if cancel else 2)
        assert scan.progress["tasks"]["analysis:fast.py"]["status"] == "completed"


@pytest.mark.parametrize("large_advisory", [False, True])
def test_oversized_issue_preview_fits_the_publication_contract(seed, security_github, client, large_advisory):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        finding = saved_finding(db, seed, scan, evidence=[{"revision": "current", "path": f"source{i}.py",
            "start_line": 1, "end_line": 1, "quote": "雪" * 20000} for i in range(3)],
            **({"title": "Long advisory title " * 5000, "explanation": "Long advisory description\n" * 5000} if large_advisory else {}))
        identity = finding.id
        evidence = deepcopy(finding.evidence)
    path = f"/api/v1/security/findings/{identity}/github-issue"
    response = client.get(path)
    assert response.status_code == 200
    preview = response.json()
    assert len(preview["body"]) <= 50000
    assert "Preview shortened" in preview["body"] and OLD in preview["body"] and "team/project/blob/" in preview["body"]
    assert client.post(path, json={key: preview[key] for key in ("title", "body", "version", "public")}).status_code == 202
    with transaction() as db:
        assert db.get(SecurityFinding, identity).evidence == evidence


@pytest.mark.parametrize("invalid", [None, "version", "operation", "revision", "unpublished", "read_only"])
def test_issue_sync_reapproval_is_explicit_versioned_and_writer_only(seed, security_github, client, monkeypatch, invalid):
    with transaction() as db:
        db.add(User(id=99, login="departed", enabled=False))
        db.flush()
        scan = saved_scan(db, seed, status="completed")
        finding = saved_finding(db, seed, scan)
        identity, operation = finding.id, uid()
        finding.issue = {"operation_id": operation, "actor_id": 99, "number": 9, "id": 99,
            "node_id": "issue-node", "url": "https://github.com/team/project/issues/9", "sync_status": "failed"}
        if invalid == "unpublished":
            finding.issue = {"operation_id": operation, "actor_id": 99, "started": True}
    path = f"/api/v1/security/findings/{identity}/github-issue"
    body = {"version": 0, "operation_id": operation, "approval_revision": 0, "reason": "I reviewed this issue and will manage synchronization."}
    if invalid == "version":
        body["version"] = 1
    elif invalid == "operation":
        body["operation_id"] = uid()
    elif invalid == "revision":
        body["approval_revision"] = 1
    elif invalid == "read_only":
        monkeypatch.setattr(github, "authorize_repo", lambda *args, **kwargs: (_ for _ in ()).throw(HTTPException(403, "Read-only")))
    response = client.post(path + "/reapprove", json=body)
    assert response.status_code == (403 if invalid == "read_only" else 409 if invalid else 202), response.text
    if invalid:
        return
    with transaction() as db:
        finding = db.get(SecurityFinding, identity)
        assert finding.version == 0 and finding.issue["actor_id"] == 99
        assert finding.issue["operation_id"] == operation and finding.issue["number"] == 9
        assert finding.issue["sync_approval"]["actor_id"] == 7 and finding.issue["sync_approval"]["revision"] == 1
        assert db.scalar(select(SecurityActivity).where(SecurityActivity.action == "issue_sync_reapproved")).detail["previous_actor_id"] == 99
    assert client.post(path + "/reapprove", json=body).status_code == 409
    with transaction() as db:
        finding = db.get(SecurityFinding, identity)
        assert security_issues.identity(db, finding)[0] == "team/project"
        db.delete(db.get(Membership, 7))
    security_issues.sync(identity)
    with transaction() as db:
        finding = db.get(SecurityFinding, identity)
        assert finding.issue["sync_status"] == "failed" and "no longer has access" in finding.issue["error"]


@pytest.mark.parametrize("related", [False, True])
def test_large_history_only_withholds_candidates_that_need_it(seed, github_stub, monkeypatch, tmp_path, related):
    root, (head,) = scan_repository(tmp_path, {"app.py": "safe\n", "independent.py": "safe\n"})
    use_scan_repository(monkeypatch, root, head)

    def answer(task, request):
        if task == "analysis":
            path = "app.py" if '"assigned_path": "app.py"' in request.messages[0].content else "independent.py"
            return {"findings": [scan_proposal(path)], "required_paths": []}
        return {"verdict": "rejected", "finding_id": None, "explanation": "Guarded", "evidence": [], "required_paths": []}

    calls = answer_scan(monkeypatch, answer)
    with transaction() as db:
        earlier = saved_scan(db, seed, status="completed")
        # Sixty earlier findings of 30 KB each exceed the context limit of one assessment.
        for index in range(60):
            saved_finding(db, seed, earlier, state="false_positive", source_sha=head,
                path="app.py" if related else f"unrelated/{index}.py", explanation="e" * 30000)
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(connection_id="connection", request_key=uid())).id
    perform_security(identity, "test:1")
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == ("partial" if related else "completed"), scan.error
        # Only the candidate that needs the large history is withheld; the independent candidate is assessed.
        assert [task for task, _ in calls].count("assessment") == (1 if related else 2)
        assert scan.stages["assessment"]["failed"] == int(related)
        assert scan.stages["assessment"]["completed"] == (1 if related else 2)
        assert scan.progress["tokens"] == (3 if related else 4)


@pytest.mark.parametrize("change", ["approval", "permission"])
@pytest.mark.parametrize("partial", [False, True])
def test_sync_rechecks_approval_and_permission_before_comment_mutation(seed, security_github, monkeypatch, change, partial):
    with transaction() as db:
        scan = saved_scan(db, seed, status="partial" if partial else "completed")
        finding = saved_finding(db, seed, scan, state="resolved")
        if partial:
            db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="fixed",
                snapshot={"version": 0, "state": "resolved", "verification": {"verdict": "fixed"}}))
        identity, operation = finding.id, uid()
        finding.issue = {"number": 9, "id": 99, "node_id": "issue-node", "operation_id": operation,
            "actor_id": 7, "desired_state": "closed", "intent_version": 0, "verification_scan_id": scan.id,
            "sync_approval": {"actor_id": 7, "revision": 1}}
        marker = security_issues.marker(finding, operation)
    writes = []
    remote = {"id": 99, "node_id": "issue-node", "number": 9, "state": "open", "body": marker,
        "html_url": "https://github.com/team/project/issues/9", "repository_url": "https://api.github.com/repos/team/project",
        "user": {"login": "mortis-test[bot]", "type": "Bot"}}

    def request(method, path, token, **kwargs):
        if method != "GET":
            writes.append(method)
        return remote if "/issues/9" in path else {"sha": SHA} if "/commits/" in path else security_github

    def comments(*args, **kwargs):
        with transaction() as db:
            finding = db.get(SecurityFinding, identity)
            if change == "approval":
                finding.issue = {**finding.issue, "sync_approval": {"actor_id": 7, "revision": 2}}
            else:
                db.get(User, 7).enabled = False
        return []

    monkeypatch.setattr(github, "request", request)
    monkeypatch.setattr(github, "pages", comments)
    security_issues.sync(identity)
    assert writes == []
    with transaction() as db:
        assert db.get(SecurityFinding, identity).issue["sync_status"] == "failed"


@pytest.mark.parametrize("status", ["partial", "completed"])
@pytest.mark.parametrize("proof", ["fixed", "missing", "uncertain", "not_observed", "stale", "other_finding", "other_scan", "failed_scan"])
def test_scan_with_unsettled_work_requires_this_findings_applied_verification(seed, security_github, monkeypatch, proof, status):
    with transaction() as db:
        scan = saved_scan(db, seed, status="failed" if proof == "failed_scan" else status,
                          report={"unsettled_candidates": [{"assessment": {"verdict": "uncertain"}}]})
        finding = saved_finding(db, seed, scan, state="resolved")
        finding.version = 1
        identity, operation = finding.id, uid()
        finding.issue = {"number": 9, "id": 99, "node_id": "issue-node", "operation_id": operation,
            "actor_id": 7, "desired_state": "closed", "intent_version": 1, "verification_scan_id": scan.id}
        if proof != "missing":
            other = saved_finding(db, seed, scan)
            db.add(SecurityOccurrence(scan_id=saved_scan(db, seed).id if proof == "other_scan" else scan.id,
                finding_id=other.id if proof == "other_finding" else finding.id,
                outcome=proof if proof in {"uncertain", "not_observed"} else "fixed",
                snapshot={"version": 0 if proof == "stale" else 1, "state": "resolved",
                          "verification": {"verdict": "fixed"}}))
        marker = security_issues.marker(finding, operation)
    bot = {"login": "mortis-test[bot]", "type": "Bot"}
    remote = {"id": 99, "node_id": "issue-node", "number": 9, "state": "open", "body": marker,
        "html_url": "https://github.com/team/project/issues/9", "repository_url": "https://api.github.com/repos/team/project",
        "user": bot, "closed_by": None}
    writes = []

    def request(method, path, token, **kwargs):
        if method == "GET":
            return dict(remote) if "/issues/9" in path else {"sha": SHA} if "/commits/" in path else security_github
        writes.append(method)
        if method == "PATCH":
            remote.update(state=kwargs["json"]["state"], closed_by=bot)
        return dict(remote)

    monkeypatch.setattr(github, "request", request)
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: [])
    security_issues.sync(identity)
    assert writes == (["POST", "PATCH"] if proof == "fixed" else [])
    with transaction() as db:
        issue = db.get(SecurityFinding, identity).issue
        assert issue["sync_status"] == ("synced" if proof == "fixed" else "failed")
        if proof == "fixed":
            assert issue["closed_by_app"] and issue["remote_state"] == "closed"


@pytest.fixture
def security_github(github_stub, monkeypatch):
    remote = {"id": 22, "private": True, "default_branch": "main", "permissions": {"pull": True, "push": True}}
    monkeypatch.setattr(github, "authorize_repo", lambda *args, **kwargs: remote)
    monkeypatch.setattr(github, "request", lambda method, path, token, **kwargs: {"sha": SHA} if "/commits/" in path else remote)
    return remote


def test_repository_scan_settings_default_independently_and_retry_keeps_saved_limits(seed, client, security_github):
    path = "/api/v1/repositories/22"
    scan_path = "/api/v1/security/repositories/22/scans"
    body = {"enabled": False, "connection_id": "connection", "settings": seed["repo"].settings}
    original = client.put(path, json=body)
    assert original.status_code == 200, original.text
    defaults = {"effort": "high", "exclusions": "", "max_output_tokens": None,
                "assessment_token_budget": None, "verification_token_budget": None}
    assert original.json()["scan_settings"] == {**defaults, "token_budget": None, "timeout_seconds": None, "concurrency": 4}

    options = {"effort": "medium", "exclusions": "fixtures/**,\nexample.py", "max_output_tokens": 4000,
               "assessment_token_budget": 10000, "verification_token_budget": 12000}
    limits = {"token_budget": 45000, "timeout_seconds": 600, "concurrency": 8, **options}
    saved = client.put(path, json={**body, "scan_settings": limits})
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["token_budget"] == 200000
    assert saved.json()["scan_settings"] == limits
    review_update = client.put(path, json={**body, "settings": {**body["settings"], "token_budget": 90000}})
    assert review_update.status_code == 200, review_update.text
    assert review_update.json()["scan_settings"] == limits

    updates = {"effort": "low", "timeout_seconds": None}
    partial_update = client.put(path, json={**body, "scan_settings": updates})
    limits = {**limits, **updates}
    assert partial_update.status_code == 200, partial_update.text
    assert partial_update.json()["scan_settings"] == limits

    scan_body = {"connection_id": "connection", "request_key": uid()}
    started = client.post(scan_path, json=scan_body)
    assert started.status_code == 202, started.text
    scan = started.json()
    assert scan["config"]["limits"] == limits

    with transaction() as db:
        db.get(SecurityScan, scan["id"]).status = "partial"
    changed_limits = {"token_budget": 60000, "timeout_seconds": None, "concurrency": 3}
    changed = client.put(path, json={**body, "scan_settings": {**changed_limits, **defaults}})
    assert changed.status_code == 200, changed.text
    retried = client.post(f"/api/v1/security/scans/{scan['id']}/retry", json={**scan_body, "request_key": uid()})
    assert retried.status_code == 202, retried.text
    assert retried.json()["config"]["limits"] == limits
    with transaction() as db:
        assert db.get(SecurityScan, scan["id"]).config["limits"] == limits
        db.get(SecurityScan, retried.json()["id"]).status = "completed"

    legacy = client.post(scan_path, json={**scan_body, "request_key": uid(), "token_budget": None})
    assert legacy.status_code == 202, legacy.text
    assert legacy.json()["config"]["limits"] == {**changed_limits, "token_budget": None}


@pytest.mark.parametrize("invalid", [{"effort": "maximum"}, {"exclusions": "fixtures/**,!tests/**"},
    {"max_output_tokens": 0}, {"max_output_tokens": 1_000_001}, {"assessment_token_budget": 999},
    {"verification_token_budget": 5000001}, {"assessment_token_budget": "1000"}])


def test_repository_rejects_invalid_security_scan_settings(seed, client, security_github, invalid):
    body = {"enabled": False, "connection_id": "connection", "settings": seed["repo"].settings, "scan_settings": invalid}
    response = client.put("/api/v1/repositories/22", json=body)
    assert response.status_code == 422, response.text


def saved_scan(db, seed, status="running", sha=SHA, **values):
    scan = SecurityScan(id=uid(), repository_id=seed["repo"].id, actor_id=seed["user"].id,
        connection_id=seed["connection"].id, request_key=uid(), branch="main", head_sha=sha,
        config={"analysis_engine": "mortis", "connection": security.connection_snapshot(seed["connection"]), "limits": {"token_budget": 100000, "timeout_seconds": 900}},
        status=status, progress={"tasks": {}, "tokens": 0}, stages={}, **values)
    db.add(scan)
    db.flush()
    return scan


def saved_finding(db, seed, scan, kind="code", severity="high", state="open", **extra):
    evidence = {"kind": kind, "fingerprint": digest(uid()), "title": "Missing ownership check", "path": "app.py",
                "severity": severity, "source_sha": OLD, "source_hash": digest("unsafe"), "sources": ["ocr"],
                "explanation": "Another account's resource can be read.", "remediation": "Check ownership.",
                "verification": "Test access using another account.", **extra}
    finding = SecurityFinding(id=uid(), repository_id=seed["repo"].id, fingerprint=evidence["fingerprint"],
        state=state, kind=kind, severity=severity, title=evidence["title"], path=evidence["path"],
        first_scan_id=scan.id, last_scan_id=scan.id, evidence=evidence, version=0)
    db.add(finding)
    db.flush()
    return finding


def freshness(sha=SHA):
    return {"head_sha": sha, "default_branch": "main", "checked_at": now().isoformat()}


GATES = {"ai": "authorized", "checkpoint_result": "checkpoint", "finish": "finish"}


@pytest.mark.parametrize("gate", ["ai", "checkpoint_result", "finish", "provider"])
def test_security_auth_outage_preserves_usage_before_retry(seed, github_stub, monkeypatch, tmp_path, gate):
    root, (head,) = scan_repository(tmp_path, {"app.py": "safe\n"})
    use_scan_repository(monkeypatch, root, head)
    checks = []

    def answer(task, request):
        if gate == "provider":
            raise pat_provenance.TransientAuthorizationError("Authorization interrupted the provider call")
        return {"findings": [], "required_paths": []}

    paid_calls = answer_scan(monkeypatch, answer, tokens=7)

    def scan_revoked(db, scan, **kwargs):
        if kwargs.get("network") is not False:
            checks.append(inspect.stack()[1].function)
            if checks[-1] == GATES.get(gate) and checks.count(checks[-1]) == 1:
                raise pat_provenance.TransientAuthorizationError("Temporary authorization outage")
        return False

    monkeypatch.setattr(pat_provenance, "scan_revoked", scan_revoked)
    with transaction() as db:
        scan_id = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid(), concurrency=1)).id
        job_id = db.scalar(select(Job.id).where(Job.kind == "security_scan"))
    jobs.execute_job(job_id)
    with transaction() as db:
        scan, job = db.get(SecurityScan, scan_id), db.get(Job, job_id)
        assert job.status == "queued" and scan.status == "queued", (scan.status, scan.error, checks)
        assert scan.cancel_requested is False and scan.error is None and scan.report == {}
        assert scan.progress["tokens"] == (None if gate == "provider" else 7 if gate in {"checkpoint_result", "finish"} else 0)
        job.available_at = now()
    jobs.execute_job(job_id)
    with transaction() as db:
        scan = db.get(SecurityScan, scan_id)
        assert scan.status == ("failed" if gate == "provider" else "completed"), scan.error
        assert db.get(Job, job_id).status == "done"
        assert scan.progress["tokens"] == (None if gate == "provider" else 7)
        if gate == "provider":
            assert "Token usage is unknown" in scan.error
        else:
            assert scan.progress["tasks"]["analysis:app.py"]["tokens"] == 7
    assert len(paid_calls) == 1


def test_scan_setup_outage_fails_once_and_is_reported(seed, security_github, monkeypatch):
    reported = []
    monkeypatch.setattr(jobs.sentry_sdk, "capture_exception", lambda exc, **kwargs: reported.append(exc))
    with transaction() as db:
        scan_id = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid(), concurrency=1)).id
        job_id = db.scalar(select(Job.id).where(Job.kind == "security_scan"))

    error = github.GitHubError(503, "GitHub could not be reached. Try again shortly.")

    def unavailable(*args, **kwargs):
        raise error

    monkeypatch.setattr(security, "authorize", unavailable)
    jobs.execute_job(job_id)
    with transaction() as db:
        scan, job = db.get(SecurityScan, scan_id), db.get(Job, job_id)
        assert scan.status == job.status == "failed"
        assert scan.error == job.error == str(error)
    assert reported == [error]


@pytest.mark.parametrize("kind, gate", [("security_issue_publish", 1), ("security_issue_publish", 2), ("security_issue_sync", 1)])
def test_issue_auth_outage_requeues_without_recording_failed_publication(seed, security_github, monkeypatch, kind, gate):
    calls = []

    def mapping_revoked(*args, **kwargs):
        calls.append(1)
        if len(calls) == gate:
            raise pat_provenance.TransientAuthorizationError("Temporary authorization outage")
        return False

    monkeypatch.setattr(pat_provenance, "mapping_revoked", mapping_revoked)
    monkeypatch.setattr(github, "request", lambda *a, **k: pytest.fail("outage must prevent publication"))
    monkeypatch.setattr(security_issues, "identity", lambda *a, **k: ("team/project", "token", "mortis-test[bot]"))
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        finding = saved_finding(db, seed, scan)
        finding.issue = {"operation_id": uid(), "version": 0, "started": False,
                         "publication_status": "pending", "sync_status": "pending"}
        finding_id = finding.id
        job_id = security.enqueue(db, kind, {"finding_id": finding_id}).id
    jobs.execute_job(job_id)
    with transaction() as db:
        assert db.get(Job, job_id).status == "queued"
        issue = db.get(SecurityFinding, finding_id).issue
        assert issue["sync_status"] == "pending" and issue["publication_status"] == "pending"
        assert issue["started"] is False and not issue.get("error")


def test_security_detail_counts_include_empty_lists(seed, security_github, client):
    detail = client.get("/api/v1/security/repositories/22").json()
    assert detail["finding_count"] == detail["scan_count"] == 0
    assert detail["finding_state_counts"] == {}
    assert detail["open_finding_severity_counts"] == {}
    assert detail["last_completed_scan_at"] is None
    with transaction() as db:
        scan_id = saved_scan(db, seed, status="completed").id
    detail = client.get(f"/api/v1/security/scans/{scan_id}").json()
    assert detail["finding_count"] == detail["activity_count"] == 0


def test_security_detail_counts_are_scoped_totals_independent_of_pages_and_filters(seed, security_github, client):
    completed_at = now().replace(microsecond=0) - timedelta(days=2)
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed", created_at=completed_at - timedelta(minutes=1), finished_at=completed_at)
        other = saved_scan(db, seed, status="partial", created_at=completed_at + timedelta(days=1),
                           finished_at=completed_at + timedelta(days=1, minutes=1))
        saved_scan(db, seed, status="cancelled", finished_at=now())
        scan_id = scan.id
        for index in range(25):
            finding = saved_finding(db, seed, scan, severity=["critical", "high", "low"][index % 3],
                                    state=["open", "resolved", "false_positive", "accepted_risk"][index % 4])
            db.add(SecurityOccurrence(scan_id=scan.id if index < 21 else other.id, finding_id=finding.id,
                                      outcome="present", snapshot=security.finding_snapshot(finding)))
        db.add_all([SecurityActivity(scan_id=scan.id, action="scan_stage") for _ in range(205)])
        db.add(SecurityActivity(scan_id=other.id, action="scan_created"))
        repo = Repository(id=23, installation_id=10, full_name="team/other", enabled=True)
        db.add(repo)
        db.flush()
        unrelated = saved_scan(db, {**seed, "repo": repo}, status="completed", finished_at=now())
        saved_finding(db, {**seed, "repo": repo}, unrelated)
    detail = client.get("/api/v1/security/repositories/22").json()
    assert detail["finding_count"] == 25 and detail["scan_count"] == 3
    assert detail["last_completed_scan_at"] == completed_at.isoformat().replace("+00:00", "Z")
    assert detail["summary"]["latest_status"] == "cancelled"
    assert detail["finding_state_counts"] == {"open": 7, "resolved": 6, "false_positive": 6, "accepted_risk": 6}
    assert detail["open_finding_severity_counts"] == {"critical": 3, "high": 2, "low": 2}
    path = "/api/v1/security/repositories/22/findings"
    page = client.get(path, params={"state": "open"}).json()
    assert page["total"] == 7
    for severity in ("critical", "high"):
        filtered = client.get(path, params={"state": "open", "severity": severity}).json()
        assert filtered["total"] == detail["open_finding_severity_counts"][severity]
    assert client.get("/api/v1/security/repositories/22").json() == detail
    detail = client.get(f"/api/v1/security/scans/{scan_id}").json()
    assert detail["finding_count"] == 21 and detail["activity_count"] == 205
    assert detail["finding_state_counts"] == {"open": 6, "resolved": 5, "false_positive": 5, "accepted_risk": 5}
    assert len(detail["activity"]) == 205
    assert len({event["id"] for event in detail["activity"]}) == 205
    page = client.get(f"/api/v1/security/scans/{scan_id}/findings").json()
    assert page["total"] == 21 and len(page["items"]) == 10


def test_report_findings_are_filtered_and_paginated_from_saved_evidence(seed, security_github, client, monkeypatch):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        finding = saved_finding(db, seed, scan)
        rows = [{"id": finding.id if index == 0 else uid(), "finding_id": finding.id if index == 0 else uid(),
                 "state": "open" if index < 21 else "resolved" if index < 23 else "false_positive" if index == 23 else "unknown",
                 "title": f"Original source {index}", "path": "query%_test.py" if index == 5 else f"src/{index}.py",
                 "outcome": "present" if index < 21 else "fixed" if index < 23 else "not_observed" if index == 23 else None,
                 "severity": "high" if index < 21 else "medium" if index < 23 else "low" if index == 23 else None,
                 "kind": "code" if index < 21 else "infrastructure" if index < 23 else "custom_policy" if index == 23 else None,
                 "evidence": {"explanation": f"Saved evidence {index}"}} for index in range(25)]
        scan.report = {"findings": rows, "problems": ["Saved warning"]}
        finding.title, finding.state = "Changed live title", "false_positive"
        scan_id, finding_id = scan.id, finding.id
    path = f"/api/v1/security/scans/{scan_id}/report/findings"
    first = client.get(path).json()
    second = client.get(path, params={"page": 3}).json()
    middle = client.get(path, params={"page": 2}).json()
    assert first["total"] == first["registered_total"] == 25 and first["page_size"] == 10
    assert len(first["items"]) == 10 and len(second["items"]) == 5
    assert first["items"] + middle["items"] + second["items"] == rows
    assert first["state_counts"] == {"open": 21, "resolved": 2, "false_positive": 1, "unknown": 1}
    assert client.get(path, params={"state": "resolved"}).json()["items"] == rows[21:23]
    assert client.get(path, params=[("state", "open"), ("state", "resolved")]).json()["total"] == 23
    assert client.get(path, params={"state": "open", "page": 3}).json()["items"] == rows[20:21]
    assert client.get(path, params={"state": "unknown"}).json()["items"] == rows[24:]
    filtered = client.get(path, params={"kind": "infrastructure", "severity": "medium", "outcome": "fixed"}).json()
    assert filtered["items"] == rows[21:23] and filtered["total"] == 2
    assert filtered["registered_total"] == 25 and filtered["outcome_counts"] == first["outcome_counts"]
    assert filtered["kind_counts"] == {"code": 21, "infrastructure": 2, "custom_policy": 1, "unknown": 1}
    assert client.get(path, params=[("outcome", "present"), ("outcome", "fixed")]).json()["total"] == 23
    assert client.get(path, params={"outcome": "present", "page": 3}).json()["items"] == rows[20:21]
    assert client.get(path, params={"q": "%_"}).json()["items"] == rows[5:6]
    assert client.get(path, params={"q": "SAVED EVIDENCE 24"}).json()["items"] == rows[24:]
    assert client.get(path, params={"outcome": "unknown", "severity": "unknown", "kind": "unknown"}).json()["items"] == rows[24:]
    assert client.get(path, params={"finding_id": finding_id}).json()["items"] == rows[:1]
    assert client.get(path, params={"finding_id": uid()}).json()["items"] == []
    assert client.get(path, params={"page": 4}).json()["items"] == []
    for params in ({"page": 0}, {"q": "x" * 257}, {"severity": "invalid"}, {"state": "invalid"}, {"kind": "x" * 51}):
        assert client.get(path, params=params).status_code == 422
    detail = client.get(f"/api/v1/security/scans/{scan_id}").json()
    assert detail["report_count"] == 25 and "findings" not in detail["scan"]["report"]
    assert detail["scan"]["report"]["problems"] == ["Saved warning"]
    assert client.get(f"/api/v1/security/scans/{scan_id}/report").json()["findings"] == rows

    def denied(*args, **kwargs):
        raise HTTPException(403, "Repository access revoked")

    monkeypatch.setattr(github, "authorize_repo", denied)
    assert client.get(path, params={"page": 2}).status_code == 403


def test_scan_finding_results_distinguish_new_repeats_and_verification_before_pagination(seed, security_github, client):
    expected = {"new": 2, "open_repeat": 21, "resolved_repeat": 1, "false_positive_repeat": 1,
                "accepted_risk_repeat": 1, "fixed": 1, "not_observed": 1, "uncertain": 1, "recorded": 1, "repeated": 1}
    identities = {key: [] for key in expected}
    with transaction() as db:
        earlier, scan = saved_scan(db, seed, status="completed"), saved_scan(db, seed, status="completed")
        scan_id = scan.id
        for state in ("open", "resolved"):
            finding = saved_finding(db, seed, scan, state=state)
            identities["new"].append(finding.id)
            db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
        for state in ("open", "resolved", "false_positive", "accepted_risk", "legacy"):
            key = f"{state}_repeat" if state != "legacy" else "repeated"
            for index in range(21 if state == "open" else 1):
                finding = saved_finding(db, seed, earlier, state=state, title=f"Earlier defect {index}",
                    severity="medium" if index == 20 else "high", kind="infrastructure" if index == 20 else "code")
                identities[key].append(finding.id)
                db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
        for outcome in ("fixed", "not_observed", "uncertain", "legacy"):
            finding = saved_finding(db, seed, earlier)
            identities[outcome if outcome != "legacy" else "recorded"].append(finding.id)
            db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome=outcome, snapshot=security.finding_snapshot(finding)))
        saved_finding(db, seed, earlier)
        scan.report = security.report_data(db, scan, [])
        report = deepcopy(scan.report)
        repo = Repository(id=23, installation_id=10, full_name="team/other", enabled=True)
        db.add(repo)
        db.flush()
        foreign = saved_finding(db, {**seed, "repo": repo}, earlier)
        db.add(SecurityOccurrence(scan_id=scan.id, finding_id=foreign.id, outcome="present", snapshot=security.finding_snapshot(foreign)))
    path = f"/api/v1/security/scans/{scan_id}/findings"
    page = client.get(path).json()
    assert page["total"] == 31 and len(page["items"]) == 10
    assert page["result_counts"] == expected
    for outcome, ids in identities.items():
        page = client.get(path, params={"outcome": outcome}).json()
        assert page["total"] == len(ids) and page["result_counts"] == expected
        rows = page["items"] + [row for number in (2, 3) for row in client.get(path, params={"outcome": outcome, "page": number}).json()["items"]]
        assert {row["id"] for row in rows} == set(ids)
    response = client.get(path + "?outcome=new&outcome=open_repeat&severity=medium&kind=infrastructure&search=Earlier")
    assert response.status_code == 200 and response.json()["total"] == 1
    assert response.json()["items"][0]["id"] == identities["open_repeat"][-1]
    assert response.json()["result_counts"] == expected
    assert client.get(path + "?outcome=invalid").status_code == 422
    with transaction() as db:
        db.get(SecurityFinding, identities["resolved_repeat"][0]).state = "open"
    page = client.get(path, params={"outcome": "resolved_repeat"}).json()
    assert page["total"] == 1 and page["result_counts"]["open_repeat"] == 21
    resolved = client.get(path, params={"resolved": True}).json()
    assert resolved["total"] == resolved["registered_total"] == 1
    assert resolved["items"][0]["id"] == identities["fixed"][0]
    assert resolved["items"][0]["state"] == "open"  # Reopened later, still verified by this scan.
    assert resolved["result_counts"] == {"fixed": 1}
    assert resolved["state_counts"] == {"open": 1}
    remaining = client.get(path, params={"resolved": False}).json()
    assert remaining["total"] == remaining["registered_total"] == 30
    assert "fixed" not in remaining["result_counts"]
    assert client.get(path, params={"resolved": False, "outcome": "not_observed"}).json()["total"] == 1
    assert client.get(path, params={"resolved": True, "outcome": "not_observed"}).json()["total"] == 0
    detail = client.get(f"/api/v1/security/scans/{scan_id}").json()
    assert detail["finding_count"] == 31 and detail["resolved_count"] == 1
    with transaction() as db:
        assert db.get(SecurityScan, scan_id).report == report
        assert db.scalar(select(SecurityOccurrence.snapshot).where(SecurityOccurrence.finding_id == identities["new"][0]))["state"] == "open"


def test_unfinished_scan_exposes_saved_observation_without_claiming_a_report(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed)
        finding = saved_finding(db, seed, scan)
        scan_id, finding_id = scan.id, finding.id
        snapshot = {"title": "Original finding", "path": "app.py", "state": "open"}
        db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=snapshot))
        finding.title, finding.state = "Later title", "resolved"
    rows = client.get(f"/api/v1/security/scans/{scan_id}/report/findings", params={"finding_id": finding_id}).json()
    assert rows["items"] == [{**snapshot, "finding_id": finding_id, "outcome": "present"}]
    detail = client.get(f"/api/v1/security/scans/{scan_id}").json()
    assert detail["finding_count"] == 1 and detail["resolved_count"] == detail["report_count"] == 0
    assert detail["finding_state_counts"] == {"open": 1}
    assert client.get(f"/api/v1/security/scans/{scan_id}/report").status_code == 409


@pytest.mark.parametrize(("severity", "grade"), [(None, "A"), ("low", "B"), ("medium", "C"), ("high", "D"), ("critical", "F"), ("unknown", None)])
def test_rating_uses_highest_unresolved_severity(severity, grade):
    assert security.grade_for([severity] if severity else []) == grade


def test_create_scan_is_independent_of_pr_reviews_and_idempotent(seed, security_github, client):
    from code_mortis.models import Repository

    with transaction() as db:
        db.get(Repository, 22).enabled = False
    body = {"connection_id": "connection", "request_key": uid(), "token_budget": 100000, "timeout_seconds": 900}
    first = client.post("/api/v1/security/repositories/22/scans", json=body)
    assert first.status_code == 202, first.text
    scan = first.json()
    assert scan["head_sha"] == SHA and scan["branch"] == "main" and scan["status"] == "queued"
    assert "tasks" not in scan["progress"]
    assert client.post("/api/v1/security/repositories/22/scans", json=body).json()["id"] == scan["id"]
    assert client.post("/api/v1/security/repositories/22/scans", json={**body, "request_key": uid()}).status_code == 409
    with transaction() as db:
        assert db.scalar(select(Job.kind)) == "security_scan"
    assert jobs.job_queue("security_scan") == "security"
    assert jobs.job_queue("security_issue_publish") == "sync"


def test_scan_reads_and_writes_recheck_github_access(seed, security_github, client, monkeypatch):
    with transaction() as db:
        scan = saved_scan(db, seed)
        identity = scan.id
    monkeypatch.setattr(github, "authorize_repo", lambda *args, **kwargs: (_ for _ in ()).throw(github.GitHubError(403, "Denied")))
    assert client.get(f"/api/v1/security/scans/{identity}").status_code == 403
    assert client.post(f"/api/v1/security/scans/{identity}/cancel").status_code == 403
    assert client.get(f"/api/v1/security/scans/{identity}/assessments").status_code == 403
    assert client.get(f"/api/v1/security/scans/{identity}/assessments/0").status_code == 403


def test_security_assessment_history_is_live_scoped_filtered_and_read_only(seed, security_github, client):
    proposals = [{"title": f"Candidate {number}", "category": "Access Control", "severity": "high", "path": "app.py",
        "explanation": "Synthetic", "trigger": "Input", "impact": "Impact", "remediation": "Fix", "verification": "Test",
        "evidence": [{"revision": "current", "path": "app.py", "start_line": 1, "end_line": 1, "quote": f"source {number}"}]}
        for number in range(25)]
    with transaction() as db:
        scan = saved_scan(db, seed)
        scan.stages = {"analysis": {"status": "completed"}, "assessment": {"status": "running"}}
        scan.coverage = {"inventory": {"app.py": {"code": True}}}
        tasks = {"analysis:app.py": {"status": "completed", "result": {"findings": proposals}}}
        for number, verdict in enumerate(["confirmed", "rejected", "uncertain"]):
            tasks[f"assessment:{number}"] = {"status": "completed", "proposal": proposals[number], "tokens": 12,
                "result": {"verdict": verdict, "finding_id": None, "explanation": verdict,
                           "evidence": proposals[number]["evidence"], "required_paths": [], "api_key": "internal-secret"},
                "input_hash": "internal-hash", "credentials": "internal-secret"}
        tasks["assessment:3"] = {"status": "failed", "proposal": proposals[3], "tokens": None, "error": "Invalid citation"}
        tasks["assessment:4"] = {"status": "running", "proposal": proposals[4]}
        tasks["assessment:5"] = {**tasks["assessment:0"], "proposal": proposals[5]}
        scan.progress = {"tasks": tasks, "tokens": None, "execution": "untouched:1"}
        fingerprint = digest(json.dumps(["code", "app.py", "Access Control", "source 0", "Candidate 0"]))
        finding = saved_finding(db, seed, scan, kind="infrastructure", ai_analysis={"fingerprint": fingerprint})
        db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
        identity, finding_id = scan.id, finding.id
        original = json.dumps([scan.progress, scan.stages, scan.coverage], sort_keys=True)
        other = saved_scan(db, seed, status="completed")
        other_id = other.id
    detail = client.get(f"/api/v1/security/scans/{identity}").json()
    assert detail["assessment"]["total"] == 25
    assert detail["assessment"]["status_counts"] == {"completed": 3, "failed": 1, "running": 2, "queued": 19}
    assert detail["finding_count"] == 1
    page = client.get(f"/api/v1/security/scans/{identity}/assessments").json()
    assert page["total"] == page["registered_total"] == 25 and len(page["items"]) == 10
    assert page["outcome_counts"] == {"confirmed": 1, "rejected": 1, "uncertain": 1, "failed": 1, "pending": 21}
    assert page["revision"] == detail["assessment"]["revision"]
    assert page["items"][0]["finding_id"] == finding_id
    assert page["items"][5]["progress_phase"] == "validating" and page["items"][5]["finding_id"] is None
    assert all(value not in json.dumps(page) for value in ("internal-secret", "internal-hash", "credentials"))
    second = client.get(f"/api/v1/security/scans/{identity}/assessments?page=2").json()
    assert second["page_size"] == 10
    assert [row["id"] for row in second["items"]] == [str(number) for number in range(10, 20)]
    filtered = client.get(f"/api/v1/security/scans/{identity}/assessments?outcome=rejected&severity=high&category=Access%20Control&q=candidate%201").json()
    assert filtered["total"] == 1 and filtered["registered_total"] == 25 and filtered["items"][0]["id"] == "1"
    assert filtered["outcome_counts"] == page["outcome_counts"]
    assert client.get(f"/api/v1/security/scans/{identity}/assessments/3").json()["tokens"] is None
    assert client.get(f"/api/v1/security/scans/{identity}/assessments/99").status_code == 404
    assert client.get(f"/api/v1/security/scans/{other_id}/assessments/0").status_code == 404
    for query in ("page=0", "page_size=101", "outcome=invented", "severity=bad", "q=" + "x" * 201):
        assert client.get(f"/api/v1/security/scans/{identity}/assessments?{query}").status_code == 422
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert original == json.dumps([scan.progress, scan.stages, scan.coverage], sort_keys=True)
        scan.status = "partial"
    ended = client.get(f"/api/v1/security/scans/{identity}/assessments").json()
    assert ended["revision"] != page["revision"]
    assert ended["items"][4]["status"] == "interrupted"
    assert ended["items"][5]["outcome"] == "withheld"
    assert "pending" not in ended["outcome_counts"]


def test_security_assessment_detail_hides_stale_result_during_automatic_retry(seed, security_github, client):
    stale = {"verdict": "uncertain", "finding_id": None,
             "explanation": "Finding history changed during assessment. Retry this security scan to evaluate the candidate with the updated history.",
             "evidence": [], "required_paths": []}
    with transaction() as db:
        scan = saved_scan(db, seed, status="queued")
        identity = scan.id
    endpoint = f"/api/v1/security/scans/{identity}/assessments/0"
    fresh = {**stale, "verdict": "rejected", "explanation": "The current evidence does not support the proposal."}
    for scan_status, task_status, result, phase, outcome in (
        ("queued", "queued", stale, "queued", "pending"),
        ("running", "running", stale, "checking", "pending"),
        ("running", "completed", fresh, "finished", "rejected"),
        ("partial", "completed", stale, "finished", "uncertain"),
    ):
        with transaction() as db:
            scan = db.get(SecurityScan, identity)
            scan.status = scan_status
            task = {"status": task_status, "proposal": {"title": "Candidate", "path": "app.py"}, "result": result,
                    "stale_history": result == stale, "history_retry": {"after": [1]}}
            scan.progress = {**scan.progress, "tasks": {"assessment:0": task}}
        response = client.get(endpoint)
        assert response.status_code == 200, response.text
        item = response.json()
        assert (item["status"], item["progress_phase"], item["outcome"]) == (task_status, phase, outcome)
        assert item["result"] == (None if outcome == "pending" else result)
        with transaction() as db:
            assert db.get(SecurityScan, identity).progress["tasks"]["assessment:0"] == task


def test_security_assessments_support_legacy_checkpoints_and_do_not_renumber_during_analysis(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed)
        scan.stages = {"analysis": {"status": "running"}, "assessment": {"status": "pending"}}
        scan.coverage = {"inventory": {"a.py": {"code": True}, "b.py": {"code": True}}}
        scan.progress = {"tasks": {"analysis:b.py": {"status": "completed", "result": {"findings": [{"title": "B", "path": "b.py"}]}},
            "analysis:a.py": {"status": "completed", "result": {"findings": [{"title": "A", "path": "a.py"}]}}}, "tokens": 0}
        identity = scan.id
    endpoint = f"/api/v1/security/scans/{identity}/assessments"
    early = [(f"found:{digest('a.py')[:16]}:0", "A"), (f"found:{digest('b.py')[:16]}:0", "B")]
    page = client.get(endpoint).json()
    assert [(row["id"], row["proposal"]["title"]) for row in page["items"]] == early
    assert {(row["status"], row["progress_phase"], row["outcome"]) for row in page["items"]} == {("queued", "found", "pending")}
    assert client.get(f"{endpoint}/{early[1][0]}").json()["proposal"]["title"] == "B"
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.coverage = {"inventory": {"0.py": {"code": True}, **scan.coverage["inventory"]}}
        scan.progress = {**scan.progress, "tasks": {**scan.progress["tasks"], "analysis:0.py": {
            "status": "completed", "result": {"findings": [{"title": "Zero", "path": "0.py"}]}}}}
    rows = client.get(endpoint).json()["items"]
    assert [(row["id"], row["proposal"]["title"]) for row in rows][1:] == early
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.progress = {**scan.progress, "tasks": {**scan.progress["tasks"], "assessment:0": {"status": "completed", "proposal": {"title": "Zero"}}}}
    assert [row["id"] for row in client.get(endpoint).json()["items"]] == ["0"]
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.progress = {**scan.progress, "tasks": {key: value for key, value in scan.progress["tasks"].items() if key != "assessment:0"}}
    with transaction() as db:
        db.get(SecurityScan, identity).status = "partial"
    assert client.get(endpoint).json()["registered_total"] == 0
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.status = "running"
        scan.stages = {"analysis": {"status": "completed"}, "assessment": {"status": "running"}}
        scan.progress = {**scan.progress, "tasks": {**scan.progress["tasks"], "assessment:0": {
            "status": "completed", "result": {"verdict": "rejected", "explanation": "Not supported", "finding_id": None}}}}
    rows = client.get(f"/api/v1/security/scans/{identity}/assessments").json()["items"]
    assert [(row["id"], row["proposal"]["title"], row["outcome"]) for row in rows] == [
        ("0", "Zero", "rejected"), ("1", "A", "pending"), ("2", "B", "pending")]
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.coverage, scan.progress = {}, {"tasks": {"assessment:7": {"status": "failed", "error": "Legacy interrupted result"}}}
    rows = client.get(f"/api/v1/security/scans/{identity}/assessments").json()["items"]
    assert len(rows) == 1 and rows[0]["id"] == "7" and rows[0]["proposal"] == {}


def test_scan_findings_list_checkpointed_fixes_until_the_scan_closes(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed)
        fixed, uncertain, accepted, observed, dismissed, closing, closed = (saved_finding(db, seed, scan) for _ in range(7))
        accepted.state, dismissed.state, closing.state, closed.state = "accepted_risk", "false_positive", "resolved", "resolved"
        closing.issue = {"number": 4, "desired_state": "closed"}
        # A requeued scan can keep a fixed checkpoint for a finding its rerun observed again.
        db.add(SecurityOccurrence(scan_id=scan.id, finding_id=observed.id, outcome="present",
                                  snapshot=security.finding_snapshot(observed)))
        scan.progress = {"tasks": {
            **{f"verification:{row.id}": {"status": "completed", "result": {"verdict": "fixed", "explanation": "Removed"}}
               for row in (fixed, accepted, observed, dismissed, closing, closed)},
            f"verification:{uncertain.id}": {"status": "completed", "result": {"verdict": "uncertain", "explanation": "?"}},
        }, "tokens": 0}
        identity, ids = scan.id, {fixed.id, accepted.id}
    endpoint = f"/api/v1/security/scans/{identity}/findings"
    page = client.get(endpoint).json()
    assert sorted(row["id"] for row in page["items"]) == sorted([fixed.id, accepted.id, observed.id, closing.id])
    assert page["result_counts"] == {"fixing": 3, "new": 1}
    # Fixes keep the recorded state until closing resolves them.
    fixing = client.get(endpoint, params={"outcome": "fixing"}).json()["items"]
    assert {(row["id"], row["state"], row["scan_result"]) for row in fixing} == {
        (fixed.id, "open", "fixing"), (accepted.id, "accepted_risk", "fixing"), (closing.id, "resolved", "fixing")}
    assert [row["id"] for row in client.get(endpoint, params={"state": "resolved"}).json()["items"]] == [closing.id]
    assert client.get(endpoint, params={"resolved": "true"}).json()["total"] == 0
    assert {row["id"] for row in client.get(endpoint, params={"resolved": "false", "outcome": "fixing"}).json()["items"]} == ids | {closing.id}
    detail = client.get(f"/api/v1/security/scans/{identity}").json()
    assert detail["finding_state_counts"] == {"open": 2, "accepted_risk": 1, "resolved": 1}
    assert detail["finding_count"] == 4 and detail["resolved_count"] == 0
    # Reports list saved occurrences only, never the live overlay.
    assert [row["id"] for row in client.get(f"/api/v1/security/scans/{identity}/report/findings").json()["items"]] == [observed.id]
    with transaction() as db:
        assert db.get(SecurityFinding, fixed.id).state == "open"
        db.get(SecurityScan, identity).cancel_requested = True
    assert [row["id"] for row in client.get(endpoint).json()["items"]] == [observed.id]
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.cancel_requested, scan.status, scan.report = False, "partial", {"findings": []}
    assert client.get(endpoint).json()["total"] == 0


def test_personal_scans_require_owner_and_repository_grant(seed, security_github):
    with transaction() as db:
        connection = db.get(type(seed["connection"]), "connection")
        connection.kind, connection.owner_id, connection.auth_status = "chatgpt", 7, "connected"
        body = SecurityScanInput(connection_id="connection", request_key=uid(), concurrency=8)
        with pytest.raises(ValueError, match="retired"):
            security.create_scan(db, seed["repo"], seed["user"], body)
        db.add(ConnectionGrant(connection_id="connection", repository_id=22, automatic=False))
        db.flush()
        with pytest.raises(ValueError, match="retired"):
            security.create_scan(db, seed["repo"], seed["user"], body)
        assert not list(db.scalars(select(SecurityScan)))


@pytest.mark.parametrize(("complete", "current", "resolved"), [(True, True, True), (False, True, False), (True, False, False)])
def test_resolution_requires_complete_current_evidence(seed, security_github, complete, current, resolved):
    with transaction() as db:
        scan = saved_scan(db, seed)
        finding = saved_finding(db, seed, scan)
        scan_id, finding_id = scan.id, finding.id
    security.finish(scan_id, {finding_id: {"verdict": "fixed", "explanation": "Ownership is now checked.", "finding_version": 0}},
                    [] if complete else ["Other source was not analyzed"], freshness(SHA if current else "c" * 40), True)
    with transaction() as db:
        scan, finding = db.get(SecurityScan, scan_id), db.get(SecurityFinding, finding_id)
        assert (finding.state == "resolved") == resolved
        assert scan.grade == ("A" if resolved else "D")
        assert scan.report["commit"] == SHA


def test_scan_verifies_dependency_removal_with_empty_npm_inventory(seed, github_stub, monkeypatch, tmp_path):
    root, (old, head) = scan_repository(tmp_path, {"package.json": "{}", "package-lock.json": "old lockfile"},
                                        {"package-lock.json": '{"lockfileVersion":3,"packages":{"":{}}}'})

    def trivy(item):
        result = security_engine.native.normalize_trivy(item, {"Results": []})
        assert result["targets"] == {}
        return {**result, "metadata": {"database_fresh": True, "scanners": ["vuln"]}}

    use_scan_repository(monkeypatch, root, head, trivy)
    # Mortis Engine analyzes package.json; the dependency check itself sends no request.
    calls = answer_scan(monkeypatch, lambda task, request: {"findings": [], "required_paths": []})
    with transaction() as db:
        prior = saved_scan(db, seed, status="completed")
        finding = saved_finding(db, seed, prior, kind="dependency", path="package-lock.json", source_sha=old, rule_id="CVE-2026-1",
                                package="example", installed_version="1.0.0", fixed_version="1.1.0").id
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid())).id
    perform_security(identity, "test:1")
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "completed", scan.error
        assert scan.grade == "A"
        assert db.get(SecurityFinding, finding).state == "resolved"
    assert {task for task, _ in calls} <= {"analysis"}


@pytest.mark.parametrize("advisory_available", [False, True])
def test_uncertain_dependency_does_not_block_forty_independently_verified_fixes(seed, github_stub, monkeypatch, tmp_path, advisory_available):
    root, (old, head) = scan_repository(tmp_path, {"bun.lock": "original"}, {"bun.lock": "updated"})
    packages = [{"name": f"dependency-{index}", "version": "1.1.0"} for index in range(40)]
    packages.append({"name": "http-cache-semantics", "version": "4.3.0"})
    use_scan_repository(monkeypatch, root, head, lambda item: {"findings": [], "problems": [], "metadata": {"database_fresh": True},
        "targets": {"bun.lock": {"packages": packages}}})
    answer_scan(monkeypatch, lambda task, request: pytest.fail("Dependency verification must not dispatch inference"))
    request = github.request
    lookups, tokens = [], []

    def installation_token(db, installation_id):
        tokens.append(f"installation-{len(tokens)}")
        return tokens[-1]

    def advisory_request(method, path, token, **kwargs):
        if path.startswith("/advisories?"):
            lookups.append(path)
            # The lookup uses a token that was issued for it, not the token of the fetch.
            assert token == tokens[-1] and token != tokens[1]
            return [deepcopy(DEPENDENCY_ADVISORY)] if advisory_available else []
        return request(method, path, token, **kwargs)

    monkeypatch.setattr(github, "installation_token", installation_token)
    monkeypatch.setattr(github, "request", advisory_request)
    with transaction() as db:
        prior = saved_scan(db, seed, status="completed")
        fixed = [saved_finding(db, seed, prior, kind="dependency", path="bun.lock", package=p["name"], source_sha=old,
            rule_id=f"CVE-2026-{index}", installed_version="1.0.0", fixed_version="1.1.0").id for index, p in enumerate(packages[:-1])]
        unknown = saved_finding(db, seed, prior, kind="dependency", title="Disputed cache advisory", path="bun.lock", source_sha=old,
            package="http-cache-semantics", installed_version="4.2.0", fixed_version="", package_type="bun", rule_id="CVE-2026-93748").id
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid())).id
    perform_security(identity, "test:1")
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == ("completed" if advisory_available else "partial"), scan.error
        assert scan.stages["verification"]["status"] == ("completed" if advisory_available else "partial")
        assert scan.stages["verification"]["completed"] == scan.stages["verification"]["total"] == 41
        assert all(db.get(SecurityFinding, key).state == "resolved" for key in fixed)
        assert db.get(SecurityFinding, unknown).state == ("resolved" if advisory_available else "open")
        assert {row["outcome"] for row in scan.report["findings"] if row["finding_id"] in fixed} == {"fixed"}
        if advisory_available:
            assert scan.error is None and scan.report["problems"] == []
            outcome = next(row for row in scan.report["findings"] if row["finding_id"] == unknown)
            assert outcome["verification"]["advisory"]["affected_range"] == "<= 4.2.0"
            assert outcome["verification"]["original_hash"] == digest("original")
            assert outcome["verification"]["current_hash"] == digest("updated")
        else:
            assert "Disputed cache advisory" in scan.error and "bun.lock" in scan.error
            assert "safe version" in scan.error and "Previous findings still require verification" not in scan.error
            assert scan.report["problems"] == [scan.error]
        assert scan.progress["tokens"] == 0
        assert scan.grade == ("A" if advisory_available else "D")
        assert security.summaries(db, [22])[22].state == ("current" if advisory_available else "incomplete")
        assert len(list(db.scalars(select(SecurityActivity).where(SecurityActivity.action == "finding_resolved")))) == (41 if advisory_available else 40)
        markdown = security.markdown_report(scan.report)
        assert "### Fix verification" in markdown and ("affected range" if advisory_available else "safe version") in markdown
    assert len(lookups) == 1


@pytest.mark.parametrize("blocker", ["coverage", "outdated", "branch", "unsupported", "cancelled", "permission", "version", "triage"])
def test_independent_resolution_preserves_global_guards_and_finding_versions(seed, security_github, monkeypatch, blocker):
    with transaction() as db:
        scan = saved_scan(db, seed)
        first, second, unknown = [saved_finding(db, seed, scan) for _ in range(3)]
        identity, ids = scan.id, [row.id for row in (first, second, unknown)]
        verdicts = {key: {"verdict": "fixed" if key != unknown.id else "uncertain", "explanation": "Checked", "finding_version": 0} for key in ids}
        if blocker in {"version", "triage"}:
            first.version += 1
        if blocker == "triage":
            first.state = "false_positive"
        if blocker == "cancelled":
            scan.cancel_requested = True
    fresh = {**freshness("c" * 40 if blocker == "outdated" else SHA), "default_branch": "other" if blocker == "branch" else "main"}
    if blocker == "permission":
        monkeypatch.setattr(github, "authorize_repo", lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("Access revoked")))
        with pytest.raises(ValueError, match="Access revoked"):
            security.finish(identity, verdicts, [], fresh, True)
    else:
        security.finish(identity, verdicts, ["Source coverage incomplete"] if blocker == "coverage" else [], fresh, blocker != "unsupported")
    with transaction() as db:
        assert db.get(SecurityFinding, ids[0]).state == ("false_positive" if blocker == "triage" else "open")
        assert db.get(SecurityFinding, ids[1]).state == ("resolved" if blocker in {"version", "triage"} else "open")
        assert db.get(SecurityFinding, ids[2]).state == "open"
        if blocker not in {"cancelled", "permission"}:
            scan = db.get(SecurityScan, identity)
            assert scan.status == "partial"
            if blocker in {"version", "triage"}:
                assert {row["finding_id"]: row["outcome"] for row in scan.report["findings"]} == {
                    ids[0]: "not_observed", ids[1]: "fixed", ids[2]: "uncertain"}


@pytest.mark.parametrize("condition", ["version", "cancel", "replacement", "job_replaced"])
def test_security_fix_verification_refills_and_keeps_resolution_guards(seed, github_stub, monkeypatch, tmp_path, condition):
    root, (old, head) = scan_repository(tmp_path, {"app.py": "previous\n"}, {"app.py": "current\n"})
    use_scan_repository(monkeypatch, root, head)
    started, release = Event(), Event()

    async def answer(task, request):
        if task == "analysis":
            return {"findings": [], "required_paths": []}
        started.set()
        assert await asyncio.to_thread(release.wait, 10)
        return {"verdict": "fixed", "explanation": "Pinned fix verified", "change_explanation": "The guard was added.",
                "original_issue_present": True, "required_paths": [],
                "evidence": scan_citations(request, ("current", "app.py"), ("original", "app.py"))}

    calls = answer_scan(monkeypatch, answer, tokens=2)
    with transaction() as db:
        prior = saved_scan(db, seed, status="completed")
        finding_ids = [saved_finding(db, seed, prior, source_sha=old).id for _ in range(3)]
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid(), concurrency=4)).id
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(perform_security, identity, "test:1")
        try:
            assert started.wait(10)
            with transaction() as db:
                scan = db.get(SecurityScan, identity)
                if condition == "version":
                    db.get(SecurityFinding, finding_ids[0]).version += 1
                elif condition == "cancel":
                    security.cancel(db, scan)
                elif condition == "replacement":
                    scan.progress = {**scan.progress, "execution": "replacement:2"}
                else:
                    db.get(Job, scan.progress["execution"].rsplit(":", 1)[0]).attempts += 1
        finally:
            release.set()
        worker.result(timeout=10)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        findings = [db.get(SecurityFinding, key).state for key in finding_ids]
        if condition == "version":
            # A finding that changed during its verification stays open; the others close.
            assert scan.status == "partial" and findings == ["open", "resolved", "resolved"], scan.error
            assert [task for task, _ in calls].count("verification") == 3
            return
        # A cancelled scan, or a scan that another execution took over, closes nothing and records nothing.
        assert set(findings) == {"open"}
        assert scan.status == ("cancelled" if condition == "cancel" else "running")
        assert not db.scalar(select(SecurityOccurrence.id).where(SecurityOccurrence.scan_id == identity))
        if condition == "replacement":
            assert scan.progress["execution"] == "replacement:2"


def test_summaries_separate_current_grade_coverage_and_freshness(seed):
    with transaction() as db:
        prior = saved_scan(db, seed, "completed", grade="A", finished_at=now() - timedelta(minutes=5))
        prior.created_at = now() - timedelta(minutes=5)
        latest = saved_scan(db, seed, "partial")
        latest.progress = {"freshness": freshness()}
        saved_finding(db, seed, latest, severity="critical")
        summary = security.summaries(db, [22])[22]
        assert summary.grade == "F" and summary.state == "incomplete"
        assert summary.coverage == "incomplete" and summary.freshness == "current"
        assert prior.grade == "A"
        assert summary.counts == {"critical": 1}
        latest.progress = {"freshness": freshness("c" * 40)}
        summary = security.summaries(db, [22])[22]
        assert summary.state == summary.freshness == "outdated"
        assert summary.grade == "F" and summary.coverage == "incomplete"
        latest.progress = {"freshness": {"checked_at": now().isoformat(), "error": "Unavailable"}}
        summary = security.summaries(db, [22])[22]
        assert summary.state == summary.freshness == "unavailable"
        assert summary.grade == "F" and summary.coverage == "incomplete"


@pytest.mark.parametrize("scan_status", ["completed", "partial", "running", "failed", "cancelled"])
@pytest.mark.parametrize("fresh_state", ["current", "outdated", "unavailable"])
def test_triage_updates_live_grades_without_changing_scan_history_or_coverage(seed, security_github, client, monkeypatch, scan_status, fresh_state):
    monkeypatch.setattr(github, "visible_repositories", lambda db, user: list(db.scalars(select(Repository))))
    with transaction() as db:
        scan = saved_scan(db, seed, "completed", grade="F", finished_at=now())
        critical = saved_finding(db, seed, scan, severity="critical")
        accepted = saved_finding(db, seed, scan, severity="high", state="accepted_risk")
        saved_finding(db, seed, scan, severity="critical", state="resolved")
        for finding in (critical, accepted):
            db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
        scan.report = security.report_data(db, scan, [])
        report = deepcopy(scan.report)
        latest = scan if scan_status == "completed" else saved_scan(db, seed, scan_status)
        latest.progress = {"freshness": freshness(OLD if fresh_state == "outdated" else SHA)}
        if fresh_state == "unavailable":
            latest.progress["freshness"]["checked_at"] = (now() - timedelta(minutes=11)).isoformat()
        scan_id, critical_id, accepted_id = scan.id, critical.id, accepted.id
    current_states = {critical_id: "open", accepted_id: "accepted_risk"}
    expected_coverage = "complete" if scan_status == "completed" else "incomplete"
    for identity, state, version, grade in [
        (critical_id, "false_positive", 0, "D"),
        (accepted_id, "false_positive", 0, "A"),
        (critical_id, "open", 1, "F"),
        (critical_id, "accepted_risk", 2, "F"),
    ]:
        response = client.patch(f"/api/v1/security/findings/{identity}", json={"state": state, "reason": "Reviewed the source evidence", "version": version})
        assert response.status_code == 200
        assert response.json()["state"] == state
        summary = client.get("/api/v1/security/repositories/22").json()["summary"]
        assert summary["grade"] == grade
        assert summary["coverage"] == expected_coverage and summary["freshness"] == fresh_state
        assert summary["grade_scan_id"] == scan_id
        assert summary["state"] == (fresh_state if fresh_state != "current" else "current" if scan_status == "completed" else "incomplete")
        overview = client.get("/api/v1/security/repositories", params={"grade": grade}).json()
        assert overview["total"] == overview["grade_counts"][grade] == 1
        assert overview["items"][0]["summary"] == summary
        assert client.get("/api/v1/repositories").json()[0]["security"] == summary
        current_states[identity] = state
        detail = client.get(f"/api/v1/security/scans/{scan_id}").json()
        assert detail["finding_state_counts"] == {"open": 1, "accepted_risk": 1}
        repository = client.get("/api/v1/security/repositories/22").json()
        assert repository["finding_state_counts"] == {**{value: list(current_states.values()).count(value) for value in set(current_states.values())}, "resolved": 1}
        saved = detail["scan"]
        assert saved["grade"] == saved["report"]["grade"] == "F"
        assert client.get(f"/api/v1/security/scans/{scan_id}/report").json() == report
    with transaction() as db:
        assert not db.scalar(select(SecurityActivity.id).where(SecurityActivity.action == "finding_resolved"))


def test_live_grade_stays_unrated_without_report_or_with_unknown_severity(seed):
    with transaction() as db:
        assert security.summaries(db, [22])[22].grade is None
        scan = saved_scan(db, seed, "running")
        finding = saved_finding(db, seed, scan, severity="critical")
        assert security.summaries(db, [22])[22].grade is None
        scan.status, scan.grade = "completed", "F"
        finding.severity = "unknown"
        assert security.summaries(db, [22])[22].grade is None
        finding.state = "false_positive"
        assert security.summaries(db, [22])[22].grade == "A"


def test_finished_partial_report_is_graded_without_claiming_complete_coverage(seed, security_github):
    with transaction() as db:
        scan = saved_scan(db, seed)
        saved_finding(db, seed, scan, severity="high")
        identity = scan.id
    security.finish(identity, {}, ["Source analysis could not be validated: docker-compose.yml."], freshness(), True)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.grade == scan.report["grade"] == "D"
        assert scan.status == scan.report["status"] == "partial"
        assert scan.stages["report"]["status"] == "completed"
        assert "docker-compose.yml" in scan.error
        summary = security.summaries(db, [22])[22]
        assert summary.grade == "D" and summary.state == "incomplete"
        assert summary.grade_scan_id == summary.latest_scan_id == identity


@pytest.mark.parametrize("task", ["analysis", "assessment"])
def test_legacy_citation_failure_explains_mismatch_without_rewriting_saved_evidence(seed, task):
    error = ("Proposed finding" if task == "assessment" else "Source analysis") + " could not be validated: docker-compose.yml."
    with transaction() as db:
        scan = saved_scan(db, seed, "partial", error=error)
        scan.report = {"problems": [error]}
        key = "assessment:2" if task == "assessment" else "analysis:docker-compose.yml"
        scan.progress = {"tasks": {key: {"status": "failed", "error": "Invalid citation", "proposal": {"path": "docker-compose.yml"},
            "validation_feedback": {"quote": "synthetic", "reason": "quote is not verbatim text within the cited source lines"}}}}
        public = security.public_scan(scan)
        assert public.error.startswith("AI citation mismatch in docker-compose.yml:")
        assert public.report["problems"] == [public.error]
        assert scan.error == error and scan.report["problems"] == [error]


@pytest.mark.parametrize("task", ["analysis", "assessment"])
@pytest.mark.parametrize("origin", [None, "gateway_incomplete", "ocr_mismatch", "unavailable"])
def test_delivery_failure_names_the_completion_contract_without_rewriting_history(seed, task, origin):
    path = "src/scriptSchemaValidator.ts"
    error = ("Proposed finding" if task == "assessment" else "Source analysis") + f" could not be validated: {path}."
    feedback = {"kind": "delivery", "reason": "task_done did not include the required DONE state and result object."}
    if origin:
        feedback["transport"] = {"origin": origin}
    with transaction() as db:
        scan = saved_scan(db, seed, "partial", error=error)
        scan.report = {"problems": [error]}
        key = "assessment:82" if task == "assessment" else "analysis:" + path
        scan.progress = {"tasks": {key: {"status": "failed", "proposal": {"path": path}, "validation_feedback": feedback}}}
        public = security.public_scan(scan)
        assert public.error == security.validation_problem(path, feedback, task=task)
        expected = f"AI result delivery failed for {path}: {feedback['reason']}"
        if origin:
            expected += " " + security.result_diagnostics.explanation(feedback["transport"])
        assert public.error == expected
        assert public.report["problems"] == [public.error]
        assert scan.error == error and scan.status == "partial" and scan.report["problems"] == [error]


def test_finding_recurrence_reuses_identity_and_invalidates_rotation(seed):
    with transaction() as db:
        scan = saved_scan(db, seed)
        finding = saved_finding(db, seed, scan, kind="secret", state="resolved")
        finding.rotation = {"identity": "old"}
        finding.issue = {"number": 9, "closed_by_app": True}
        evidence = {**finding.evidence, "source_sha": SHA}
        found = security.observe(db, scan, evidence)
        assert found.id == finding.id and found.state == "open" and found.rotation is None
        assert found.issue["desired_state"] == "open"
        assert found.issue["intent_version"] == found.version


def test_reworded_or_renamed_confirmed_finding_updates_canonical_location_without_duplication(seed):
    with transaction() as db:
        scan = saved_scan(db, seed)
        finding = saved_finding(db, seed, scan)
        found = security.observe(db, scan, {**finding.evidence, "path": "renamed.py", "title": "Ownership guard missing"}, finding.id)
        assert found.id == finding.id and found.path == "renamed.py" and found.title == "Ownership guard missing"
        assert len(list(db.scalars(select(SecurityFinding)))) == 1


def test_reports_preserve_snapshots_after_triage(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed, "completed")
        finding = saved_finding(db, seed, scan)
        db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
        scan.report = security.report_data(db, scan, [])
        scan_id, finding_id = scan.id, finding.id
    assert client.patch(f"/api/v1/security/findings/{finding_id}", json={"state": "false_positive", "reason": "Protected by middleware", "version": 0}).status_code == 200
    report = client.get(f"/api/v1/security/scans/{scan_id}/report").json()
    assert report["findings"][0]["state"] == "open"
    assert client.get(f"/api/v1/security/scans/{scan_id}/report?format=markdown").headers["content-type"].startswith("text/markdown")
    assert client.get(f"/api/v1/security/findings/{finding_id}").json()["finding"]["state"] == "false_positive"


@pytest.mark.parametrize(("current", "fixed", "safe"), [
    ("1.2.4", "1.2.3", True), ("1.2.2", "1.2.3", False), ("1.1.0", "1.0.7, 1.1.4", False),
    ("1.0.8", "1.0.7, 1.1.4", True), ("2.0.0", "1.0.7, 1.1.4", True),
    ("1.2.3-rc.1", "1.2.3", False), ("1!2.0", "1!2.0", True), ("1.0", "", False),
])


def test_dependency_resolution_does_not_guess_version_schemes(current, fixed, safe):
    assert security.safe_dependency_version(current, fixed) == safe


@pytest.mark.parametrize("case", ["valid", "other_package", "affected", "mixed", "prerelease", "original_unaffected",
    "complex_range", "missing_range", "wrong_package", "wrong_cve", "withdrawn", "unreviewed", "wrong_url",
    "missing_updated", "wrong_ecosystem", "unsupported_ecosystem", "malformed", "multiple", "short_version", "v_prefix", "leading_zero"])


def test_dependency_advisory_range_requires_current_matching_reviewed_evidence(monkeypatch, case):
    evidence = {"package_type": "bun", "rule_id": "CVE-2026-93748", "package": "http-cache-semantics", "installed_version": "4.2.0"}
    advisory = deepcopy(DEPENDENCY_ADVISORY)
    packages = [{"name": evidence["package"], "version": "4.3.0"}]
    entry = advisory["vulnerabilities"][0]
    if case == "other_package":
        evidence["package"] = entry["package"]["name"] = packages[0]["name"] = "another-dependency"
    if case == "affected":
        packages[0]["version"] = "4.1.0"
    if case == "mixed":
        packages.append({"name": evidence["package"], "version": "4.2.0"})
    if case == "prerelease":
        packages[0]["version"] = "4.3.0-rc.1"
    if case in {"short_version", "v_prefix", "leading_zero"}:
        packages[0]["version"] = {"short_version": "4.3", "v_prefix": "v4.3.0", "leading_zero": "04.3.0"}[case]
    if case == "original_unaffected":
        evidence["installed_version"] = "4.3.0"
    if case in {"complex_range", "missing_range"}:
        entry["vulnerable_version_range"] = ">= 1.0.0, < 4.2.0 || >= 4.3.0" if case == "complex_range" else None
    if case == "wrong_package":
        entry["package"]["name"] = "different-package"
    if case == "wrong_cve":
        advisory["cve_id"] = "CVE-2026-12345"
    if case == "withdrawn":
        advisory["withdrawn_at"] = "2026-10-03T00:00:00Z"
    if case == "unreviewed":
        advisory["type"] = "unreviewed"
    if case == "wrong_url":
        advisory["html_url"] = "https://untrusted.example/advisory"
    if case == "missing_updated":
        advisory.pop("updated_at")
    if case == "wrong_ecosystem":
        entry["package"]["ecosystem"] = "pip"
    if case == "unsupported_ecosystem":
        evidence["package_type"] = "pip"
    response = {} if case == "malformed" else [advisory, advisory] if case == "multiple" else [advisory]
    calls = []

    def request(method, path, token):
        calls.append((method, path, token))
        return response

    monkeypatch.setattr(github, "request", request)
    cache = {}
    proof = security.dependency_advisory(evidence, packages, lambda: "token", lambda: False, cache)
    assert bool(proof) == (case in {"valid", "other_package"})
    if proof:
        assert proof["affected_range"] == "<= 4.2.0" and proof["current_versions"] == ["4.3.0"]
        assert proof["url"] == advisory["html_url"] and proof["updated_at"] == advisory["updated_at"]
        assert security.dependency_advisory(evidence, packages, lambda: "token", lambda: False, cache) == proof
    assert len(calls) == (0 if case == "unsupported_ecosystem" else 1)


@pytest.mark.parametrize("failure", ["network", "cancel_before", "cancel_after", "timeout"])
def test_dependency_advisory_lookup_stops_safely_without_manufacturing_a_fix(monkeypatch, failure):
    evidence = {"package_type": "bun", "rule_id": "CVE-2026-93748", "package": "http-cache-semantics", "installed_version": "4.2.0"}
    calls = []

    def request(*args):
        calls.append(1)
        if failure == "network":
            raise github.GitHubError(503, "Unavailable")
        return []

    def stopped():
        if failure == "timeout":
            raise TimeoutError("Deadline reached")
        return failure == "cancel_before" or failure == "cancel_after" and bool(calls)

    monkeypatch.setattr(github, "request", request)
    error = ValueError if failure == "network" else TimeoutError if failure == "timeout" else security.ReviewStopped
    with pytest.raises(error):
        security.dependency_advisory(evidence, [{"name": evidence["package"], "version": "4.3.0"}], lambda: "token", stopped, {})
    assert len(calls) == int(failure in {"network", "cancel_after"})


def test_security_citations_require_exact_supplied_source():
    evidence = [{"revision": "current", "path": "app.py", "start_line": 1, "end_line": 1, "quote": "unsafe"}]
    assert security_engine.validate_citations(evidence, {"current": {"app.py": "unsafe\n"}}) == {"current"}
    with pytest.raises(ValueError):
        security_engine.validate_citations(evidence, {"current": {"app.py": "safe\n"}})


@pytest.mark.parametrize("value", [0, 9, 1.5, True, "4"])
def test_security_concurrency_is_validated_at_the_api_boundary(seed, security_github, client, value):
    response = client.post("/api/v1/security/repositories/22/scans", json={
        "connection_id": "connection", "request_key": uid(), "concurrency": value})
    assert response.status_code == 422


@pytest.mark.parametrize("failure", ["citation", "history_selection"])
def test_invalid_assessment_preserves_other_confirmed_findings(seed, github_stub, monkeypatch, tmp_path, failure):
    root, (head,) = scan_repository(tmp_path, {"app.py": "unsafe\n"})
    use_scan_repository(monkeypatch, root, head)

    def answer(task, request):
        if task == "analysis":
            return {"findings": [scan_proposal("app.py", title="Invalid candidate", severity="low"),
                                 scan_proposal("app.py", title="Synthetic defect", severity="low")], "required_paths": []}
        result = {"verdict": "confirmed", "finding_id": None, "explanation": "Confirmed", "required_paths": [],
                  "evidence": scan_citations(request, ("current", "app.py"))}
        if scan_metadata(request)["proposal"]["title"] == "Invalid candidate":
            # The model selects an earlier finding or a source that the request did not supply.
            result.update({"finding_id": "history_999"} if failure == "history_selection" else
                          {"evidence": [{"source_id": "source_9", "start_line": 1, "end_line": 1}]})
        return result

    answer_scan(monkeypatch, answer, tokens=12)
    with transaction() as db:
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(connection_id="connection", request_key=uid())).id
    perform_security(identity, "test:1")
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "partial" and scan.grade == "B", scan.error
        # One analysis, the rejected assessment with its one correction, and the valid assessment.
        assert scan.progress["tokens"] == 48
        assert scan.stages["assessment"]["completed"] == scan.stages["assessment"]["failed"] == 1
        assert scan.stages["assessment"]["status"] == "partial"
        assert scan.stages["verification"]["status"] == "completed"
        assert scan.progress["tasks"]["assessment:0"]["status"] == "failed" and scan.progress["tasks"]["assessment:0"]["error"]
        assert db.scalar(select(SecurityFinding.title)) == "Synthetic defect"
        assert len(scan.report["findings"]) == 1


@pytest.mark.parametrize("relationship", ["rename", "requested_source", "fix_evidence", "incomplete_trivy"])
def test_partial_assessment_closes_only_independent_fixes(seed, github_stub, monkeypatch, tmp_path, relationship):
    related_path = "old.py" if relationship == "rename" else "dependent.py"
    candidate = "A candidate file with enough text for Git to detect its rename.\n"
    first = {"dependent.py": "dependent first\n", "independent.py": "independent first\n",
             **({"old.py": candidate} if relationship == "rename" else {})}
    second = {"dependent.py": "dependent second\n", "independent.py": "independent second\n", "candidate.py": candidate,
              **({"old.py": None} if relationship == "rename" else {})}
    root, (old, head) = scan_repository(tmp_path, first, second)
    use_scan_repository(monkeypatch, root, head, lambda item: {"findings": [], "targets": {},
        "problems": ["Coverage incomplete"] if relationship == "incomplete_trivy" else [], "metadata": {}})

    def answer(task, request):
        metadata = scan_metadata(request)
        if task == "analysis":
            return {"findings": [scan_proposal("candidate.py", title="Pending candidate", severity="low")]
                    if metadata["assigned_path"] == "candidate.py" else [], "required_paths": []}
        supplied = {(source["revision"], source["path"]) for source in metadata["citation_sources"].values()}
        if task == "assessment":
            # The model can ask for the source of the related finding and stay uncertain without a citation of it.
            ask_source = relationship == "requested_source" and ("current", related_path) not in supplied
            return {"verdict": "uncertain", "finding_id": None, "explanation": "Still needs evaluation",
                    "required_paths": [related_path] if ask_source else [],
                    "evidence": scan_citations(request, ("current", "candidate.py"))}
        wanted = [pair for pair in supplied if pair[1] != "candidate.py" or relationship == "rename"]
        if relationship == "fix_evidence" and metadata["finding"]["path"] == related_path:
            if ("current", "candidate.py") not in supplied:
                return {"verdict": "uncertain", "explanation": "More source is needed", "change_explanation": "",
                        "original_issue_present": True, "evidence": [], "required_paths": ["candidate.py"]}
            wanted.append(("current", "candidate.py"))
        return {"verdict": "fixed", "explanation": "Correction verified", "change_explanation": "The defect was removed.",
                "original_issue_present": True, "required_paths": [], "evidence": scan_citations(request, *sorted(wanted))}

    answer_scan(monkeypatch, answer)
    with transaction() as db:
        prior = saved_scan(db, seed, status="completed")
        related = saved_finding(db, seed, prior, path=related_path, source_sha=old).id
        independent = saved_finding(db, seed, prior, path="independent.py", source_sha=old).id
        scan_id = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid())).id
    perform_security(scan_id, "test:1")

    with transaction() as db:
        scan = db.get(SecurityScan, scan_id)
        blocked = relationship == "incomplete_trivy"
        assert scan.status == scan.report["status"] == ("partial" if blocked else "completed"), scan.error
        assert scan.stages["assessment"]["status"] == "completed"
        assert scan.stages["verification"]["completed"] == 2
        assert scan.report["unsettled_candidates"][0]["proposal"]["path"] == "candidate.py"
        # The unsettled candidate blocks only the finding that it relates to; a coverage problem blocks every closure.
        assert db.get(SecurityFinding, related).state == "open"
        assert db.get(SecurityFinding, independent).state == ("open" if blocked else "resolved")
        assert {row["finding_id"]: row["outcome"] for row in scan.report["findings"]} == {
            related: "not_observed", independent: "not_observed" if blocked else "fixed",
        }
        assert next(row for row in scan.report["findings"] if row["finding_id"] == related)["verification"]["verdict"] == "fixed"


@pytest.mark.parametrize(("earlier_error", "assessment_result", "verification_result"), [
    (None, "rejected", "still_present"),
    ("analysis", "rejected", "still_present"),
    ("analysis", "uncertain", "still_present"),
    ("trivy", "rejected", "still_present"),
    (None, "uncertain", "still_present"),
    (None, "error", "still_present"),
    ("analysis", "rejected", "uncertain"),
    (None, "rejected", "error"),
])
def test_security_stage_status_only_reflects_its_own_results(
    seed, github_stub, monkeypatch, tmp_path, earlier_error, assessment_result, verification_result,
):
    root, (old, head) = scan_repository(tmp_path, {"app.py": "unsafe\n"}, {"app.py": "unsafe\nchanged\n", "bad.py": "unsafe\n"})
    use_scan_repository(monkeypatch, root, head, lambda item: {"findings": [], "targets": {},
        "problems": ["Dependency scan incomplete"] if earlier_error == "trivy" else [], "metadata": {}})
    invalid = [{"source_id": "source_9", "start_line": 1, "end_line": 1}]

    def answer(task, request):
        metadata = scan_metadata(request)
        if task == "analysis":
            if metadata["assigned_path"] == "bad.py":
                return {"findings": [{**scan_proposal("bad.py"), "evidence": invalid}] if earlier_error == "analysis" else [],
                        "required_paths": []}
            return {"findings": [scan_proposal("app.py", title="Synthetic defect", severity="low")], "required_paths": []}
        verdict = assessment_result if task == "assessment" else verification_result
        evidence = invalid if verdict == "error" else scan_citations(request, ("current", "app.py"))
        if task == "assessment":
            return {"verdict": "rejected" if verdict == "error" else verdict, "finding_id": None, "explanation": "Checked",
                    "evidence": evidence, "required_paths": []}
        return {"verdict": "still_present" if verdict == "error" else verdict, "explanation": "Checked", "change_explanation": "",
                "original_issue_present": True, "evidence": evidence, "required_paths": []}

    answer_scan(monkeypatch, answer, tokens=12)
    with transaction() as db:
        finding_id = saved_finding(db, seed, saved_scan(db, seed, status="completed"), source_sha=old).id
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid())).id
    perform_security(identity, "test:1")
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        partial = bool(earlier_error or assessment_result == "error" or verification_result != "still_present")
        assert scan.status == ("partial" if partial else "completed"), scan.error
        assert scan.stages["assessment"]["total"] == 1
        assert scan.stages["assessment"]["status"] == ("partial" if assessment_result == "error" else "completed")
        if earlier_error == "analysis" and assessment_result == "uncertain":
            assert scan.progress["tasks"]["analysis:bad.py"]["status"] == "failed"
            assert len(scan.report["unsettled_candidates"]) == 1
        assert scan.stages["verification"]["status"] == ("completed" if verification_result == "still_present" else "partial")
        assert scan.stages["verification"]["completed"] == scan.stages["verification"]["total"] == 1
        assert bool(scan.error) == bool(scan.report["problems"]) == partial
        assert scan.stages["report"]["status"] == "completed" and scan.grade == "D"
        assert db.get(SecurityFinding, finding_id).state == "open"


@pytest.mark.parametrize(("change", "status"), [
    ("model", "completed"), ("api_key", "cancelled"), ("base_url", "cancelled"), ("options", "cancelled")])
def test_only_a_new_default_model_keeps_a_running_scan(seed, github_stub, monkeypatch, tmp_path, change, status):
    root, (head,) = scan_repository(tmp_path, {"app.py": "safe\n"})
    use_scan_repository(monkeypatch, root, head)

    def answer(task, request):
        edit_connection(monkeypatch, change)
        return {"findings": [], "required_paths": []}

    requests = answer_scan(monkeypatch, answer)
    with transaction() as db:
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid())).id
    perform_security(identity, "test:1")
    assert requests  # The connection changed while the scan was running.
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == status, scan.error


@pytest.mark.parametrize("change", ["extra_body", "retry_codes", "model", "base_url", "timeout_seconds", "token_budget", "language"])
def test_security_timeout_retry_still_rejects_other_configuration_changes(seed, security_github, change):
    with transaction() as db:
        parent = security.create_scan(db, seed["repo"], seed["user"],
            SecurityScanInput(connection_id="connection", request_key=uid()))
        parent.status = "failed"
        original = deepcopy(parent.config)
        connection = db.get(Connection, "connection")
        connection.options = {**connection.options, "timeout_sec": 900}
        body = {"connection_id": "connection", "request_key": uid()}
        if change in {"extra_body", "retry_codes"}:
            connection.options = {**connection.options, change: {"temperature": 0} if change == "extra_body" else [429]}
        elif change in {"model", "base_url"}:
            setattr(connection, change, "different-model" if change == "model" else "https://other.example.com/v1")
        elif change == "language":
            seed["repo"].settings = {**seed["repo"].settings, "language": "Spanish"}
        else:
            body[change] = 60 if change == "timeout_seconds" else 1000
        with pytest.raises(HTTPException, match="Retry must use the original"):
            security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(**body), parent=parent)
        assert parent.config == original


@pytest.mark.parametrize("revision", ["original", "current"])
@pytest.mark.parametrize("trailing_newline", [False, True])
def test_security_citations_reanchor_only_unchanged_unique_source_text(revision, trailing_newline):
    source = "def list_installations(db, user):\n    remote = {}\n    visible = user_installations(db, user)\n    results = {}\n"
    quote = "    remote = {}\n    visible = user_installations(db, user)\n    results = {}" + ("\n" if trailing_newline else "")
    citation = {"revision": revision, "path": "app.py", "start_line": 1, "end_line": 3, "quote": quote}
    assert security_engine.validate_citations([citation], {revision: {"app.py": source}}) == {revision}
    assert citation["start_line"] == 2 and citation["end_line"] == 4 and citation["quote"] == quote


@pytest.mark.parametrize("revision", ["original", "current"])
@pytest.mark.parametrize(("claimed", "expected"), [(75, 74), (56, 55), (34, 33), (44, None)])
def test_security_recovers_repeated_exact_quotes_only_at_a_unique_nearest_line(revision, claimed, expected):
    lines = ["# filler"] * 91
    for number in (33, 55, 74):
        lines[number - 1:number + 1] = ["    volumes:", "      - .:/app"]
    source = "\n".join(lines)
    quote = "    volumes:\n      - .:/app"
    citation = {"revision": revision, "path": "docker-compose.yml", "start_line": claimed, "end_line": claimed + 1, "quote": quote}
    if expected is None:
        with pytest.raises(security_engine.verification.ResultValidationError):
            security_engine.validate_citations([citation], {revision: {"docker-compose.yml": source}})
        assert citation["start_line"] == claimed
    else:
        assert security_engine.validate_citations([citation], {revision: {"docker-compose.yml": source}}) == {revision}
        assert citation["start_line"] == expected and citation["end_line"] == expected + 1
    assert citation["quote"] == quote


def test_security_recovers_multiple_exact_matches_on_the_same_source_line():
    citation = {"revision": "current", "path": "app.py", "start_line": 2, "end_line": 2, "quote": "safe"}
    assert security_engine.validate_citations([citation], {"current": {"app.py": "safe safe\nother"}}) == {"current"}
    assert citation["start_line"] == citation["end_line"] == 1


@pytest.mark.parametrize("quote", ["invented", "safe", 'value = \\"synthetic\\"', "safe\n...\nsafe"])
def test_security_citations_never_reanchor_invented_escaped_or_ambiguous_quotes(quote):
    citation = {"revision": "current", "path": "app.py", "start_line": 2, "end_line": 2, "quote": quote}
    with pytest.raises(security_engine.verification.ResultValidationError):
        security_engine.validate_citations([citation], {"current": {"app.py": 'safe\nvalue = "synthetic"\nsafe'}})
    assert citation["start_line"] == citation["end_line"] == 2


@pytest.mark.parametrize("case", SCAN_CITATIONS, ids=lambda case: case["task"])
@pytest.mark.parametrize("revision", ["original", "current"])
def test_legacy_citation_validation_keeps_recorded_nonverbatim_quotes_invalid(case, revision):
    citation = {**case["citation"], "revision": revision}
    source = "\n" * (citation["start_line"] - 1) + case["source_lines"]
    with pytest.raises(security_engine.verification.ResultValidationError):
        security_engine.validate_citations([citation], {revision: {citation["path"]: source}})
    assert citation == {**case["citation"], "revision": revision}


@pytest.mark.parametrize(("source", "quote", "path"), [
    ('if a:\n    if b:\n        allow()\n    deny()\n', 'if a:\n    if b:\n        allow()\n        deny()', "app.py"),
    ('message = """first\n    allowed\nlast"""\n', 'message = """first\n allowed\nlast"""', "app.py"),
    ('message = f"""first\n    {value}\nlast"""\n', 'message = f"""first\n {value}\nlast"""', "app.py"),
    ('value = " allowed"\n', '    value = "allowed"', "app.py"),
    ('value = 150\n', '    value = 151', "app.py"),
    ('if a:\n    allow()\n', 'if not a:\n    allow()', "app.py"),
    ('if a:\n    allow()  # authenticated\n', 'if a:\n        allow()  # unauthenticated', "app.py"),
    ('value = "quoted"\n', '    value = \\"quoted\\"', "app.py"),
    ('    elif allowed:\n        run()\n', 'elif allowed:\n    run()', "app.py"),
    ('    a:\n        b: true\n', 'a:\n    b: true', "config.yml"),
    ('{\n  "a": "b"\n}\n', '{\n"a": "b"\n}', "config.json"),
    ('value = "' + "x" * 19990 + '"\n', '    value = "' + "x" * 19990 + '"', "app.py"),
], ids=["block-structure", "multiline-string", "f-string", "string-value", "number", "condition", "comment", "escaping",
        "invalid-fragment", "yaml", "json", "source-limit"])


def test_legacy_citation_validation_rejects_changed_code_literals_comments_and_formatting(source, quote, path):
    citation = {"revision": "current", "path": path, "start_line": 1, "end_line": len(source.splitlines()), "quote": quote}
    original = citation.copy()
    with pytest.raises(security_engine.verification.ResultValidationError):
        security_engine.validate_citations([citation], {"current": {path: source}})
    assert citation == original


@pytest.mark.parametrize("concurrency", [1, 2])
@pytest.mark.parametrize("uncertain", [False, True])
def test_security_scan_persists_selected_citations_and_preserves_uncertain_and_rejected_results(
    seed, github_stub, tmp_path, monkeypatch, concurrency, uncertain,
):
    cases = {case["citation"]["path"]: case for case in SCAN_CITATIONS}
    root, (head,) = scan_repository(tmp_path, {
        path: "\n" * (case["citation"]["start_line"] - 1) + case["source_lines"] + "\n" for path, case in cases.items()})
    use_scan_repository(monkeypatch, root, head)

    def answer(task, request):
        metadata = scan_metadata(request)
        path = metadata.get("assigned_path") or metadata["proposal"]["path"]
        citation = cases[path]["citation"]
        selected = {**scan_citations(request, ("current", path))[0], "start_line": citation["start_line"], "end_line": citation["end_line"]}
        if task == "analysis":
            return {"findings": [{**scan_proposal(path, severity="low"), "evidence": [selected]}], "required_paths": []}
        return {"verdict": "rejected" if cases[path].get("verdict") == "rejected" else
                "uncertain" if uncertain and cases[path].get("verdict") == "uncertain" else "confirmed",
                "finding_id": None, "explanation": "Checked", "evidence": [selected], "required_paths": []}

    calls = answer_scan(monkeypatch, answer, tokens=7)
    with transaction() as db:
        identity = security.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid(), concurrency=concurrency)).id
    perform_security(identity, "test:1")
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "completed", scan.error
        assert scan.report["problems"] == []
        assert scan.grade == "B"
        assert all(scan.stages[name]["status"] == "completed" for name in security.STAGES)
        assert scan.stages["assessment"]["completed"] == 3 and scan.stages["assessment"]["failed"] == 0
        assert len(calls) == 6 and scan.progress["tokens"] == 42
        assert len(scan.report["findings"]) == (1 if uncertain else 2)
        assert len(scan.report["unsettled_candidates"]) == int(uncertain)
        if uncertain:
            assert scan.report["unsettled_candidates"][0]["assessment"]["verdict"] == "uncertain"
        for finding in scan.report["findings"]:
            assert finding["evidence"]["evidence"][0]["quote"] == cases[finding["path"]]["source_lines"]
        rejected = next(task for key, task in scan.progress["tasks"].items() if key.startswith("assessment:") and task["proposal"]["path"] == "frontend/src/reviews.tsx")
        assert rejected["status"] == "completed" and rejected["result"]["verdict"] == "rejected"


def test_github_issue_creation_is_explicit_and_reconciles_unknown_delivery(seed, security_github, monkeypatch, client):
    security_github["private"] = False
    with transaction() as db:
        db.get(Repository, 22).private = False
        scan = saved_scan(db, seed)
        finding = saved_finding(db, seed, scan)
        identity = finding.id
    draft = client.get(f"/api/v1/security/findings/{identity}/github-issue").json()
    assert draft["public"] is True
    approved = client.post(f"/api/v1/security/findings/{identity}/github-issue", json={"title": draft["title"], "body": draft["body"], "version": 0, "public": True})
    assert approved.status_code == 202
    posted = []

    def request(method, path, token, **kwargs):
        assert method == "POST" and path.endswith("/issues")
        posted.append(kwargs["json"])
        raise github.GitHubError(503, "Unknown outcome")

    monkeypatch.setattr(github, "request", request)
    security_issues.publish(identity)
    assert len(posted) == 1
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: [])
    security_issues.sync(identity)
    with transaction() as db:
        issue = db.get(SecurityFinding, identity).issue
        assert issue["started"] is True and issue["sync_status"] == "uncertain"
    path = f"/api/v1/security/findings/{identity}/github-issue"
    recovery_preview = client.get(path)
    assert recovery_preview.status_code == 200
    assert recovery_preview.json()["recovery_token"] == issue["attempt_id"]
    assert client.post(path, json={"title": "Another issue", "body": draft["body"], "version": 0, "public": True}).status_code == 409
    assert client.post(path + "/sync").status_code == 202
    security_issues.sync(identity)
    assert len(posted) == 1
    remote = {"id": 99, "node_id": "issue-node", "number": 9, "state": "open",
              "html_url": "https://github.com/team/project/issues/9", "repository_url": "https://api.github.com/repos/team/project",
              "user": {"login": "mortis-test[bot]", "type": "Bot"}, "body": posted[0]["body"]}
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: [remote])
    security_issues.publish(identity)
    security_issues.publish(identity)
    assert len(posted) == 1
    with transaction() as db:
        assert db.get(SecurityFinding, identity).issue["number"] == 9


def test_issue_permission_upgrade_is_actionable(monkeypatch):
    monkeypatch.setattr(github, "request", lambda *args, **kwargs: {"token": "test", "permissions": {"issues": "read"}})
    with pytest.raises(github.GitHubError, match="Issues: Read and write"):
        github.installation_token_from_jwt("jwt", 10, issues=True)


@pytest.mark.parametrize("remote_appears", [False, True])
def test_issue_recovery_requires_current_explicit_approval_and_reconciles_first(seed, security_github, monkeypatch, client, remote_appears):
    with transaction() as db:
        finding_id = saved_finding(db, seed, saved_scan(db, seed)).id
    path = f"/api/v1/security/findings/{finding_id}/github-issue"
    draft = client.get(path).json()
    body = {key: draft[key] for key in ("title", "body", "version", "public")}
    original = client.post(path, json=body).json()["issue"]
    with transaction() as db:
        finding = db.get(SecurityFinding, finding_id)
        finding.issue = {**finding.issue, "started": True, "publication_status": "creating"}
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: [])
    posted = []
    remote = {"id": 99, "node_id": "issue-node", "number": 9, "state": "open",
              "html_url": "https://github.com/team/project/issues/9", "repository_url": "https://api.github.com/repos/team/project",
              "user": {"login": "mortis-test[bot]", "type": "Bot"}, "body": original["body"]}

    def request(method, endpoint, token, **kwargs):
        assert method == "POST" and endpoint == "/repos/team/project/issues"
        posted.append(kwargs["json"])
        return {**remote, "body": kwargs["json"]["body"]}

    monkeypatch.setattr(github, "request", request)
    security_issues.publish(finding_id)
    assert not posted
    token = client.get(path).json()["recovery_token"]
    assert token == original["operation_id"]
    assert client.post(path, json={**body, "recovery_token": uid()}).status_code == 409
    approval = {**body, "recovery_token": token}
    assert client.post("/api/v1/security/repositories/22/github-issues", json={"issues": [{"finding_id": finding_id, **approval}]}).status_code == 409
    approved = client.post(path, json=approval)
    assert approved.status_code == 202, approved.text
    assert client.post(path, json=approval).status_code == 202
    assert client.get(path).status_code == 409
    assert approved.json()["issue"]["approved_at"] == original["approved_at"]
    if remote_appears:
        monkeypatch.setattr(github, "pages", lambda *args, **kwargs: [remote])
    security_issues.publish(finding_id)
    security_issues.publish(finding_id)
    assert len(posted) == int(not remote_appears)
    with transaction() as db:
        issue = db.get(SecurityFinding, finding_id).issue
        assert issue["operation_id"] == original["operation_id"]
        assert issue["number"] == 9 and issue["sync_status"] == "synced"
    assert client.post(path, json=approval).status_code == 409


@pytest.mark.parametrize("failure", ["timeout", "permission", "permission_after_claim", "version", "multiple"])
def test_issue_recovery_approval_does_not_authorize_unbounded_or_unsafe_retries(seed, security_github, monkeypatch, client, failure):
    with transaction() as db:
        finding_id = saved_finding(db, seed, saved_scan(db, seed)).id
    path = f"/api/v1/security/findings/{finding_id}/github-issue"
    body = {"title": "Security finding", "body": "Check ownership.", "version": 0, "public": False}
    original = client.post(path, json=body).json()["issue"]
    with transaction() as db:
        finding = db.get(SecurityFinding, finding_id)
        finding.issue = {**finding.issue, "started": True, "sync_status": "uncertain"}
    approval = {**body, "recovery_token": original["operation_id"]}
    assert client.post(path, json=approval).status_code == 202
    matches = [{"body": original["body"]}] * 2 if failure == "multiple" else []
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: matches)
    posted = []

    def request(method, endpoint, token, **kwargs):
        posted.append(kwargs["json"])
        raise github.GitHubError(503, "Unknown outcome")

    monkeypatch.setattr(github, "request", request)
    if failure == "version":
        with transaction() as db:
            db.get(SecurityFinding, finding_id).version += 1
    elif failure == "permission":
        def denied(*args, **kwargs):
            raise github.GitHubError(403, "Access denied")
        monkeypatch.setattr(github, "authorize_repo", denied)
    elif failure == "permission_after_claim":
        original_identity = security_issues.identity
        def denied_before_post(db, finding, *, publishing=False):
            if publishing:
                raise github.GitHubError(403, "Access denied before POST")
            return original_identity(db, finding, publishing=publishing)
        monkeypatch.setattr(security_issues, "identity", denied_before_post)
    security_issues.publish(finding_id)
    security_issues.publish(finding_id)
    assert len(posted) == int(failure == "timeout")
    with transaction() as db:
        issue = db.get(SecurityFinding, finding_id).issue
        assert issue["started"] is True and not issue.get("number")
        if failure in {"timeout", "permission_after_claim"}:
            assert issue["attempt_id"] != approval["recovery_token"]
            assert issue["recovery_approved"] is None
    if failure in {"timeout", "permission_after_claim"}:
        assert client.post(path, json=approval).status_code == 409


def test_issue_sync_does_not_infer_a_fix_from_human_closure(seed, security_github, monkeypatch):
    with transaction() as db:
        scan = saved_scan(db, seed, "completed")
        finding = saved_finding(db, seed, scan)
        identity = finding.id
        operation = uid()
        finding.issue = {"number": 9, "id": 99, "node_id": "issue-node", "operation_id": operation,
                         "actor_id": 7, "closed_by_app": False}
        body = security_issues.marker(finding, operation)
    remote = {"id": 99, "node_id": "issue-node", "number": 9, "state": "closed", "body": body,
              "html_url": "https://github.com/team/project/issues/9", "repository_url": "https://api.github.com/repos/team/project",
              "user": {"login": "mortis-test[bot]", "type": "Bot"}, "closed_by": {"login": "owner"}}
    monkeypatch.setattr(github, "request", lambda *args, **kwargs: remote)
    security_issues.sync(identity)
    with transaction() as db:
        finding = db.get(SecurityFinding, identity)
        assert finding.state == "open" and finding.issue["remote_state"] == "closed"
        assert finding.issue["closed_by_app"] is False


def test_security_citation_feedback_keeps_missing_source_ranges_and_quote_mismatches_distinct():
    evidence = [{"revision": "current", "path": "app.py", "start_line": start, "end_line": start, "quote": quote}
                for start, quote in [(1, "safe}"), (5, "missing"), (1, " ")]]
    evidence.append({**evidence[0], "path": "missing.py"})
    with pytest.raises(security_engine.verification.ResultValidationError) as error:
        security_engine.validate_citations(evidence, {"current": {"app.py": "safe\nsafe"}})
    problems = error.value.feedback["errors"]
    assert [problem["reason"] for problem in problems] == [
        "quote is not verbatim text within the cited source lines", "invalid source line range",
        "quote is not verbatim text within the cited source lines", "unavailable source",
    ]
    assert problems[0]["source_lines"] == problems[2]["source_lines"] == "safe\n"
    assert "source_lines" not in problems[1] and "source_lines" not in problems[3]


def test_unknown_severity_prevents_completion_and_grade(seed, security_github):
    with transaction() as db:
        scan = saved_scan(db, seed)
        saved_finding(db, seed, scan, severity="unknown")
        identity = scan.id
    security.finish(identity, {}, [], freshness(), True)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "partial" and scan.grade is None and "unclassified" in scan.error


def test_cancel_saves_report_and_explicit_retry_creates_a_new_history_entry(seed, security_github, client):
    body = {"connection_id": "connection", "request_key": uid(), "token_budget": 100000, "timeout_seconds": 900}
    created = client.post("/api/v1/security/repositories/22/scans", json=body).json()
    cancelled = client.post(f"/api/v1/security/scans/{created['id']}/cancel")
    assert cancelled.json()["status"] == "cancelled"
    assert client.get(f"/api/v1/security/scans/{created['id']}/report").status_code == 200
    changed = client.post(f"/api/v1/security/scans/{created['id']}/retry",
                          json={**body, "request_key": uid(), "concurrency": 2})
    assert changed.status_code == 409
    retry = client.post(f"/api/v1/security/scans/{created['id']}/retry", json={**body, "request_key": uid()})
    assert retry.status_code == 202 and retry.json()["parent_id"] == created["id"] and retry.json()["id"] != created["id"]


@pytest.mark.parametrize(("report", "expected_status"), [
    (None, 409),
    ({"unsettled_candidates": []}, 409),
    ({"unsettled_candidates": [{"assessment": {"verdict": "uncertain"}}]}, 202),
])


def test_completed_scan_retry_requires_an_unsettled_candidate(seed, security_github, client, report, expected_status):
    body = {"connection_id": "connection", "request_key": uid()}
    created = client.post("/api/v1/security/repositories/22/scans", json=body)
    assert created.status_code == 202
    identity = created.json()["id"]
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.status = "completed"
        scan.report = report
    retry = client.post(f"/api/v1/security/scans/{identity}/retry", json={**body, "request_key": uid()})
    assert retry.status_code == expected_status, retry.text
    if expected_status == 202:
        assert retry.json()["parent_id"] == identity


def test_busy_checks_cover_running_background_and_summary_jobs(seed):
    with transaction() as db:
        job = Job(id=uid(), kind="generate_background", payload={"connection_id": "connection"}, status="running")
        db.add(job)
        db.flush()
        assert security.connection_busy(db, "connection")
        assert not security.connection_busy(db, "connection", job_id=job.id)
        job.kind, job.payload = "generate_summary", {"config": {"connection": {"id": "connection"}}, "run_id": "run"}
        assert security.connection_busy(db, "connection") and not security.connection_busy(db, "connection", run_id="run")


def test_security_migration_preserves_existing_workspace(seed):
    from alembic import command
    from alembic.config import Config

    from code_mortis.models import Connection, PullRequest, User

    with transaction() as db:
        original = (db.get(User, 7).access_token, db.get(Connection, "connection").secret, db.get(PullRequest, "pr").title)
    try:
        command.downgrade(Config("alembic.ini"), "20261019_ignored_pulls")
    finally:
        command.upgrade(Config("alembic.ini"), "head")
    with transaction() as db:
        assert (db.get(User, 7).access_token, db.get(Connection, "connection").secret, db.get(PullRequest, "pr").title) == original


def test_finished_report_grades_migration_uses_saved_findings_and_preserves_failures(seed):
    from alembic import command
    from alembic.config import Config

    config = Config("alembic.ini")
    cases = [("partial", "high", True, None, "D"), ("completed", "medium", True, None, "C"),
             ("partial", "unknown", True, None, None), ("partial", "high", False, None, None),
             ("cancelled", "high", True, None, None), ("partial", "high", True, "B", "B"),
             ("partial", None, True, None, "A")]
    identities = []
    with transaction() as db:
        for status, severity, supported, grade, expected in cases:
            scan = saved_scan(db, seed, status, grade=grade, finished_at=now(), error="Saved failure")
            scan.stages = {"report": {"status": "completed"}}
            scan.coverage = {"inventory": {"app.py": {"code": True}}} if supported else {}
            scan.report = {"schema_version": security_engine.POLICY, "grade": grade, "problems": ["Saved failure"],
                "findings": [{"state": "open", "severity": severity}] if severity else []}
            identities.append((scan.id, status, expected))
        saved_finding(db, seed, scan, severity="critical")  # Current state must not replace historical report evidence.
    try:
        command.downgrade(config, "20261020_security_scans")
    finally:
        command.upgrade(config, "head")
    with transaction() as db:
        for identity, status, expected in identities:
            scan = db.get(SecurityScan, identity)
            assert scan.grade == scan.report["grade"] == expected
            assert scan.status == status and scan.error == "Saved failure"
            assert scan.report["problems"] == ["Saved failure"]


@pytest.mark.parametrize("lost_response", [False, True])
@pytest.mark.parametrize("unsettled", [False, True])
def test_verified_issue_close_and_recurrence_reopen_reconcile_without_inference(seed, security_github, monkeypatch, lost_response, unsettled):
    with transaction() as db:
        scan = saved_scan(db, seed, "completed")
        finding = saved_finding(db, seed, scan, state="resolved")
        identity = finding.id
        operation = uid()
        finding.issue = {"number": 9, "id": 99, "node_id": "issue-node", "operation_id": operation, "actor_id": 7,
            "closed_by_app": False, "desired_state": "closed", "intent_version": 0, "verification_scan_id": scan.id}
        body = security_issues.marker(finding, operation)
    bot = {"login": "mortis-test[bot]", "type": "Bot"}
    remote = {"id": 99, "node_id": "issue-node", "number": 9, "state": "open", "body": body,
        "html_url": "https://github.com/team/project/issues/9", "repository_url": "https://api.github.com/repos/team/project",
        "user": bot, "closed_by": None}
    comments, mutations = [], []

    def request(method, path, token, **kwargs):
        if method == "GET":
            if "/issues/9" in path:
                return dict(remote)
            return {"sha": SHA} if "/commits/" in path else security_github
        if method == "POST":
            assert path.endswith("/comments")
            comments.append({"body": kwargs["json"]["body"], "user": bot})
            return comments[-1]
        assert method == "PATCH"
        remote.update(state=kwargs["json"]["state"], closed_by=bot if kwargs["json"]["state"] == "closed" else None)
        mutations.append(kwargs["json"]["state"])
        if lost_response and len(mutations) == 1:
            raise github.GitHubError(503, "Connection closed after mutation")
        return dict(remote)

    monkeypatch.setattr(github, "request", request)
    monkeypatch.setattr(github, "pages", lambda *args, **kwargs: list(comments))
    monkeypatch.setattr(llm, "send", lambda *args, **kwargs: pytest.fail("Issue synchronization must never repeat inference"))
    security_issues.sync(identity)
    if lost_response:
        security_issues.sync(identity)
    with transaction() as db:
        finding = db.get(SecurityFinding, identity)
        assert finding.state == "resolved" and finding.issue["closed_by_app"] and finding.issue["sync_status"] == "synced", finding.issue
        recurrence = saved_scan(db, seed)
        security.observe(db, recurrence, {**finding.evidence, "source_sha": recurrence.head_sha})
        recurrence.status = "completed"
        recurrence.report = {"unsettled_candidates": [
            {"proposal": {"path": "other.py"}, "assessment": {"verdict": "uncertain"}},
        ] if unsettled else []}
    security_issues.sync(identity)
    with transaction() as db:
        finding = db.get(SecurityFinding, identity)
        assert finding.issue["remote_state"] == "open" and finding.issue["sync_status"] == "synced", finding.issue
        assert finding.issue["closed_by_app"] is False
    assert mutations == ["closed", "open"] and len(comments) == 2


def test_secret_material_and_configured_credentials_cannot_enter_issue_payload(seed, security_github, client):
    material = "synthetic-private-material"
    with transaction() as db:
        scan = saved_scan(db, seed)
        finding = saved_finding(db, seed, scan, kind="secret", rule_id="fixture", match_bytes=len(material),
                                identity=security_engine.secure_digest("fixture\0" + material))
        identity = finding.id
    for secret in (material, "provider-secret"):
        response = client.post(f"/api/v1/security/findings/{identity}/github-issue", json={"title": "Security", "body": f"A credential: {secret}", "version": 0, "public": False})
        assert response.status_code == 422, response.text
    with transaction() as db:
        assert not db.get(SecurityFinding, identity).issue


def test_issue_double_submission_is_idempotent_and_stale_unsent_payload_can_be_reapproved(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed)
        finding = saved_finding(db, seed, scan)
        identity = finding.id
    path = f"/api/v1/security/findings/{identity}/github-issue"
    body = {"title": "Security finding", "body": "Apply an ownership guard.", "version": 0, "public": False}
    first = client.post(path, json=body)
    assert first.status_code == 202
    assert client.post(path, json=body).json()["issue"]["operation_id"] == first.json()["issue"]["operation_id"]
    with transaction() as db:
        finding = db.get(SecurityFinding, identity)
        finding.version += 1
    security_issues.publish(identity)
    assert client.get(path).status_code == 200
    second = client.post(path, json={**body, "version": 1})
    assert second.status_code == 202
    assert second.json()["issue"]["operation_id"] != first.json()["issue"]["operation_id"]


def test_bulk_issue_previews_exclude_ineligible_findings_and_do_not_approve_anything(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed)
        eligible = [saved_finding(db, seed, scan).id for _ in range(20)]
        eligible.append(saved_finding(db, seed, scan, state="accepted_risk").id)
        for state in ("resolved", "false_positive"):
            saved_finding(db, seed, scan, state=state)
        for issue in ({"number": 31}, {"publication_status": "pending"}, {"publication_status": "failed"}):
            saved_finding(db, seed, scan).issue = issue
        repo = Repository(id=23, installation_id=10, full_name="team/other", enabled=True)
        db.add(repo)
        db.flush()
        other_seed = {**seed, "repo": repo}
        saved_finding(db, other_seed, saved_scan(db, other_seed))
        # Saved visibility is deliberately stale; previews must use GitHub's current value.
        db.get(Repository, 22).private = False
    path = "/api/v1/security/repositories/22/github-issues"
    first, second = client.get(path).json(), client.get(path + "?page=3").json()
    middle = client.get(path + "?page=2").json()
    assert first["public"] is False and first["repository"] == "team/project"
    assert first["total"] == second["total"] == 21 and len(first["items"]) == 10
    assert {item["id"] for item in first["items"] + middle["items"] + second["items"]} == set(eligible)
    assert all(item["public"] is False and item["version"] == 0 and item["body"] for item in first["items"])
    with transaction() as db:
        assert not db.scalar(select(Job.id)) and not db.scalar(select(SecurityActivity.id))
        assert all(not db.get(SecurityFinding, identity).issue for identity in eligible)


def test_bulk_issue_approval_is_explicit_and_idempotent(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed)
        identities = [saved_finding(db, seed, scan, state=state).id for state in ("open", "accepted_risk")]
    path = "/api/v1/security/repositories/22/github-issues"
    previews = client.get(path).json()["items"]
    drafts = [{key: item[key] for key in ("title", "body", "version", "public")} | {"finding_id": item["id"]} for item in previews]
    drafts[0].update(title="Reviewed security finding", body="Apply the reviewed ownership guard.")
    response = client.post(path, json={"issues": drafts})
    assert response.status_code == 202, response.text
    approved = response.json()
    assert [row["id"] for row in approved] == [draft["finding_id"] for draft in drafts]
    assert approved[0]["issue"]["title"] == drafts[0]["title"]
    assert approved[0]["issue"]["body"].startswith(drafts[0]["body"] + "\n\n<!--")
    assert all(row["issue"]["publication_status"] == "pending" for row in approved)
    retry = client.post(path, json={"issues": drafts})
    assert retry.status_code == 202 and retry.json() == approved
    assert client.get(path).json()["total"] == 0
    with transaction() as db:
        assert len(list(db.scalars(select(Job).where(Job.kind == "security_issue_publish")))) == 2
        assert len(list(db.scalars(select(SecurityActivity).where(SecurityActivity.action == "issue_approved")))) == 2
        assert {db.get(SecurityFinding, identity).state for identity in identities} == {"open", "accepted_risk"}


@pytest.mark.parametrize(("change", "status"), [
    ("version", 409), ("resolved", 409), ("false_positive", 409), ("linked", 409), ("pending", 409),
    ("missing", 404), ("foreign", 404), ("visibility", 409), ("duplicate", 422), ("secret", 422), ("blank", 422),
])


def test_bulk_issue_approval_revalidates_the_whole_selection_atomically(seed, security_github, client, change, status):
    with transaction() as db:
        scan = saved_scan(db, seed)
        first, second = saved_finding(db, seed, scan), saved_finding(db, seed, scan)
        identities = [first.id, second.id]
    drafts = [{"finding_id": identity, "title": "Security finding", "body": "Check ownership.", "version": 0, "public": False} for identity in identities]
    with transaction() as db:
        second = db.get(SecurityFinding, identities[1])
        if change == "version":
            second.version += 1
        elif change in {"resolved", "false_positive"}:
            second.state = change
        elif change in {"linked", "pending"}:
            second.issue = {"operation_id": uid(), "publication_status": "pending", **({"number": 42} if change == "linked" else {})}
        elif change == "foreign":
            db.add(Repository(id=23, installation_id=10, full_name="team/other", enabled=True))
            db.flush()
            second.repository_id = 23
    if change == "missing":
        drafts[1]["finding_id"] = uid()
    elif change == "visibility":
        security_github["private"] = False
    elif change == "duplicate":
        drafts[1] = drafts[0]
    elif change == "secret":
        drafts[1]["body"] = "Exposed credential: provider-secret"
    elif change == "blank":
        drafts[1]["title"] = " "
    response = client.post("/api/v1/security/repositories/22/github-issues", json={"issues": drafts})
    assert response.status_code == status, response.text
    with transaction() as db:
        assert not db.get(SecurityFinding, identities[0]).issue
        assert not db.scalar(select(Job.id)) and not db.scalar(select(SecurityActivity.id))


def test_bulk_issues_require_write_access_and_a_bounded_selection(seed, security_github, client, monkeypatch):
    path = "/api/v1/security/repositories/22/github-issues"
    draft = {"finding_id": uid(), "title": "Security", "body": "Fix the finding.", "version": 0, "public": False}
    for issues in ([], [draft] * 101):
        assert client.post(path, json={"issues": issues}).status_code == 422
    monkeypatch.setattr(github, "authorize_repo", lambda *args, **kwargs: (_ for _ in ()).throw(github.GitHubError(403, "Denied")))
    assert client.get(path).status_code == 403
    assert client.post(path, json={"issues": [draft]}).status_code == 403


def test_cancelled_scan_cannot_write_late_observations_and_retains_unknown_consumption(seed):
    with transaction() as db:
        scan = saved_scan(db, seed)
        finding = saved_finding(db, seed, scan)
        scan.progress = {"tokens": 20, "tasks": {"analysis:app.py": {"status": "running"}}}
        security.cancel(db, scan)
        assert scan.progress["tokens"] is None and scan.report["tokens"] is None
        with pytest.raises(security.ReviewStopped):
            security.observe(db, scan, finding.evidence)


def test_expired_security_job_preserves_interruption_without_automatic_inference_retry(seed, monkeypatch):
    with transaction() as db:
        scan = saved_scan(db, seed)
        scan.progress = {"tokens": 20, "tasks": {"analysis:app.py": {"status": "running"}}}
        identity = scan.id
        job = Job(id=uid(), kind="security_scan", payload={"scan_id": identity}, status="running", lease_until=now() - timedelta(minutes=1))
        db.add(job)
    monkeypatch.setattr(jobs.execute_job, "apply_async", lambda *args, **kwargs: pytest.fail("Interrupted inference must not be dispatched again"))
    jobs.dispatch()
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "partial" and scan.progress["tokens"] is None and "Retry explicitly" in scan.error


def test_issue_visibility_is_bound_to_the_reviewed_preview(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed)
        identity = saved_finding(db, seed, scan).id
    path = f"/api/v1/security/findings/{identity}/github-issue"
    draft = client.get(path).json()
    assert draft["public"] is False
    body = {"title": draft["title"], "body": draft["body"], "version": draft["version"], "public": draft["public"]}
    security_github["private"] = False
    assert client.post(path, json=body).status_code == 409
    security_github["private"] = True
    assert client.post(path, json=body).status_code == 202
    security_github["private"] = False
    security_issues.publish(identity)
    with transaction() as db:
        finding = db.get(SecurityFinding, identity)
        assert not finding.issue["started"] and not finding.issue.get("number")
        assert "visibility changed" in finding.issue["error"]
    assert client.get(path).json()["public"] is True
    assert client.post(path, json={**body, "public": True}).status_code == 202


def test_security_overview_filters_all_visible_repositories_before_pagination(seed, security_github, client, monkeypatch):
    with transaction() as db:
        db.add_all([Repository(id=100 + index, installation_id=10, full_name=f"team/app-{index:02}", enabled=True)
                    for index in range(25)])
        db.add(Repository(id=999, installation_id=10, full_name="private/hidden", enabled=True))
        scan = saved_scan(db, seed, status="completed", grade="A", finished_at=now())
        scan.progress = {"tasks": {}, "freshness": freshness()}
    monkeypatch.setattr(github, "visible_repositories", lambda db, user: list(db.scalars(select(Repository).where(Repository.id != 999))))
    path = "/api/v1/security/repositories"
    first = client.get(path).json()
    second = client.get(path, params={"page": 3}).json()
    middle = client.get(path, params={"page": 2}).json()
    assert first["total"] == first["registered_total"] == 26
    assert len(first["items"]) == first["page_size"] == 10 and len(second["items"]) == 6
    assert len({row["repository"]["id"] for row in first["items"] + middle["items"] + second["items"]}) == 26
    assert first["grade_counts"] == {"A": 1, "unrated": 25}
    assert first["status_counts"] == {"current": 1, "not_scanned": 25}
    union = client.get(path, params=[("grade", "A"), ("grade", "unrated"), ("status", "current"), ("status", "not_scanned")]).json()
    assert union["total"] == 26
    filtered = client.get(path, params={"search": "APP-24", "grade": "unrated", "status": "not_scanned"}).json()
    assert filtered["total"] == 1 and filtered["items"][0]["repository"]["id"] == 124
    assert filtered["grade_counts"] == first["grade_counts"] and filtered["registered_total"] == 26
    assert client.get(path, params={"page": 4}).json()["items"] == []
    for params in ({"page": 0}, {"grade": "Z"}, {"status": "invalid"}, {"search": "x" * 201}):
        assert client.get(path, params=params).status_code == 422


def test_security_finding_multiselect_uses_union_within_filters_and_intersection_between_filters(seed, security_github, client, monkeypatch):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        scan_id = scan.id
        for index in range(26):
            severity, kind, state = (("high", "code", "open") if index < 21 else
                ("medium", "secret", "resolved") if index < 23 else
                ("low", "infrastructure", "accepted_risk") if index < 25 else ("unknown", "dependency", "false_positive"))
            finding = saved_finding(db, seed, scan, severity=severity, kind=kind, state=state)
            db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
        unrelated = saved_scan(db, seed, status="completed")
        saved_finding(db, seed, unrelated, severity="critical", kind="dependency")
    repository_path = "/api/v1/security/repositories/22/findings"
    scan_path = f"/api/v1/security/scans/{scan_id}/findings"
    filters = [("severity", "high"), ("severity", "medium"), ("kind", "code"), ("kind", "secret")]
    for path in (repository_path, scan_path):
        params = filters + ([("state", "open"), ("state", "resolved")] if path == repository_path else [("outcome", "new")])
        first = client.get(path, params=params).json()
        second = client.get(path, params=params + [("page", "3")]).json()
        middle = client.get(path, params=params + [("page", "2")]).json()
        assert first["total"] == second["total"] == 23
        assert len(first["items"]) == 10 and len(second["items"]) == 3
        assert len({row["id"] for row in first["items"] + middle["items"] + second["items"]}) == 23
        assert first["severity_counts"]["low"] == 2 and first["kind_counts"]["infrastructure"] == 2
        assert first["registered_total"] == (27 if path == repository_path else 26)
        assert second["severity_counts"] == first["severity_counts"]
        assert client.get(path, params=filters + [("page", "4")]).json()["page"] == (4 if path == repository_path else 3)
        for invalid in ([("severity", "high"), ("severity", "invalid")], [("kind", "code"), ("kind", "invalid")], [("page", "0")]):
            assert client.get(path, params=invalid).status_code == 422
    assert client.get(repository_path, params=[("state", "open"), ("state", "resolved")]).json()["total"] == 24

    def denied(*args, **kwargs):
        raise HTTPException(403, "Access revoked")

    monkeypatch.setattr(github, "authorize_repo", denied)
    assert client.get(scan_path, params=filters + [("page", "2")]).status_code == 403
    assert client.get(repository_path, params=filters).status_code == 403


def test_repository_finding_facets_share_one_query_and_keep_unfiltered_counts(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        saved_finding(db, seed, scan)
        target = saved_finding(db, seed, scan, kind="dependency", state="open", path="target.py").id
        saved_finding(db, seed, scan, kind="dependency", severity="low", state="resolved")

    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "FROM security_findings" in statement:
            statements.append(statement)

    path = "/api/v1/security/repositories/22/findings"
    event.listen(engine(), "after_cursor_execute", record)
    try:
        unfiltered = client.get(path).json()
        assert len(statements) == 2
        statements.clear()
        filtered = client.get(path, params={"state": "open", "search": "TARGET"}).json()
        assert len(statements) == 3
    finally:
        event.remove(engine(), "after_cursor_execute", record)
    assert unfiltered["total"] == unfiltered["registered_total"] == filtered["registered_total"] == 3
    assert filtered["total"] == 1 and [row["id"] for row in filtered["items"]] == [target]
    for key, expected in {
        "state_counts": {"open": 2, "resolved": 1},
        "severity_counts": {"high": 2, "low": 1},
        "kind_counts": {"code": 1, "dependency": 2},
    }.items():
        assert unfiltered[key] == filtered[key] == expected


def test_scan_findings_lookup_only_snapshot_ids_and_preserve_history(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        earlier = saved_scan(db, seed, status="completed")
        new = saved_finding(db, seed, scan)
        repeat = saved_finding(db, seed, earlier)
        fixed = saved_finding(db, seed, earlier, state="resolved")
        saved_finding(db, seed, earlier)
        foreign_repo = Repository(id=23, installation_id=10, full_name="team/other")
        db.add(foreign_repo)
        db.flush()
        foreign_seed = {**seed, "repo": foreign_repo}
        foreign_scan = saved_scan(db, foreign_seed, status="completed")
        foreign = saved_finding(db, foreign_seed, foreign_scan)
        missing_id = uid()
        scan.report = {"findings": [
            {**security.finding_snapshot(row), "finding_id": row.id, "outcome": "present"}
            for row in (new, repeat, foreign)
        ] + [
            {**security.finding_snapshot(repeat), "finding_id": missing_id, "outcome": "present"},
            {**security.finding_snapshot(fixed), "finding_id": fixed.id, "outcome": "fixed"},
        ]}
        scan_id, earlier_id = scan.id, earlier.id
        new_id, repeat_id, fixed_id, foreign_id = new.id, repeat.id, fixed.id, foreign.id

    returned_rows = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "SELECT security_findings.id, security_findings.first_scan_id" in statement:
            returned_rows.append(cursor.rowcount)

    path = f"/api/v1/security/scans/{scan_id}/findings"
    event.listen(engine(), "after_cursor_execute", record)
    try:
        present = client.get(path, params={"ordering": "position", "resolved": "false"}).json()
        resolved = client.get(path, params={"resolved": "true"}).json()
    finally:
        event.remove(engine(), "after_cursor_execute", record)

    assert returned_rows == [2, 1]
    assert present["registered_total"] == present["total"] == 4
    assert present["result_counts"] == {"new": 1, "open_repeat": 3}
    assert [(row["id"], row["first_scan_id"]) for row in present["items"]] == [
        (new_id, scan_id), (repeat_id, earlier_id), (foreign_id, scan_id), (missing_id, scan_id),
    ]
    assert resolved["result_counts"] == {"fixed": 1}
    assert [(row["id"], row["first_scan_id"]) for row in resolved["items"]] == [(fixed_id, earlier_id)]


def test_scan_activity_filters_findings_before_counts_and_pagination_preserving_finding_history(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        other = saved_scan(db, seed, status="completed")
        finding = saved_finding(db, seed, scan, title="Current title", path="current.py")
        db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present",
                                  snapshot={"title": "Title at this scan", "path": "original.py"}))
        for index in range(13):
            db.add(SecurityActivity(scan_id=scan.id, action="scan_stage", detail={"stage": "analysis", "status": "completed"},
                                    created_at=now() - timedelta(seconds=index * 2)))
            db.add(SecurityActivity(scan_id=scan.id, finding_id=finding.id, action="finding_created",
                                    created_at=now() - timedelta(seconds=index * 2 + 1)))
        db.add_all([
            SecurityActivity(scan_id=scan.id, finding_id=finding.id, action="finding_resolved"),
            SecurityActivity(scan_id=scan.id, finding_id=finding.id, action="ai_evidence_merged"),
            SecurityActivity(scan_id=scan.id, action="finding_created"),
            SecurityActivity(scan_id=other.id, action="scan_completed"),
        ])
        scan_id, finding_id = scan.id, finding.id
    path = f"/api/v1/security/scans/{scan_id}/activity"
    first, second = client.get(path).json(), client.get(path, params={"page": 2}).json()
    assert first["total"] == second["total"] == 13
    assert len(first["items"]) == 10 and len(second["items"]) == 3
    milestones = first["items"] + second["items"]
    assert len({row["id"] for row in milestones}) == 13
    assert all(row["action"] == "scan_stage" and row["finding_id"] is None for row in milestones)
    detail = client.get(f"/api/v1/security/scans/{scan_id}").json()
    assert detail["activity_count"] == 13 and detail["activity"] == milestones
    assert client.get(path, params={"page": 3}).json()["items"] == []
    history = client.get(f"/api/v1/security/findings/{finding_id}/activity").json()
    assert history["total"] == 15
    assert all(row["finding_title"] == "Title at this scan" and row["finding_path"] == "original.py" for row in history["items"])
    assert client.get(f"/api/v1/security/findings/{finding_id}").json()["activity_count"] == 15


def test_compact_scan_history_and_repository_summary_skip_large_scan_records(seed, security_github, client, monkeypatch):
    created = now()
    fields = {"id", "branch", "head_sha", "status", "grade", "created_at", "started_at", "finished_at"}
    evidence = {"path": "app.py", "explanation": "Saved finding evidence. " * 5000}
    inventory = {f"src/{index}.py": {"code": True} for index in range(300)}
    with transaction() as db:
        scan_ids = []
        for _ in range(4):
            scan = saved_scan(db, seed, status="completed", grade="A", created_at=created,
                              started_at=created, finished_at=created + timedelta(seconds=42))
            scan.progress = {"freshness": freshness(), "tasks": {
                f"analysis:{path}": {"status": "completed"} for path in inventory}}
            scan.coverage = {"inventory": inventory}
            scan.report = {"findings": [evidence]}
            scan_ids.append(scan.id)
    path = "/api/v1/security/repositories/22"
    scans = f"{path}/scans"
    projections = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "FROM security_scans" in statement:
            projections.append({column.name for column in cursor.description})

    event.listen(engine(), "after_cursor_execute", record)
    try:
        compact = client.get(scans, params={"compact": "true"})
        metadata = client.get(path)
    finally:
        event.remove(engine(), "after_cursor_execute", record)
    assert compact.status_code == metadata.status_code == 200
    assert projections and all(
        not row.intersection({"report", "coverage", "progress", "config", "stages"}) for row in projections)
    assert fields in projections and any("freshness" in row for row in projections)
    assert metadata.json()["summary"]["state"] == "current"
    assert metadata.json()["summary"]["grade"] == "A"
    assert metadata.json()["summary"]["latest_scan_id"] == max(scan_ids)
    assert len(compact.content) < 2000
    response = client.get(scans)
    assert response.status_code == 200
    assert len(response.content) > 400_000
    full = response.json()
    history = compact.json()
    assert history == {**full, "items": [{key: row[key] for key in fields} for row in full["items"]]}
    assert history["total"] == 4
    assert [item["id"] for item in history["items"]] == sorted(scan_ids, reverse=True)
    assert client.get(scans, params={"compact": "true", "page": 2}).json()["items"] == []
    detail = f"/api/v1/security/scans/{max(scan_ids)}"
    assert client.get(detail).json()["scan"]["coverage"]["inventory_count"] == len(inventory)
    assert client.get(f"{detail}/report").json()["findings"] == [evidence]

    def denied(*args, **kwargs):
        raise HTTPException(403, "Access revoked")

    monkeypatch.setattr(github, "authorize_repo", denied)
    assert client.get(scans, params={"compact": "true"}).status_code == 403


def test_security_histories_and_coverage_have_backend_pages_and_recheck_access(seed, security_github, client, monkeypatch):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        scan.coverage = {"inventory": {f"src/{index:03}.py": {} for index in range(25)},
            "excluded": [{"path": f"dist/{index}.js", "reason": "Generated"} for index in range(25)],
            "units": [{"task": f"analysis:{index}", "status": "completed"} for index in range(25)],
            "problems": [{"path": f"source/{index}.py", "reason": "Unsupported"} for index in range(25)]}
        finding = saved_finding(db, seed, scan)
        scan_id, finding_id = scan.id, finding.id
        for index in range(25):
            observation_scan = scan if index == 0 else saved_scan(db, seed, status="completed")
            db.add(SecurityOccurrence(scan_id=observation_scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
            db.add(SecurityActivity(scan_id=scan.id, finding_id=finding.id, action="finding_observed", created_at=now() - timedelta(seconds=index)))
            db.add(SecurityActivity(scan_id=scan.id, action="scan_stage", created_at=now() - timedelta(seconds=index)))
        other = saved_scan(db, seed, status="completed")
        db.add(SecurityActivity(scan_id=other.id, action="scan_created"))
    paths = [f"/api/v1/security/scans/{scan_id}/activity", f"/api/v1/security/findings/{finding_id}/activity",
             f"/api/v1/security/findings/{finding_id}/observations",
             *[f"/api/v1/security/scans/{scan_id}/coverage/{section}" for section in ("inventory", "excluded", "units", "problems")]]
    for path in paths:
        first, second = client.get(path).json(), client.get(path, params={"page": 3}).json()
        middle = client.get(path, params={"page": 2}).json()
        assert first["total"] == second["total"] == 25
        assert len(first["items"]) == first["page_size"] == 10 and len(second["items"]) == 5
        assert len({row["id"] for row in first["items"] + middle["items"] + second["items"]}) == 25
        assert client.get(path, params={"page": 4}).json()["items"] == []
        assert client.get(path, params={"page": 0}).status_code == 422
    detail = client.get(f"/api/v1/security/scans/{scan_id}").json()
    assert detail["scan"]["coverage"]["inventory_count"] == 25
    history_path = "/api/v1/security/repositories/22/scans"
    history = client.get(history_path).json()
    assert history["page_size"] == len(history["items"]) == 10 and history["total"] == 26
    compact_pages = [client.get(history_path, params={"compact": "true", "page": page}).json() for page in (1, 2, 3)]
    assert [len(page["items"]) for page in compact_pages] == [10, 10, 6]
    assert len({row["id"] for page in compact_pages for row in page["items"]}) == 26
    assert [row["id"] for row in compact_pages[0]["items"]] == [row["id"] for row in history["items"]]
    assert not {"inventory", "excluded", "units", "problems"}.intersection(detail["scan"]["coverage"])
    detail = client.get(f"/api/v1/security/findings/{finding_id}").json()
    assert detail["observation_count"] == detail["activity_count"] == 25

    def denied(*args, **kwargs):
        raise HTTPException(403, "Access revoked")

    monkeypatch.setattr(github, "authorize_repo", denied)
    for path in paths:
        assert client.get(path, params={"page": 2}).status_code == 403


def test_security_repository_ordering_uses_latest_security_changes_before_pagination(seed, security_github, client, monkeypatch):
    base = now() - timedelta(days=10)
    with transaction() as db:
        scans = []
        for index in range(25):
            repo = Repository(id=100 + index, installation_id=10, full_name=f"team/app-{index:02}", enabled=True)
            db.add(repo)
            db.flush()
            scan = saved_scan(db, {**seed, "repo": repo}, status="completed")
            scan.created_at = base + timedelta(hours=index)
            scans.append(scan)
        scans[0].finished_at = base + timedelta(hours=30)
        finding = saved_finding(db, {**seed, "repo": db.get(Repository, 101)}, scans[1])
        finding.updated_at = base + timedelta(hours=31)
        db.add(SecurityActivity(scan_id=scans[2].id, action="scan_stage", created_at=base + timedelta(hours=32)))
        finding = saved_finding(db, {**seed, "repo": db.get(Repository, 103)}, scans[3])
        finding.updated_at = base + timedelta(hours=3)
        db.add(SecurityActivity(finding_id=finding.id, action="issue_state_synced", created_at=base + timedelta(hours=33)))
        scans[4].created_at = base + timedelta(hours=33)
        scans[5].progress = {"tasks": {}, "freshness": freshness()}
    monkeypatch.setattr(github, "visible_repositories", lambda db, user: list(db.scalars(select(Repository))))
    path = "/api/v1/security/repositories"

    def identities(params=None):
        first = client.get(path, params=params or {}).json()
        second = client.get(path, params={**(params or {}), "page": 3}).json()
        middle = client.get(path, params={**(params or {}), "page": 2}).json()
        assert first["total"] == second["total"] == 26
        assert len(first["items"]) == 10 and len(second["items"]) == 6
        return [row["repository"]["id"] for row in first["items"] + middle["items"] + second["items"]]

    expected = [103, 104, 102, 101, 100, *range(124, 104, -1), 22]
    assert identities() == expected
    assert identities({"ordering": "-updated_at"}) == expected
    assert identities({"ordering": "updated_at"}) == [*range(105, 125), 100, 101, 102, 103, 104, 22]
    assert identities({"ordering": "repository"}) == [*range(100, 125), 22]
    assert identities({"ordering": "-repository"}) == [22, *range(124, 99, -1)]
    assert client.get(path, params={"search": "app-0", "ordering": "-updated_at"}).json()["items"][0]["repository"]["id"] == 103
    assert client.get(path, params={"ordering": "invalid"}).status_code == 422


def test_security_ordering_sorts_full_lists_and_preserves_saved_evidence(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed)
        rows = []
        for index in range(21):
            severity = "unknown" if index == 0 else ["low", "medium", "high", "critical"][index % 4]
            finding = saved_finding(db, seed, scan, severity=severity, path=f"src/{20 - index:02}.py")
            db.flush()
            rows.append({"id": finding.id, "finding_id": finding.id, "severity": severity,
                         "path": finding.path, "title": f"Saved title {index}"})
            db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
        scan.report = {"findings": rows}
        scan.stages = {"analysis": {"status": "completed"}}
        scan.coverage = {"inventory": {"app.py": {}}}
        scan.progress = {"tasks": {"analysis:app.py": {"status": "completed", "result": {"findings": rows}}}}
        scan_id = scan.id
    paths = ["/repositories/22/findings", f"/scans/{scan_id}/findings", f"/scans/{scan_id}/report/findings", f"/scans/{scan_id}/assessments"]
    ranks = {"low": 1, "medium": 2, "high": 3, "critical": 4}
    for path in paths:
        assert client.get("/api/v1/security" + path).json() == client.get("/api/v1/security" + path, params={"ordering": "-severity"}).json()
        for ordering in ("severity", "-severity", "path", "-path"):
            pages = [client.get("/api/v1/security" + path, params={"ordering": ordering, "page": page}) for page in (1, 2, 3)]
            assert all(page.status_code == 200 for page in pages), [page.text for page in pages]
            items = [row.get("proposal", row) for page in pages for row in page.json()["items"]]
            assert len(items) == 21
            if "severity" in ordering:
                assert items[-1]["severity"] == "unknown"
                values = [ranks[row["severity"]] for row in items[:-1]]
            else:
                values = [row["path"] for row in items]
            assert values == sorted(values, reverse=ordering.startswith("-"))
        assert client.get("/api/v1/security" + path, params={"ordering": "invalid"}).status_code == 422
        if path.startswith("/scans/"):
            for ordering in ("created_at", "-created_at", "updated_at", "-updated_at"):
                assert client.get("/api/v1/security" + path, params={"ordering": ordering}).status_code == 422
    with transaction() as db:
        assert db.get(SecurityScan, scan_id).report["findings"] == rows


@pytest.mark.parametrize("scope", ["repository", "scan"])
def test_security_current_state_filters_and_default_severity_sort_before_paging(seed, security_github, client, scope):
    with transaction() as db:
        scan = saved_scan(db, seed)
        for state, total in [("open", 13), ("resolved", 15), ("false_positive", 1)]:
            for index in range(total):
                finding = saved_finding(db, seed, scan, state=state,
                    severity="critical" if index == total - 1 else "low", path=f"{state}/{index}.py")
                db.flush()
                db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id, outcome="present", snapshot=security.finding_snapshot(finding)))
        scan_id = scan.id
    path = "/api/v1/security/repositories/22/findings" if scope == "repository" else f"/api/v1/security/scans/{scan_id}/findings"
    for state, total in [("open", 13), ("resolved", 15)]:
        first = client.get(path, params={"state": state}).json()
        second = client.get(path, params={"state": state, "page": 2}).json()
        assert first["total"] == second["total"] == total
        assert len(first["items"]) == 10 and len(second["items"]) == total - 10
        assert first["items"][0]["severity"] == "critical"
        assert {item["state"] for item in first["items"] + second["items"]} == {state}
        assert not {item["id"] for item in first["items"]} & {item["id"] for item in second["items"]}
        assert first["state_counts"] == {"open": 13, "resolved": 15, "false_positive": 1}
    assert client.get(path, params={"state": "invalid"}).status_code == 422


def test_report_state_groups_use_saved_states_and_preserve_unknown_history(seed, security_github, client):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed")
        live = saved_finding(db, seed, scan, state="open")
        rows = [{"id": f"{state}-{index}", "finding_id": live.id if state == "resolved" and index == 12 else f"{state}-{index}",
                 "state": state, "severity": "critical" if index == 12 else "low", "title": f"Saved {state} {index}",
                 "path": f"src/{index}.py", "outcome": "uncertain" if state == "open" else "fixed"}
                for state in ("open", "resolved") for index in range(13)]
        rows += [{"finding_id": "legacy", "outcome": "fixed"}, {"finding_id": "not-observed", "outcome": "not_observed"}]
        scan.report = {"findings": rows}
        scan_id = scan.id
    path = f"/api/v1/security/scans/{scan_id}/report/findings"
    for state in ("open", "resolved"):
        first = client.get(path, params={"state": state}).json()
        second = client.get(path, params={"state": state, "page": 2}).json()
        assert first["total"] == second["total"] == 13 and first["registered_total"] == 28
        assert len(first["items"]) == 10 and len(second["items"]) == 3
        assert first["items"][0]["severity"] == "critical"
        assert {row["state"] for row in first["items"] + second["items"]} == {state}
        assert first["state_counts"] == {"open": 13, "resolved": 13, "unknown": 2}
    legacy = client.get(path, params={"state": "unknown"}).json()
    assert [row["state"] for row in legacy["items"]] == ["unknown", "unknown"]
    assert [row["outcome"] for row in legacy["items"]] == ["fixed", "not_observed"]
    assert client.get(f"/api/v1/security/scans/{scan_id}/report").json()["findings"] == rows


@pytest.mark.parametrize("reported", [True, False])
def test_scan_findings_and_counts_are_historical_while_repository_is_current(seed, security_github, client, reported):
    with transaction() as db:
        scan = saved_scan(db, seed, status="completed" if reported else "running")
        for state in ("open", "resolved", "accepted_risk", "false_positive"):
            for index in range(12):
                finding = saved_finding(db, seed, scan, state=state, title=f"Saved {state} {index}", path=f"{state}/{index}.py")
                db.add(SecurityOccurrence(scan_id=scan.id, finding_id=finding.id,
                    outcome="fixed" if state == "resolved" else "present", snapshot=security.finding_snapshot(finding)))
        db.flush()
        if reported:
            scan.report = security.report_data(db, scan, [])
        scan_id = scan.id
    path = f"/api/v1/security/scans/{scan_id}"
    before = client.get(path).json()
    pages = {(state, page): client.get(path + "/findings", params={"state": state, "page": page}).json()
             for state in ("open", "resolved", "accepted_risk", "false_positive") for page in (1, 2)}
    assert before["finding_state_counts"] == {state: 12 for state in ("open", "resolved", "accepted_risk", "false_positive")}
    for (state, page), result in pages.items():
        assert result["total"] == 12 and len(result["items"]) == (10 if page == 1 else 2)
        assert all(item["state"] == state and item["title"].startswith("Saved") for item in result["items"])
    with transaction() as db:
        for finding in db.scalars(select(SecurityFinding).where(SecurityFinding.repository_id == 22)):
            finding.state = "resolved" if finding.state == "open" else "open"
            finding.title, finding.path, finding.severity = "Changed later", "later.py", "critical"
            finding.version += 1
    after = client.get(path).json()
    assert after["finding_state_counts"] == before["finding_state_counts"]
    assert after["finding_count"] == before["finding_count"]
    for (state, page), expected in pages.items():
        assert client.get(path + "/findings", params={"state": state, "page": page}).json() == expected
    current = client.get("/api/v1/security/repositories/22").json()
    assert current["finding_state_counts"] == {"open": 36, "resolved": 12}
    assert client.get("/api/v1/security/repositories/22/findings", params={"state": "open"}).json()["items"][0]["title"] == "Changed later"


@pytest.mark.parametrize("status", ["queued", "running", "completed"])
def test_security_repository_updated_order_accepts_nullable_scan_times(seed, security_github, client, monkeypatch, status):
    monkeypatch.setattr(github, "visible_repositories", lambda db, user: [db.get(Repository, 22)])
    with transaction() as db:
        saved_scan(db, seed, status=status, created_at=now(), started_at=None, finished_at=None)
    response = client.get("/api/v1/security/repositories?ordering=-updated_at")
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["repository"]["id"] == 22


def test_retry_of_mortis_history_keeps_inert_ocr_metadata(seed, security_github):
    with transaction() as db:
        repo, actor = db.get(Repository, 22), db.get(User, 7)
        initial = security.create_scan(db, repo, actor, SecurityScanInput(connection_id="connection", request_key=uid()))
        initial.status = "partial"
        initial.config = {**initial.config, "connection": {**initial.config["connection"], "ocr_version": "1.13.1"}}
        original = deepcopy(initial.config)
        retried = security.create_scan(db, repo, actor,
            SecurityScanInput(connection_id="connection", request_key=uid()), parent=initial)
        assert retried.parent_id == initial.id and retried.config == original
        assert initial.config == original and retried.config["analysis_engine"] == "mortis"


