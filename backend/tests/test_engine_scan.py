"""The security scan runs through Mortis Engine `scan()` on durable App tasks (real Git objects, synthetic provider HTTP)."""

import copy
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from threading import Event

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from test_llm_http import result as wire_result

from code_mortis.core import analysis
from code_mortis.core.db import now, transaction, uid
from code_mortis.core.security import digest
from code_mortis.integrations import github, llm
from code_mortis.models import (
    AnalysisAttempt,
    AnalysisBudget,
    AnalysisPlan,
    Job,
    Repository,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
)
from code_mortis.schemas.security import SecurityScanInput
from code_mortis.security_scans import engine as security_engine
from code_mortis.security_scans import service as security

SOURCE = {"app.py": "import os\n\n\ndef run(command):\n    os.system(command)\n", "safe.py": "VALUE = 1\n"}
PROPOSAL = {"title": "Command injection", "category": "injection", "severity": "high", "path": "app.py",
            "explanation": "The caller controls the shell command.", "trigger": "A caller passes a command.",
            "impact": "Arbitrary commands run.", "remediation": "Do not use a shell.", "verification": "Pass a command.",
            "evidence": [{"source_id": "source_1", "start_line": 5, "end_line": 5}]}


def answer(body):
    """One valid result for each scan task: a finding in app.py, which the assessment confirms."""
    text = json.dumps(body)
    if "assigned_path" in text:
        return {"findings": [PROPOSAL] if '\\"assigned_path\\": \\"app.py\\"' in text else [], "required_paths": []}
    if "original_sha" in text:
        return {"verdict": "still_present", "explanation": "The call remains.", "change_explanation": "",
                "original_issue_present": True, "required_paths": [],
                "evidence": [{"source_id": "source_1", "start_line": 5, "end_line": 5}]}
    return {"verdict": "confirmed", "finding_id": None, "explanation": "The shell receives caller input.",
            "evidence": [{"source_id": "source_1", "start_line": 5, "end_line": 5}], "required_paths": []}


@pytest.fixture
def case(seed, github_stub, monkeypatch, tmp_path):
    root = tmp_path / "repository"
    root.mkdir()

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
                              cwd=root, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "--quiet")
    for path, text in SOURCE.items():
        (root / path).write_text(text)
    git("add", ".")
    git("commit", "--quiet", "-m", "initial")
    sha = git("rev-parse", "HEAD")
    remote = {"id": 22, "private": True, "default_branch": "main", "permissions": {"pull": True, "push": True}}
    state = {**seed, "wire": [], "answer": answer, "sha": sha,
             "trivy": {"findings": [], "targets": {}, "problems": [], "metadata": {"database_fresh": True}}}

    def handler(request):
        body = json.loads(request.content)
        state["wire"].append(body)
        return httpx.Response(200, json=wire_result("openai", content=json.dumps(state["answer"](body))))

    monkeypatch.setattr(github, "authorize_repo", lambda *args, **kwargs: remote)
    monkeypatch.setattr(github, "request", lambda method, path, token, **kwargs: {"sha": sha} if "/commits/" in path else remote)
    monkeypatch.setattr(security_engine, "fetched", lambda *args: nullcontext(root))
    monkeypatch.setattr(security_engine, "trivy", lambda item, timeout, stopped: copy.deepcopy(state["trivy"]))
    monkeypatch.setattr(llm, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    return state


def start(case, parent=None, **limits):
    with transaction() as db:
        body = SecurityScanInput(connection_id="connection", request_key=uid(), **limits)
        return security.create_scan(db, case["repo"], case["user"], body, parent=parent and db.get(SecurityScan, parent)).id


def perform(identity, attempt=1):
    with transaction() as db:
        job = db.scalar(select(Job).where(Job.kind == "security_scan", Job.payload["scan_id"].as_string() == identity))
        job.status, job.attempts, job.lease_until = "running", attempt, now() + timedelta(minutes=10)
        claim = f"{job.id}:{attempt}"
    return security.perform(identity, claim)


def test_scan_saves_engine_results_as_app_rows(case):
    identity = start(case)
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "completed", scan.error
        assert scan.config["scan_policy"] == "security-scan/v2"
        # Two analyses and one assessment: each Engine request is one durable task with known usage.
        assert len(case["wire"]) == len(list(db.scalars(select(AnalysisAttempt)))) == 3
        assert scan.progress["tokens"] == scan.report["tokens"] == 36
        tasks = scan.progress["tasks"]
        assert {key: task["status"] for key, task in tasks.items()} == {
            "analysis:app.py": "completed", "analysis:safe.py": "completed", "assessment:0": "completed"}
        assert tasks["analysis:app.py"]["tokens"] == tasks["assessment:0"]["tokens"] == 12
        assert tasks["assessment:0"]["result"]["verdict"] == "confirmed"
        assert {name: value["status"] for name, value in scan.stages.items()} == dict.fromkeys(security.STAGES, "completed")
        assert set(scan.coverage["inventory"]) == set(SOURCE)
        finding = db.scalar(select(SecurityFinding))
        assert (finding.kind, finding.path, finding.state, finding.first_scan_id) == ("code", "app.py", "open", identity)
        assert finding.evidence["evidence"][0]["quote"] == "    os.system(command)"
        assert scan.grade == "D"
        assert "history" not in security.public_scan(scan).progress


def test_resumed_job_repeats_no_request(case, monkeypatch):
    identity = start(case)
    finish = security.finish

    def lost_worker(*args, **kwargs):
        raise KeyboardInterrupt  # The worker ends before the scan is closed; no handler runs.

    monkeypatch.setattr(security, "finish", lost_worker)
    with pytest.raises(KeyboardInterrupt):
        perform(identity)
    monkeypatch.setattr(security, "finish", finish)
    with transaction() as db:
        assert db.get(SecurityScan, identity).status == "running"
        version = db.scalar(select(SecurityFinding)).version
    perform(identity, attempt=2)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "completed", scan.error
        # The second attempt received the findings as they were at the start, so every request was the same.
        assert len(case["wire"]) == 3 and scan.progress["tokens"] == 36
        assert db.scalar(select(SecurityFinding)).version == version
        assert len(list(db.scalars(select(SecurityOccurrence)))) == 1


def test_retry_of_the_same_commit_keeps_paid_analysis(case):
    first = start(case)
    perform(first)
    with transaction() as db:
        db.get(SecurityScan, first).status = "partial"
    second = start(case, parent=first)
    perform(second)
    with transaction() as db:
        scan = db.get(SecurityScan, second)
        assert scan.status == "completed", scan.error
        tasks = scan.progress["tasks"]
        # The analysis requests are identical, so the earlier scan supplies their results.
        assert tasks["analysis:app.py"]["reused"] and tasks["analysis:safe.py"]["reused"]
        assert tasks["analysis:app.py"]["tokens"] == 0
        # The assessment now sees the finding of the first scan: it is a new request.
        assert len(case["wire"]) == 4 and scan.progress["tokens"] == 12
        assert security.public_scan(scan).progress["work"]["reused"] == 2


def test_scanner_findings_and_coverage_are_saved_before_ai_and_merge_with_ai_evidence(case, monkeypatch):
    evidence = {"kind": "infrastructure", "fingerprint": digest("fixture"), "title": "Shell call", "path": "app.py",
                "severity": "medium", "rule_id": "FIXTURE-1", "resource": "", "source_sha": case["sha"],
                "source_hash": digest(SOURCE["app.py"]), "sources": ["trivy"]}
    case["trivy"]["findings"] = [evidence]
    seen = []

    def confirm_scanner_finding(body):
        if not seen:
            with transaction() as db:  # The first AI request: Trivy results are already saved.
                seen.append((db.scalar(select(SecurityFinding.kind)), "trivy" in db.scalar(select(SecurityScan.coverage))))
        result = answer(body)
        return {**result, "finding_id": "history_1"} if "verdict" in result else result

    case["answer"] = confirm_scanner_finding
    identity = start(case)
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "completed", scan.error
        assert seen == [("infrastructure", True)]
        # The model linked its candidate to the scanner finding of this scan: one row holds both.
        finding = db.scalar(select(SecurityFinding))
        assert len(list(db.scalars(select(SecurityFinding)))) == 1
        assert finding.kind == "infrastructure" and finding.evidence["sources"] == ["mortis", "trivy"]
        assert finding.evidence["ai_analysis"]["assessment"]["finding_id"] == finding.id
        assert scan.progress["tasks"]["assessment:0"]["result"]["finding_id"] == finding.id


def test_phase_budget_and_output_cap_reach_the_durable_plan_and_the_provider(case):
    identity = start(case, token_budget=200_000)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.config = {**scan.config, "limits": {**scan.config["limits"], "max_output_tokens": 600,
                                                 "assessment_token_budget": 50_000}}
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "completed", scan.error
        plan = db.scalar(select(AnalysisPlan))
        assert {stage: db.get(AnalysisBudget, (plan.id, stage)).charged_tokens for stage in ("security", "assessment")} == {
            "security": 36, "assessment": 12}
    assert {body["max_tokens"] for body in case["wire"]} == {600}


@pytest.mark.parametrize("exclusions", ["", "docs/**"])
def test_repository_exclusions_limit_an_earlier_finding_to_its_revalidated_evidence(case, exclusions):
    with transaction() as db:
        db.get(Repository, case["repo"].id).scan_settings = {"exclusions": exclusions}
        earlier = SecurityScan(id=uid(), repository_id=case["repo"].id, actor_id=case["user"].id, connection_id="connection",
                               request_key=uid(), branch="main", head_sha=case["sha"], config={}, status="completed",
                               progress={}, stages={})
        db.add(earlier)
        db.flush()
        evidence = {"kind": "code", "fingerprint": digest("earlier"), "title": "Earlier shell finding", "path": "app.py",
                    "severity": "high", "source_sha": case["sha"], "source_hash": digest(SOURCE["app.py"]), "sources": ["mortis"],
                    "explanation": "Prose of the earlier model.", "evidence": [
                        {"revision": "current", "path": "app.py", "start_line": 5, "end_line": 5, "quote": "    os.system(command)"}]}
        db.add(SecurityFinding(id=uid(), repository_id=case["repo"].id, fingerprint=evidence["fingerprint"], state="false_positive",
                               kind="code", severity="high", title=evidence["title"], path="app.py", first_scan_id=earlier.id,
                               last_scan_id=earlier.id, evidence=evidence, version=0))
    identity = start(case)
    perform(identity)
    assessment = next(json.dumps(body) for body in case["wire"] if "history_1" in json.dumps(body))
    with transaction() as db:
        assert db.get(SecurityScan, identity).status == "completed"
    assert "os.system(command)" in assessment
    # With exclusions, earlier model prose may describe a file that is now excluded: only cited evidence is sent.
    assert ("Prose of the earlier model." in assessment) == (not exclusions)


def test_resolved_finding_with_a_pending_issue_closure_is_verified_again(case):
    with transaction() as db:
        earlier = SecurityScan(id=uid(), repository_id=case["repo"].id, actor_id=case["user"].id, connection_id="connection",
                               request_key=uid(), branch="main", head_sha=case["sha"], config={}, status="completed",
                               progress={}, stages={})
        db.add(earlier)
        db.flush()
        evidence = {"kind": "dependency", "fingerprint": digest("dependency"), "title": "Old package", "path": "bun.lock",
                    "severity": "high", "source_sha": case["sha"], "source_hash": digest("old"), "sources": ["trivy"],
                    "rule_id": "CVE-2026-1", "package": "example", "installed_version": "1.0.0", "fixed_version": "1.1.0"}
        finding = SecurityFinding(id=uid(), repository_id=case["repo"].id, fingerprint=evidence["fingerprint"], state="resolved",
                                  kind="dependency", severity="high", title="Old package", path="bun.lock", first_scan_id=earlier.id,
                                  last_scan_id=earlier.id, evidence=evidence, version=3,
                                  issue={"number": 9, "desired_state": "closed", "sync_status": "failed"})
        db.add(finding)
        finding_id = finding.id
    identity = start(case)
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        # The scan verifies the finding again; a new verdict is recorded for it (here: the lockfile is absent, uncertain).
        assert scan.stages["verification"]["total"] == 1
        occurrence = db.scalar(select(SecurityOccurrence).where(SecurityOccurrence.finding_id == finding_id))
        assert occurrence.scan_id == identity and occurrence.snapshot["verification"]["verdict"] == "uncertain"
        assert db.get(SecurityFinding, finding_id).state == "resolved"


def test_scan_of_the_earlier_flow_cannot_run_or_be_retried(case):
    identity = start(case)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        scan.config = {key: value for key, value in scan.config.items() if key != "scan_policy"}
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert (scan.status, scan.error) == ("cancelled", security.EARLIER_FLOW_MESSAGE)
    assert not case["wire"]
    with pytest.raises(HTTPException) as error:
        start(case, parent=identity)
    assert error.value.status_code == 409 and error.value.detail == security.EARLIER_FLOW_MESSAGE


def test_request_that_the_budget_cannot_admit_fails_its_unit_only(case, monkeypatch):
    monkeypatch.setattr(llm, "reservation", lambda *args: 5000)
    identity = start(case, token_budget=1000)
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "partial" and scan.progress["tokens"] == 0, scan.error
        assert {task["status"] for task in scan.progress["tasks"].values()} == {"failed"}
        assert scan.stages["analysis"]["failed"] == 2 and "app.py" in scan.error
    assert not case["wire"]


def test_trivy_failure_fails_the_scan_before_any_ai_request(case, monkeypatch):
    def unavailable(item, timeout, stopped):
        raise ValueError("Security scanning requires Trivy 0.0.0.")

    monkeypatch.setattr(security_engine, "trivy", unavailable)
    identity = start(case)
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert (scan.status, scan.error) == ("failed", "Security scanning requires Trivy 0.0.0.")
        assert scan.stages["trivy"]["status"] == "failed" and scan.stages["analysis"]["status"] == "skipped"
    assert not case["wire"]


@pytest.mark.parametrize(("exclusions", "cited", "sent"), [("", "app.py", "complete"), ("docs/**", "app.py", "evidence"),
                                                          ("safe.py", "safe.py", "withheld")])
def test_repository_exclusions_limit_the_finding_that_fix_verification_sends(case, exclusions, cited, sent):
    quote = {"app.py": (5, "    os.system(command)"), "safe.py": (1, "VALUE = 1")}[cited]
    with transaction() as db:
        db.get(Repository, case["repo"].id).scan_settings = {"exclusions": exclusions}
        earlier = SecurityScan(id=uid(), repository_id=case["repo"].id, actor_id=case["user"].id, connection_id="connection",
                               request_key=uid(), branch="main", head_sha=case["sha"], config={}, status="completed",
                               progress={}, stages={})
        db.add(earlier)
        db.flush()
        evidence = {"kind": "code", "fingerprint": digest("earlier"), "title": "Earlier shell finding", "path": "app.py",
                    "severity": "high", "source_sha": case["sha"], "source_hash": digest(SOURCE["app.py"]), "sources": ["mortis"],
                    "explanation": "Prose of the earlier model.", "evidence": [
                        {"revision": "current", "path": cited, "start_line": quote[0], "end_line": quote[0], "quote": quote[1]}]}
        finding = SecurityFinding(id=uid(), repository_id=case["repo"].id, fingerprint=evidence["fingerprint"], state="open",
                                  kind="code", severity="high", title=evidence["title"], path="app.py", first_scan_id=earlier.id,
                                  last_scan_id=earlier.id, evidence=evidence, version=0)
        db.add(finding)
        finding_id = finding.id
    identity = start(case)
    perform(identity)
    requests = [json.dumps(body) for body in case["wire"] if "original_sha" in json.dumps(body)]
    with transaction() as db:
        verdict = db.scalar(select(SecurityOccurrence.snapshot).where(
            SecurityOccurrence.scan_id == identity, SecurityOccurrence.finding_id == finding_id))["verification"]
    if sent == "withheld":
        # The earlier finding cites a file that the repository now excludes: no request is sent for it.
        assert not requests and verdict["verdict"] == "uncertain" and "excluded from AI analysis" in verdict["explanation"]
        return
    assert len(requests) == 1 and "os.system(command)" in requests[0]
    assert ("Prose of the earlier model." in requests[0]) == (sent == "complete")


def test_cancel_with_a_request_in_flight_leaves_the_usage_unknown(case):
    started, release = Event(), Event()

    def slow(body):
        started.set()
        assert release.wait(10)
        return answer(body)

    case["answer"] = slow
    identity = start(case, concurrency=1)
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(perform, identity)
        try:
            assert started.wait(10)
            with transaction() as db:
                security.cancel(db, db.get(SecurityScan, identity))
        finally:
            release.set()
        worker.result(timeout=10)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        # The request was sent before the cancel and its usage was not settled: the total is not a known number.
        assert scan.status == "cancelled" and scan.progress["tokens"] is None and scan.report["tokens"] is None
        assert not db.scalar(select(SecurityFinding))


def test_host_error_before_a_request_fails_its_unit_and_keeps_the_usage_known(case, monkeypatch):
    create = analysis.workflow_task

    def workflow_task(db, plan_id, attempt, specification):
        if not case["wire"]:  # The first unit: the durable layer refuses the task before any request.
            case["wire"].append("refused")
            raise ValueError("Saved workflow task inputs are immutable; start new work for changed evidence")
        return create(db, plan_id, attempt, specification)

    monkeypatch.setattr(analysis, "workflow_task", workflow_task)
    identity = start(case, concurrency=1)
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        statuses = sorted(task["status"] for key, task in scan.progress["tasks"].items() if key.startswith("analysis:"))
        # One unit failed; the other units ran and the total is the real usage, not "unknown".
        assert scan.status == "partial" and statuses == ["completed", "failed"], scan.error
        assert "immutable" in scan.error and "Token usage is unknown" not in scan.error
        assert scan.progress["tokens"] == 12 * (len(case["wire"]) - 1)


def saved_finding(case, kind, **evidence):
    """An open finding of an earlier scan, saved with the given scanner evidence."""
    with transaction() as db:
        earlier = SecurityScan(id=uid(), repository_id=case["repo"].id, actor_id=case["user"].id, connection_id="connection",
                               request_key=uid(), branch="main", head_sha=case["sha"], config={}, status="completed",
                               progress={}, stages={})
        db.add(earlier)
        db.flush()
        evidence = {"kind": kind, "fingerprint": digest(kind), "title": "Saved finding", "path": "bun.lock", "severity": "high",
                    "source_sha": case["sha"], "source_hash": digest("old"), "sources": ["trivy"], **evidence}
        finding = SecurityFinding(id=uid(), repository_id=case["repo"].id, fingerprint=evidence["fingerprint"], state="open",
                                  kind=kind, severity="high", title="Saved finding", path="bun.lock", first_scan_id=earlier.id,
                                  last_scan_id=earlier.id, evidence=evidence, version=1, issue={})
        db.add(finding)
        return finding.id


def test_invalid_saved_finding_is_set_aside_and_the_scan_continues(case):
    # The dependency evidence has no installed version: Mortis Engine cannot use the finding as history.
    finding_id = saved_finding(case, "dependency", rule_id="CVE-2026-1", package="example", fixed_version="1.1.0")
    identity = start(case)
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "partial"
        assert f"Previous security finding {finding_id} was set aside" in scan.error
        assert scan.error in scan.report["problems"][0]
        # The finding is not closed, not verified and not observed; its row stays as it was.
        finding = db.get(SecurityFinding, finding_id)
        assert (finding.state, finding.version, finding.last_scan_id != identity) == ("open", 1, True)
        assert not db.scalar(select(SecurityOccurrence.id).where(SecurityOccurrence.finding_id == finding_id))
        # The scan continued: the analysis found and saved the code finding.
        assert db.scalar(select(SecurityFinding.id).where(SecurityFinding.kind == "code", SecurityFinding.last_scan_id == identity))


def test_saved_secret_with_invalid_redaction_metadata_fails_the_scan_and_names_the_finding(case):
    finding_id = saved_finding(case, "secret", rule_id="fixture", identity="0" * 64, match_offset=0)  # No `match_bytes`.
    identity = start(case)
    perform(identity)
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert (scan.status, scan.error) == ("failed", "Historical secret metadata is invalid; source cannot be safely "
                                             f"redacted. Finding {finding_id}: Saved finding (bun.lock).")
        assert db.get(SecurityFinding, finding_id).state == "open"
    assert not case["wire"]


def test_trivy_name_is_looked_up_in_path(monkeypatch, tmp_path):
    installed = tmp_path / "trivy"
    installed.write_text("#!/bin/sh\n")
    installed.chmod(0o755)
    monkeypatch.setattr(security_engine.process, "child_environment", lambda: {"PATH": str(tmp_path)})
    sent = {}
    monkeypatch.setattr(security_engine.scanner, "trivy", lambda item, timeout, stopped, **kwargs: sent.update(kwargs))
    security_engine.trivy(None, 300, lambda: False)
    assert sent["binary"] == str(installed)


def test_the_scanner_settlement_does_not_wait_for_its_own_lease_renewal(case, monkeypatch):
    """The cancellation check renews a short lease in another transaction; under the job lock it waited forever."""
    from code_mortis.core.db import engine

    case["trivy"]["findings"] = [{
        "kind": "infrastructure", "fingerprint": digest("fixture"), "title": "Shell call", "path": "app.py",
        "severity": "medium", "rule_id": "FIXTURE-1", "resource": "", "source_sha": case["sha"],
        "source_hash": digest(SOURCE["app.py"]), "sources": ["trivy"]}]
    perform(start(case))
    identity = start(case)  # The saved finding is compared with the renamed files, which checks for cancellation.
    trivy = security_engine.trivy

    def slow_trivy(*args):
        result = trivy(*args)
        time.sleep(1.1)  # The check asks the database at most once a second.
        with transaction() as db:
            db.scalar(select(Job).where(Job.payload["scan_id"].as_string() == identity)).lease_until = now() + timedelta(minutes=4)
        return result

    monkeypatch.setattr(security_engine, "trivy", slow_trivy)
    with engine().connect() as admin:
        admin.exec_driver_sql("ALTER DATABASE mortis_test SET lock_timeout = '3s'")
        admin.commit()
        engine().dispose()
        try:
            perform(identity)
        finally:
            admin.exec_driver_sql("ALTER DATABASE mortis_test RESET lock_timeout")
            admin.commit()
            engine().dispose()
    with transaction() as db:
        scan = db.get(SecurityScan, identity)
        assert scan.status == "completed", scan.error
