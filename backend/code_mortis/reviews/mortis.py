"""PR analysis on Mortis Engine.

The Engine plans the units, builds each request, runs the review loop and validates the results. The App
keeps the durable plan and tasks, budgets, authorization, the comparison with an earlier review and progress.
"""

import json
import time
from datetime import timedelta

from mortis_engine.llm_http import InferenceError
from mortis_engine.review import engine as native
from mortis_engine.review import execution, source_lines
from mortis_engine.schemas import Usage
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from code_mortis.api_tokens import provenance as pat
from code_mortis.core import analysis, file_policy, source
from code_mortis.core.db import now, transaction
from code_mortis.core.engine_session import DurableSession
from code_mortis.core.errors import InferenceOutputError, ReviewStopped, engine_stopped, spaced
from code_mortis.core.security import unseal
from code_mortis.integrations import github, llm
from code_mortis.mcp import provenance as mcp
from code_mortis.models import (
    AnalysisPlan,
    AnalysisTask,
    Connection,
    Job,
    Membership,
    PullRequest,
    Repository,
    ReviewRun,
    User,
)
from code_mortis.reviews import comparison, graph_context, planning
from code_mortis.schemas.analysis import PlanSpec

# The source tools of a new run. The Engine default adds symbol search; the App adopts it with evaluation evidence.
SOURCE_TOOL_POLICY = "bounded-reads/v2"
SECOND_PASS = {"off": False, "all": True, "candidates": "candidates", "parallel": "parallel"}


class HostFailure(ReviewStopped):
    """A host condition that ends the analysis. Mortis Engine lets it reach `review`, which raises its cause."""


class ReviewSession(DurableSession):
    """The session of one analysis. Each Engine request is one durable task of the saved plan."""

    def __init__(self, connection, credentials, *, plan_id, prepared, second_pass, **options):
        super().__init__(connection, credentials, **options)
        self.plan_id, self.prepared, self.second_pass = plan_id, prepared, second_pass
        self.outcomes = {1: {}, 2: {}}  # Discovery pass -> unit key -> the validated outcome.
        self.discovery_pass = 1
        # (discovery pass, unit keys) of each batch that can run now. Parallel looks run at the same time.
        self.open = [(look, {unit.key for unit in batch.units}) for look in ((1, 2) if second_pass == "parallel" else (1,))
                     for batch in prepared if look == 1 or not batch.error]

    def record(self, key, outcome, discovery_pass):
        """`on_outcome` of the Engine loop. A completed unit also saves its comments for the candidate list."""
        self.outcomes[discovery_pass][key] = outcome
        if outcome["status"] == "completed" and outcome.get("comments"):
            name = f"outcome:{discovery_pass}:{key}"
            with transaction() as db:
                # Not a request: it has no attempt, so no budget or usage counts it. A replay finds the row.
                db.execute(insert(AnalysisTask).values(
                    id=analysis.fingerprint([self.plan_id, name]), plan_id=self.plan_id, key=name, stage="analysis",
                    input_hash=analysis.fingerprint(outcome["comments"]), scope=[], dependencies=[], status="completed",
                    attempts=0, result={"kind": "final", "comments": outcome["comments"]}).on_conflict_do_nothing())

    def task(self, stage, key):
        if ":discovery:2" in key and self.discovery_pass == 1:
            self.discovery_pass = 2
            self.open = [(2, {unit.key for unit in batch.units}) for batch in native.second_pass_batches(
                self.prepared, self.outcomes[1], self.second_pass)]
        # Batches that still share the analysis budget, also those that did not start.
        return {**super().task(stage, key), "budget_demand": max(1, sum(
            bool(units - self.outcomes[look].keys()) for look, units in self.open))}

    def status(self, key):
        """The state of a unit. With parallel looks it ends with the last look, and either look covers it."""
        looks = {1}
        if self.discovery_pass == 1:
            looks.update(look for look, units in self.open if key in units)
        values = [self.outcomes[look].get(key) for look in looks]
        return ("running" if None in values else
                "completed" if any(value["status"] == "completed" for value in values) else "failed")

    def usage(self, stage=None):
        with transaction() as db:
            # A request that is not settled has unknown usage; unknown is never zero.
            tokens = analysis.attempts_usage(db, AnalysisTask.plan_id == self.plan_id, AnalysisTask.stage == "analysis",
                                             pending=True)
        return {"requests": [], "reserved_tokens": tokens or 0, "total_tokens": tokens, "budget_exceeded": False}

    def _charge(self, usage, key=None):
        # The durable tasks hold the usage of the review. Unknown usage blocks a request there only when a token
        # limit applies (`analysis.budget_state`), so one unknown request does not stop the other files.
        return None

    def allowance(self, token_budget):
        tokens = self.usage()["total_tokens"]
        return None if token_budget is None else max(0, token_budget - (tokens or 0))

    async def send(self, stage, key, request, **options):
        try:
            return await super().send(stage, key, request, **options)
        except (ReviewStopped, TimeoutError, InferenceError):
            raise
        except analysis.ImmutableTaskError:
            # The Engine fails the units of this batch as `saved_input_mismatch`.
            raise ValueError("The saved task has different immutable inputs.") from None
        except InferenceOutputError as exc:
            cause, tokens = exc.__cause__, (exc.usage or {}).get("tokens")
            if exc.code is None and isinstance(cause, TimeoutError):
                raise cause from None
            if exc.code is None:
                raise HostFailure(str(exc)) from (cause or exc)
            code = exc.code
            if code in {"cancelled", "stale_attempt"}:
                if self.stopped() or self.deadline is None or time.monotonic() < self.deadline:
                    raise ReviewStopped("Review cancelled, superseded or its task lease expired") from exc
                code = "deadline"
            # The Engine loop decides from the code: repair, split the batch, or fail its units.
            raise InferenceError(code, str(exc), usage=Usage(total_tokens=tokens), consumption_unknown=tokens is None) from exc
        except Exception as exc:
            raise HostFailure(str(exc)) from exc


def review(full_name, number, base_sha, head_sha, connection, credentials, options, token, *,
           run_id, claim, stopped=lambda: False, progress=lambda value: None, checkpoint=None,
           saved_review=None, after_review=None, before_analysis=None, graph_options=None):
    from code_mortis.reviews.service import (
        authorize_connection,
        connection_snapshot,
        execution_identity,
        review_stopped,
        same_connection,
        target_matches,
    )

    if not isinstance(claim, str) or ":" not in claim:
        raise ValueError("Mortis analysis requires a durable job attempt")
    job_id, attempt = claim.rsplit(":", 1)
    job_attempt = int(attempt)
    with transaction() as db:
        run = db.get(ReviewRun, run_id)
        job = db.get(Job, job_id)
        pr = db.get(PullRequest, run.pr_id) if run else None
        repo = db.get(Repository, pr.repository_id) if pr else None
        current = db.get(Connection, connection.get("id"))
        if (not run or not repo or not current or current.kind != "api"
                or run.engine != "mortis" or run.config.get("analysis_engine") != "mortis"
                or job is None or job.payload.get("run_id") != run.id
                or not analysis.job_live(job, job_attempt, now())
                or (repo.full_name, pr.number, run.base_sha, run.head_sha) != (full_name, number, base_sha, head_sha)
                or run.config["connection"] != connection):
            raise ValueError("Mortis inputs must match an active immutable PR job")
        saved_credentials = json.loads(unseal(current.secret))
        if any(saved_credentials.get(key, default) != credentials.get(key, default)
               for key, default in (("api_key", ""), ("extra_headers", {}))):
            raise ValueError("The shared connection credentials changed before analysis")
        secret = current.secret
        if saved_review is None and run.config.get("planner_version") != planning.VERSION:
            raise ValueError(planning.EARLIER_FLOW_MESSAGE)
        immutable_options = dict(run.config["settings"])
        output_token_policy = analysis.configured_output_policy(run.config)
        budget_schedule = (run.config.get("budget_schedule")
                           if output_token_policy == analysis.WORKFLOW_OUTPUT_POLICY else None)
        deadline = (run.started_at + timedelta(seconds=immutable_options["timeout_seconds"])
                    if immutable_options.get("timeout_seconds") is not None else None)
        repository_id, actor_id = repo.id, run.actor_id
        authority = {"actor_id": actor_id, "trigger": run.trigger,
                     "pat": pat.provenance_from_run(run), "mcp": mcp.provenance_from_run(run)}
        trigger = run.trigger
        prior = db.scalar(select(AnalysisPlan).where(AnalysisPlan.job_id == job_id))
        # A resumed job keeps the plan of its first attempt, also across an upgrade.
        frozen_plan = prior.snapshot if prior else None
        frozen_graph = prior.snapshot.get("graph", {}) if prior else None

    def cancelled():
        return stopped() or review_stopped(run_id, claim)

    def check_admission(*, check_deadline=True):
        if cancelled():
            raise ReviewStopped("The PR analysis was cancelled or superseded")
        if check_deadline and deadline and now() >= deadline:
            raise TimeoutError("The PR analysis reached its configured deadline")

    def authorize(*, check_deadline=True):
        check_admission(check_deadline=check_deadline)
        with transaction() as db:
            current_run = db.get(ReviewRun, run_id)
            current_repo = db.get(Repository, repository_id)
            selected = db.get(Connection, connection["id"])
            if (selected is None or selected.secret != secret
                    or not same_connection(connection, connection_snapshot(selected, workflow="execution_limits" in connection))):
                raise ValueError("The shared connection changed during analysis; start a new review")
            if mcp.run_revoked(db, current_run) or pat.run_revoked(db, current_run):
                raise ReviewStopped("The originating permission was revoked")
            current_actor, current_trigger = execution_identity(current_run)
            actor = db.get(User, current_actor) if current_actor else None
            if current_actor and (not actor or not actor.enabled or not db.get(Membership, current_actor)):
                raise ReviewStopped("The requesting user no longer has access")
            authorize_connection(db, selected, current_repo, current_trigger, actor)
            if current_actor:
                github.authorize_repo(db, actor, full_name, write=True)
            fresh_token = github.installation_token(db, current_repo.installation_id)
        remote = github.request("GET", f"/repos/{full_name}/pulls/{number}", fresh_token)
        if not target_matches(current_run, remote["head"]["sha"], remote["base"]["sha"], remote["state"]):
            raise ReviewStopped("The PR changed during analysis")

    def analyze(path, env, merge_base):
        check = spaced(lambda: engine_stopped(cancelled))

        saved_versions = frozen_plan["versions"] if frozen_plan else {}
        prompt_version = immutable_options.get("_prompt_version") or native.PROMPT_VERSION
        source_code_policy = saved_versions.get("source_code") if frozen_plan else native.SOURCE_CODE_POLICY
        source_tool_policy = saved_versions.get("source_tools") if frozen_plan else SOURCE_TOOL_POLICY
        second_pass = SECOND_PASS[immutable_options.get("second_pass", "off")]
        ceiling = connection.get("options", {}).get("prompt_token_ceiling")

        selection = planning.plan_review(path, env, base_sha, head_sha, merge_base, immutable_options, cancelled,
                                         max_unit_bytes=planning.unit_byte_limit(ceiling), prompt_version=prompt_version)
        limited = native._report(selection, [], {}, tokens=0)[1] if selection.limit_reason else None
        if before_analysis:
            before_analysis(limited)
        if not selection.limit_reason:
            progress({"phase": "analysis", "selected": len(selection.selected), "completed": 0, "failed": 0})
        graph_records, graph_sources, remaining = {}, {}, graph_context.MAX_RUN_BYTES
        if graph_options and not selection.limit_reason:
            for item in selection.selected:
                if item.error or not item.units:
                    continue
                saved = frozen_graph.get("selections", {}).get(item.path) if frozen_graph is not None else None
                if frozen_graph is not None and saved is None:
                    raise ValueError("A resumed graph selection cannot expand its original scope")
                record, supporting = graph_context.prepare(graph_options, item.path, head_sha, path, env,
                    immutable_options, credentials, cancelled, remaining=remaining, saved=saved,
                    base_sha=base_sha, trusted_rules=selection.rules)
                graph_records[item.path] = record
                remaining -= record.get("reserved_bytes", 0)
                if supporting:
                    graph_sources[item.path] = supporting
        versions = {"engine": native.VERSION, "planner": planning.VERSION, "prompt": prompt_version,
                    "rules": selection.rules_digest, "schema": native.SCHEMA_VERSION, "file_policy": str(file_policy.VERSION),
                    **({"source_tools": source_tool_policy} if source_tool_policy else {}),
                    **({"source_code": source_code_policy} if source_code_policy else {}),
                    **({"budget_schedule": budget_schedule} if budget_schedule else {}),
                    **({"output_tokens": output_token_policy} if output_token_policy else {})}
        execution_settings = {**immutable_options, "max_evidence_rounds": native.ROUNDS[immutable_options["effort"]],
                              "workflow_contract": "mortis-workflow/v1"}
        baseline = {}
        if frozen_plan is not None:
            baseline = frozen_plan["settings"].get("comparison", {})
        elif immutable_options.get("incremental_reviews") and not graph_options and not second_pass:
            # Like the Engine, a second pass needs the full diff as context.
            signature = comparison.signature(selection, execution_settings, versions, connection, secret,
                                             credentials.get("redaction_rules", ()))
            baseline = comparison.select_baseline(run_id, signature, selection, path, env, cancelled)
        if baseline:
            execution_settings["comparison"] = baseline
        reused = set(baseline.get("reused_paths", ()))
        selected = [{"path": item.path, "old_path": item.old_path, "status": item.status,
                     "blob_sha": item.blob_sha, "error": item.error,
                     "units": [{"key": unit.key, "input_hash": unit.input_hash, "start_line": unit.start_line,
                                "end_line": unit.end_line} for unit in item.units]} for item in selection.selected]
        if reused:
            # The saved plan and the source bounds keep the full scope. The Engine reviews the other files.
            # shortcut: with affected callers on, caller sites in a reused file lose their unit; plan again with
            # `reused_paths` when the App adopts that policy together with incremental reviews.
            selection.reused = [item.path for item in selection.selected if item.path in reused]
            selection.batches = [batch for batch in selection.batches if batch[0].path not in reused]
            selection.units = [unit for unit in selection.units if unit.path not in reused]
        engine_options = planning.engine_options(immutable_options, second_pass=second_pass,
                                                 max_output_tokens=analysis.output_token_limit(output_token_policy))
        prepared = native.prepare_batches(
            selection, llm.engine_connection(connection, preserve_cache_key_budget=True), engine_options, credentials,
            graph_by_path=graph_sources, stopped=check, source_code_policy=source_code_policy,
            prompt_version=prompt_version, source_tool_policy=source_tool_policy, repo=path, env=env)
        graph_omissions = {batch.key: batch.graph_omitted for batch in prepared if batch.graph_omitted}
        graph = {"options": graph_options, "selections": graph_records, "prompt_omissions": graph_omissions}
        specification = PlanSpec(repository_id=repository_id, run_id=run_id, initiator_id=actor_id,
            authorization=authority, trigger=trigger, connection=connection,
            revisions={"base": base_sha, "head": head_sha, "merge_base": merge_base},
            versions=versions, settings=execution_settings,
            file_policy={**file_policy.policy(immutable_options), "digest": selection.policy_digest},
            selected=selected,
            exclusions=selection.exclusions, graph=frozen_graph if frozen_plan is not None else graph,
            budgets={"analysis": immutable_options.get("token_budget"),
                     "assessment": immutable_options.get("assessment_token_budget"),
                     "verification": immutable_options.get("verification_token_budget"),
                     "summary": immutable_options.get("summary_token_budget", 60000)},
            deadlines={stage: deadline for stage in ("analysis", "assessment", "verification")} if deadline else {},
            tasks=[])  # Each request of the Engine loop becomes a task when the loop sends it.
        authorize()
        with transaction() as db:
            # A resumed job must plan the same scope and settings; a changed plan is refused here.
            plan_id = analysis.persist_plan(db, job_id, specification).id
        progress({"analysis_plan_id": plan_id, "code_graph": graph_records,
                  "code_graph_prompt_omissions": graph_omissions})

        session = ReviewSession(
            connection, credentials, claim=claim, stopped=cancelled, run_id=run_id, plan_id=plan_id, prepared=prepared,
            second_pass=second_pass, before=lambda key, context: authorize(),
            deadline=None if deadline is None else time.monotonic() + (deadline - now()).total_seconds())
        for batch in prepared:
            batch.connection = session.connection  # The durable task applies the request timeout of the connection.
        last = None

        def report(_value):
            """The App progress of the analysis. The Engine reports when a batch starts or ends."""
            nonlocal last
            items = {}
            for item in selection.selected:
                values = {session.status(unit.key) for unit in item.units}
                items[item.path] = {"status": "reused" if item.path in reused
                    else "failed" if item.error or "failed" in values
                    else "completed" if values == {"completed"} else "running"}
            read = {key for look in session.outcomes.values() for key, outcome in look.items() if outcome["status"] == "completed"}
            value = {"phase": "analysis", "selected": len(selection.selected),
                **({"discovery_pass": 2, "second_pass_units": {
                    "selected": sum(len(units) for _, units in session.open),
                    "completed": sum(value["status"] == "completed" for value in session.outcomes[2].values())}}
                   if session.discovery_pass == 2 else {}),
                # With parallel looks no file is complete until late, so also count the files that one look has read.
                **({"read_once": sum(bool(item.units) and read.issuperset(unit.key for unit in item.units)
                                     for item in selection.selected)} if second_pass == "parallel" else {}),
                "completed": sum(value["status"] == "completed" for value in items.values()),
                **({"reused": len(reused)} if reused else {}),
                "failed": sum(value["status"] == "failed" for value in items.values()), "items": items,
                "completed_units": sum(session.status(unit.key) == "completed" for batch in prepared for unit in batch.units),
                "selected_units": sum(len(batch.units) for batch in prepared)}
            if value != last:
                last = value
                progress(value)

        report(None)
        try:
            status, analysis_report, comments = execution.execute(
                path, env, selection, prepared, credentials, stopped=check, progress=report, deadline=session.deadline,
                session=session, authorize=authorize, on_outcome=session.record)
        except HostFailure as exc:
            raise exc.__cause__ from None
        # The App report has the token total only; the saved attempts hold the requests.
        analysis_report.pop("usage", None)
        analysis_report["summary"].pop("reserved_tokens", None)
        if reused:
            analysis_report["comparison"] = {"strategy": "incremental", "baseline_run_id": baseline["baseline_run_id"],
                                             "baseline_head_sha": baseline["baseline_head_sha"]}
        return status, analysis_report, comments

    authorize()
    with source.review_snapshot(full_name, number, base_sha, head_sha, token, cancelled,
                                timeout_seconds=options.get("timeout_seconds")) as (path, env, fetch_env, merge_base):
        if saved_review is not None:
            if after_review:
                after_review(saved_review, path, env, fetch_env)
            return saved_review
        with source_lines.use(immutable_options.get("_source_line_policy")):
            result = analyze(path, env, merge_base)
        authorize(check_deadline=False)
        if after_review:
            after_review(result, path, env, fetch_env)
        return result
