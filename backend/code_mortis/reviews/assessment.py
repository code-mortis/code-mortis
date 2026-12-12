"""Assess proposed comments before they acquire a finding identity or publication claim."""

import asyncio
import json
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from datetime import datetime
from itertools import groupby
from threading import Event
from types import SimpleNamespace

from mortis_engine.review import assessment as engine_assessment
from mortis_engine.review import assessment_policy, source_lines, workflows
from sqlalchemy import case, func, select

from code_mortis.core import source as git_source
from code_mortis.core.analysis import require_execution_engine, rolling_budget_enabled
from code_mortis.core.db import now, transaction, uid
from code_mortis.core.engine_session import DurableSession
from code_mortis.core.errors import ReviewStopped, RunnerBlocked
from code_mortis.core.review_results import fingerprint, report_tokens
from code_mortis.core.security import clean_text, digest
from code_mortis.core.shared_execution import require_shared
from code_mortis.integrations import github
from code_mortis.models import (
    Activity,
    Connection,
    Finding,
    FindingVerification,
    Installation,
    Membership,
    Occurrence,
    PullRequest,
    Repository,
    ReviewCandidate,
    ReviewRun,
    User,
)
from code_mortis.reviews import verification
from code_mortis.schemas.common import AssessmentProgress, AssessmentSummary

POLICY_VERSION = 1
ASSESSMENT_OUTCOMES = {"completed", "failed", "skipped"}
# Runs saved before the Engine assessment contract keep the evidence bar they started with.
UNMARKED_ASSESSMENT_CONTRACT = assessment_policy.LEGACY_ASSESSMENT_POLICY
ASSESSMENT_CONTRACT = assessment_policy.ASSESSMENT_POLICY
SCOPE_INSTRUCTIONS = (
    " Confirm only candidates within this reporting scope. For a defect outside the selected "
    "scope, return rejected and explain that the reporting policy excludes it. "
    "A policy exclusion does not mean an existing finding is fixed or resolved."
)


def contract(run):
    return assessment_policy.check(run.config.get("assessment_contract", UNMARKED_ASSESSMENT_CONTRACT))


class ScopedSession(DurableSession):
    """Adds the App reporting-scope sentence to each assessment request of the Engine."""

    async def ask(self, stage, key, *, instructions, **request):
        return await super().ask(stage, key, instructions=instructions + SCOPE_INSTRUCTIONS, **request)


class HistoryChanged(ReviewStopped):
    def __init__(self):
        super().__init__("Finding history changed during assessment. Retry this assessment to check the updated history.")


def assessment_only(run):
    return (run.progress.get("assessment_retry") or {}).get("assessment_only") is True


def enabled(run):
    return run.config.get("assessment_policy") == POLICY_VERSION


def summary(db, run):
    if not enabled(run):
        return None
    progress = AssessmentProgress()
    result = AssessmentSummary(progress=progress)
    linked = ReviewCandidate.finding_id.is_not(None)
    verdict = ReviewCandidate.result["verdict"].as_string()
    status_column = ReviewCandidate.status
    progress_status = status_column
    if run.status == "running" and not run.cancel_requested:
        stage = run.stages.get("assessment", {}) if run.config.get("pipeline_version") == 2 else run.progress
        claim = stage.get("execution")
        if claim and (run.config.get("pipeline_version") != 2 or stage.get("status") == "running"):
            pending = ReviewCandidate.usage["assessment_progress"]
            progress_status = case(
                (status_column.in_(["queued", "running"]) & (pending["claim"].as_string() == claim),
                 pending["status"].as_string()),
                else_=status_column,
            )
    for status, has_finding, is_new, decision, work_status, count in db.execute(select(
        status_column, linked, ReviewCandidate.is_new, verdict, progress_status, func.count(),
    ).where(ReviewCandidate.run_id == run.id).group_by(
        status_column, linked, ReviewCandidate.is_new, verdict, progress_status,
    )):
        result.candidates += count
        if work_status in ASSESSMENT_OUTCOMES:
            setattr(progress, work_status, getattr(progress, work_status) + count)
        if has_finding:
            if is_new:
                result.new_findings += count
            else:
                result.repeated_observations += count
        elif decision == "rejected":
            result.rejected_candidates += count
        elif status in {"queued", "running"}:
            result.pending += count
        else:
            result.withheld_candidates += count
        if status in {"failed", "skipped"} or decision == "uncertain":
            result.incomplete += count
        if status in {"failed", "skipped"}:
            setattr(result, status, getattr(result, status) + count)
    batches = set(db.scalars(select(Finding.publication_batch).where(
        Finding.publication_run_id == run.id, Finding.published_review_id.is_not(None),
    )))
    for index in batches:
        if index is not None and index < len(run.publication_plan or []):
            payload = run.publication_plan[index]
            # A summary body is one published comment, even when it contains several findings.
            result.published_comments += len(payload["comments"]) + int("<!-- code-mortis:finding:" in payload["body"])
    return result


def record_summary(db, run, *, advance_revision=False, totals_unchanged=False):
    from code_mortis.reviews import pipeline

    value = None if totals_unchanged and "assessment" in run.progress else summary(db, run)
    if advance_revision:
        run.progress = {**run.progress, "assessment_revision": run.progress.get("assessment_revision", 0) + 1}
    if value is not None:
        run.progress = {**run.progress, "assessment": value.model_dump(exclude={"progress"})}
    if pipeline.enabled(run) and run.stages.get("assessment"):
        rows = list(db.scalars(select(ReviewCandidate).where(ReviewCandidate.run_id == run.id)))
        amounts = [row.usage.get("tokens", 0 if not row.usage else None) for row in rows]
        amounts += [attempt["usage"].get("tokens", 0 if not attempt["usage"] else None) for row in rows for attempt in row.attempts]
        pipeline.update(run, "assessment", run.stages["assessment"]["status"], tokens=pipeline.usage(amounts))


def withhold_pending(db, run, reason):
    changed = False
    for row in db.scalars(select(ReviewCandidate).where(
        ReviewCandidate.run_id == run.id, ReviewCandidate.status.in_(["queued", "running"]),
    )):
        row.status, row.error, row.finished_at = "skipped", reason, now()
        row.failure_reason = None
        if "assessment_progress" in row.usage:
            row.usage = {key: value for key, value in row.usage.items() if key != "assessment_progress"}
        changed = True
    db.flush()
    record_summary(db, run, advance_revision=changed)


def history(db, run, *, lock=False):
    findings = []
    query = select(Finding).where(Finding.pr_id == run.pr_id).order_by(Finding.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    for finding in db.scalars(query):
        occurrence = db.scalar(select(Occurrence).join(ReviewRun).where(
            Occurrence.finding_id == finding.id,
        ).order_by(ReviewRun.created_at.desc(), Occurrence.id).limit(1))
        if not occurrence:
            continue
        previous = db.get(ReviewRun, occurrence.run_id)
        accepted = db.scalar(select(ReviewCandidate).where(
            ReviewCandidate.finding_id == finding.id, ReviewCandidate.status == "completed",
        ).order_by(ReviewCandidate.created_at.desc(), ReviewCandidate.position.desc()).limit(1))
        assessment_run = db.get(ReviewRun, accepted.run_id) if accepted else None
        reasons = list(db.scalars(select(Activity.reason).where(
            Activity.finding_id == finding.id, Activity.reason != "",
        ).order_by(Activity.created_at)))
        findings.append({
            "id": finding.id, "fingerprint": finding.fingerprint,
            "status": finding.status, "desired_status": finding.desired_status,
            "version": finding.sync_version, "last_seen_run_id": finding.last_seen_run_id,
            "sha": previous.head_sha, "snapshot": occurrence.snapshot, "reasons": reasons,
            "assessment": accepted.result if accepted else None,
            "review_sensitivity": assessment_run.config["settings"].get("review_sensitivity") if assessment_run else None,
        })
    prior_candidates = [
        {"id": row.id, "snapshot": row.snapshot, "result": row.result}
        for row in db.scalars(select(ReviewCandidate).join(ReviewRun).where(
            ReviewRun.pr_id == run.pr_id, ReviewCandidate.status == "completed",
            ReviewCandidate.finding_id.is_(None),
        ).order_by(ReviewCandidate.created_at, ReviewCandidate.id))
    ]
    value = {"findings": findings, "prior_candidates": prior_candidates}
    return value, digest(json.dumps(value, sort_keys=True))


def related_history(repo, env, fetch_env, head, snapshot, previous, stopped, renamed=None, *, connected_keys=None):
    # shortcut: copy of the Engine `assessment.related_history`, kept for the parallel scheduler, which needs
    # `connected_keys`. Delete it when the Engine function returns those keys.
    if renamed is None:
        renamed = {}

    def keys(value, sha=None):
        sha = sha or value.get("source_sha")
        if stopped():
            raise ReviewStopped("Review stopped while selecting related history.")
        citations = value.get("evidence", [])
        paths = {value["path"], *(citation["path"] for citation in citations)}
        if sha and sha != head:
            if sha not in renamed:
                try:
                    try:
                        git_source.git(repo, env, "cat-file", "-e", f"{sha}^{{commit}}", stopped=stopped)
                    except ValueError:
                        git_source.git(repo, fetch_env, "fetch", "--no-tags", "origin", sha, stopped=stopped)
                    rows = git_source.git(repo, env, "diff", "--find-renames", "--name-status", "-z",
                                   sha, head, stopped=stopped).rstrip("\0").split("\0")
                    mapping, index = {}, 0
                    while index < len(rows) and rows[index]:
                        status, old = rows[index:index + 2]
                        index += 2
                        if status.startswith(("R", "C")):
                            target = rows[index]
                            index += 1
                            if status.startswith("R"):
                                mapping[old] = target
                    renamed[sha] = mapping
                except ValueError:
                    renamed[sha] = {}  # Stored paths and citation anchors remain usable without the commit.
            paths.update(renamed[sha].get(path, path) for path in list(paths))
        anchors = {value.get("existing_code", "").strip(),
                   *(citation.get("quote", "").strip() for citation in citations)} - {""}
        return {("path", path) for path in paths} | {("anchor", anchor) for anchor in anchors}

    entries = []
    for item in previous["findings"]:
        evidence = (item.get("assessment") or {}).get("evidence", [])
        entries.append(("finding", item, keys({**item["snapshot"], "evidence": evidence}, item["sha"])))
    for item in previous["prior_candidates"]:
        entries.append(("candidate", item, keys({**item["snapshot"],
            "evidence": (item.get("result") or {}).get("evidence", [])})))
    connected = keys(snapshot, snapshot.get("source_sha"))
    while True:
        expanded = connected.union(*(group for _, _, group in entries if connected & group))
        if expanded == connected:
            break
        connected = expanded
    if connected_keys is not None:
        connected_keys.update(connected)
    related = [item for kind, item, group in entries if kind == "finding" and connected & group]
    related.sort(key=lambda item: item["fingerprint"] != fingerprint(snapshot))
    prior_candidates = [item for kind, item, group in entries if kind == "candidate" and connected & group]
    return related, prior_candidates


def accept(db, run, row, result):
    if assessment_only(run):
        return  # Historical verdicts must not change current findings or publication plans.
    if result["verdict"] != "confirmed":
        return
    snapshot = dict(row.snapshot)
    if not result["suggestion_supported"]:
        snapshot["suggestion_code"] = ""
    finding = db.get(Finding, result["finding_id"]) if result["relationship"] == "duplicate" else None
    if finding is None:
        # New identities are assigned once; legacy content hashes remain untouched.
        finding = Finding(
            id=uid(), pr_id=run.pr_id, fingerprint=digest("candidate:" + row.id),
            path=snapshot["path"], content=snapshot["content"], severity=snapshot["severity"],
            category=snapshot["category"], start_line=snapshot["start_line"], end_line=snapshot["end_line"],
            existing_code=snapshot["existing_code"], suggestion=snapshot["suggestion_code"], last_seen_run_id=run.id,
        )
        db.add(finding)
        db.flush()
        row.is_new = True
        db.add(Activity(finding_id=finding.id, action="detected", actor="Code Mortis", source="assessment",
                        reason=result["explanation"]))
    finding.last_seen_run_id, finding.updated_at = run.id, now()
    row.finding_id = finding.id
    if not db.scalar(select(Occurrence.id).where(Occurrence.run_id == run.id, Occurrence.finding_id == finding.id)):
        db.add(Occurrence(run_id=run.id, finding_id=finding.id, snapshot=snapshot,
                          inline_line=snapshot.get("inline_line")))


def remaining_budget(db, run):
    rows = list(db.scalars(select(ReviewCandidate).where(ReviewCandidate.run_id == run.id)))
    used = [item.usage for item in rows]
    used += [attempt["usage"] for item in rows for attempt in item.attempts]
    options = run.config["settings"]
    separate = run.config.get("pipeline_version") == 2
    if not separate:
        used += list(db.scalars(select(FindingVerification.usage).where(FindingVerification.run_id == run.id)))
    budget = options["assessment_token_budget"] if separate else options["token_budget"]
    values = [item.get("tokens", 0 if not item else None) for item in used]
    if not separate:
        values.insert(0, report_tokens(run.report))
    known = all(type(value) is int and value >= 0 for value in values)
    return (None if budget is None else budget - sum(values) if known else 0), known


def evidence_keys(citations):
    return ({("path", citation["path"]) for citation in citations}
            | {("anchor", quote) for citation in citations if (quote := citation.get("quote", "").strip())})


def independent_batch(rows, keys, concurrency=None, *, admitted=()):
    groups = []
    for row in rows:
        members, connected, remaining = [row], set(keys[row.id]), []
        for group, group_keys in groups:
            if connected & group_keys:
                members.extend(group)
                connected.update(group_keys)
            else:
                remaining.append((group, group_keys))
        groups = [*remaining, (members, connected)]
    first = [min(group, key=lambda row: row.position) for group, _ in groups
             if all(row.id not in admitted for row in group)]
    return sorted(first, key=lambda row: row.position)[:concurrency]


def perform(run_id, repo_path, env, fetch_env, connection, credentials, claim, *, stage=None):
    require_shared(connection)
    from code_mortis.reviews import pipeline, planning
    from code_mortis.reviews.service import (
        authorize_connection,
        execution_identity,
        review_stopped,
        target_matches,
    )

    def owns(run):
        if stage:
            return pipeline.owns(run, stage, claim) and run.stages[stage]["status"] == "running"
        return run.progress.get("execution") == claim

    with transaction() as db:
        run = db.get(ReviewRun, run_id)
        require_execution_engine(run.config)
        if not enabled(run):
            return
        retry = run.progress.get("assessment_retry")
        ids = [retry["candidate_id"]] if retry else list(db.scalars(select(ReviewCandidate.id)
            .where(ReviewCandidate.run_id == run_id).order_by(ReviewCandidate.position)))
        options = dict(run.config["settings"])
        if run.config.get("pipeline_version") == 2:
            options["token_budget"] = options["assessment_token_budget"]
        finite_rolling = (options["token_budget"] is not None
                          and run.config.get("pipeline_version") == 2 and rolling_budget_enabled(db, claim, run.config))
        version = contract(run)
        # Missing sensitivity identifies a legacy run whose instructions must remain unchanged.
        session_type = ScopedSession if "review_sensitivity" in options else DurableSession
        started_at = datetime.fromisoformat(retry["started_at"]) if retry else run.started_at
        deadline = started_at.timestamp() + options["timeout_seconds"] if options["timeout_seconds"] is not None else None
    concurrency = options.get("concurrency", 1)
    parallel = (connection["kind"] == "api" and (options["token_budget"] is None or finite_rolling)
                and not retry and concurrency > 1 and len(ids) > 1)
    stop_workers = Event()

    def stopped():
        return stop_workers.is_set() or review_stopped(run_id, claim, stage=stage) or (deadline is not None and now().timestamp() >= deadline)

    def engine_run(run, budget, graph=None):
        """The run as Engine workflows read it. Policies that the run did not save stay off."""
        return SimpleNamespace(base_sha=run.base_sha, head_sha=run.head_sha, config={
            "connection": connection, "settings": planning.engine_options(
                options, assessment_token_budget=budget, _assessment_policy=version,
                **({"_graph": graph} if graph is not None else {}))})

    def history_matches(history_key):
        with transaction() as db:
            current = db.get(ReviewRun, run_id)
            return owns(current) and history(db, current)[1] == history_key

    def prepare():
        with transaction() as db:
            run = db.get(ReviewRun, run_id)
            db.scalar(select(PullRequest).where(PullRequest.id == run.pr_id).with_for_update())
            run = db.scalar(select(ReviewRun).where(ReviewRun.id == run_id).with_for_update().execution_options(populate_existing=True))
            if not owns(run):
                return None
            rows = list(db.scalars(select(ReviewCandidate).where(ReviewCandidate.id.in_(ids))
                                   .order_by(ReviewCandidate.position)))
            for row in rows:
                if row.status == "running":
                    row.status, row.usage = "queued", {"tokens": 0}
                elif row.status == "queued" and "assessment_progress" in row.usage:
                    row.usage = {key: value for key, value in row.usage.items() if key != "assessment_progress"}
            rows = [row for row in rows if row.status == "queued"]
            if not rows:
                return None
            pr = db.get(PullRequest, run.pr_id)
            if (run.cancel_requested or run.status in {"cancelled", "superseded"}
                or not target_matches(run, pr.head_sha, pr.base_sha, pr.state)
                or run.progress.get("analysis_status") not in {"completed", "partial"}):
                withhold_pending(db, run, "Assessment could not continue because the review stopped, was replaced by a newer run, or did not finish. Check the review outcome.")
                return None
            previous, history_key = history(db, run)
            budget, usage_known = remaining_budget(db, run)
            return run, rows, previous, history_key, budget, usage_known

    def assess(row, run, previous, history_key, budget, usage_known, context=None, *, budget_demand=None):
        from code_mortis.reviews import graph_context

        identity, snapshot = row.id, dict(row.snapshot)
        attempt_id = "assess-" + identity + (f"-retry-{len(row.attempts)}" if row.attempts else "")
        marker, requests, session, failure_reason = None, 0, None, None

        def authorize_history():
            if not history_matches(history_key):
                raise HistoryChanged()

        def check():
            if stopped():
                raise ReviewStopped("The assessment stopped because the review was cancelled, replaced by a newer run, or reached its time limit. Check the review outcome.")
            return False

        def admit(key, supplied):
            """Fence, authorize and reserve before each request of this candidate."""
            nonlocal marker, requests
            if session.tokens is None:
                raise verification.VerificationOutputError(
                    "Assessment token consumption is unknown; further inference is blocked.", {"tokens": None})
            check()
            allowance = None if budget is None else budget - session.tokens
            remaining = max(0, int(deadline - now().timestamp())) if deadline is not None else None
            with transaction() as db:
                current = db.scalar(select(ReviewRun).where(ReviewRun.id == run_id).with_for_update())
                row = db.get(ReviewCandidate, identity)
                if not owns(current):
                    raise verification.Fenced()
                if current.cancel_requested:
                    raise ReviewStopped("The run was cancelled during assessment.")
                if supplied.get("validation_feedback") and history(db, current, lock=True)[1] != history_key:
                    raise HistoryChanged()
                repo = db.get(Repository, db.get(PullRequest, current.pr_id).repository_id)
                selected = db.get(Connection, current.connection_id)
                if (not repo.active or not repo.enabled or not db.get(Installation, repo.installation_id).active
                    or not selected or any(connection[key] != getattr(selected, key)
                                           for key in ("kind", "owner_id", "provider", "protocol", "base_url"))):
                    raise ValueError("The selected connection or repository changed during assessment.")
                actor_id, trigger = execution_identity(current)
                actor = db.get(User, actor_id) if actor_id else None
                if actor_id:
                    if not actor or not actor.enabled or not db.get(Membership, actor.id):
                        raise ValueError("The requesting user no longer has access.")
                    github.authorize_repo(db, actor, repo.full_name, write=True)
                authorize_connection(db, selected, repo, trigger, actor)
                if selected.kind != "api" and selected.auth_status != "connected":
                    raise RunnerBlocked("authentication")
                if (remaining is not None and remaining < 10) or (allowance is not None and allowance <= 0):
                    reason = verification.limit_error(options, allowance, remaining, usage_known)
                    raise ValueError(reason + " Assessment stopped.")
                marker = ({"tokens": None} if finite_rolling else {"tokens": None, "reserved_tokens": budget}
                          if run.config.get("pipeline_version") == 2 else {"tokens": budget})
                row.status, row.usage = "running", marker
                row.context = {**{name: value for name, value in supplied.items()
                                  if name not in {"task_contract", "citation_sources"}},
                               **({"code_graph": graph.selection} if graph is not None and graph.selection else {}),
                               **({"assessment_only": True} if assessment_only(run) else {})}
                # Queued and running both count as pending; only usage and the UI revision change.
                record_summary(db, current, advance_revision=True, totals_unchanged=True)
            requests += 1

        try:
            check()
            if isinstance(context, Exception):
                raise context
            graph = graph_context.hints(run.config.get("code_graph"), run.head_sha, repo_path, env, options, credentials,
                                        stopped, base_sha=run.base_sha)
            session = session_type(
                connection, credentials, claim=claim, stopped=stopped, run_id=run_id, authorize=authorize_history,
                before=admit, deadline=None if deadline is None else time.monotonic() + deadline - now().timestamp(),
                **({"budget_demand": budget_demand} if budget_demand is not None else {}))
            # Mortis Engine builds the evidence, asks, validates and loads requested source, for up to three rounds.
            with source_lines.use(options.get("_source_line_policy")):
                result = asyncio.run(workflows.assess_candidate(
                    repo_path, env, engine_run(run, budget, graph), snapshot, previous, session, task_key=attempt_id,
                    stopped=check))
            if session.tokens is None:
                raise verification.VerificationOutputError(
                    "Assessment token consumption is unknown; further inference is blocked.", {"tokens": None})
            status, error = "completed", None
        except verification.Fenced:
            return None
        except Exception as exc:
            result, status = None, "skipped" if isinstance(exc, ReviewStopped) else "failed"
            failure_reason = "history_changed" if isinstance(exc, HistoryChanged) else None
            if isinstance(exc, verification.VerificationOutputError):
                status = exc.status
            error = str(exc) if isinstance(exc, (ValueError, TimeoutError, ReviewStopped)) else "The AI could not confirm or reject this proposed finding. No comment was published for it. Start a new review to try again."
        # A request that failed without a usage report keeps its reservation.
        usage = ({"tokens": 0} if session is None else marker if session.interrupted and marker
                 else {"tokens": session.tokens})
        return identity, result, status, error, usage, failure_reason

    def save(outcomes, history_key):
        secrets = (credentials.get("api_key", ""), *credentials.get("extra_headers", {}).values())
        with transaction() as db:
            run = db.get(ReviewRun, run_id)
            db.scalar(select(PullRequest).where(PullRequest.id == run.pr_id).with_for_update())
            run = db.scalar(select(ReviewRun).where(ReviewRun.id == run_id).with_for_update().execution_options(populate_existing=True))
            if not owns(run):
                return False
            pr = db.get(PullRequest, run.pr_id)
            repo = db.get(Repository, pr.repository_id)
            current_connection = db.get(Connection, run.connection_id)
            # Compare once before saving any outcome that used this history snapshot.
            stale = (run.cancel_requested or run.status in {"cancelled", "superseded"}
                     or (deadline is not None and now().timestamp() >= deadline)
                     or not target_matches(run, pr.head_sha, pr.base_sha, pr.state) or not repo.enabled or not repo.active
                     or not db.get(Installation, repo.installation_id).active or not current_connection
                     or (current_connection.kind != "api" and current_connection.auth_status != "connected")
                     or any(connection[key] != getattr(current_connection, key)
                            for key in ("kind", "owner_id", "provider", "protocol", "base_url")))
            history_changed = not stale and history(db, run, lock=True)[1] != history_key
            for identity, result, status, error, usage, failure_reason in outcomes:
                row = db.get(ReviewCandidate, identity)
                if stale:
                    result, status, error = None, "skipped", "The review stopped or its commit, access, connection, or time limit changed during assessment. Check the review outcome."
                    failure_reason = None
                elif history_changed:
                    result, status, error, failure_reason = None, "skipped", str(HistoryChanged()), "history_changed"
                elif result:
                    try:
                        actor_id, trigger = execution_identity(run)
                        actor = db.get(User, actor_id) if actor_id else None
                        if actor_id and (not actor or not actor.enabled or not db.get(Membership, actor.id)):
                            raise ValueError("The requesting user no longer has access.")
                        if actor:
                            github.authorize_repo(db, actor, repo.full_name, write=True)
                        authorize_connection(db, current_connection, repo, trigger, actor)
                    except (ValueError, github.GitHubError):
                        result, status, error = None, "skipped", "Access to the repository or AI connection changed while this finding was being checked. Restore access before starting another review."
                row.result = json.loads(clean_text(json.dumps(result), secrets)) if result else None
                row.failure_reason = failure_reason
                row.status, row.error, row.usage, row.finished_at = status, clean_text(error, secrets)[:10000] if error else None, usage, now()
                if result:
                    accept(db, run, row, row.result)
            db.flush()
            record_summary(db, run, advance_revision=True)
            return True

    with ThreadPoolExecutor(max_workers=concurrency) if parallel else nullcontext() as pool:
        try:
            while ids:
                prepared = prepare()
                if prepared is None:
                    return
                run, rows, previous, history_key, budget, usage_known = prepared
                # Engine workflows read the pinned snapshot; fetch the earlier commits of the history that it lacks.
                for sha in ({row.snapshot.get("source_sha") for row in rows} | {item["sha"] for item in previous["findings"]}
                            | {item["snapshot"].get("source_sha") for item in previous["prior_candidates"]}) - {None, run.head_sha}:
                    try:
                        verification.fetch_commit(repo_path, env, fetch_env, sha, stopped)
                    except (ValueError, ReviewStopped):
                        pass  # Stored paths and citation anchors remain usable without the commit.
                contexts = {}
                batch = rows[:1]
                if parallel:
                    keys, renamed = {}, {}
                    for row in rows:
                        snapshot = row.snapshot
                        keys[row.id] = {("path", snapshot["path"])} | evidence_keys(snapshot.get("evidence", []))
                        anchor = snapshot.get("existing_code", "").strip()
                        if anchor:
                            keys[row.id].add(("anchor", anchor))
                        try:
                            if snapshot.get("source_sha", run.head_sha) != run.head_sha:
                                contexts[row.id] = engine_assessment.build_context(repo_path, env, engine_run(run, budget), snapshot, previous, stopped)
                                current_path = contexts[row.id].get("current_path")
                                if current_path:
                                    keys[row.id].add(("path", current_path))
                            related, related_prior = related_history(repo_path, env, fetch_env, run.head_sha, snapshot,
                                previous, stopped, renamed, connected_keys=keys[row.id])
                            keys[row.id].update(("finding", item["id"]) for item in related)
                            keys[row.id].update(("prior_candidate", item["id"]) for item in related_prior)
                        except Exception as exc:
                            contexts[row.id] = exc
                    initial_keys = keys.copy()
                    candidate_keys = set().union(*keys.values())
                    ready = deque(independent_batch(rows, keys))
                    futures, results, admitted_at = {}, {}, {}
                    refill = True
                    wave, expanded = 0, False
                    while True:
                        if refill:
                            for _ in range(min(len(ready), concurrency - len(futures))):
                                row = ready[0]
                                if row.id not in contexts:
                                    try:
                                        contexts[row.id] = engine_assessment.build_context(repo_path, env, engine_run(run, budget), row.snapshot, previous, stopped)
                                    except Exception as exc:
                                        contexts[row.id] = exc
                                if any(future.done() for future in futures):
                                    break
                                ready.popleft()
                                demand = len(ready) + len(futures) + 1 if finite_rolling else None
                                future = pool.submit(assess, row, run, previous, history_key, budget, usage_known,
                                                     contexts.pop(row.id), budget_demand=demand)
                                futures[future] = row
                                admitted_at[row.id] = wave
                        if not futures:
                            break
                        finished, _ = wait(futures, return_when=FIRST_COMPLETED)
                        wave += 1
                        changed_keys = False
                        for future in finished:
                            candidate = futures.pop(future)
                            identity = candidate.id
                            outcome = results[identity] = future.result()
                            if outcome is None:
                                stop_workers.set()
                                refill = False
                                continue
                            _, result, status, _, usage, failure_reason = outcome
                            if usage["tokens"] is None or failure_reason == "history_changed":
                                refill = False
                            if result:
                                citations = result["evidence"]
                                cited = evidence_keys(citations)
                                mapping = renamed.get(candidate.snapshot.get("source_sha"), {})
                                cited.update(("path", mapping[item["path"]]) for item in citations
                                             if item["revision"] == "original" and item["path"] in mapping)
                                added = (cited & candidate_keys) - keys[identity]
                                if added:
                                    keys[identity] = keys[identity] | added
                                    changed_keys = expanded = True
                            if status in ASSESSMENT_OUTCOMES:
                                with transaction() as db:
                                    current = db.scalar(select(ReviewRun).where(ReviewRun.id == run_id).with_for_update())
                                    if owns(current) and not current.cancel_requested and current.status == "running":
                                        row = db.get(ReviewCandidate, identity)
                                        if row.status in {"queued", "running"}:
                                            row.usage = {**(row.usage or {"tokens": 0}),
                                                "assessment_progress": {"claim": claim, "status": status},
                                                **({"response_received": True} if result is not None else {})}
                                            current.progress = {**current.progress, "assessment_revision": current.progress.get("assessment_revision", 0) + 1}
                        if refill and ready:
                            if changed_keys:
                                # Keep related candidates waiting even after a response, until its outcome is saved.
                                ready = deque(independent_batch(rows, keys, admitted=admitted_at))
                            refill = bool(ready) and not stopped() and history_matches(history_key)
                    if expanded:
                        # A late citation can link a refilled slot to work that had yet to finish.
                        earlier_citations = set()
                        for _, admissions in groupby(admitted_at, key=admitted_at.__getitem__):
                            wave_citations = set()
                            for identity in admissions:
                                outcome = results[identity]
                                if not outcome or not outcome[1]:
                                    continue
                                if initial_keys[identity] & earlier_citations:
                                    results[identity] = (identity, None, "skipped", str(HistoryChanged()),
                                                         outcome[4], "history_changed")
                                else:
                                    wave_citations.update(keys[identity] - initial_keys[identity])
                            earlier_citations.update(wave_citations)
                    batch = [row for row in rows if row.id in admitted_at]
                    outcomes = [results[row.id] for row in batch]
                else:
                    outcomes = [assess(batch[0], run, previous, history_key, budget, usage_known,
                                       budget_demand=1 if finite_rolling else None)]
                if any(outcome is None for outcome in outcomes) or not save(outcomes, history_key):
                    return
                done = {row.id for row in batch}
                ids = [identity for identity in ids if identity not in done]
        except BaseException:
            stop_workers.set()
            raise
