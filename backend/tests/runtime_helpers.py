"""Factories for persisted review evidence used across workflow regressions."""

from code_mortis.core.security import digest


def file_limit_result(paths, maximum):
    if maximum is None or len(paths) <= maximum:
        return None
    message = f"{len(paths)} reviewable files exceeds the maximum of {maximum}."
    selected = [{"item_id": digest(path), "path": path} for path in paths]
    return "skipped", {
        "manifest": {"schema_version": "code-mortis.file-limit/v1", "terminal_state": "skipped",
            "coverage": {"selected": selected, "completed": [], "reused": [], "failed": [],
                         "waived": [{**item, "reason": message} for item in selected]}},
        "message": message, "summary": {"findings": 0, "total_tokens": 0},
    }, []


def ask_security(*args, **kwargs):
    """Exercise the security workflow with an explicit Mortis gateway callback."""
    from code_mortis.core import workflow_inference
    from code_mortis.security_scans import engine

    def infer(context, *, schema, instructions, validator, budget, timeout, round):
        if budget is not None and budget <= 0:
            from code_mortis.core.errors import InferenceOutputError

            raise InferenceOutputError("No allowance remains for new inference.", {"tokens": 0}, "skipped")
        return workflow_inference.execute(args[1], args[2], context, schema=schema, instructions=instructions,
            validator=validator, token_budget=budget, timeout=timeout, stopped=args[7],
            claim="fixture:1", stage="security", task_key=f"fixture:{round}")

    return engine.ask(*args, infer=kwargs.pop("infer", infer), **kwargs)


def perform_security(identity, claim):
    """Give workflow fixtures the same durable Job claim required in production."""
    from datetime import timedelta

    from sqlalchemy import select

    from code_mortis.core.db import now, transaction
    from code_mortis.models import Job
    from code_mortis.security_scans import service

    with transaction() as db:
        job = db.scalar(select(Job).where(Job.kind == "security_scan", Job.payload["scan_id"].as_string() == identity))
        job.status, job.attempts, job.lease_until = "running", 1, now() + timedelta(minutes=10)
        execution = f"{job.id}:1"
    return service.perform(identity, execution)


def route_summary_requests(monkeypatch, infer):
    """Send the request of the Engine summary workflow to the stub that `infer()` returns.

    The stub has the signature of `verification.mortis_verify`. The Engine still builds the context
    and validates the result; only the durable request is replaced.
    """
    from mortis_engine.workflow import StageResultError

    from code_mortis.core.engine_session import DurableSession

    original = DurableSession.ask

    async def ask(self, stage, key, *, instructions, context, schema, validate, token_budget=None, timeout=None, **options):
        if stage != "summary":
            return await original(self, stage, key, instructions=instructions, context=context, schema=schema,
                                  validate=validate, token_budget=token_budget, timeout=timeout, **options)
        # The durable task authorizes before it dispatches; a result that fails validation ends the stage.
        self.owner["authorize"]()
        try:
            result, usage = infer()(
                self.connection, self.credentials, context, token_budget, timeout, self.stopped, stage=stage,
                instructions=instructions, schema=schema, validator=lambda raw, supplied: validate(raw))
        except Exception as exc:
            self._charge(getattr(exc, "usage", None))
            raise
        self._charge(usage)
        try:
            return validate(result)
        except ValueError as exc:
            raise StageResultError(str(exc)) from exc

    monkeypatch.setattr(DurableSession, "ask", ask)


def answer_engine_requests(monkeypatch, stub):
    """Replace the durable request of an Engine workflow with `stub`.

    `stub` has the earlier signature of `workflow_inference.execute` and returns the raw model output and
    its usage. The Engine still builds the request, validates the output and repairs it.
    """
    import json

    from mortis_engine.schemas import Response

    from code_mortis.core import workflow_inference

    def execute(connection, credentials, _context, *, prepared, **kwargs):
        request, accept = prepared
        kwargs.update(instructions=request.instructions, schema=request.output_schema)
        value, usage = stub(connection, credentials, json.loads(request.messages[0].content), **kwargs)
        return accept(Response(output=value)), usage

    monkeypatch.setattr(workflow_inference, "execute", execute)


def route_engine_requests(monkeypatch, fake):
    """Answer each request of an Engine verification or assessment workflow with `fake`.

    `fake` has the earlier signature of `verification.mortis_verify` and returns the complete result with
    quoted evidence, and its usage. The Engine still builds the context, validates the result and repairs
    it; only the durable request is replaced. The fixture repository has no Git objects to fetch.
    """
    from mortis_engine.review.context import source_id
    from mortis_engine.schemas import Response
    from mortis_engine.workflow import Session

    from code_mortis.core import workflow_inference
    from code_mortis.reviews import verification

    contexts, build = {}, Session.request

    def request(self, stage, key, *, context, **kwargs):
        contexts[key] = context
        return build(self, stage, key, context=context, **kwargs)

    def execute(connection, credentials, _context, *, prepared, stage, task_key, token_budget, timeout, stopped, claim,
                run_id=None, authorize=None, budget_demand=None, **_):
        request, accept = prepared
        key = task_key.removesuffix(":repair")
        refute = key.endswith(":refute")
        owner, _, round = key.removesuffix(":refute").rpartition(":")
        value, usage = fake(
            connection, credentials, contexts[key], token_budget, timeout, stopped, run_id=run_id, claim=claim,
            stage=stage, task_key=owner, round=f"{round}:refute" if refute else int(round),
            instructions=request.instructions, schema=request.output_schema, authorize=authorize, effort=request.effort,
            **({"budget_demand": budget_demand} if budget_demand is not None else {}))
        if isinstance(value, dict) and isinstance(value.get("evidence"), list):
            value = {**value, "evidence": [selection(item, contexts[key]) for item in value["evidence"]]}
        return accept(Response(output=value)), usage

    def selection(item, context):
        """The model selects line ranges and the Engine builds the quotes. A quote that the cited lines
        do not contain becomes a selection that the Engine rejects."""
        try:
            lines = context["sources"][item["revision"]][item["path"]].splitlines()
            cited = "\n".join(lines[item["start_line"] - 1:item["end_line"]])
            supplied = bool(item["quote"].strip()) and item["quote"].strip() in cited
        except (KeyError, TypeError, AttributeError):
            if not isinstance(item, dict) or "quote" not in item:
                return item
            supplied = False
        return {"source_id": source_id(item["revision"], item["path"]) if supplied else "source_not_supplied",
                "start_line": item["start_line"], "end_line": item["end_line"]}

    monkeypatch.setattr(Session, "request", request)
    monkeypatch.setattr(workflow_inference, "execute", execute)
    monkeypatch.setattr(verification, "fetch_commit", lambda *args: None)
