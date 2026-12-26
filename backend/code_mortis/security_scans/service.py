"""Repository security lifecycle. Absence never substitutes for fix evidence."""

import asyncio
import json
import re
import time
from datetime import datetime, timedelta
from functools import partial
from urllib.parse import quote

from fastapi import HTTPException
from mortis_engine.security_scans import service as engine_service
from mortis_engine.security_scans.policy import SCAN_POLICY
from sqlalchemy import func, select

from code_mortis.api_tokens.provenance import TransientAuthorizationError
from code_mortis.core import file_policy
from code_mortis.core.analysis import (
    EXECUTION_LIMITS,
    ROLLING_BUDGET,
    attempts_usage,
    engine_snapshot,
    fingerprint,
    job_live,
    new_engine_snapshot,
    require_execution_engine,
)
from code_mortis.core.config import settings
from code_mortis.core.db import now, transaction, uid
from code_mortis.core.engine_session import DurableSession
from code_mortis.core.errors import InferenceOutputError, ReviewStopped, RunnerBlocked, spaced
from code_mortis.core.security import clean_text, digest, safe_repo_name, unseal
from code_mortis.core.shared_execution import RETIRED_MESSAGE, is_shared
from code_mortis.integrations import github
from code_mortis.models import (
    AnalysisPlan,
    AnalysisTask,
    Connection,
    ConnectionGrant,
    Installation,
    Job,
    Membership,
    Repository,
    ReviewRun,
    SecurityActivity,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
    User,
)
from code_mortis.reviews import diagnostics as result_diagnostics
from code_mortis.reviews.service import authorize_connection, connection_snapshot, enqueue, same_connection
from code_mortis.schemas.common import ScanLimits, ScanSettings, SecuritySummary
from code_mortis.schemas.security import SecurityScanOut
from code_mortis.security_scans import engine as security_engine
from code_mortis.security_scans import payload

ACTIVE = {"queued", "running", "blocked"}
STAGES = ("snapshot", "trivy", "analysis", "assessment", "verification", "report")
RATING_POLICY = "highest-unresolved-severity/v1"
ASSESSMENT_TARGETS = "direct-history/v1"
EARLIER_FLOW_MESSAGE = "This security scan was saved by an earlier scan workflow and cannot continue. Start a new scan."


class ScanStopped(ReviewStopped):
    """A host condition that ends the whole scan. Mortis Engine lets it reach `perform` unchanged."""


class ScanSession(DurableSession):
    """One session for a whole scan. The durable plan holds the scan budget and the stage budgets."""

    def __init__(self, connection, credentials, *, budget, capped, **options):
        super().__init__(connection, credentials, **options)
        self.budget, self.capped = budget, capped
        self.demand = None  # Units that still share the scan budget; `perform` sets it from the Engine progress.
        self.supplied = None  # `supplied(stage, context)` returns the context that the model may receive, or raises.
        self.units = {}  # Unit key -> the tokens of its requests, and whether an earlier scan supplied all of them.
        self.requested = {}  # Unit key -> the paths that the model asked for.

    def allowance(self, token_budget):
        return None if self.budget is None else max(0, self.budget - (self.tokens or 0))

    def task(self, stage, key):
        phase = stage.removeprefix("security_")
        return {**self.owner, "stage": "security", **({"scan_phase": phase} if phase in self.capped else {}),
                **({"budget_demand": self.demand} if self.demand else {})}

    def _charge(self, usage, key=None):
        if usage is None:
            # The error carried no usage. It is unknown only if a request of this task was sent and not settled.
            with transaction() as db:
                task = "workflow:security:" + fingerprint(key)
                usage = {"tokens": 0 if plan_usage(db, self.owner["scan_id"], pending=True, task=task) is not None else None}
        super()._charge(usage, key)
        unit = self.units.setdefault(key.partition(":pass:")[0], {"tokens": 0, "reused": True})
        amount = (usage or {}).get("tokens")
        known = type(amount) is int and amount >= 0 and unit["tokens"] is not None
        unit["tokens"] = unit["tokens"] + amount if known else None
        unit["reused"] = unit["reused"] and bool((usage or {}).get("reused"))

    async def ask(self, stage, key, *, context, **request):
        if self.supplied:
            context = self.supplied(stage, context)
        return await super().ask(stage, key, context=context, **request)

    async def send(self, stage, key, request, **options):
        try:
            value = await super().send(stage, key, request, **options)
            self.requested.setdefault(key.partition(":pass:")[0], set()).update(
                (value.get("result") or {}).get("required_paths", ()))
            return value
        except TransientAuthorizationError as exc:
            raise ScanStopped(str(exc)) from exc
        except RunnerBlocked as exc:
            if exc.reason != "prompt_limit" or self.tokens is None:
                raise ScanStopped(str(exc)) from exc
            raise InferenceOutputError("Necessary security context exceeds the connection's per-prompt limit; "
                                       "this task was withheld.", exc.usage) from exc
        except InferenceOutputError as exc:
            if self.tokens is None:  # A failed request ends its unit. Unknown usage ends the scan.
                raise ScanStopped("Token usage is unknown; further AI checks require an explicit retry.") from exc
            raise


def history_entry(row):
    return {**finding_snapshot(row), "fingerprint": row.fingerprint}


def engine_finding(old):
    """A saved finding as Mortis Engine scan history."""
    # shortcut: a resolved finding whose issue closure is pending is sent as open, because the Engine
    # verifies open findings only. Remove this when the Engine can verify a finding that the host names.
    return {**old, "state": "open"} if old["state"] == "resolved" and old["pending_close"] else old


def activity(db, action, *, scan=None, finding=None, actor=None, **detail):
    db.add(SecurityActivity(id=uid(), scan_id=scan.id if scan else None,
                           finding_id=finding.id if finding else None,
                           actor_id=actor.id if actor else None, action=action, detail=detail))


def authorize(db, repo, actor, connection, *, fresh=True):
    if not repo or not repo.active or not (installation := db.get(Installation, repo.installation_id)) or not installation.active:
        raise ValueError("The repository or GitHub installation is no longer available.")
    if not actor or not actor.enabled or not db.get(Membership, actor.id):
        raise ValueError("The user requesting this security scan no longer has access.")
    if not connection:
        raise ValueError("The selected AI connection no longer exists.")
    authorize_connection(db, connection, repo, "manual", actor, check_repository=False)
    if connection.kind != "api":
        if not db.get(ConnectionGrant, (connection.id, repo.id)):
            raise ValueError("Authorize this repository on your personal AI connection before scanning it.")
        if connection.auth_status != "connected":
            raise RunnerBlocked("authentication")
    return github.authorize_repo(db, actor, repo.full_name, write=True) if fresh else None


def branch_head(full_name, token, remote=None):
    safe_repo_name(full_name)
    remote = remote or github.request("GET", f"/repos/{full_name}", token)
    branch = remote.get("default_branch")
    if not isinstance(branch, str) or not branch or len(branch) > 255:
        raise ValueError("GitHub did not return a valid default branch.")
    commit = github.request("GET", f"/repos/{full_name}/commits/{quote(branch, safe='')}", token)
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("GitHub did not return a valid default-branch commit.")
    return {"default_branch": branch, "head_sha": sha, "checked_at": now().isoformat()}


def without_request_timeout(config):
    connection = config["connection"]
    return {**config, "connection": {**connection, "options": {
        key: value for key, value in connection["options"].items() if key != "timeout_sec"}}}


def checkpoint_config(config):
    return {**config, "limits": {key: value for key, value in config["limits"].items() if key != "concurrency"}}


def create_scan(db, repo, actor, body, remote=None, parent=None):
    connection = db.get(Connection, body.connection_id)
    if parent:
        require_execution_engine(parent.config)
        if "scan_policy" not in parent.config:
            raise HTTPException(409, EARLIER_FLOW_MESSAGE)
    else:
        new_engine_snapshot(repo.settings)
    authorized = authorize(db, repo, actor, connection, fresh=remote is None)
    freshness = branch_head(repo.full_name, github.installation_token(db, repo.installation_id), remote or authorized)
    scan_settings = db.scalar(select(Repository.scan_settings).where(Repository.id == repo.id).with_for_update())
    existing = db.scalar(select(SecurityScan).where(SecurityScan.request_key == body.request_key))
    if existing:
        if existing.repository_id != repo.id or existing.actor_id != actor.id:
            raise HTTPException(409, "This scan request identity is already in use.")
        return existing
    active = db.scalar(select(SecurityScan).where(SecurityScan.repository_id == repo.id, SecurityScan.status.in_(ACTIVE)))
    if active:
        raise HTTPException(409, f"A security scan is already active for this repository: {active.id}.",
                            headers={"Location": f"/api/v1/security/scans/{active.id}", "X-Active-Security-Scan": active.id})
    if parent and (parent.branch != freshness["default_branch"] or parent.head_sha != freshness["head_sha"]):
        raise HTTPException(409, "The default branch changed. Start a new scan instead of retrying the old revision.")
    workflow = parent is None or parent.config.get("execution_limits") == EXECUTION_LIMITS
    if parent is None:
        selected = ScanSettings.model_validate(scan_settings)
        limits = {**selected.model_dump(exclude_defaults=True), **selected.model_dump(include=set(ScanLimits.model_fields))}
    else:
        limits = {"concurrency": 1, **parent.config["limits"]}
    limits.update(body.model_dump(include=set(ScanLimits.model_fields), exclude_unset=True))
    if connection.kind != "api":
        limits["concurrency"] = 1
    config = {"connection": connection_snapshot(connection, workflow=workflow),
              "limits": limits,
              "policy": security_engine.POLICY, "rating_policy": RATING_POLICY,
              "trivy_version": settings().trivy_version, "language": repo.settings.get("language", "English")}
    config.update(engine_snapshot(parent.config) if parent else new_engine_snapshot(repo.settings))
    if workflow:
        config["execution_limits"] = EXECUTION_LIMITS
        if parent is None or "budget_schedule" in parent.config:
            config["budget_schedule"] = parent.config["budget_schedule"] if parent else ROLLING_BUDGET
    if parent is None or "task_contract" in parent.config:
        config["task_contract"] = parent.config["task_contract"] if parent else security_engine.TASK_CONTRACT
    if parent is None or "assessment_targets" in parent.config:
        config["assessment_targets"] = parent.config["assessment_targets"] if parent else ASSESSMENT_TARGETS
    config["scan_policy"] = parent.config["scan_policy"] if parent else SCAN_POLICY
    config["connection"]["model"] = body.model.strip() or (repo.settings.get("model") if repo.connection_id == connection.id else None) or connection.model
    if not config["connection"]["model"]:
        raise ValueError("Choose a model before starting a security scan.")
    if parent:
        # Retain inert metadata in immutable retry identities without restoring its adapter.
        if "ocr_version" in parent.config["connection"]:
            config["connection"]["ocr_version"] = parent.config["connection"]["ocr_version"]
        original = {**parent.config, **engine_snapshot(parent.config), "limits": {**parent.config["limits"],
                    "concurrency": parent.config["limits"].get("concurrency", 1) if workflow else config["limits"]["concurrency"]}}
        if without_request_timeout(config) != without_request_timeout(original):
            raise HTTPException(409, "Retry must use the original connection, model and limits. Start a new scan to change them.")
    run = SecurityScan(id=uid(), repository_id=repo.id, actor_id=actor.id, connection_id=connection.id,
                       parent_id=parent.id if parent else None, request_key=body.request_key,
                       branch=freshness["default_branch"], head_sha=freshness["head_sha"], config=config,
                       stages={name: {"status": "pending"} for name in STAGES},
                       progress={"freshness": freshness, "tasks": {}, "tokens": 0})
    from code_mortis.mcp import provenance as _mcp

    run.progress = _mcp.attach_progress(run.progress)
    db.add(run)
    db.flush()
    enqueue(db, "security_scan", {"scan_id": run.id})
    activity(db, "scan_queued", scan=run, actor=actor, commit=run.head_sha)
    return run


def summaries(db, repository_ids):
    ids = list(repository_ids)
    if not ids:
        return {}
    scans = (select(SecurityScan.repository_id, SecurityScan.id).where(SecurityScan.repository_id.in_(ids))
             .distinct(SecurityScan.repository_id)
             .order_by(SecurityScan.repository_id, SecurityScan.created_at.desc(), SecurityScan.id.desc()))
    latest = {row.repository_id: row for row in db.execute(scans.add_columns(
        SecurityScan.status, SecurityScan.created_at, SecurityScan.progress["freshness"].label("freshness"),
    ))}
    graded = {row.repository_id: row for row in db.execute(scans.add_columns(
        SecurityScan.head_sha, SecurityScan.branch, SecurityScan.finished_at,
    ).where(SecurityScan.grade.is_not(None)))}
    counts = {}
    for repo_id, severity, count in db.execute(select(SecurityFinding.repository_id, SecurityFinding.severity, func.count())
        .where(SecurityFinding.repository_id.in_(ids), SecurityFinding.state.in_(["open", "accepted_risk"]))
        .group_by(SecurityFinding.repository_id, SecurityFinding.severity)):
        counts.setdefault(repo_id, {})[severity] = count
    result = {}
    for identity in ids:
        scan, grade = latest.get(identity), graded.get(identity)
        data = SecuritySummary(counts=counts.get(identity, {}))
        if scan:
            fresh = scan.freshness or {}
            data.coverage = "complete" if scan.status == "completed" else "incomplete"
            data.latest_scan_id, data.latest_status, data.latest_at = scan.id, scan.status, scan.created_at
            for name in ("default_branch", "head_sha", "checked_at"):
                if fresh.get(name):
                    setattr(data, name, datetime.fromisoformat(fresh[name]) if name == "checked_at" else fresh[name])
            if grade:
                data.grade = grade_for(counts.get(identity, {}))
                data.grade_scan_id, data.grade_sha, data.graded_at = grade.id, grade.head_sha, grade.finished_at
            data.state = "current" if grade and scan.id == grade.id and scan.status == "completed" else "incomplete"
            checked = datetime.fromisoformat(fresh["checked_at"]) if fresh.get("checked_at") else None
            if fresh.get("error") or not checked or (now() - checked).total_seconds() > 600:
                data.freshness = "unavailable"
            elif grade and (grade.head_sha != fresh.get("head_sha") or grade.branch != fresh.get("default_branch")):
                data.freshness = "outdated"
            else:
                data.freshness = "current"
            if data.freshness != "current":
                data.state = data.freshness
        result[identity] = data
    return result


def grade_for(severities):
    severities = set(severities)
    if severities - security_engine.SEVERITIES:
        return None
    return next((grade for severity, grade in [("critical", "F"), ("high", "D"), ("medium", "C"), ("low", "B")]
                 if severity in severities), "A")


def validation_problem(path, feedback, *, task="analysis"):
    if (feedback or {}).get("kind") in {"context_limit", "redaction"}:
        return f"Security task withheld for {path}: {feedback.get('reason', 'Context could not be safely supplied')}."
    if (feedback or {}).get("kind") == "delivery":
        return f"AI result delivery failed for {path}: {feedback['reason']}" + (
            " " + result_diagnostics.explanation(feedback["transport"]) if feedback.get("transport") else "")
    if (feedback or {}).get("kind") == "citation_selection":
        path = feedback.get("path", path)
        return f"AI source selection is invalid in {path}: {feedback.get('reason', 'source reference or line range was not supplied')}."
    if (feedback or {}).get("reason") in {"quote is not verbatim text within the cited source lines", "invalid source line range"}:
        path = feedback.get("path", path)
        return f"AI citation mismatch in {path}: the quoted text or line numbers do not match the supplied source."
    label = "Proposed finding" if task == "assessment" else "Source analysis"
    return f"{label} could not be validated: {path}."


def redact_finding_text(db, finding, text):
    secrets = []
    scan = db.get(SecurityScan, finding.last_scan_id)
    connection = db.get(Connection, scan.connection_id) if scan and scan.connection_id else None
    if connection:
        credentials = json.loads(unseal(connection.secret))
        secrets = [credentials.get("api_key", ""), *credentials.get("extra_headers", {}).values()]
    rules = [secret.evidence for secret in db.scalars(select(SecurityFinding).where(
        SecurityFinding.repository_id == finding.repository_id, SecurityFinding.kind == "secret"))]
    return security_engine.redact_secrets(text, secrets, rules)


def connection_busy(db, connection_id, *, scan_id=None, run_id=None, job_id=None):
    scans = select(SecurityScan.id).where(SecurityScan.connection_id == connection_id, SecurityScan.status == "running")
    if scan_id:
        scans = scans.where(SecurityScan.id != scan_id)
    reviews = select(ReviewRun.id).where(ReviewRun.connection_id == connection_id, ReviewRun.status == "running")
    if run_id:
        reviews = reviews.where(ReviewRun.id != run_id)
    jobs = select(Job).where(Job.kind.in_(["generate_background", "generate_summary"]), Job.status == "running")
    if job_id:
        jobs = jobs.where(Job.id != job_id)
    for job in db.scalars(jobs):
        payload = job.payload
        selected = payload.get("connection_id") or payload.get("config", {}).get("connection", {}).get("id")
        if selected == connection_id and (not run_id or payload.get("run_id") != run_id):
            return True
    return db.scalar(scans.limit(1)) is not None or db.scalar(reviews.limit(1)) is not None


def cancel(db, scan, actor=None, reason="Security scan cancelled."):
    if scan.status not in ACTIVE:
        return
    scan.cancel_requested, scan.status, scan.finished_at, scan.error = True, "cancelled", now(), reason
    interrupt_work(scan)
    if scan.progress.get("tokens") is not None:
        # A request that is still in flight has no known usage yet.
        scan.progress = {**scan.progress, "tokens": plan_usage(db, scan.id, pending=True)}
    scan.stages = {name: {**value, "status": "cancelled"} if value.get("status") in {"running", "pending"} else value
                   for name, value in scan.stages.items()}
    scan.report = report_data(db, scan, [reason])
    activity(db, "scan_cancelled", scan=scan, actor=actor, reason=reason)


def interrupt_work(scan):
    tasks = scan.progress.get("tasks", {})
    if any(task["status"] == "running" for task in tasks.values()):
        scan.progress = {**scan.progress, "tokens": None, "tasks": {
            key: {**task, "status": "interrupted"} if task["status"] == "running" else task for key, task in tasks.items()}}


def cancel_access(db, *, repository_ids=None, connection_id=None, actor_id=None, reason="Security scan access was revoked."):
    query = select(SecurityScan).where(SecurityScan.status.in_(ACTIVE))
    if repository_ids is not None:
        query = query.where(SecurityScan.repository_id.in_(repository_ids))
    if connection_id:
        query = query.where(SecurityScan.connection_id == connection_id)
    if actor_id:
        query = query.where(SecurityScan.actor_id == actor_id)
    for scan in db.scalars(query.order_by(SecurityScan.id).with_for_update()):
        cancel(db, scan, reason=reason)


def executing(scan, claim):
    return scan and scan.status == "running" and (claim is None or scan.progress.get("execution") == claim)


def live_claim(db, claim, *, lock=False):
    if claim is None:
        return True
    job_id, _, attempt = claim.rpartition(":")
    return attempt.isdigit() and job_live(db.get(Job, job_id, with_for_update=lock or None), int(attempt), now())


def plan_usage(db, scan_id, *, pending=False, task=None):
    """Tokens of every request that the scan sent. None when the usage of one request is unknown.

    `pending` also counts a request in flight as unknown. `task` limits the answer to one durable task key.
    """
    return attempts_usage(db, AnalysisPlan.scan_id == scan_id, *([AnalysisTask.key == task] if task else []),
                          pending=pending)


def checkpoint(scan_id, key, state, *, claim=None, **values):
    authorization_error = None
    with transaction() as db:
        scan = db.scalar(select(SecurityScan).where(SecurityScan.id == scan_id).with_for_update())
        if not executing(scan, claim) or scan.cancel_requested or not live_claim(db, claim):
            raise ReviewStopped("Security scan is no longer running.")
        from code_mortis.api_tokens import provenance as _pat
        from code_mortis.mcp import provenance as _mcp

        if _mcp.scan_revoked(db, scan, repository_id=scan.repository_id):
            scan.cancel_requested = True
            raise ReviewStopped(_mcp.REVOKED_MESSAGE)
        try:
            pat_denied = _pat.scan_revoked(db, scan, repository_id=scan.repository_id)
        except TransientAuthorizationError as exc:
            if state not in {"completed", "failed"}:
                raise
            # Save already consumed usage and results before retrying authorization.
            authorization_error, pat_denied = exc, False
        if pat_denied:
            scan.cancel_requested = True
            raise ReviewStopped(_pat.REVOKED_MESSAGE)
        tasks = dict(scan.progress.get("tasks", {}))
        tasks[key] = {**tasks.get(key, {}), "status": state, **values}
        scan.progress = {**scan.progress, "tasks": tasks, "tokens": plan_usage(db, scan_id)}
    if authorization_error is not None:
        raise authorization_error
    return tasks[key]


def stage(scan_id, name, status, *, claim=None, **values):
    with transaction() as db:
        scan = db.scalar(select(SecurityScan).where(SecurityScan.id == scan_id).with_for_update())
        if executing(scan, claim) and not scan.cancel_requested and live_claim(db, claim):
            previous = scan.stages.get(name, {})
            scan.stages = {**scan.stages, name: {**previous, "status": status, **values}}
            if previous.get("status") != status:
                activity(db, "scan_stage", scan=scan, stage=name, status=status)


def finding_snapshot(row):
    return {"id": row.id, "state": row.state, "kind": row.kind, "severity": row.severity,
            "title": row.title, "path": row.path, "version": row.version, "evidence": row.evidence,
            "rotation": row.rotation, "pending_close": row.issue.get("desired_state") == "closed"}


def assessment_keys(value, item, history=(), *, primary_only=False):
    evidence = value.get("evidence", [])
    source_sha = item.sha
    if isinstance(evidence, dict):
        source_sha = evidence["source_sha"]
        ai_analysis = evidence.get("ai_analysis", {})
        citations = [*evidence.get("evidence", []), *evidence.get("locations", []),
                     *ai_analysis.get("evidence", []),
                     *(evidence.get("assessment") or {}).get("evidence", []),
                     *(ai_analysis.get("assessment") or {}).get("evidence", [])]
    else:
        citations = evidence
    def names(path):
        if source_sha != item.sha:
            try:
                return {path, item.renamed(source_sha, path)}
            except ValueError:
                pass  # Original paths and citation anchors still relate unavailable historical commits.
        return {path}

    if primary_only:
        return {("path", path) for path in names(value["path"])} | {
            ("anchor", path, quote) for citation in citations
            if (quote := citation.get("quote", "").strip()) for path in names(citation["path"])}
    paths = {value["path"], *(citation["path"] for citation in citations)}
    connected = {("path", path) for original in paths for path in names(original)} | {
        ("anchor", citation["quote"].strip()) for citation in citations if citation.get("quote", "").strip()}
    dependencies = [assessment_keys(old, item) for old in history]
    while True:
        expanded = connected.union(*(group for group in dependencies if connected & group))
        if expanded == connected:
            return connected
        connected = expanded


def assessment_fingerprint(proposal):
    return digest(json.dumps(["code", proposal["path"], proposal["category"],
                              proposal["evidence"][0]["quote"], proposal["title"]]))


def direct_assessment_history(proposal, history, item, fingerprint_match):
    keys = assessment_keys(proposal, item, primary_only=True)
    finding_ids = {fingerprint_match, *proposal.get("related_finding_ids", ())}
    return [old for old in history
            if (old["id"] in finding_ids or keys & assessment_keys(old, item, primary_only=True))
            and model_finding_allowed(old, item)]


def model_finding_allowed(finding, item):
    ai_policy = item.policy
    return not ai_policy or (
        not payload.excluded_source_paths(finding, ai_policy, additional_only=True)
        and not any(file_policy.additionally_excluded(path, ai_policy)
                    for kind, path in assessment_keys(finding, item) if kind == "path"))


def merged_observation(snapshot, evidence):
    previous = snapshot["evidence"]
    combined = combine_observation_sources({**previous, "ai_analysis": evidence}, evidence)
    return {**snapshot, "version": snapshot["version"] + 1, "evidence": combined}


def combine_observation_sources(evidence, previous):
    return {**evidence, "sources": sorted(set(previous.get("sources", [])) | set(evidence.get("sources", [])))}


def pin_history(scan, identity, before):
    """Keep a finding as it was before this scan first changed it (None: this scan created it)."""
    history = scan.progress.get("history", {})
    if identity not in history:
        scan.progress = {**scan.progress, "history": {**history, identity: before}}


def observe(db, scan, evidence, existing_id=None):
    scan = db.scalar(select(SecurityScan).where(SecurityScan.id == scan.id).with_for_update().execution_options(populate_existing=True))
    if scan.status != "running" or scan.cancel_requested:
        raise ReviewStopped("Security scan is no longer authorized to record observations.")
    query = select(SecurityFinding).where(SecurityFinding.id == existing_id) if existing_id else select(SecurityFinding).where(
        SecurityFinding.repository_id == scan.repository_id, SecurityFinding.fingerprint == evidence["fingerprint"])
    finding = db.scalar(query.with_for_update().execution_options(populate_existing=True))
    previous = None
    if finding and finding.repository_id != scan.repository_id:
        raise ValueError("Finding identity belongs to another repository.")
    if finding is None:
        finding = SecurityFinding(id=uid(), repository_id=scan.repository_id, fingerprint=evidence["fingerprint"],
            kind=evidence["kind"], severity=evidence["severity"], title=evidence["title"], path=evidence["path"],
            first_scan_id=scan.id, last_scan_id=scan.id, evidence=evidence)
        db.add(finding)
        db.flush()
        pin_history(scan, finding.id, None)
        activity(db, "finding_created", scan=scan, finding=finding)
    else:
        previous = db.scalar(select(SecurityOccurrence).where(SecurityOccurrence.scan_id == scan.id,
                                                             SecurityOccurrence.finding_id == finding.id))
        if (previous and previous.outcome == "present" and finding.last_scan_id == scan.id
                and finding.state != "resolved"):
            snapshot, current = previous.snapshot, finding_snapshot(finding)
            observed = snapshot["evidence"]
            same_evidence = combine_observation_sources(evidence, observed) == observed
            merged = finding.evidence.get("ai_analysis")
            if finding.id in scan.progress.get("history", {}) and evidence["kind"] != "code" and same_evidence:
                # A resumed job repeats the Trivy observation. Later assessments may have
                # updated the same finding several times before the worker resumed.
                return finding
            if snapshot == current and (same_evidence or (finding.kind != "code" and evidence == merged)):
                return finding
            if (finding.kind != "code" and merged and (same_evidence or evidence == merged)
                    and merged_observation(snapshot, merged) == current):
                return finding
        pin_history(scan, finding.id, history_entry(finding))
        finding.version += 1
        if finding.state == "resolved":
            finding.state, finding.rotation = "open", None
            activity(db, "finding_recurred", scan=scan, finding=finding)
        sources = sorted(set(finding.evidence.get("sources", [])) | set(evidence.get("sources", [])))
        if evidence["kind"] == "code" and finding.kind != "code":
            activity(db, "ai_evidence_merged", scan=scan, finding=finding, evidence=evidence)
            evidence = {**finding.evidence, "ai_analysis": evidence}
        finding.evidence = {**evidence, "sources": sources}
        finding.title, finding.path = evidence["title"], evidence["path"]
        finding.last_scan_id, finding.updated_at = scan.id, now()
        if finding.state != "false_positive":
            finding.severity = evidence["severity"]
        if finding.state == "open" and finding.issue.get("closed_by_app"):
            finding.issue = {**finding.issue, "desired_state": "open", "sync_status": "pending",
                             "intent_version": finding.version, "verification_scan_id": scan.id}
            enqueue(db, "security_issue_sync", {"finding_id": finding.id})
        elif finding.state == "open" and finding.issue.get("desired_state") == "closed":
            finding.issue = {**finding.issue, "desired_state": None, "sync_status": "synced", "error": None}
    if not previous:
        db.add(SecurityOccurrence(id=uid(), scan_id=scan.id, finding_id=finding.id, outcome="present",
                                  snapshot=finding_snapshot(finding)))
    return finding


stable_version = engine_service.stable_version
safe_dependency_version = engine_service.safe_dependency_version


def dependency_advisory(evidence, packages, installation_token, stopped, cache):
    rule = evidence.get("rule_id", "")
    if evidence.get("package_type") not in {"bun", "npm", "yarn", "pnpm"} or not re.fullmatch(r"CVE-\d{4}-\d{4,}", rule):
        return None
    if stopped():
        raise ReviewStopped("Security scan stopped before advisory verification.")
    if rule not in cache:
        try:
            cache[rule] = (github.request("GET", f"/advisories?cve_id={rule}&type=reviewed&per_page=100",
                                          installation_token()), now().isoformat())
        except github.GitHubError as exc:
            cache[rule] = exc
    if stopped():
        raise ReviewStopped("Security scan stopped during advisory verification.")
    if isinstance(cache[rule], github.GitHubError):
        raise ValueError("GitHub advisory metadata could not be verified; no dependency fix was established.") from cache[rule]
    rows, checked_at = cache[rule]
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    advisory = rows[0]
    ghsa = advisory.get("ghsa_id", "")
    if (not isinstance(ghsa, str) or not re.fullmatch(r"GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}", ghsa)
        or advisory.get("cve_id") != rule or advisory.get("type") != "reviewed"
        or "withdrawn_at" not in advisory or advisory["withdrawn_at"] is not None
        or advisory.get("html_url") != f"https://github.com/advisories/{ghsa}"):
        return None
    try:
        updated = datetime.fromisoformat(advisory["updated_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if updated.tzinfo is None or updated > datetime.fromisoformat(checked_at):
        return None
    entries = advisory.get("vulnerabilities")
    if not isinstance(entries, list) or not all(isinstance(row, dict) and isinstance(row.get("package"), dict) for row in entries):
        return None
    entries = [row for row in entries if row["package"] == {"ecosystem": "npm", "name": evidence["package"]}]
    if len(entries) != 1:
        return None
    affected = entries[0].get("vulnerable_version_range")
    # shortcut: only a single inclusive upper bound on stable npm releases is supported; other ranges stay uncertain.
    stable = r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}"
    boundary = re.fullmatch(rf"<=\s*({stable})", affected) if isinstance(affected, str) else None
    limit = stable_version(boundary[1]) if boundary else None
    original = stable_version(evidence["installed_version"])
    versions = sorted({p["version"] for p in packages})
    if (not limit or not original or not re.fullmatch(stable, evidence["installed_version"]) or not versions
        or any(p["name"] != evidence["package"] for p in packages) or original > limit
        or any(not re.fullmatch(stable, version) or stable_version(version) <= limit for version in versions)):
        return None
    return {"schema_version": "code-mortis.dependency-advisory/v1", "ghsa_id": ghsa, "cve_id": rule,
        "url": advisory["html_url"], "updated_at": advisory["updated_at"], "checked_at": checked_at,
        "package": evidence["package"], "ecosystem": "npm", "affected_range": affected,
        "original_version": evidence["installed_version"], "current_versions": versions}


def perform(scan_id, claim):
    """Run the scan through Mortis Engine. The App keeps the rows, the authority checks, the budgets and the closure."""
    started = time.monotonic()
    with transaction() as db:
        scan = db.scalar(select(SecurityScan).where(SecurityScan.id == scan_id).with_for_update())
        if not scan or scan.status not in ACTIVE or scan.cancel_requested:
            return
        from code_mortis.api_tokens import provenance as _pat
        from code_mortis.mcp import provenance as _mcp

        if _mcp.scan_revoked(db, scan, repository_id=scan.repository_id):
            cancel(db, scan, reason=_mcp.REVOKED_MESSAGE)
            return
        if _pat.scan_revoked(db, scan, repository_id=scan.repository_id):
            cancel(db, scan, reason=_pat.REVOKED_MESSAGE)
            return
        if not is_shared(scan.config.get("connection", {})):
            cancel(db, scan, reason=RETIRED_MESSAGE)
            return
        require_execution_engine(scan.config)
        if "scan_policy" not in scan.config:
            cancel(db, scan, reason=EARLIER_FLOW_MESSAGE)
            return
        job_id, _, attempt = claim.rpartition(":")
        job = db.get(Job, job_id) if attempt.isdigit() else None
        if not attempt.isdigit() or not job_live(job, int(attempt), now()) or job.payload.get("scan_id") != scan_id:
            raise ValueError("Mortis security analysis requires its live durable job attempt.")
        execution = scan.progress.get("execution")
        if execution and scan.status == "running":
            if execution == claim:
                return
            job_id, _, attempt = execution.rpartition(":")
            owner = db.get(Job, job_id) if attempt.isdigit() else None
            if owner and owner.status == "running" and owner.attempts == int(attempt) and owner.lease_until and owner.lease_until > now():
                return
        repo, actor, connection = db.get(Repository, scan.repository_id), db.get(User, scan.actor_id), db.get(Connection, scan.connection_id)
        authorize(db, repo, actor, connection)
        if connection.kind != "api":
            db.scalar(select(Connection).where(Connection.id == connection.id).with_for_update())
            if connection_busy(db, connection.id, scan_id=scan.id):
                scan.status = "blocked"
                raise RunnerBlocked("busy")
        workflow = scan.config.get("execution_limits") == EXECUTION_LIMITS
        current_connection = connection_snapshot(connection, workflow=workflow)
        if not same_connection(scan.config["connection"], current_connection):
            raise ValueError("The AI connection changed. Start a new security scan.")
        scan.status, scan.started_at = "running", scan.started_at or now()
        if workflow:
            started -= scan.progress.get("execution_seconds", 0)
        scan.progress = {**scan.progress, "execution": claim}
        config, full_name, head_sha = scan.config, repo.full_name, scan.head_sha
        credentials = json.loads(unseal(connection.secret))
        token = github.installation_token(db, repo.installation_id)
        scan.progress = {**scan.progress, "freshness": branch_head(repo.full_name, token)}
        # A resumed job gives Mortis Engine the findings as they were when the scan started. The Engine
        # then repeats the same requests, and the durable tasks supply their saved results.
        pinned = scan.progress.get("history", {})
        previous = [entry for row in db.scalars(select(SecurityFinding).where(
            SecurityFinding.repository_id == repo.id).order_by(SecurityFinding.id))
            if (entry := pinned[row.id] if row.id in pinned else history_entry(row)) is not None]
        # Earlier scans of the same commit and settings: an identical request keeps its paid result.
        earlier, source = [], db.get(SecurityScan, scan.parent_id) if scan.parent_id else None
        settings_identity = without_request_timeout(checkpoint_config(config))
        while (source and source.id not in earlier
               and (source.repository_id, source.branch, source.head_sha) == (scan.repository_id, scan.branch, scan.head_sha)
               and without_request_timeout(checkpoint_config(source.config)) == settings_identity):
            earlier.append(source.id)
            source = db.get(SecurityScan, source.parent_id) if source.parent_id else None
    limits = config["limits"]
    concurrency = limits.get("concurrency", 1) if config["connection"]["kind"] == "api" else 1
    save_task = partial(checkpoint, scan_id, claim=claim)
    secrets = [value for value in (token, credentials.get("api_key", ""), *credentials.get("extra_headers", {}).values()) if value]
    snapshot = []  # The Engine snapshot, from the moment the scanner receives it.

    def fresh_installation_token():
        with transaction() as db:
            fresh_token = github.installation_token(db, db.get(Repository, scan.repository_id).installation_id)
        for values in (secrets, *(item.secret_values for item in snapshot)):
            values.append(fresh_token)
        return fresh_token

    def settlement_row(db):
        if live_claim(db, claim, lock=True):
            row = db.scalar(select(SecurityScan).where(SecurityScan.id == scan_id).with_for_update())
            if executing(row, claim):
                return row

    def stopped():
        with transaction() as db:
            row = db.get(SecurityScan, scan_id)
            if not row or row.cancel_requested or row.status != "running" or row.progress.get("execution") != claim:
                return True
            from code_mortis.api_tokens import provenance as _pat
            from code_mortis.mcp import provenance as _mcp

            if _mcp.scan_revoked(db, row, repository_id=row.repository_id):
                row.cancel_requested = True
                return True
            if _pat.scan_revoked(db, row, repository_id=row.repository_id, network=False):
                row.cancel_requested = True
                return True
            try:
                authorize(db, db.get(Repository, row.repository_id), db.get(User, row.actor_id), db.get(Connection, row.connection_id), fresh=False)
            except (ValueError, RunnerBlocked):
                return True
            job_id, _, attempt = claim.rpartition(":")
            job = db.get(Job, job_id)
            timestamp = now()
            if not job_live(job, int(attempt), timestamp):
                return True
            if job.lease_until < timestamp + timedelta(seconds=300):
                job.lease_until = timestamp + timedelta(seconds=360)
        return False

    def check():
        if stopped():
            raise ReviewStopped("Security scan cancelled.")
        return False

    def authorized():
        check()
        with transaction() as db:
            current = db.get(SecurityScan, scan_id)
            from code_mortis.api_tokens import provenance as _pat
            from code_mortis.mcp import provenance as _mcp

            if (_mcp.scan_revoked(db, current, repository_id=current.repository_id)
                    or _pat.scan_revoked(db, current, repository_id=current.repository_id)):
                raise ReviewStopped("The originating security scan permission was revoked.")
            selected = db.get(Connection, current.connection_id)
            if (not selected or selected.secret != connection.secret
                    or not same_connection(current_connection, connection_snapshot(selected, workflow=workflow))):
                raise ReviewStopped("The shared connection changed during the security scan.")
            authorize(db, db.get(Repository, current.repository_id), db.get(User, current.actor_id), selected)

    ai_policy = file_policy.policy(limits) if limits.get("exclusions") else None
    def admit(key, context):
        """The authority check before a durable task exists: a temporary outage then leaves no failed task."""
        try:
            authorized()
        except (ReviewStopped, TransientAuthorizationError):
            raise
        except Exception as exc:  # Lost access ends the scan, not only this unit.
            raise ScanStopped(str(exc)) from exc

    session = ScanSession(config["connection"], credentials, claim=claim, stopped=stopped, scan_id=scan_id,
                          authorize=authorized, before=admit, reuse=earlier, budget=limits["token_budget"],
                          capped={phase for phase in ("assessment", "verification")
                                  if limits.get(f"{phase}_token_budget") is not None})
    known = {old["id"]: old for old in previous}
    history = {"schema_version": "mortis.security/v1", "findings": [engine_finding(old) for old in previous]}
    saved_ids = {}  # The Engine id of a finding that this scan created -> the id of its row.
    problems, observed = [], set()
    verdicts, uncertain_keys, assessment_blockers, events = {}, set(), set(), {}

    def scanner(item, timeout, cancelled):
        """Trivy, then the coverage and the scanner findings are saved before any AI request."""
        snapshot.append(item)
        item.secret_values.extend(secrets)
        stage(scan_id, "snapshot", "completed", files=len(item.inventory))
        with transaction() as db:
            db.get(SecurityScan, scan_id).coverage = {"inventory": item.inventory, "excluded": item.excluded, "problems": item.problems}
        stage(scan_id, "trivy", "running")
        result = security_engine.trivy(item, timeout if limits["timeout_seconds"] is not None else None, cancelled)
        # Both calls check for cancellation, which renews the lease of the job in another transaction. Inside the
        # settlement below that update would wait forever for the job lock of this same thread.
        targets = security_engine.native.redact_secrets(
            json.dumps(result["targets"]), item.secret_values,
            [*item.secret_rules, *engine_service.secret_rules(history)], item.stopped, key=item.key)
        matched = [(evidence, next((p for p in previous if p["kind"] == evidence["kind"]
                                    and p["evidence"].get("rule_id") == evidence.get("rule_id")
                                    and p["evidence"].get("package") == evidence.get("package")
                                    and p["evidence"].get("resource") == evidence.get("resource")
                                    and item.renamed(p["evidence"]["source_sha"], p["path"]) == evidence["path"]), None))
                   for evidence in result["findings"]]
        with transaction() as db:
            row = settlement_row(db)
            if row is None:
                raise ReviewStopped("Security scan cancelled.")
            row.coverage = {"inventory": item.inventory, "excluded": item.excluded, "problems": item.problems,
                            "trivy": result["metadata"], "targets": json.loads(targets),
                            "redacted_lines": item.secret_lines}
            for evidence, old in matched:
                finding = observe(db, row, evidence, old["id"] if old and evidence["kind"] != "secret" else None)
                saved_ids[evidence["fingerprint"][:32]] = finding.id
                observed.add(finding.id)
        stage(scan_id, "trivy", "completed" if not result["problems"] else "partial", findings=len(result["findings"]))
        return result

    def progress(event):
        name = event["phase"]
        if name == "analysis":
            # Every file that still needs analysis shares the remaining scan budget.
            session.demand = max(1, event["selected_files"] - event["completed_files"] - event["failed_files"])
            stage(scan_id, "analysis", "running", claim=claim, total=event["selected_files"],
                  completed=event["completed_files"], failed=event["failed_files"], concurrency=concurrency)
        elif name == "assessment":
            if name not in events:
                analysis = events.get("analysis", {})
                stage(scan_id, "analysis", "partial" if analysis.get("failed_files") else "completed", claim=claim,
                      files=analysis.get("selected_files", 0), candidates=event["possible_findings"])
            session.demand = max(1, event["selected_candidates"] - event["assessed_candidates"])
            stage(scan_id, "assessment", "running", claim=claim, total=event["selected_candidates"],
                  completed=event["assessed_candidates"] - event["failed_candidates"], failed=event["failed_candidates"],
                  concurrency=concurrency)
        elif name == "verification":
            if name not in events:
                stage(scan_id, "assessment", "partial" if event["failed_candidates"] else "completed", claim=claim)
            total, completed = event.get("selected_verifications", 0), event.get("completed_verifications", 0)
            # Only the model checks of code findings share the budget.
            session.demand = max(1, sum(old["kind"] == "code" and old["id"] not in observed and old["id"] not in verdicts
                                        and engine_finding(old)["state"] in {"open", "accepted_risk"} for old in previous))
            stage(scan_id, "verification", "running", claim=claim, total=total, completed=completed, failed=0)
        events[name] = event

    def usage(key):
        unit = session.units.get(key, {"tokens": 0, "reused": False})
        return {"tokens": unit["tokens"], **({"reused": True} if unit["reused"] else {})}

    def on_unit(event):
        """Save each result when Mortis Engine completes it."""
        item = snapshot[0]
        if event["stage"] == "analysis":
            unit = event["unit"]
            save_task(unit["task"], unit["status"], result={"findings": event["proposals"]}, **usage(unit["task"]))
        elif event["stage"] == "assessment":
            candidate = event["candidate"]
            proposal, assessed, key = candidate["snapshot"], candidate["result"], f"assessment:{candidate['position']}"
            if assessed is None:
                save_task(key, "failed", proposal=proposal, error=candidate["error"], **usage(key))
                return
            assessed = {**assessed, "finding_id": saved_ids.get(assessed["finding_id"], assessed["finding_id"])}
            save_task(key, "completed", proposal=proposal, result=assessed, **usage(key))
            if assessed["verdict"] == "uncertain":
                # An unsettled candidate also blocks the closure of the findings that it relates to.
                uncertain_keys.update(assessment_keys({**proposal, "evidence": [
                    *proposal["evidence"], *assessed["evidence"],
                    *({"path": path} for path in sorted(session.requested.get(key, ())))]}, item, previous))
            if event["finding"]:
                evidence = {**proposal, "kind": "code", "sources": ["mortis"], "source_sha": item.sha,
                            "source_hash": item.inventory[proposal["path"]]["hash"], "assessment": assessed,
                            "fingerprint": assessment_fingerprint(proposal)}
                with transaction() as db:
                    row = settlement_row(db)
                    if row is None:
                        raise ReviewStopped("Security scan cancelled.")
                    finding = observe(db, row, evidence, assessed["finding_id"])
                    if event["finding"]["id"] not in known:  # The id of a saved finding always names its own row.
                        saved_ids[event["finding"]["id"]] = finding.id
                    observed.add(finding.id)
        elif event["finding_id"] not in observed:  # The App can match a moved scanner finding that the Engine did not.
            old, verdict = known[event["finding_id"]], event["result"]
            if advisory := verdict.get("advisory"):
                verdict = {**verdict, "explanation": (
                    "The lockfile changed, and each installed version in the verified project is outside "
                    f"the GitHub-reviewed advisory's affected range ({advisory['affected_range']}).")}
            if old["kind"] == "code":
                key = "verification:" + old["id"]
                save_task(key, "completed", result=verdict, **usage(key))
            if verdict["verdict"] == "fixed" and uncertain_keys & (assessment_keys(old, item) | assessment_keys(
                    {"path": old["path"], "evidence": verdict.get("evidence", [])}, item)):
                assessment_blockers.add(old["id"])
            verdicts[old["id"]] = {**verdict, "finding_version": old["version"]}

    def history_for(proposal, history, item):
        """The `direct-history/v1` selection. With repository exclusions, an earlier finding supplies only revalidated evidence."""
        match = next((old["id"] for old in history if old.get("fingerprint") == assessment_fingerprint(proposal)), None)
        selected = direct_assessment_history(proposal, history, item, match)
        if not ai_policy:
            return selected
        # A finding of this scan has list evidence and was made under the current policy.
        return [entry for old in selected if (entry := old if not isinstance(old.get("evidence"), dict)
                                              else security_engine.historical_evidence(item, old))]

    def supplied(stage, context):
        """With repository exclusions, fix verification receives only the revalidated evidence of the earlier finding."""
        if stage != "security_verification":
            return context
        old, item = known[context["finding"]["id"]], snapshot[0]
        if not model_finding_allowed(old, item):
            raise ValueError("Required finding evidence is excluded from AI analysis by repository settings.")
        finding = security_engine.historical_evidence(item, old)
        if finding is None:
            raise ValueError("The original finding has no revalidated evidence within the AI scan scope.")
        return {**context, "finding": finding}

    if ai_policy:
        session.supplied = supplied

    def advisory_lookup(evidence, packages, cancelled, cache):
        return dependency_advisory(evidence, packages, fresh_installation_token, stopped, cache)

    try:
        settings().work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        stage(scan_id, "snapshot", "running")
        remaining = None
        if limits["timeout_seconds"] is not None:
            remaining = limits["timeout_seconds"] - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("Security scan reached its time limit. Start a new scan with a larger timeout.")
        options = {key: limits[key] for key in ("token_budget", "assessment_token_budget", "verification_token_budget",
                                                "max_output_tokens") if limits.get(key) is not None}
        options.update(concurrency=concurrency, effort=limits.get("effort", "high"), language=config.get("language", "English"),
                       exclusions=limits.get("exclusions", ""), timeout_seconds=remaining and max(1, int(remaining)))
        with security_engine.fetched(full_name, head_sha, [old["evidence"]["source_sha"] for old in previous],
                                     token, stopped) as repository:
            try:
                report = asyncio.run(engine_service.scan(
                    repository, ref=head_sha, session=session, options=options, scanner=scanner, progress=progress,
                    previous=history,
                    scan_policy=config["scan_policy"], stopped=spaced(check), advisory_lookup=advisory_lookup, on_unit=on_unit,
                    **({"history_for": history_for} if config.get("assessment_targets") == ASSESSMENT_TARGETS else {})))
            except ScanStopped as exc:
                cause = exc.__cause__
                raise cause if isinstance(cause, (TransientAuthorizationError, RunnerBlocked)) else ValueError(str(exc)) from None
            except engine_service.HistoryError as exc:
                # No source was read. The message names the saved finding that needs correction.
                old = known.get(exc.finding_id)
                raise ValueError(f"{exc} Finding {exc.finding_id}: {old['title']} ({old['path']})." if old else str(exc)) from None
        if report["status"] == "failed":
            # Trivy did not complete: Mortis Engine withheld the AI analysis.
            raise ValueError(report["stages"]["trivy"].get("error") or report["problems"][0])
        # The App closes findings by its own rules: a coverage problem, which includes an assessment that did not
        # finish, blocks every closure; an unsettled candidate blocks its related findings. `finish` adds the
        # messages for verdicts, severity and missing targets, so the Engine versions are left out.
        # A finding that the Engine set aside (`invalid_history`) is a coverage problem: its row stays as it is.
        engine_only = {engine_service.PROBLEM_ASSESSMENT_UNCERTAIN, engine_service.PROBLEM_VERIFICATION_UNCERTAIN,
                       engine_service.PROBLEM_GRADE_UNKNOWN, engine_service.PROBLEM_NO_TARGETS}
        codes = {row["code"] for row in report["problem_details"]}
        problems.extend(row["message"] for row in report["problem_details"] if row["code"] not in engine_only)
        stage(scan_id, "verification", "partial" if any(row["verdict"] == "uncertain" for row in verdicts.values())
              else "completed", claim=claim, findings=len(verdicts))
        if stopped():
            raise ReviewStopped("Security scan cancelled.")
        fresh = branch_head(full_name, fresh_installation_token())
        finish(scan_id, {old["id"]: verdicts[old["id"]] for old in previous if old["id"] in verdicts}, problems, fresh,
               engine_service.PROBLEM_NO_TARGETS not in codes, claim=claim, assessment_blockers=assessment_blockers)
    except TransientAuthorizationError:
        with transaction() as db:
            if row := settlement_row(db):
                row.status = "queued"
                row.progress = {**row.progress, "execution": None, "tokens": plan_usage(db, scan_id)}
                if workflow:
                    row.progress["execution_seconds"] = time.monotonic() - started
        raise
    except ReviewStopped:
        with transaction() as db:
            if row := settlement_row(db):
                cancel(db, row)
    except Exception as exc:
        try:
            message = clean_text(snapshot[0].redact(str(exc)) if snapshot else str(exc), secrets)
        except Exception:
            message = f"Security scan failed ({type(exc).__name__}); diagnostic text could not be safely sanitized."
        with transaction() as db:
            if row := settlement_row(db):
                row.status = "blocked" if isinstance(exc, RunnerBlocked) else "partial" if observed else "failed"
                row.error, row.finished_at = message[:2000], now()
                row.stages = {name: {**value, "status": "failed" if value.get("status") == "running" else "skipped"}
                              if value.get("status") in {"running", "pending"} else value for name, value in row.stages.items()}
                row.progress = {**row.progress, "tokens": plan_usage(db, scan_id)}
                row.report = report_data(db, row, problems + [message[:2000]])
                activity(db, "scan_failed", scan=row, reason=row.error)


def finish(scan_id, verdicts, problems, freshness, supported, *, claim=None,
           assessment_problems=(), assessment_blockers=()):
    with transaction() as db:
        scan = db.get(SecurityScan, scan_id)
        if not executing(scan, claim) or scan.cancel_requested or not live_claim(db, claim):
            return
        from code_mortis.api_tokens import provenance as _pat
        from code_mortis.mcp import provenance as _mcp

        reason = None
        if _mcp.scan_revoked(db, scan, repository_id=scan.repository_id):
            reason = _mcp.REVOKED_MESSAGE
        elif _pat.scan_revoked(db, scan, repository_id=scan.repository_id):
            reason = _pat.REVOKED_MESSAGE
        if reason:
            if live_claim(db, claim, lock=True):
                db.refresh(scan, with_for_update=True)
                if executing(scan, claim):
                    cancel(db, scan, reason=reason)
            return
        authorize(db, db.get(Repository, scan.repository_id), db.get(User, scan.actor_id), db.get(Connection, scan.connection_id))
    with transaction() as db:
        if not live_claim(db, claim, lock=True):
            return
        scan = db.scalar(select(SecurityScan).where(SecurityScan.id == scan_id).with_for_update())
        if not executing(scan, claim) or scan.cancel_requested:
            return
        repo, actor, connection = db.get(Repository, scan.repository_id), db.get(User, scan.actor_id), db.get(Connection, scan.connection_id)
        authorize(db, repo, actor, connection, fresh=False)
        current = scan.head_sha == freshness["head_sha"] and scan.branch == freshness["default_branch"]
        if not supported:
            problems.append("No supported security analysis targets were available.")
        if db.scalar(select(SecurityFinding.id).where(SecurityFinding.repository_id == scan.repository_id,
            SecurityFinding.state.in_(["open", "accepted_risk"]), SecurityFinding.severity.not_in(security_engine.SEVERITIES)).limit(1)):
            problems.append("An unresolved finding has unclassified severity; the repository cannot be graded.")
        # Coverage failures block all closures. Candidate uncertainty only blocks related findings.
        resolution_ready = not problems
        problems = [*problems, *assessment_problems]
        for identity, verdict in verdicts.items():
            finding = db.scalar(select(SecurityFinding).where(SecurityFinding.id == identity).with_for_update())
            if finding.version != verdict["finding_version"]:
                problems.append(f"Finding state changed during verification: {finding.title} ({finding.path}).")
            if verdict["verdict"] == "uncertain":
                problems.append(f"Fix verification remains uncertain for {finding.title} ({finding.path}): {verdict['explanation']}")
        complete = not problems
        for identity, verdict in verdicts.items():
            finding = db.get(SecurityFinding, identity)
            outcome = {"fixed": "fixed", "still_present": "present", "uncertain": "uncertain"}[verdict["verdict"]]
            verified = (resolution_ready and current and identity not in assessment_blockers
                        and finding.version == verdict["finding_version"] and verdict["verdict"] == "fixed")
            if verified and finding.state in {"open", "accepted_risk"}:
                finding.state, finding.updated_at = "resolved", now()
                finding.version += 1
                if finding.issue.get("number"):
                    finding.issue = {**finding.issue, "desired_state": "closed", "sync_status": "pending",
                                     "intent_version": finding.version, "verification_scan_id": scan.id}
                    enqueue(db, "security_issue_sync", {"finding_id": finding.id})
                activity(db, "finding_resolved", scan=scan, finding=finding, verification=verdict)
            elif verified and finding.state == "resolved" and finding.issue.get("desired_state") == "closed":
                finding.issue = {**finding.issue, "sync_status": "pending", "intent_version": finding.version,
                                 "verification_scan_id": scan.id}
                enqueue(db, "security_issue_sync", {"finding_id": finding.id})
            elif outcome == "fixed":
                outcome = "not_observed"
            db.add(SecurityOccurrence(id=uid(), scan_id=scan.id, finding_id=finding.id,
                                      outcome=outcome, snapshot={**finding_snapshot(finding), "verification": verdict}))
        scan.status, scan.finished_at = "completed" if complete else "partial", now()
        scan.error = "; ".join(str(problem) for problem in problems)[:2000] or None
        scan.progress = {**scan.progress, "freshness": freshness, "tokens": plan_usage(db, scan_id)}
        if supported:
            scan.grade = grade_for(db.scalars(select(SecurityFinding.severity).where(
                SecurityFinding.repository_id == scan.repository_id, SecurityFinding.state.in_(["open", "accepted_risk"]))))
        scan.stages = {**scan.stages, "report": {"status": "completed"}}
        scan.report = report_data(db, scan, problems)
        activity(db, "scan_completed", scan=scan, grade=scan.grade, status=scan.status, current=current)


def report_data(db, scan, problems):
    db.flush()
    observations = [{"finding_id": row.finding_id, "outcome": row.outcome, **row.snapshot}
                    for row in db.scalars(select(SecurityOccurrence).where(SecurityOccurrence.scan_id == scan.id))]
    scan.coverage = {**scan.coverage, "units": work_units(scan.progress)}
    return {"schema_version": security_engine.POLICY, "repository_id": scan.repository_id,
            "scan_id": scan.id, "branch": scan.branch, "commit": scan.head_sha, "grade": scan.grade,
            "rating_policy": RATING_POLICY, "status": scan.status, "findings": observations,
            "coverage": scan.coverage, "problems": problems, "tokens": scan.progress.get("tokens"),
            "unsettled_candidates": [{"proposal": task.get("proposal", {}), "assessment": task["result"]}
                for key, task in scan.progress.get("tasks", {}).items()
                if key.startswith("assessment:") and task.get("result", {}).get("verdict") == "uncertain"],
            "generated_at": now().isoformat()}


def work_units(progress):
    return [{"task": key, **{name: value for name, value in task.items() if name not in {"result", "proposal", "history_retry"}}}
            for key, task in progress.get("tasks", {}).items()]


def markdown_report(report):
    lines = ["# Code Mortis security report", "", f"Commit: {report['commit']}",
             f"Status: {report['status']}", f"Grade: {report.get('grade') or 'Not rated'}", ""]
    for item in report.get("findings", []):
        evidence = item.get("evidence", {})
        lines.extend([f"## {item['title']}", "", f"{item['severity'].title()} | {item['outcome']} | {item['path']}", "",
                      evidence.get("explanation", ""), "", "### Remediation", "", evidence.get("remediation", ""),
                      "", "### Verification", "", evidence.get("verification", ""), ""])
        if verification := item.get("verification"):
            lines.extend(["### Fix verification", "", verification["verdict"], "", verification["explanation"], ""])
    for candidate in report.get("unsettled_candidates", []):
        proposal = candidate["proposal"]
        lines.extend([f"## Requires verification: {proposal.get('title', 'Security candidate')}", "",
                      proposal.get("path", ""), "", candidate["assessment"]["explanation"], ""])
    if report.get("problems"):
        lines.extend(["## Incomplete analysis", "", *(f"- {value}" for value in report["problems"]), ""])
    lines.extend(["## Coverage", "", "```json", json.dumps(report.get("coverage", {}), indent=2), "```", ""])
    return "\n".join(lines)


def refresh_repository(repository_id):
    with transaction() as db:
        repo = db.get(Repository, repository_id)
        scan = db.scalar(select(SecurityScan).where(SecurityScan.repository_id == repository_id)
                         .order_by(SecurityScan.created_at.desc(), SecurityScan.id.desc()).limit(1))
        if not repo or not repo.active or not scan:
            return
        token = github.installation_token(db, repo.installation_id)
        name, identity = repo.full_name, scan.id
    requested_at = now().isoformat()
    try:
        freshness = branch_head(name, token)
    except (github.GitHubError, ValueError):
        freshness = {"error": "Unable to verify default-branch freshness"}
    freshness = {**freshness, "checked_at": requested_at}
    with transaction() as db:
        scan = db.scalar(select(SecurityScan).where(SecurityScan.id == identity).with_for_update())
        if scan and scan.progress.get("freshness", {}).get("checked_at", "") <= requested_at:
            scan.progress = {**scan.progress, "freshness": freshness}


def public_scan(scan):
    result = SecurityScanOut.model_validate(scan)
    # Checkpoints are internal result transports; the report and counters are the public history.
    tasks = result.progress.get("tasks", {})
    for key, task in tasks.items():
        feedback = task.get("validation_feedback") or {}
        if key.startswith(("analysis:", "assessment:")) and ("quote" in feedback or feedback.get("kind") == "delivery"):
            assessment = key.startswith("assessment:")
            path = task.get("proposal", {}).get("path", "") if assessment else key.removeprefix("analysis:")
            if not path:
                continue
            label = "Proposed finding" if assessment else "Source analysis"
            old = f"{label} could not be validated: {path}."
            message = validation_problem(path, task["validation_feedback"], task="assessment" if assessment else "analysis")
            result.error = result.error.replace(old, message) if result.error else None
            if "problems" in result.report:
                result.report = {**result.report, "problems": [problem.replace(old, message) if isinstance(problem, str) else problem
                                                             for problem in result.report["problems"]]}
    result.progress = {key: value for key, value in result.progress.items()
                       if key not in {"tasks", "execution", "execution_seconds", "assessment_resume", "history"}}
    result.progress["work"] = {state: sum(task["status"] == state for task in tasks.values())
                                for state in ("running", "completed", "failed", "interrupted")}
    result.progress["work"]["reused"] = sum(bool(task.get("reused")) for task in tasks.values())
    result.progress["work"]["analysis_total"] = sum(bool(value.get("code")) for value in result.coverage.get("inventory", {}).values())
    completed = sum(key.startswith("analysis:") and value["status"] == "completed" for key, value in tasks.items())
    result.progress["work"]["analysis_completed"] = completed
    analysis_stage = result.stages.get("analysis")
    if isinstance(analysis_stage, dict) and analysis_stage.get("status") in ("running", "cancelled", "failed"):
        saved, total = analysis_stage.get("completed"), analysis_stage.get("total")
        if type(saved) is int and type(total) is int and 0 <= saved < completed <= total:
            # An interrupted dispatcher may never consume the future after checkpointing.
            result.stages = {**result.stages, "analysis": {**analysis_stage, "completed": completed}}
    return result
