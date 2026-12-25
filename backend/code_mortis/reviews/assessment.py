"""Assess proposed comments before they acquire a finding identity or publication claim."""

import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from threading import Event
from types import SimpleNamespace

from mortis_engine.review import assessment_policy, source_lines, workflows
from sqlalchemy import case, func, select

from code_mortis.core.analysis import (
    ImmutableTaskError,
    attempts_usage,
    require_execution_engine,
    rolling_budget_enabled,
)
from code_mortis.core.db import now, transaction, uid
from code_mortis.core.engine_session import DurableSession
from code_mortis.core.errors import ReviewStopped, RunnerBlocked, spaced
from code_mortis.core.review_results import report_tokens
from code_mortis.core.security import clean_text, digest
from code_mortis.core.shared_execution import require_shared
from code_mortis.integrations import github, llm
from code_mortis.models import (
    Activity,
    AnalysisPlan,
    AnalysisTask,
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

logger = logging.getLogger(__name__)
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


class AssessmentSession(DurableSession):
    """The finding history can change between two rounds of one assessment, or before a restarted job continues it.
    A request with the same input replays its saved task; one with a new input becomes a new task."""

    def execute(self, *args, task_key, prepared, **options):
        try:
            return super().execute(*args, task_key=task_key, prepared=prepared, **options)
        except ImmutableTaskError:
            return super().execute(*args, task_key=f"{task_key}:{llm.input_fingerprint(prepared[0])}", prepared=prepared, **options)


class ScopedSession(AssessmentSession):
    """Adds the App reporting-scope sentence to each assessment request of the Engine."""

    async def ask(self, stage, key, *, instructions, **request):
        return await super().ask(stage, key, instructions=instructions + SCOPE_INSTRUCTIONS, **request)


class MergeSession(AssessmentSession):
    """The duplicate merge of one review. A request with unknown usage stops the others only through the durable
    budget (`analysis.budget_state`), which refuses them when a token limit applies, as in Mortis Engine."""

    spent = 0

    def _charge(self, usage, key=None):
        amount = (usage or {}).get("tokens")
        self.spent = self.spent + amount if type(amount) is int and self.spent is not None else None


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
    merged = ReviewCandidate.duplicate_of.is_not(None)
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
    for status, has_finding, is_merged, is_new, decision, work_status, count in db.execute(select(
        status_column, linked, merged, ReviewCandidate.is_new, verdict, progress_status, func.count(),
    ).where(ReviewCandidate.run_id == run.id).group_by(
        status_column, linked, merged, ReviewCandidate.is_new, verdict, progress_status,
    )):
        result.candidates += count
        if work_status in ASSESSMENT_OUTCOMES:
            setattr(progress, work_status, getattr(progress, work_status) + count)
        if has_finding:
            if is_merged:
                result.merged_duplicates += count
            elif is_new:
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


ACCESS_CHANGED = "Access to the repository or AI connection changed while this finding was being checked. Restore access before starting another review."
GITHUB_UNAVAILABLE = "GitHub was not available, so the App could not check access and did not save this result. Start another review when GitHub is available."


def merge_warning(run):
    return ("Some duplicate findings could not be merged and can appear more than once."
            if run.progress.get("finding_merge", {}).get("errors") else None)


def recorded_tokens(db, run):
    """Tokens of each candidate, each earlier attempt and the rest of the stage (`finding_merge`: the duplicate merge
    and the requests that a changed history replaced); None where the usage is unknown."""
    rows = list(db.scalars(select(ReviewCandidate).where(ReviewCandidate.run_id == run.id)))
    used = [row.usage for row in rows] + [attempt["usage"] for row in rows for attempt in row.attempts]
    if merge := run.progress.get("finding_merge"):
        used.append({"tokens": merge["tokens"]})
    return [item.get("tokens", 0 if not item else None) for item in used]


def record_summary(db, run, *, advance_revision=False, totals_unchanged=False):
    from code_mortis.reviews import pipeline

    value = None if totals_unchanged and "assessment" in run.progress else summary(db, run)
    if advance_revision:
        run.progress = {**run.progress, "assessment_revision": run.progress.get("assessment_revision", 0) + 1}
    if value is not None:
        run.progress = {**run.progress, "assessment": value.model_dump(exclude={"progress"})}
    if pipeline.enabled(run) and run.stages.get("assessment"):
        pipeline.update(run, "assessment", run.stages["assessment"]["status"], tokens=pipeline.usage(recorded_tokens(db, run)))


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
            ReviewCandidate.duplicate_of.is_(None),  # Its assessment describes another candidate than the finding shows.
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
    values = recorded_tokens(db, run)
    options = run.config["settings"]
    separate = run.config.get("pipeline_version") == 2
    if not separate:
        values += [item.get("tokens", 0 if not item else None) for item in db.scalars(
            select(FindingVerification.usage).where(FindingVerification.run_id == run.id))]
        values.append(report_tokens(run.report))
    budget = options["assessment_token_budget"] if separate else options["token_budget"]
    known = all(type(value) is int and value >= 0 for value in values)
    return (None if budget is None else budget - sum(values) if known else 0), known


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
        session_type = ScopedSession if "review_sensitivity" in options else AssessmentSession
        started_at = datetime.fromisoformat(retry["started_at"]) if retry else run.started_at
        deadline = started_at.timestamp() + options["timeout_seconds"] if options["timeout_seconds"] is not None else None
    # Assess all candidates at the same time. These go one at a time, with the history so far: a run without the marker,
    # the retry of one candidate, and a finite budget without rolling reservations, which gives its whole remainder to
    # each request.
    independent = (workflows.assessment_order_policy(options) and not retry
                   and (options["token_budget"] is None or finite_rolling))
    stop_workers = Event()

    def stopped():
        return stop_workers.is_set() or review_stopped(run_id, claim, stage=stage) or (deadline is not None and now().timestamp() >= deadline)

    def engine_run(run, budget, graph=None):
        """The run as Engine workflows read it. Policies that the run did not save stay off."""
        return SimpleNamespace(base_sha=run.base_sha, head_sha=run.head_sha, config={
            "connection": connection, "settings": planning.engine_options(
                options, assessment_token_budget=budget, _assessment_policy=version,
                **({"_graph": graph} if graph is not None else {}))})

    def check():
        if stopped():
            raise ReviewStopped("The assessment stopped because the review was cancelled, replaced by a newer run, or reached its time limit. Check the review outcome.")
        return False

    engine_check = spaced(check)

    def same_history(history_key):
        def authorize():
            with transaction() as db:
                current = db.get(ReviewRun, run_id)
                if not owns(current) or history(db, current)[1] != history_key:
                    raise HistoryChanged()
        return authorize

    def requester(db, run):
        """The user (None for an automatic run) and trigger of this work; ValueError when the user lost access here."""
        actor_id, trigger = execution_identity(run)
        actor = db.get(User, actor_id) if actor_id else None
        if actor_id and (not actor or not actor.enabled or not db.get(Membership, actor.id)):
            raise ValueError("The requesting user no longer has access.")
        return actor, trigger

    def admit_request(db, allowance, usage_known):
        """Fence and authorize one model request; the caller holds the transaction."""
        def fence(run):
            if not owns(run):
                raise verification.Fenced()
            if run.cancel_requested:
                raise ReviewStopped("The run was cancelled during assessment.")
            return run

        current = fence(db.get(ReviewRun, run_id))
        repo = db.get(Repository, db.get(PullRequest, current.pr_id).repository_id)
        selected = db.get(Connection, current.connection_id)
        if (not repo.active or not repo.enabled or not db.get(Installation, repo.installation_id).active
            or not selected or any(connection[key] != getattr(selected, key)
                                   for key in ("kind", "owner_id", "provider", "protocol", "base_url"))):
            raise ValueError("The selected connection or repository changed during assessment.")
        actor, trigger = requester(db, current)
        if actor:
            github.authorize_repo(db, actor, repo.full_name, write=True)
        authorize_connection(db, selected, repo, trigger, actor)
        if selected.kind != "api" and selected.auth_status != "connected":
            raise RunnerBlocked("authentication")
        # GitHub answered before this lock: a slow answer does not block the other workers of the run.
        current = fence(db.scalar(select(ReviewRun).where(ReviewRun.id == run_id).with_for_update()
                                  .execution_options(populate_existing=True)))
        remaining = max(0, int(deadline - now().timestamp())) if deadline is not None else None
        if (remaining is not None and remaining < 10) or (allowance is not None and allowance <= 0):
            raise ValueError(verification.limit_error(options, allowance, remaining, usage_known) + " Assessment stopped.")
        return current

    def prepare():
        with transaction() as db:
            run = db.get(ReviewRun, run_id)
            db.scalar(select(PullRequest).where(PullRequest.id == run.pr_id).with_for_update(key_share=True))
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

    def assess(row, run, previous, history_key, budget, usage_known, *, budget_demand=None):
        from code_mortis.reviews import graph_context

        identity, snapshot = row.id, dict(row.snapshot)
        attempt_id = "assess-" + identity + (f"-retry-{len(row.attempts)}" if row.attempts else "")
        marker, session, failure_reason = None, None, None

        def admit(key, supplied):
            """Fence, authorize and reserve before each request of this candidate."""
            nonlocal marker
            if session.tokens is None:
                raise verification.VerificationOutputError(
                    "Assessment token consumption is unknown; further inference is blocked.", {"tokens": None})
            check()
            with transaction() as db:
                current = admit_request(db, None if budget is None else budget - session.tokens, usage_known)
                if not independent and supplied.get("validation_feedback") and history(db, current, lock=True)[1] != history_key:
                    raise HistoryChanged()
                row = db.get(ReviewCandidate, identity)
                marker = ({"tokens": None} if finite_rolling else {"tokens": None, "reserved_tokens": budget}
                          if run.config.get("pipeline_version") == 2 else {"tokens": budget})
                row.status, row.usage = "running", marker
                row.context = {**{name: value for name, value in supplied.items()
                                  if name not in {"task_contract", "citation_sources"}},
                               **({"code_graph": graph.selection} if graph is not None and graph.selection else {}),
                               **({"assessment_only": True} if assessment_only(run) else {})}
                # Queued and running both count as pending; only usage and the UI revision change.
                record_summary(db, current, advance_revision=True, totals_unchanged=True)

        try:
            check()
            graph = graph_context.hints(run.config.get("code_graph"), run.head_sha, repo_path, env, options, credentials,
                                        stopped, base_sha=run.base_sha)
            session = session_type(
                connection, credentials, claim=claim, stopped=stopped, run_id=run_id,
                # Independent results are compared with the history once, when they are saved together.
                **({} if independent else {"authorize": same_history(history_key)}), before=admit, deadline=None if deadline is None else time.monotonic() + deadline - now().timestamp(),
                **({"budget_demand": budget_demand} if budget_demand is not None else {}))
            # Mortis Engine builds the evidence, asks, validates and loads requested source, for up to three rounds.
            with source_lines.use(options.get("_source_line_policy")):
                result = asyncio.run(workflows.assess_candidate(
                    repo_path, env, engine_run(run, budget, graph), snapshot, previous, session, task_key=attempt_id,
                    stopped=engine_check))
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

    def merge(rows, outcomes, run, previous, budget):
        """Mortis Engine turns the assessed candidates into findings and merges the duplicates."""
        used = [usage["tokens"] for _, _, _, _, usage, _ in outcomes]
        known = None not in used
        remaining = None if budget is None else budget - sum(used) if known else 0
        assessed = [{"id": row.id, "snapshot": dict(row.snapshot), "result": outcome[1]}
                    for row, outcome in zip(rows, outcomes, strict=True)]
        earlier = [{"id": item["id"], "status": item["status"]} for item in previous["findings"]]

        def admit(key, supplied):
            check()
            with transaction() as db:
                admit_request(db, None if remaining is None else remaining - (session.spent or 0), known)

        session = MergeSession(connection, credentials, claim=claim, stopped=stopped, run_id=run_id, before=admit,
                               deadline=None if deadline is None else time.monotonic() + deadline - now().timestamp())
        try:
            merged = asyncio.run(workflows.merge_findings(
                assessed, engine_run(run, remaining).config["settings"], session, previous=earlier, stopped=engine_check))
            errors = [item["error"] for item in merged["stage_errors"]]
        except verification.Fenced:
            return None
        except Exception as exc:
            if isinstance(exc, ReviewStopped) and (deadline is None or now().timestamp() < deadline):
                # Access, the commit or the claim is no longer valid, so no result of this review is accepted.
                outcomes[:] = [(identity, None, "skipped", str(exc), usage, None) if result else
                               (identity, result, status, error, usage, reason)
                               for identity, result, status, error, usage, reason in outcomes]
                assessed = [{**row, "result": None} for row in assessed]
            # No finding is lost: without the merge policy only exact repeats become one.
            merged = asyncio.run(workflows.merge_findings(assessed, {}, session, previous=earlier))
            errors = [str(exc) if isinstance(exc, (ValueError, ReviewStopped)) else "The duplicate check could not run."]
        tokens = session.spent
        if known and tokens is not None:
            # The durable attempts also hold a merge request that was cancelled in flight, and requests of an earlier round.
            with transaction() as db:
                stage_tokens = attempts_usage(db, AnalysisPlan.run_id == run_id, AnalysisTask.stage == "assessment", pending=True)
            tokens = None if stage_tokens is None else max(tokens, stage_tokens - sum(used))
        return {"placed": {row["id"]: row.get("finding_id") for row in merged["candidates"]}, "tokens": tokens, "errors": errors}

    def save(outcomes, history_key, merged=None, *, final=True):
        """Accept the outcomes. False when another worker owns the run; None, without a change, when the history
        changed and this round is not the final one."""
        denied = None
        for delay in (5, 30, None) if any(result for _, result, *_ in outcomes) else ():
            try:
                denied = ACCESS_CHANGED if access_denied() else None
                break
            except github.GitHubError as exc:
                # An outage does not mean that access was revoked. Wait, then withhold the results.
                if delay is None:
                    denied = GITHUB_UNAVAILABLE
                else:
                    logger.warning("GitHub returned %s while an assessment was saved; retrying", exc.status)
                    time.sleep(delay)
        return save_once(outcomes, history_key, merged, final=final, denied=denied)

    def access_denied():
        """True when the results must be withheld. GitHub answers before the save takes its locks, so a slow answer
        blocks no other work on the pull request. Raises only when GitHub is not available."""
        with transaction() as db:
            run = db.get(ReviewRun, run_id)
            selected = db.get(Connection, run.connection_id)
            if not owns(run) or run.cancel_requested or not selected:
                return False  # The save accepts no result.
            repo = db.get(Repository, db.get(PullRequest, run.pr_id).repository_id)
            try:
                actor, trigger = requester(db, run)
                if actor:
                    github.authorize_repo(db, actor, repo.full_name, write=True)
                authorize_connection(db, selected, repo, trigger, actor)
            except (ValueError, github.GitHubError) as exc:
                if isinstance(exc, github.GitHubError) and (exc.rate_limited or exc.status in github.TRANSIENT_SERVER_ERRORS):
                    raise
                return True
            return False

    def save_once(outcomes, history_key, merged, *, final, denied):
        secrets = (credentials.get("api_key", ""), *credentials.get("extra_headers", {}).values())
        with transaction() as db:
            run = db.get(ReviewRun, run_id)
            db.scalar(select(PullRequest).where(PullRequest.id == run.pr_id).with_for_update(key_share=True))
            run = db.scalar(select(ReviewRun).where(ReviewRun.id == run_id).with_for_update().execution_options(populate_existing=True))
            if not owns(run):
                return False
            try:
                requester(db, run)  # The user can lose access while this save waits for its locks.
            except ValueError:
                denied = ACCESS_CHANGED
            pr = db.get(PullRequest, run.pr_id)
            repo = db.get(Repository, pr.repository_id)
            current_connection = db.get(Connection, run.connection_id)
            # Compare once before saving any outcome that used this history snapshot.
            stale = (run.cancel_requested or run.status in {"cancelled", "superseded"}
                     # Independent results are saved together, so one that finished in time survives a later deadline.
                     or (merged is None and deadline is not None and now().timestamp() >= deadline)
                     or not target_matches(run, pr.head_sha, pr.base_sha, pr.state) or not repo.enabled or not repo.active
                     or not db.get(Installation, repo.installation_id).active or not current_connection
                     or (current_connection.kind != "api" and current_connection.auth_status != "connected")
                     or any(connection[key] != getattr(current_connection, key)
                            for key in ("kind", "owner_id", "provider", "protocol", "base_url")))
            history_changed = not stale and history(db, run, lock=True)[1] != history_key
            if history_changed and not final:
                return None
            accepted = []
            for identity, result, status, error, usage, failure_reason in outcomes:
                row = db.get(ReviewCandidate, identity)
                if stale:
                    result, status, error = None, "skipped", "The review stopped or its commit, access, connection, or time limit changed during assessment. Check the review outcome."
                    failure_reason = None
                elif history_changed:
                    result, status, error, failure_reason = None, "skipped", str(HistoryChanged()), "history_changed"
                elif result and denied:
                    result, status, error = None, "skipped", denied
                row.result = json.loads(clean_text(json.dumps(result), secrets)) if result else None
                row.failure_reason = failure_reason
                row.status, row.error, row.usage, row.finished_at = status, clean_text(error, secrets)[:10000] if error else None, usage, now()
                if result:
                    accepted.append(row)
            placed, created = merged["placed"] if merged else {}, {}
            # The Engine names a new finding after the candidate that supplies it. That candidate goes first: the
            # duplicates that join its finding can have a lower position.
            for row in sorted(accepted, key=lambda row: placed.get(row.id) != f"finding-{row.id}"):
                if (finding_id := created.get(placed.get(row.id))):
                    row.finding_id = row.duplicate_of = finding_id
                    continue
                accept(db, run, row, row.result)
                if row.is_new and row.id in placed:
                    created[placed[row.id]] = row.finding_id
            # A failed merge matters only when findings were saved without it; its tokens always count.
            errors = [clean_text(error, secrets)[:1000] for error in merged["errors"]] if merged and accepted else []
            if merged and (merged["tokens"] != 0 or errors):
                run.progress = {**run.progress, "finding_merge": {"tokens": merged["tokens"], "errors": errors}}
            db.flush()
            record_summary(db, run, advance_revision=True)
            return True

    def fetch_history(rows, run, previous):
        # Engine workflows read the pinned snapshot; fetch the earlier commits of the history that it lacks.
        for sha in ({row.snapshot.get("source_sha") for row in rows} | {item["sha"] for item in previous["findings"]}
                    | {item["snapshot"].get("source_sha") for item in previous["prior_candidates"]}) - {None, run.head_sha}:
            try:
                verification.fetch_commit(repo_path, env, fetch_env, sha, stopped)
            except (ValueError, ReviewStopped):
                pass  # Stored paths and citation anchors remain usable without the commit.

    def finished(outcome):
        """Show the outcome in the progress; the result itself is saved with all others."""
        identity, result, status, *_ = outcome
        with transaction() as db:
            current = db.scalar(select(ReviewRun).where(ReviewRun.id == run_id).with_for_update())
            if owns(current) and not current.cancel_requested and current.status == "running":
                row = db.get(ReviewCandidate, identity)
                if row.status in {"queued", "running"}:
                    row.usage = {**(row.usage or {"tokens": 0}), "assessment_progress": {"claim": claim, "status": status},
                                 **({"response_received": True} if result is not None else {})}
                    current.progress = {**current.progress, "assessment_revision": current.progress.get("assessment_revision", 0) + 1}

    def assess_all(rows, run, previous, history_key, budget, usage_known):
        results = {}

        def start(row):
            return assess(row, run, previous, history_key, budget, usage_known,
                          budget_demand=max(1, len(rows) - len(results)) if finite_rolling else None)

        with ThreadPoolExecutor(max_workers=options.get("concurrency", 1)) as pool:
            try:
                futures = {pool.submit(start, row): row.id for row in rows}
                for future in as_completed(futures):
                    outcome = results[futures[future]] = future.result()
                    if outcome is None:
                        stop_workers.set()  # Another worker owns the run.
                    else:
                        finished(outcome)
            except BaseException:
                stop_workers.set()
                raise
        return [results[row.id] for row in rows]

    if independent:
        # No candidate of this review is saved before all are assessed, so the history holds earlier reviews only.
        # When it changes meanwhile, for example by a reply on GitHub, the candidates get the new history. A request
        # that this does not change replays its saved result without inference.
        for final in (False, False, True):
            if (prepared := prepare()) is None:
                return
            run, rows, previous, history_key, budget, usage_known = prepared
            fetch_history(rows, run, previous)
            outcomes = assess_all(rows, run, previous, history_key, budget, usage_known)
            if (None in outcomes or (merged := merge(rows, outcomes, run, previous, budget)) is None
                    or save(outcomes, history_key, merged, final=final) is not None):
                return

    while ids:
        if (prepared := prepare()) is None:
            return
        run, rows, previous, history_key, budget, usage_known = prepared
        fetch_history(rows, run, previous)
        outcome = assess(rows[0], run, previous, history_key, budget, usage_known, budget_demand=1 if finite_rolling else None)
        if outcome is None or not save([outcome], history_key):
            return
        ids.remove(rows[0].id)
