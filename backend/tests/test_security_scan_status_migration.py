from copy import deepcopy
from datetime import timedelta

from alembic import command
from alembic.config import Config

from code_mortis.core.db import now, transaction, uid
from code_mortis.models import SecurityActivity, SecurityFinding, SecurityOccurrence, SecurityScan
from code_mortis.security_scans.engine import redact_secrets

UNCERTAIN = "A proposed security finding requires additional verification."
MISSING_EVIDENCE = "Required security evidence remains unavailable:"


def save_scan(db, seed, *, variant):
    identity, finished_at = uid(), now()
    head_sha = "a" * 40
    proposal = {"path": "app.py", "title": "An unproven condition"}
    assessment = {"verdict": "uncertain", "finding_id": None, "explanation": "Input control remains unproven.",
                  "required_paths": [], "evidence": []}
    analysis = {"status": "completed", "tokens": 10, "result": {"findings": [proposal], "required_paths": []}}
    task = {"status": "completed", "tokens": 5, "proposal": proposal, "result": assessment}
    tasks = {"analysis:app.py": analysis, "assessment:0": task}
    stages = {
        "snapshot": {"status": "completed", "files": 1},
        "trivy": {"status": "completed", "findings": 0},
        "analysis": {"status": "completed", "total": 1, "completed": 1, "failed": 0, "files": 1, "candidates": 1},
        "assessment": {"status": "partial", "total": 1, "completed": 1, "failed": 0},
        "verification": {"status": "completed", "total": 0, "completed": 0, "failed": 0, "findings": 0},
        "report": {"status": "completed"},
    }
    problems = [UNCERTAIN]
    if variant == "incomplete scanner":
        stages["trivy"]["status"] = "partial"
        problems.append("The vulnerability database is stale.")
    elif variant == "failed assessment":
        task["status"] = "failed"
        stages["assessment"].update(completed=0, failed=1)
    elif variant == "invalidated history":
        task["stale_history"] = True
    elif variant == "legacy invalidated history":
        assessment["explanation"] = "Finding history changed during assessment. Retry this scan."
    elif variant == "missing evidence":
        assessment["explanation"] = f"{MISSING_EVIDENCE} dependency.py."
    elif variant in {"redacted missing evidence", "fully masked missing evidence prefix"}:
        secret = "security" if variant == "redacted missing evidence" else MISSING_EVIDENCE
        assessment["explanation"] = redact_secrets(f"{MISSING_EVIDENCE} dependency.py.", [secret])
        assert "[redacted]" in assessment["explanation"]
    elif variant == "redacted ordinary uncertainty":
        assessment["explanation"] = redact_secrets("Input synthetic-secret is unproven.", ["synthetic-secret"])
    elif variant == "structured missing evidence":
        task["assessment_incomplete"] = True
    elif variant == "mismatched proposal":
        task["proposal"] = {**proposal, "title": "Unrelated checkpoint"}
    elif variant == "missing fix verification":
        stages["verification"].update(total=1, completed=0)
    elif variant == "extra fix verification":
        tasks["verification:unrelated"] = {"status": "completed", "tokens": 0, "result": {"verdict": "fixed"}}
    elif variant == "legacy verification":
        del stages["verification"]["failed"]
    elif variant == "malformed task":
        task["result"] = []

    units = [{"task": key, **{name: value for name, value in task.items() if name not in {"result", "proposal"}}}
             for key, task in tasks.items()]
    if variant == "mismatched coverage":
        units[1]["tokens"] = 8
    coverage = {"inventory": {"app.py": {"code": True}}, "units": units, "problems": []}
    report = {"schema_version": "code-mortis.security/v1", "scan_id": identity, "commit": head_sha,
              "status": "partial", "problems": problems, "grade": "D", "coverage": coverage,
              "unsettled_candidates": [{"proposal": task["proposal"], "assessment": assessment}],
              "findings": [{"finding_id": "finding-" + identity[:8], "state": "open"}]}
    row = SecurityScan(
        id=identity, request_key=uid(), repository_id=seed["repo"].id, actor_id=seed["user"].id,
        connection_id=seed["connection"].id, branch="main", head_sha=head_sha, config={"task_contract": "security-task/v4"},
        status="partial", error="; ".join(problems), finished_at=finished_at, grade="D", stages=stages,
        progress={"tasks": tasks, "tokens": 15, "execution": "job:1"}, coverage=coverage, report=report,
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    finding_id = report["findings"][0]["finding_id"]
    db.add(SecurityFinding(id=finding_id, repository_id=row.repository_id, fingerprint=identity, state="open",
                           kind="code", severity="high", title="A confirmed finding", path="other.py",
                           first_scan_id=identity, last_scan_id=identity, evidence={"evidence": "Saved proof"}, version=3))
    db.flush()
    occurrence = SecurityOccurrence(id=uid(), scan_id=identity, finding_id=finding_id, outcome="present",
                                    snapshot={"state": "open", "version": 3})
    db.add(occurrence)
    older = {"stage": "assessment", "status": "partial", "note": "Earlier attempt"}
    activity = {
        "earlier": SecurityActivity(id=uid(), scan_id=identity, action="scan_stage",
                                    detail=older, created_at=finished_at - timedelta(minutes=1)),
        "assessment": SecurityActivity(id=uid(), scan_id=identity, action="scan_stage",
                                       detail={"stage": "assessment", "status": "partial", "note": "Final assessment"},
                                       created_at=finished_at - timedelta(seconds=1)),
        "completion": SecurityActivity(id=uid(), scan_id=identity, action="scan_completed",
                                       detail={"status": "partial", "current": True, "grade": "D"},
                                       created_at=finished_at),
    }
    db.add_all(activity.values())
    return {"scan": identity, "occurrence": occurrence.id, "finding": finding_id,
            "activity": {key: (event.id, deepcopy(event.detail), event.created_at) for key, event in activity.items()},
            "finished_at": row.finished_at, "activity_xid": row.activity_xid, "stages": deepcopy(stages),
            "progress": deepcopy(row.progress), "report": deepcopy(report), "error": row.error}


def test_complete_historical_scan_when_only_assessment_verdict_is_inconclusive(seed):
    config = Config("alembic.ini")
    command.downgrade(config, "20261128_mcp_tasks")
    variants = ("complete", "legacy verification", "incomplete scanner", "failed assessment", "invalidated history",
                "legacy invalidated history", "missing evidence", "redacted missing evidence",
                "fully masked missing evidence prefix", "redacted ordinary uncertainty",
                "structured missing evidence", "mismatched proposal",
                "missing fix verification", "extra fix verification", "mismatched coverage", "malformed task")
    try:
        with transaction() as db:
            saved = {variant: save_scan(db, seed, variant=variant) for variant in variants}
    finally:
        command.upgrade(config, "head")

    with transaction() as db:
        for variant, original in saved.items():
            scan = db.get(SecurityScan, original["scan"])
            complete = variant in {"complete", "legacy verification", "redacted ordinary uncertainty"}
            status = "completed" if complete else "partial"
            assert scan.status == status, variant
            assert scan.error == (None if complete else original["error"])
            assert (scan.finished_at, scan.activity_xid, scan.progress, scan.grade) == (
                original["finished_at"], original["activity_xid"], original["progress"], "D")
            expected_stages, expected_report = original["stages"], original["report"]
            if complete:
                expected_stages["assessment"]["status"] = "completed"
                expected_report.update(status="completed", problems=[])
            assert scan.stages == expected_stages
            assert scan.report == expected_report
            assert scan.coverage == expected_report["coverage"]
            finding = db.get(SecurityFinding, original["finding"])
            assert (finding.state, finding.version, finding.evidence) == ("open", 3, {"evidence": "Saved proof"})
            occurrence = db.get(SecurityOccurrence, original["occurrence"])
            assert (occurrence.outcome, occurrence.snapshot) == ("present", {"state": "open", "version": 3})
            for event_name, (event_id, detail, created_at) in original["activity"].items():
                event = db.get(SecurityActivity, event_id)
                if complete and event_name != "earlier":
                    detail["status"] = "completed"
                assert (event.detail, event.created_at) == (detail, created_at)
