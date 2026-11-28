"""Mark fully executed security scans complete when only a proposal was inconclusive."""

import sqlalchemy as sa
from alembic import op

revision = "20261128_security_scan_status"
down_revision = "20261128_mcp_tasks"
branch_labels = None
depends_on = None

UNCERTAIN = "A proposed security finding requires additional verification."
INCOMPLETE_EVIDENCE = "Required security evidence remains unavailable:"
STALE_HISTORY = "Finding history changed during assessment."


def complete_except_verdicts(row):
    stages, progress, coverage, report = (row[key] for key in ("stages", "progress", "coverage", "report"))
    if not all(isinstance(value, dict) for value in (stages, progress, coverage, report)):
        return False
    expected_stages = {"snapshot": "completed", "trivy": "completed", "analysis": "completed",
                       "assessment": "partial", "verification": "completed", "report": "completed"}
    for name, status in expected_stages.items():
        stage = stages.get(name)
        if not isinstance(stage, dict) or stage.get("status") != status:
            return False
        if name in {"analysis", "assessment", "verification"}:
            total = stage.get("total")
            failed = stage.get("failed", 0 if name == "verification" else None)
            completed = stage.get("completed")
            if (type(total) is not int or type(completed) is not int or type(failed) is not int
                    or total < 0 or completed != total or failed != 0):
                return False
    if (report.get("schema_version") != "code-mortis.security/v1" or report.get("status") != "partial"
            or report.get("scan_id") != row["id"] or report.get("commit") != row["head_sha"]
            or coverage.get("problems") != [] or report.get("coverage") != coverage):
        return False
    resume = progress.get("assessment_resume")
    if type(progress.get("tokens")) is not int:
        return False
    if resume is not None and (not isinstance(resume, dict) or resume.get("remaining")):
        return False

    tasks, inventory = progress.get("tasks"), coverage.get("inventory")
    if not isinstance(tasks, dict) or not isinstance(inventory, dict) or any(not isinstance(value, dict) for value in inventory.values()):
        return False
    if any(not isinstance(task, dict) or task.get("status") != "completed" or not isinstance(task.get("result"), dict)
           for task in tasks.values()):
        return False
    units = [{"task": key, **{name: value for name, value in task.items()
                             if name not in {"result", "proposal", "history_retry"}}} for key, task in tasks.items()]
    if coverage.get("units") != units:
        return False
    analysis_keys = ["analysis:" + path for path, value in inventory.items() if value.get("code")]
    if (len(analysis_keys) != stages["analysis"].get("total")
            or set(analysis_keys) != {key for key in tasks if key.startswith("analysis:")}):
        return False
    proposals = []
    for key in analysis_keys:
        result = tasks[key]["result"]
        if not isinstance(result.get("findings"), list) or result.get("required_paths") != []:
            return False
        proposals.extend(result["findings"])
    assessment_tasks = {key: task for key, task in tasks.items() if key.startswith("assessment:")}
    expected_proposals = {f"assessment:{index}": proposal for index, proposal in enumerate(proposals)}
    if (len(proposals) != stages["assessment"]["total"]
            or {key: task.get("proposal") for key, task in assessment_tasks.items()} != expected_proposals):
        return False

    unsettled = []
    for task in assessment_tasks.values():
        result = task["result"]
        verdict, explanation = result.get("verdict"), result.get("explanation")
        if (task.get("stale_history") or task.get("assessment_incomplete") or result.get("required_paths") != []
                or not isinstance(task["proposal"], dict) or verdict not in ("confirmed", "rejected", "uncertain")
                or not isinstance(explanation, str)
                or not isinstance(result.get("evidence"), list)
                or explanation.startswith((INCOMPLETE_EVIDENCE, STALE_HISTORY))):
            return False
        if verdict == "uncertain":
            # Redaction can hide the generated missing-evidence prefix in legacy results.
            visible, mask, _ = explanation.partition("[redacted]")
            if "assessment_incomplete" not in task and mask and INCOMPLETE_EVIDENCE.startswith(visible):
                return False
            unsettled.append({"proposal": task["proposal"], "assessment": result})
    verifications = [task["result"] for key, task in tasks.items() if key.startswith("verification:")]
    if (len(analysis_keys) + len(assessment_tasks) + len(verifications) != len(tasks)
            or len(verifications) > stages["verification"]["total"]
            or any(result.get("verdict") not in ("fixed", "still_present") for result in verifications)):
        return False
    problems = [UNCERTAIN] * len(unsettled)
    return (bool(unsettled) and report.get("unsettled_candidates") == unsettled and report.get("problems") == problems
            and row["error"] == "; ".join(problems)[:2000])


def upgrade():
    scans = sa.table("security_scans", sa.column("id", sa.String()), sa.column("head_sha", sa.String()),
                     sa.column("status", sa.String()), sa.column("error", sa.Text()), sa.column("stages", sa.JSON()),
                     sa.column("progress", sa.JSON()), sa.column("coverage", sa.JSON()), sa.column("report", sa.JSON()),
                     sa.column("cancel_requested", sa.Boolean()), sa.column("finished_at", sa.DateTime(timezone=True)))
    activities = sa.table("security_activities", sa.column("id", sa.String()), sa.column("scan_id", sa.String()),
                          sa.column("action", sa.String()), sa.column("detail", sa.JSON()),
                          sa.column("created_at", sa.DateTime(timezone=True)))
    connection = op.get_bind()
    candidates = sa.select(scans).where(scans.c.status == "partial", scans.c.finished_at.is_not(None),
                                      scans.c.cancel_requested.is_(False), scans.c.error.startswith(UNCERTAIN))
    for row in connection.execute(candidates.execution_options(yield_per=25)).mappings():
        if not complete_except_verdicts(row):
            continue
        stages, report = row["stages"], row["report"]
        stages["assessment"]["status"] = "completed"
        connection.execute(scans.update().where(scans.c.id == row["id"]).values(
            status="completed", error=None, stages=stages, report={**report, "status": "completed", "problems": []}))
        for filters in ((activities.c.action == "scan_completed",),
                        (activities.c.action == "scan_stage", activities.c.detail["stage"].as_string() == "assessment")):
            event = connection.execute(sa.select(activities.c.id, activities.c.detail).where(
                activities.c.scan_id == row["id"], *filters).order_by(
                    activities.c.created_at.desc(), activities.c.id.desc()).limit(1)).mappings().first()
            if event and isinstance(event["detail"], dict) and event["detail"].get("status") == "partial":
                connection.execute(activities.update().where(activities.c.id == event["id"]).values(
                    detail={**event["detail"], "status": "completed"}))


def downgrade():
    pass  # Preserve the corrected status and its original evidence.
