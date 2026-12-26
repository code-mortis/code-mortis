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


REVIEW_CONNECTION = {"id": "test", "kind": "api", "protocol": "openai", "model": "fixture", "options": {}}
REVIEW_OPTIONS = {"language": "Spanish", "effort": "medium", "review_sensitivity": "balanced", "exclusions": "", "concurrency": 1}
REVIEW_CREDENTIALS = {"api_key": "fixture-key", "extra_headers": {}}


def review_unit(path="app.py", *, key="u1", start=1, source="value = 1\n"):
    """One unit of a Mortis Engine review plan, without a Git repository."""
    from mortis_engine.review import planning

    return planning.ReviewUnit(key, path, None, "M", "b" * 40, start,
        max(start, start + len(source.splitlines()) - 1), source,
        f"@@ -{start},1 +{start},1 @@\n-value = 0\n+{source.rstrip()}\n", "Check defects", "c" * 64)


def review_plan(units=None):
    from mortis_engine.review import planning

    units = units or [review_unit()]
    return planning.ReviewPlan("a" * 40, "b" * 40, "a" * 40, "d" * 64, "e" * 64,
        {"layers": [{"rules": [], "include": [], "exclude": []}]},
        [planning.SelectedFile(path, None, "M", "b" * 40, units=[u for u in units if u.path == path])
         for path in sorted({u.path for u in units})], [], units, [units])


def scan_repository(tmp_path, *commits):
    """A local Git repository for a security scan: each commit is {path: text or None}. Returns its root and the commit ids."""
    import subprocess

    root = tmp_path / "scan-repository"
    root.mkdir()

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
                              cwd=root, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "--quiet")
    shas = []
    for files in commits:
        for path, text in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text) if text is not None else target.unlink()
        git("add", "--all")
        git("commit", "--quiet", "--allow-empty", "-m", "commit")
        shas.append(git("rev-parse", "HEAD"))
    return root, shas


def use_scan_repository(monkeypatch, root, sha, trivy=None):
    """Scan `root` at `sha` as the default-branch head. `trivy()` returns the scanner result; the default finds nothing."""
    from contextlib import nullcontext

    from code_mortis.integrations import github
    from code_mortis.security_scans import engine

    remote = {"id": 22, "private": True, "default_branch": "main", "permissions": {"pull": True, "push": True}}
    monkeypatch.setattr(github, "authorize_repo", lambda *args, **kwargs: remote)
    monkeypatch.setattr(github, "request", lambda method, path, token, **kwargs: {"sha": sha} if "/commits/" in path else remote)
    monkeypatch.setattr(engine, "fetched", lambda *args: nullcontext(root))
    monkeypatch.setattr(engine, "trivy", lambda item, timeout, stopped: trivy(item) if trivy else {
        "findings": [], "targets": {}, "problems": [], "metadata": {"database_fresh": True}})


def answer_scan(monkeypatch, answer, *, tokens=1):
    """Answer each scan request of Mortis Engine with `answer(task, request)`; the durable tasks stay real.

    `task` is "analysis", "assessment" or "verification". `answer` returns the model result, or an awaitable
    of it. Returns the list of `(task, request)` that were sent.
    """
    import inspect
    import json

    from code_mortis.integrations import llm
    from code_mortis.schemas.inference import Response, Usage

    calls = []

    async def send(connection, credentials, request, **kwargs):
        properties = request.output_schema["properties"]
        task = "analysis" if "findings" in properties else "assessment" if "finding_id" in properties else "verification"
        calls.append((task, request))
        result = answer(task, request)
        if inspect.isawaitable(result):
            result = await result
        return Response(content=json.dumps(result), output=result, usage=Usage(total_tokens=tokens))

    monkeypatch.setattr(llm, "send", send)
    return calls


def scan_metadata(request):
    """The structured part of a scan request: assigned_path, proposal, finding, history, citation_sources."""
    import json

    return json.JSONDecoder().raw_decode(request.messages[0].content.split("\n\n", 1)[1])[0]


def scan_citations(request, *selected):
    """Evidence selections for `(revision, path)` pairs of the sources that a scan request supplies (line 1)."""
    sources = scan_metadata(request)["citation_sources"]
    return [{"source_id": next(key for key, value in sources.items() if (value["revision"], value["path"]) == pair),
             "start_line": 1, "end_line": 1} for pair in selected]




def scan_proposal(path, *, line=1, title=None, severity="high"):
    """A valid analysis finding that cites one line of its assigned file."""
    return {"title": title or "Finding in " + path, "category": "authorization", "severity": severity, "path": path,
            "explanation": "Synthetic.", "trigger": "Input.", "impact": "Impact.", "remediation": "Fix.",
            "verification": "Test.", "evidence": [{"source_id": "source_1", "start_line": line, "end_line": line}]}


def edit_connection(monkeypatch, change):
    """Save the test connection in Settings with a new default model and name, or with one other change."""
    from code_mortis.api.routers import connections
    from code_mortis.core.db import transaction
    from code_mortis.models import Connection
    from code_mortis.schemas.common import ConnectionInput

    monkeypatch.setattr(connections, "safe_endpoint", lambda url: url)
    with transaction() as db:
        connection = db.get(Connection, "connection")
        body = {key: getattr(connection, key) for key in ("name", "provider", "protocol", "model", "base_url", "options")}
        body.update({"model": {"model": "another-model", "name": "Another name"}, "api_key": {"api_key": "another-synthetic-key"},
                     "base_url": {"base_url": "https://other.example.com/v1", "api_key": "another-synthetic-key"},
                     "options": {"options": {"extra_body": {"temperature": 0}}}}[change])
        connections.save_connection(db, ConnectionInput(**body), connection)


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


def route_engine_requests(monkeypatch, fake, merge=None):
    """Answer each request of an Engine verification or assessment workflow with `fake`.

    `fake` has the earlier signature of `verification.mortis_verify` and returns the complete result with
    quoted evidence, and its usage. The Engine still builds the context, validates the result and repairs
    it; only the durable request is replaced. The fixture repository has no Git objects to fetch.
    `merge(context)` answers the duplicate merge with `(result, usage)`; the default finds no duplicates.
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
        if key.startswith("dedupe:"):
            value, usage = merge(contexts[key]) if merge else ({"groups": []}, {"tokens": 0})
            return accept(Response(output=value)), usage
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
