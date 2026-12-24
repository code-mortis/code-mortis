"""Offline PR adapter integration through real planning, ledger, gateway and validation."""

import asyncio
import copy
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event

import httpx
import pytest
from mortis_engine.review import engine, source_lines
from runtime_helpers import edit_connection
from sqlalchemy import select
from test_code_graph_workflow import fixture_git
from test_llm_http import result as wire_result

from code_mortis.core import analysis, source
from code_mortis.core.db import now, transaction
from code_mortis.core.errors import ReviewStopped
from code_mortis.core.security import seal
from code_mortis.integrations import github, llm, llm_http
from code_mortis.models import (
    AnalysisAttempt,
    AnalysisBudget,
    AnalysisPlan,
    AnalysisTask,
    CodeGraphRepository,
    Connection,
    Finding,
    InferenceAdmission,
    Job,
    PullRequest,
    Repository,
    ReviewRun,
    User,
)
from code_mortis.reviews import assessment, comparison, graph_context, mortis, planning
from code_mortis.reviews import candidates as candidate_list
from code_mortis.reviews.service import connection_snapshot, save_analysis
from code_mortis.schemas.code_graph import EXTRACTOR_VERSION, blob_sha
from code_mortis.schemas.common import RepoSettings
from code_mortis.schemas.inference import ToolCall

CREDENTIALS = {"api_key": "synthetic-provider-value", "extra_headers": {}}


@pytest.mark.parametrize(("selected", "label"), [("mortis", "Mortis"), ("ocr", "The review engine")])
def test_failed_analysis_names_selected_engine(scenario, selected, label):
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        run.config = {**run.config, "analysis_engine": selected}
    save_analysis("mortis-run", "mortis-job:1", "failed", {"errors": ["invalid_result"]}, [])
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        assert run.error == f"{label} did not complete the selected review scope. Inspect coverage and retry the review."
        assert run.publication == "not_applicable"
        assert run.progress["analysis_status"] == "failed"


@pytest.fixture
def scenario(seed, tmp_path, monkeypatch, request):
    root = tmp_path / "fixture"
    root.mkdir()
    fixture_git(root, "init", "-q")
    fixture_git(root, "config", "user.name", "Fixture")
    fixture_git(root, "config", "user.email", "fixture@example.invalid")
    (root / "app.py").write_text("def limit():\n    return 1\n")
    (root / "guide.md").write_text("# Guide\nOld behavior.\n")
    (root / "support.py").write_text("def maximum():\n    return 1\n")
    fixture_git(root, "add", ".")
    fixture_git(root, "commit", "-qm", "base")
    base = fixture_git(root, "rev-parse", "HEAD")
    (root / "app.py").write_text(getattr(request, "param", "def limit():\n    return 0\n"))
    (root / "guide.md").write_text("# Guide\nNew behavior.\n")
    (root / ".env").write_text("TOKEN=synthetic-unreviewable-value\n")
    fixture_git(root, "add", ".")
    fixture_git(root, "commit", "-qm", "proposed change")
    head = fixture_git(root, "rev-parse", "HEAD")
    fixture_git(root, "checkout", "--detach", "-q", base)
    options = RepoSettings(analysis_engine="mortis", token_budget=200_000, timeout_seconds=900,
                           concurrency=2).model_dump()
    with transaction() as db:
        connection = db.get(Connection, "connection")
        connection.secret = seal(json.dumps(CREDENTIALS))
        snapshot = connection_snapshot(connection)
        repo, pr = db.get(Repository, 22), db.get(PullRequest, "pr")
        repo.settings, pr.base_sha, pr.head_sha = options, base, head
        db.add(ReviewRun(id="mortis-run", pr_id="pr", actor_id=7, trigger="manual", engine="mortis",
                         dedup_key="mortis-run", base_sha=base, head_sha=head, status="running", started_at=now(),
                         config={"analysis_engine": "mortis", "settings": options, "connection": snapshot,
                                 "assessment_contract": assessment.ASSESSMENT_CONTRACT,
                                 "planner_version": planning.VERSION},
                         progress={"execution": "mortis-job:1"}))
        db.add(Job(id="mortis-job", kind="review", payload={"run_id": "mortis-run"}, status="running",
                   attempts=1, lease_until=now() + timedelta(minutes=10)))
    state = {"root": root, "base": base, "head": head, "connection": snapshot, "options": options,
             "wire": [], "authorizations": [], "snapshots": [], "progress": [], "remote_head": head,
             "remote_base": base, "remote_state": "open", "revoked": False, "finding": True,
             "expand": False, "after_wire": None}

    @contextmanager
    def snapshot_repo(name, number, base_sha, head_sha, token, stopped, **kwargs):
        assert (name, number, base_sha, head_sha, token) == ("team/project", 3, base, head, "synthetic-github-token")
        assert not stopped()
        state["snapshots"].append((base_sha, head_sha))
        yield root, {}, {}, base

    def authorize(db, actor, name, **kwargs):
        state["authorizations"].append((actor.id, name, kwargs))
        if state["revoked"]:
            raise github.GitHubError(403, "Synthetic permission revocation")
        return {"id": 22, "permissions": {"pull": True, "push": True}}

    def remote(method, path, token, **kwargs):
        assert (method, path, token) == ("GET", "/repos/team/project/pulls/3", "synthetic-github-token")
        return {"state": state["remote_state"], "head": {"sha": state["remote_head"]},
                "base": {"sha": state["remote_base"]}}

    def handler(request):
        body = json.loads(request.content)
        state["wire"].append(body)
        supplied = next(json.loads(message["content"]) for message in body["messages"]
                        if message["role"] == "user" and "assigned_units" in message["content"])
        units = supplied["assigned_units"]
        findings = []
        if state["finding"]:
            unit = next((unit for unit in units if unit["path"] == "app.py"), None)
            if unit:
                findings = [{"unit_key": unit["key"], "path": "app.py", "start_line": 2, "end_line": 2,
                    "severity": "medium", "category": "correctness", "content": "The limit returns zero.",
                    "suggestion_code": "    return 1",
                    "trigger": "A caller asks for the permitted limit.", "consequence": "No work can be allocated.",
                    "evidence": [{"source_id": next(source["source_id"] for source in supplied["citation_sources"]
                                                   if source["path"] == "app.py"), "start_line": 2, "end_line": 2}]}]
                properties = body["response_format"]["json_schema"]["schema"]["$defs"]["EngineFinding"]["properties"]
                if "existing_code" in properties:
                    findings[0]["existing_code"] = "    return 0"
        if state["after_wire"]:
            state["after_wire"]()
        if state["expand"] and len(state["wire"]) == 1:
            return httpx.Response(200, json=wire_result("openai", content=None, call=ToolCall(
                id="source-1", name="read_source", arguments={"path": "support.py", "start_line": 1, "end_line": 2})))
        output = {"task_key": supplied["task_key"], "completed_units": [unit["key"] for unit in units],
                  "findings": findings}
        return httpx.Response(200, json=wire_result("openai", content=json.dumps(output)))

    monkeypatch.setattr(source, "review_snapshot", snapshot_repo)
    monkeypatch.setattr(github, "authorize_repo", authorize)
    monkeypatch.setattr(github, "installation_token", lambda *a, **kw: "synthetic-github-token")
    monkeypatch.setattr(github, "request", remote)
    monkeypatch.setattr(llm_http, "safe_endpoint", lambda url: url)
    monkeypatch.setattr(llm, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    state["handler"] = handler
    return state


def review(scenario, **changes):
    options = {"run_id": "mortis-run", "claim": "mortis-job:1", "progress": scenario["progress"].append}
    options.update(changes)
    return mortis.review("team/project", 3, scenario["base"], scenario["head"], scenario["connection"],
                         copy.deepcopy(CREDENTIALS), copy.deepcopy(scenario["options"]), "synthetic-github-token", **options)


def settings(scenario, **changes):
    scenario["options"] = {**scenario["options"], **changes}
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        run.config = {**run.config, "settings": scenario["options"]}
        db.get(Repository, 22).settings = scenario["options"]


def assigned(body):
    return next(json.loads(message["content"]) for message in body["messages"]
                if message["role"] == "user" and "assigned_units" in message["content"])


def route(scenario, monkeypatch, respond):
    """Answer each request with `respond(path, number, body, valid)`; None keeps the valid answer.

    `number` counts the requests for the assigned file, so an answer does not depend on which batch runs first.
    """
    counts = Counter()

    def handler(request):
        valid = scenario["handler"](request)
        body = json.loads(request.content)
        path = assigned(body)["assigned_units"][0]["path"]
        counts[path] += 1
        return respond(path, counts[path], body, valid) or valid

    monkeypatch.setattr(llm, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))


def read_support(number=1):
    return httpx.Response(200, json=wire_result("openai", content=None, call=ToolCall(
        id=f"source-{number}", name="read_source", arguments={"path": "support.py", "start_line": 1, "end_line": 2})))


def requests_of(db):
    """The durable tasks of the provider requests; the other analysis rows hold validated unit results."""
    return [task for task in db.scalars(select(AnalysisTask)) if task.key.startswith("workflow:analysis:")]


@pytest.mark.parametrize(("case", "new_paths", "reused_paths"), [
    ("new_push", ["guide.md"], ["app.py"]),
    ("unchanged_scope", [], ["app.py", "guide.md"]),
    ("incomplete", ["app.py", "guide.md"], []),
    ("unpublished", ["app.py", "guide.md"], []),
    ("settings_changed", ["app.py", "guide.md"], []),
    ("engine_upgraded", ["app.py", "guide.md"], []),
    ("rewritten_history", ["app.py", "guide.md"], []),
    ("manual", ["app.py", "guide.md"], []),
])
def test_incremental_review_uses_only_compatible_saved_coverage(scenario, monkeypatch, case, new_paths, reused_paths):
    settings(scenario, incremental_reviews=True)
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        run.config = {**run.config, "planner_version": planning.VERSION}
    baseline = scenario["head"]
    with monkeypatch.context() as baseline_env:
        if case == "engine_upgraded":
            baseline_env.setattr(comparison, "engine_version", "0.1.8")
        assert (first := review(scenario))[0] == "completed"
    save_analysis("mortis-run", "mortis-job:1", *first)

    root = scenario["root"]
    fixture_git(root, "checkout", "--detach", "-q", baseline)
    if case == "rewritten_history":
        fixture_git(root, "reset", "--soft", scenario["base"])
    name = ".env" if case == "unchanged_scope" else "guide.md"
    (root / name).write_text("Updated behavior.\n")
    fixture_git(root, "add", name)
    fixture_git(root, "commit", "-qm", "subsequent push")
    head = fixture_git(root, "rev-parse", "HEAD")
    if case == "settings_changed":
        scenario["options"] = {**scenario["options"], "language": "Spanish"}
    with transaction() as db:
        previous = db.get(ReviewRun, "mortis-run")
        previous.status = "partial" if case == "incomplete" else "completed"
        previous.publication = "failed" if case == "unpublished" else "published"
        previous.stages = {"assessment": {"status": "completed"}}
        previous.progress = {**previous.progress, **scenario["progress"][1]}
        db.get(PullRequest, "pr").head_sha = head
        db.add(ReviewRun(id="next-run", pr_id="pr", actor_id=7,
                         trigger="manual" if case == "manual" else "automatic", engine="mortis",
                         dedup_key="next-run", base_sha=scenario["base"], head_sha=head, started_at=now(),
                         created_at=previous.created_at + timedelta(seconds=1), status="running",
                         config={**previous.config, "settings": scenario["options"]},
                         progress={"execution": "next-job:1"}))
        db.add(Job(id="next-job", kind="review", payload={"run_id": "next-run"}, status="running",
                   attempts=1, lease_until=now() + timedelta(minutes=10)))

    @contextmanager
    def snapshot_repo(name, number, base_sha, head_sha, token, stopped, **kwargs):
        assert (base_sha, head_sha) == (scenario["base"], head)
        assert not stopped()
        yield root, {}, {}, base_sha

    monkeypatch.setattr(source, "review_snapshot", snapshot_repo)
    scenario.update(head=head, remote_head=head)
    scenario["wire"].clear()
    result = review(scenario, run_id="next-run", claim="next-job:1")
    status, report, comments = result
    coverage = report["manifest"]["coverage"]
    assert status == "completed"
    assert [item["path"] for item in coverage["selected"]] == ["app.py", "guide.md"]
    assert [item["path"] for item in coverage["completed"]] == new_paths
    assert [item["path"] for item in coverage["reused"]] == reused_paths
    assert len(scenario["wire"]) == len(new_paths)
    if reused_paths:
        assert report["comparison"] == {"strategy": "incremental", "baseline_run_id": "mortis-run",
                                        "baseline_head_sha": baseline}
        assert not comments
        # A later baseline change must not rewrite the current job's frozen assignments.
        with transaction() as db:
            db.get(ReviewRun, "mortis-run").publication = "failed"
        assert review(scenario, run_id="next-run", claim="next-job:1") == result
        assert len(scenario["wire"]) == len(new_paths)
        save_analysis("next-run", "next-job:1", *result)
        with transaction() as db:
            finding = db.scalar(select(Finding))
            assert finding.status == "open" and finding.last_seen_run_id == "mortis-run"
    else:
        assert "comparison" not in report


@pytest.mark.parametrize("workflow", [False, True])
def test_review_plans_with_the_engine_saves_each_request_and_replays_without_inference(scenario, monkeypatch, workflow):
    if workflow:
        monkeypatch.setattr(llm, "safe_endpoint", lambda url: url)
        monkeypatch.setattr(llm.engine_http, "safe_endpoint", lambda url: url)
        with transaction() as db:
            run = db.get(ReviewRun, "mortis-run")
            scenario["connection"] = connection_snapshot(db.get(Connection, "connection"), workflow=True)
            run.config = {**run.config, "connection": scenario["connection"],
                          "execution_limits": analysis.EXECUTION_LIMITS, "budget_schedule": analysis.ROLLING_BUDGET}
    first = review(scenario)
    status, report, comments = first
    # One request for each file: the App keeps the files in separate batches.
    assert status == "completed" and report["summary"]["total_tokens"] == 24
    assert "usage" not in report and "reserved_tokens" not in report["summary"]
    coverage = report["manifest"]["coverage"]
    assert {entry["path"] for entry in coverage["selected"]} == {"app.py", "guide.md"}
    assert coverage["completed"] == coverage["selected"] and not coverage["failed"]
    assert len(comments) == 1 and comments[0]["source_sha"] == scenario["head"]
    assert comments[0]["existing_code"] == "    return 0"
    assert scenario["progress"][0] == {"phase": "analysis", "selected": 2, "completed": 0, "failed": 0}
    assert scenario["progress"][-1]["items"] == {"app.py": {"status": "completed"}, "guide.md": {"status": "completed"}}
    assert comments[0]["evidence"] == [{"revision": scenario["head"], "path": "app.py", "start_line": 2,
                                         "end_line": 2, "quote": "    return 0"}]
    assert len(scenario["wire"]) == 2 and scenario["wire"][0]["model"] == scenario["connection"]["model"]
    assert scenario["snapshots"] == [(scenario["base"], scenario["head"])]
    with transaction() as db:
        plan = db.scalar(select(AnalysisPlan))
        assert plan.run_id == "mortis-run" and plan.job_id == "mortis-job"
        assert plan.snapshot["versions"]["planner"] == planning.VERSION == "mortis-pr-plan/v3"
        assert plan.snapshot["versions"]["source_code"] == engine.SOURCE_CODE_POLICY
        assert plan.snapshot["versions"]["source_tools"] == "bounded-reads/v2"
        assert plan.snapshot["versions"]["output_tokens"] == (
            analysis.WORKFLOW_OUTPUT_POLICY if workflow else analysis.OUTPUT_TOKEN_POLICY)
        assert plan.snapshot["revisions"] == {"base": scenario["base"], "head": scenario["head"], "merge_base": scenario["base"]}
        assert {entry["path"] for entry in plan.snapshot["selected"]} == {"app.py", "guide.md"}
        assert any(entry["path"] == ".env" for entry in plan.snapshot["exclusions"])
        assert plan.snapshot["tasks"] == []
        tasks = requests_of(db)
        # The task of a request holds the sanitized response; the Engine validates it again on each replay.
        assert len(tasks) == 2 and all(task.status == "completed" and "output" in task.result for task in tasks)
        saved = [task for task in db.scalars(select(AnalysisTask)) if task.key.startswith("outcome:")]
        assert [task.result for task in saved] == [{"kind": "final", "comments": comments}]
        attempts = list(db.scalars(select(AnalysisAttempt)))
        assert [(row.usage_tokens, row.usage_state) for row in attempts] == [(12, "known")] * 2
        assert all(ticket.status == "released" for ticket in db.scalars(select(InferenceAdmission)))
        assert db.get(AnalysisBudget, (plan.id, "analysis")).charged_tokens == 24
        frozen = copy.deepcopy(plan.snapshot)
    assert review(scenario) == first
    assert len(scenario["wire"]) == 2
    with transaction() as db:
        assert db.scalar(select(AnalysisPlan)).snapshot == frozen
        assert len(list(db.scalars(select(AnalysisAttempt)))) == 2


def test_file_scoped_review_counts_validated_file_while_peer_is_running(scenario, monkeypatch):
    scenario["options"].pop("token_budget")
    monkeypatch.setattr(llm, "safe_endpoint", lambda url: url)
    monkeypatch.setattr(llm.engine_http, "safe_endpoint", lambda url: url)
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        scenario["connection"] = connection_snapshot(db.get(Connection, "connection"), workflow=True)
        run.config = {**run.config, "connection": scenario["connection"], "settings": scenario["options"],
                      "execution_limits": analysis.EXECUTION_LIMITS, "planner_version": planning.VERSION,
                      "budget_schedule": analysis.ROLLING_BUDGET}

    slow_started, release, counted = Event(), Event(), Event()

    async def handler(request):
        body = json.loads(request.content)
        supplied = next(json.loads(message["content"]) for message in body["messages"]
                        if message["role"] == "user" and "assigned_units" in message["content"])
        paths = {unit["path"] for unit in supplied["assigned_units"]}
        assert len(paths) == 1
        if paths == {"guide.md"}:
            slow_started.set()
            assert await asyncio.to_thread(release.wait, 10)
        return scenario["handler"](request)

    def progress(value):
        scenario["progress"].append(value)
        if value.get("completed") == 1:
            assert value["items"] == {"app.py": {"status": "completed"}, "guide.md": {"status": "running"}}
            counted.set()

    monkeypatch.setattr(llm, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    with ThreadPoolExecutor(max_workers=1) as executor:
        run = executor.submit(review, scenario, progress=progress)
        try:
            assert slow_started.wait(10)
            assert counted.wait(10), "The first file must count while its peer is still running."
            with transaction() as db:
                frozen = copy.deepcopy(db.scalar(select(AnalysisPlan)).snapshot)
                assert frozen["versions"]["planner"] == planning.VERSION
                assert frozen["budgets"]["analysis"] is None
                assert sorted(task.status for task in requests_of(db)) == ["completed", "running"]
        finally:
            release.set()
        first = run.result(timeout=10)
    assert first[0] == "completed"
    assert [value["completed"] for value in scenario["progress"] if "items" in value] == [0, 1, 2]
    assert review(scenario) == first and len(scenario["wire"]) == 2
    with transaction() as db:
        assert db.scalar(select(AnalysisPlan)).snapshot == frozen


def test_finite_review_analysis_refills_and_counts_validated_files(scenario, monkeypatch):
    budget = 200_000
    settings(scenario, token_budget=budget, concurrency=4)
    root, base = scenario["root"], scenario["base"]
    fixture_git(root, "checkout", "--detach", "-q", scenario["head"])
    for path in ("slow1.py", "slow2.py", "zz.py"):
        (root / path).write_text("value = 1\n")
    fixture_git(root, "add", ".")
    fixture_git(root, "commit", "-qm", "three more review files")
    head = fixture_git(root, "rev-parse", "HEAD")
    scenario.update(head=head, remote_head=head)
    with transaction() as db:
        db.get(PullRequest, "pr").head_sha = head
        run = db.get(ReviewRun, "mortis-run")
        run.head_sha = head
        scenario["connection"] = connection_snapshot(db.get(Connection, "connection"), workflow=True)
        run.config = {**run.config, "connection": scenario["connection"], "planner_version": planning.VERSION,
                      "execution_limits": analysis.EXECUTION_LIMITS, "budget_schedule": analysis.ROLLING_BUDGET}

    @contextmanager
    def snapshot_repo(_name, _number, base_sha, head_sha, _token, stopped, **kwargs):
        assert (base_sha, head_sha) == (base, head) and not stopped()
        yield root, {}, {}, base

    four_started, refilled, release = Event(), Event(), Event()
    started = []

    async def handler(request):
        body = json.loads(request.content)
        supplied = next(json.loads(message["content"]) for message in body["messages"]
                        if message["role"] == "user" and "assigned_units" in message["content"])
        path, = {unit["path"] for unit in supplied["assigned_units"]}
        started.append(path)
        if len(started) == 4:
            four_started.set()
        assert await asyncio.to_thread(four_started.wait, 10)
        if path == "zz.py":
            refilled.set()
        if path != "app.py":
            assert await asyncio.to_thread(release.wait, 10)
        return scenario["handler"](request)

    monkeypatch.setattr(source, "review_snapshot", snapshot_repo)
    monkeypatch.setattr(llm.engine_http, "safe_endpoint", lambda url: url)
    monkeypatch.setattr(llm, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(review, scenario)
        try:
            assert refilled.wait(10), "The fifth file must start while three peers are still running."
            assert set(started[:4]) == {"app.py", "guide.md", "slow1.py", "slow2.py"}
            assert [value["completed"] for value in scenario["progress"] if "items" in value] == [0, 1]
            with transaction() as db:
                plan = db.scalar(select(AnalysisPlan))
                assert plan.snapshot["versions"]["budget_schedule"] == analysis.ROLLING_BUDGET
                assert db.get(AnalysisBudget, (plan.id, "analysis")).charged_tokens <= budget
                assert sum(row.status == "running" for row in requests_of(db)) == 4
        finally:
            release.set()
        status, _, _ = future.result(timeout=10)
    assert status == "completed"
    assert [value["completed"] for value in scenario["progress"] if "items" in value] == list(range(6))


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("scenario", [
    pytest.param("def limit():\n    return 0  # first\u2028continued comment\n", id="unicode-line-separator"),
], indirect=True)
def test_run_keeps_the_source_line_coordinates_of_its_saved_marker(scenario, marked):
    if marked:
        settings(scenario, _source_line_policy=source_lines.POLICY)
    original = review(scenario)
    assert original[0] == "completed"
    # Without the marker, U+2028 ends a line as in the runs that predate Git line coordinates.
    assert original[2][0]["existing_code"] == ("    return 0  # first\u2028continued comment" if marked else "    return 0  # first")
    with transaction() as db:
        selected = next(item for item in db.scalar(select(AnalysisPlan)).snapshot["selected"] if item["path"] == "app.py")
        assert selected["units"][0]["end_line"] == (2 if marked else 3)
    assert review(scenario) == original and len(scenario["wire"]) == 2


def test_file_limit_keeps_waived_denominator_and_never_dispatches(scenario):
    settings(scenario, max_files=1)
    before = []
    status, report, comments = review(scenario, before_analysis=before.append)
    assert status == "skipped" and comments == [] and not scenario["wire"]
    coverage = report["manifest"]["coverage"]
    assert {entry["path"] for entry in coverage["selected"]} == {"app.py", "guide.md"}
    assert len(coverage["waived"]) == 2 and not coverage["completed"] and not coverage["failed"]
    assert before[0]["manifest"]["terminal_state"] == "skipped"
    with transaction() as db:
        assert db.scalar(select(AnalysisPlan)) is not None
        assert list(db.scalars(select(AnalysisAttempt))) == []


def test_finite_budget_failure_is_explicit_and_has_no_http_calls(scenario):
    settings(scenario, token_budget=1000)
    status, report, _ = review(scenario)
    assert status == "failed" and report["summary"]["budget_exceeded"]
    assert not scenario["wire"] and len(report["manifest"]["coverage"]["failed"]) == 2
    with transaction() as db:
        assert list(db.scalars(select(AnalysisAttempt))) == []
        assert db.scalar(select(AnalysisBudget).where(AnalysisBudget.stage == "analysis")).charged_tokens == 0
        assert not list(db.scalars(select(InferenceAdmission).where(InferenceAdmission.status == "active")))


@pytest.mark.parametrize("change", ["head", "base", "closed", "local_head", "cancel", "revoked", "disabled_actor"])
def test_changed_target_or_lost_authority_stops_before_inference(scenario, change):
    if change in {"head", "base"}:
        scenario[f"remote_{change}"] = "f" * 40
    elif change == "closed":
        scenario["remote_state"] = "closed"
    elif change == "revoked":
        scenario["revoked"] = True
    else:
        with transaction() as db:
            if change == "local_head":
                db.get(PullRequest, "pr").head_sha = "f" * 40
            elif change == "cancel":
                db.get(ReviewRun, "mortis-run").cancel_requested = True
            else:
                db.get(User, 7).enabled = False
    with pytest.raises((ReviewStopped, github.GitHubError)):
        review(scenario)
    assert not scenario["wire"]
    with transaction() as db:
        assert list(db.scalars(select(AnalysisPlan))) == []
        assert list(db.scalars(select(AnalysisAttempt))) == []


@pytest.mark.parametrize("change", ["revision", "revoked"])
def test_authority_is_checked_again_after_paid_response_before_acceptance(scenario, change):
    def revoke():
        scenario["remote_head" if change == "revision" else "revoked"] = "f" * 40 if change == "revision" else True
    settings(scenario, exclusions="guide.md")
    scenario["after_wire"] = revoke
    with pytest.raises((ReviewStopped, github.GitHubError)):
        review(scenario)
    assert len(scenario["wire"]) == 1
    with transaction() as db:
        assert [task.result for task in requests_of(db)] == [None]
        assert db.scalar(select(AnalysisAttempt)).usage_tokens == 12
        assert db.scalar(select(InferenceAdmission)).status == "released"


@pytest.mark.parametrize("change", ["model", "api_key", "base_url", "options"])
def test_a_new_default_model_does_not_stop_a_running_review(scenario, monkeypatch, change):
    scenario["after_wire"] = lambda: edit_connection(monkeypatch, change)
    if change != "model":
        with pytest.raises((ReviewStopped, ValueError), match="shared connection .*changed"):
            review(scenario)
        return
    assert review(scenario)[0] == "completed"
    assert {body["model"] for body in scenario["wire"]} == {"test-model"}
    with transaction() as db:
        assert db.get(Connection, "connection").model == "another-model"


def test_changed_credentials_cannot_use_frozen_snapshot(scenario):
    with transaction() as db:
        db.get(Connection, "connection").secret = seal(json.dumps({**CREDENTIALS, "api_key": "changed-synthetic-value"}))
    with pytest.raises(ValueError, match="credentials changed"):
        review(scenario)
    assert not scenario["wire"]


def test_missing_paused_graph_is_optional_and_keeps_ordinary_coverage(scenario):
    with transaction() as db:
        db.add(CodeGraphRepository(repository_id=22, enabled=True, actor_id=7, paused=True))
        db.flush()
        options = graph_context.configuration(db, db.get(Repository, 22), db.get(Connection, "connection"),
                                              db.get(User, 7), engine={"analysis_engine": "mortis"})
    status, report, _ = review(scenario, graph_options=options)
    assert status == "completed" and len(report["manifest"]["coverage"]["completed"]) == 2
    with transaction() as db:
        plan = db.scalar(select(AnalysisPlan))
        selections = plan.snapshot["graph"]["selections"]
        assert set(selections) == {"app.py", "guide.md"}
        assert all(record["reason"] == "unavailable" for record in selections.values())
        assert list(db.scalars(select(Job).where(Job.kind == "code_graph_refresh"))) == []
    assert all("code_graph" not in assigned(body) for body in scenario["wire"])


def test_source_expansion_reads_pinned_git_and_replays_the_saved_round(scenario, monkeypatch):
    settings(scenario, exclusions="guide.md")
    route(scenario, monkeypatch, lambda path, number, body, valid: read_support() if number == 1 else None)
    first = review(scenario)
    assert first[0] == "completed" and first[1]["summary"]["total_tokens"] == 24
    assert len(scenario["wire"]) == 2
    second_payload = json.loads(scenario["wire"][1]["messages"][-1]["content"])
    assert second_payload["supporting_sources"][0]["path"] == "support.py"
    assert second_payload["supporting_sources"][0]["revision"] == scenario["head"]
    assert second_payload["supporting_sources"][0]["text"] == "def maximum():\n    return 1"
    with transaction() as db:
        tasks = requests_of(db)
        assert len(tasks) == 2 and all(task.status == "completed" for task in tasks)
        assert sorted(bool(task.result["tool_calls"]) for task in tasks) == [False, True]
        assert len(list(db.scalars(select(AnalysisAttempt)))) == 2
    assert review(scenario) == first
    assert len(scenario["wire"]) == 2


@pytest.mark.parametrize("content", ["not JSON", "missing coverage"])
def test_engine_repairs_an_invalid_final_result_and_the_repair_replays(scenario, monkeypatch, content):
    settings(scenario, effort="low", exclusions="guide.md", _final_repair_policy=engine.FINAL_REPAIR_POLICY)

    def respond(path, number, body, valid):
        if number == 1:
            return read_support()
        if number == 2:
            output = json.loads(json.loads(valid.content)["choices"][0]["message"]["content"])
            text = content if content == "not JSON" else json.dumps({**output, "completed_units": []})
            return httpx.Response(200, json=wire_result("openai", content=text))

    route(scenario, monkeypatch, respond)
    first = review(scenario)
    # The source round used the only round of low effort; the invalid result still gets its one repair.
    assert first[0] == "completed" and len(scenario["wire"]) == 3
    assert first[1]["summary"]["total_tokens"] == 36 and len(first[2]) == 1
    assert "validation_diagnostics" in json.loads(scenario["wire"][2]["messages"][-1]["content"])
    with transaction() as db:
        assert all(row.usage_state == "known" for row in db.scalars(select(AnalysisAttempt)))
        # An answer that is not JSON fails its task, and its text is not saved.
        assert sorted(task.status for task in requests_of(db)) == (
            ["completed", "completed", "failed"] if content == "not JSON" else ["completed"] * 3)
    assert review(scenario) == first and len(scenario["wire"]) == 3


def test_two_batches_can_use_a_finite_budget_after_first_reservation_settles(scenario, monkeypatch):
    # Admit one 16,384-token response reservation, but require its settlement before the second.
    settings(scenario, token_budget=30_000)
    reserve, blocked = analysis.claim_task, []
    def claim(*args, **kwargs):
        lease = reserve(*args, **kwargs)
        if lease is None:
            blocked.append(True)
        return lease
    monkeypatch.setattr(analysis, "claim_task", claim)
    async def delayed(request):
        await asyncio.sleep(0.05)
        return scenario["handler"](request)
    monkeypatch.setattr(llm, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(delayed), trust_env=False))
    status, report, _ = review(scenario)
    assert status == "completed" and len(scenario["wire"]) == 2
    assert blocked, "The second batch must wait for the first reservation to settle"
    assert report["summary"]["total_tokens"] == 24
    assert len(report["manifest"]["coverage"]["completed"]) == 2
    with transaction() as db:
        budget = db.scalar(select(AnalysisBudget).where(AnalysisBudget.stage == "analysis"))
        assert budget.token_limit == 30_000 and budget.charged_tokens == 24
        assert len(list(db.scalars(select(AnalysisAttempt)))) == 2


@pytest.fixture
def optional_graph(scenario, monkeypatch):
    state = {"available": True, "text": "def maximum():\n    return 1\n", "calls": []}
    options = {"version": graph_context.ENGINE_VERSION, "repository_id": 22, "actor_id": 7,
               "policy_digest": "e" * 64}

    def prepare(config, path, sha, _repo, _env, _settings, _credentials, _stopped, *, remaining,
                saved=None, base_sha=None, trusted_rules=None):
        state["calls"].append((path, copy.deepcopy(saved)))
        file = {"path": "support.py", "blob_sha": blob_sha(state["text"].encode()),
                "size_bytes": len(state["text"].encode()), "relationship": "imports_file"}
        record = copy.deepcopy(saved) if saved is not None else {
            "version": graph_context.ENGINE_VERSION, "repository_id": 22, "commit_sha": sha,
            "base_sha": base_sha, "extractor_version": EXTRACTOR_VERSION,
            "policy_digest": config["policy_digest"], "snapshot_id": "synthetic-graph-snapshot",
            "status": "ready", "reason": "used", "files": [file], "source_bytes": file["size_bytes"],
            "reserved_bytes": file["size_bytes"], "truncated": False,
        }
        if not state["available"]:
            return graph_context.omitted(record, "source_unavailable")
        return record, {"commit_sha": sha, "snapshot_id": record["snapshot_id"], "index_status": "ready",
                        "sources": [{**file, "text": state["text"]}]}

    monkeypatch.setattr(graph_context, "prepare", prepare)
    return state, options


def test_lost_graph_on_resume_fails_only_the_requests_that_it_changes(scenario, optional_graph):
    graph, options = optional_graph
    first = review(scenario, graph_options=options)
    assert first[0] == "completed" and len(scenario["wire"]) == 2
    with transaction() as db:
        plan = db.scalar(select(AnalysisPlan))
        identity, frozen = plan.id, copy.deepcopy(plan.snapshot)
    graph["available"] = False
    status, report, comments = review(scenario, graph_options=options)
    # The request without the graph source differs from the saved one. No request is sent and no result is reused.
    assert status == "failed" and not comments and len(scenario["wire"]) == 2
    assert {unit["error"] for unit in report["units"]} == {"saved_input_mismatch"}
    assert report["summary"]["total_tokens"] == 24
    assert all(saved is not None for _, saved in graph["calls"][-2:])
    with transaction() as db:
        plan = db.scalar(select(AnalysisPlan))
        assert plan.id == identity and plan.snapshot == frozen
        assert all(record["reason"] == "used" for record in plan.snapshot["graph"]["selections"].values())
        assert len(list(db.scalars(select(AnalysisAttempt)))) == 2
    graph_progress = [value for value in scenario["progress"] if "analysis_plan_id" in value][-1]
    assert all(record["reason"] == "source_unavailable" for record in graph_progress["code_graph"].values())
    graph["available"] = True
    assert review(scenario, graph_options=options) == first and len(scenario["wire"]) == 2


def test_prompt_omissions_preserve_graph_selection_provenance_and_replay(scenario, optional_graph):
    graph, options = optional_graph
    graph["text"] = "x" * graph_context.MAX_BYTES
    with transaction() as db:
        connection = db.get(Connection, "connection")
        connection.options = {"prompt_token_ceiling": 14_000}
        scenario["connection"] = connection_snapshot(connection)
        run = db.get(ReviewRun, "mortis-run")
        run.config = {**run.config, "connection": scenario["connection"]}
    first = review(scenario, graph_options=options)
    assert first[0] == "completed" and len(scenario["wire"]) == 2
    payloads = [assigned(body) for body in scenario["wire"]]
    assert all("code_graph" not in payload for payload in payloads)
    assert {source["path"] for payload in payloads for source in payload["citation_sources"]} == {"app.py", "guide.md"}
    with transaction() as db:
        frozen_graph = db.scalar(select(AnalysisPlan)).snapshot["graph"]
        assert all(record["reason"] == "used" for record in frozen_graph["selections"].values())
        assert sorted(frozen_graph["prompt_omissions"].values()) == [["app.py"], ["guide.md"]]
    progress = next(value for value in scenario["progress"] if "analysis_plan_id" in value)
    assert progress["code_graph_prompt_omissions"] == frozen_graph["prompt_omissions"]
    assert review(scenario, graph_options=options) == first
    assert len(scenario["wire"]) == 2


def test_small_prompt_ceiling_splits_required_source_and_diff_into_complete_batches(scenario, monkeypatch):
    root, base = scenario["root"], scenario["base"]
    fixture_git(root, "checkout", "--detach", "-q", scenario["head"])
    text = "def limit():\n    return 0\n" + "".join(f"value_{index:04} = 1\n" for index in range(240))
    (root / "app.py").write_text(text)
    fixture_git(root, "add", "app.py")
    fixture_git(root, "commit", "-qm", "many required source lines")
    head = fixture_git(root, "rev-parse", "HEAD")
    fixture_git(root, "checkout", "--detach", "-q", base)
    scenario.update(head=head, remote_head=head, finding=False)
    with transaction() as db:
        connection = db.get(Connection, "connection")
        connection.options = {"prompt_token_ceiling": 12_000}
        scenario["connection"] = connection_snapshot(connection)
        run = db.get(ReviewRun, "mortis-run")
        run.head_sha = db.get(PullRequest, "pr").head_sha = head
        run.config = {**run.config, "connection": scenario["connection"]}

    @contextmanager
    def snapshot_repo(_name, _number, base_sha, head_sha, _token, stopped, **kwargs):
        assert (base_sha, head_sha) == (base, head) and not stopped()
        yield root, {}, {}, base

    original, observed = planning.plan_review, {}
    def plan(*args, **kwargs):
        assert kwargs["max_unit_bytes"] == (12_000 - 8192) // 2
        observed["plan"] = original(*args, **kwargs)
        return observed["plan"]
    monkeypatch.setattr(source, "review_snapshot", snapshot_repo)
    monkeypatch.setattr(planning, "plan_review", plan)
    status, report, comments = review(scenario)
    assert status == "completed" and comments == [] and len(scenario["wire"]) > 1
    assert {item["path"] for item in report["manifest"]["coverage"]["completed"]} == {"app.py", "guide.md"}
    assert not report["manifest"]["coverage"]["failed"] and not report["errors"]
    payloads = [next(json.loads(message["content"]) for message in request["messages"]
                     if message["role"] == "user" and "assigned_units" in message["content"])
                for request in scenario["wire"]]
    assigned = [unit for payload in payloads for unit in payload["assigned_units"]]
    assert len({unit["key"] for unit in assigned}) == len(assigned) == len(observed["plan"].units)
    assert {unit["key"] for unit in assigned} == {unit.key for unit in observed["plan"].units}
    app = sorted((unit for unit in assigned if unit["path"] == "app.py"), key=lambda unit: unit["start_line"])
    assert len(app) > 1 and "".join(unit["source"] for unit in app) == text
    assert [line for unit in app for line in range(unit["start_line"], unit["end_line"] + 1)] == list(range(1, 243))
    expected_diff = source.git(root, {}, "diff", "--no-ext-diff", "--no-textconv", "--unified=3",
                               base, head, "--", "app.py")
    def rows(patch):
        return [line for line in patch.splitlines(keepends=True)
                if line[:1] in {"+", "-", " ", "\\"} and not line.startswith(("+++", "---"))]
    assert [line for unit in app for line in rows(unit["diff"])] == rows(expected_diff)
    with transaction() as db:
        frozen = db.scalar(select(AnalysisPlan)).snapshot
        assert len(requests_of(db)) == len(scenario["wire"])
        assert {entry["path"] for entry in frozen["selected"]} == {"app.py", "guide.md"}
        assert all(task.status == "completed" for task in requests_of(db))


def test_resumed_job_keeps_the_source_tools_of_its_saved_plan(scenario, monkeypatch):
    settings(scenario, exclusions="guide.md")

    async def interrupt(*args, **kwargs):
        raise ReviewStopped("Synthetic worker interruption before analysis")

    with monkeypatch.context() as patcher:
        patcher.setattr(llm, "execute_task", interrupt)
        with pytest.raises(ReviewStopped, match="worker interruption"):
            review(scenario)
    # The App adopts the symbol search of the Engine between the two attempts of the job.
    monkeypatch.setattr(mortis, "SOURCE_TOOL_POLICY", engine.SOURCE_TOOL_POLICY)
    assert review(scenario)[0] == "completed" and len(scenario["wire"]) == 1
    assert [tool["function"]["name"] for tool in scenario["wire"][0]["tools"]] == ["read_source"]
    with transaction() as db:
        assert db.scalar(select(AnalysisPlan)).snapshot["versions"]["source_tools"] == "bounded-reads/v2"


@pytest.mark.parametrize("failure", ["server_error", "output_limit", "unknown_usage"])
def test_failed_provider_request_leaves_its_file_uncovered_and_replays(scenario, monkeypatch, failure):
    settings(scenario, exclusions="guide.md")

    def respond(path, number, body, valid):
        if failure == "server_error":
            return httpx.Response(500, json={"error": {"message": "PRIVATE_PROVIDER_TEXT"}})
        return httpx.Response(200, json=wire_result("openai", stop="length", usage=failure == "output_limit"))

    route(scenario, monkeypatch, respond)
    first = review(scenario)
    # An answer that reached the output limit gets one narrowed request. Unknown usage ends the unit.
    calls = 2 if failure == "output_limit" else 1
    assert first[0] == "failed" and not first[1]["manifest"]["coverage"]["completed"] and not first[2]
    assert len(scenario["wire"]) == calls
    assert first[1]["summary"]["total_tokens"] == (24 if failure == "output_limit" else None)
    assert [unit["error"] for unit in first[1]["units"]] == [
        {"server_error": "provider_http_500", "output_limit": "output_limit", "unknown_usage": "output_limit"}[failure]]
    assert "PRIVATE_PROVIDER_TEXT" not in json.dumps(first[1])
    with transaction() as db:
        assert all(ticket.status == "released" for ticket in db.scalars(select(InferenceAdmission)))
    assert review(scenario) == first and len(scenario["wire"]) == calls


def test_output_limit_gets_one_narrowed_request_under_a_new_task(scenario, monkeypatch):
    settings(scenario, exclusions="guide.md")
    route(scenario, monkeypatch, lambda path, number, body, valid:
          httpx.Response(200, json=wire_result("openai", stop="length")) if number == 1 else None)
    first = review(scenario)
    assert first[0] == "completed" and len(scenario["wire"]) == 2 and len(first[2]) == 1
    assert first[1]["summary"]["total_tokens"] == 24
    narrowed = scenario["wire"][1]
    assert "tools" not in narrowed and assigned(narrowed)["remaining_source_rounds"] == 0
    with transaction() as db:
        assert sorted(task.status for task in requests_of(db)) == ["completed", "failed"]
        plan = db.scalar(select(AnalysisPlan))
        assert db.get(AnalysisBudget, (plan.id, "analysis")).charged_tokens == 24
    assert review(scenario) == first and len(scenario["wire"]) == 2


@pytest.mark.parametrize("path", ["docs/ghp_" + "a" * 36 + ".md", "docs/a\u0007b.md"])
def test_unsafe_identifier_in_a_model_answer_fails_only_its_batch(scenario, monkeypatch, path):
    def respond(assigned_path, number, body, valid):
        if assigned_path == "app.py":
            return httpx.Response(200, json=wire_result("openai", content=None, call=ToolCall(
                id="unsafe", name="read_source", arguments={"path": path, "start_line": 1, "end_line": 2})))

    route(scenario, monkeypatch, respond)
    first = review(scenario)
    status, report, comments = first
    # Redaction would change the requested path, so the answer is not saved. The other file is still reviewed.
    assert status == "partial" and not comments and len(scenario["wire"]) == 2
    assert [item["path"] for item in report["manifest"]["coverage"]["completed"]] == ["guide.md"]
    assert report["errors"] == [{"path": "app.py", "message": "invalid_result"}]
    assert report["summary"]["total_tokens"] == 24
    with transaction() as db:
        assert sorted((task.status, task.result is None) for task in requests_of(db)) == [("completed", False), ("failed", True)]
    assert review(scenario) == first and len(scenario["wire"]) == 2


SECRET = "arbitrary historical credential 雪"


@pytest.mark.parametrize("scenario", [f"def limit():\n    return 0  # {SECRET}\n"], indirect=True)
def test_saved_secret_reaches_neither_the_provider_nor_the_saved_rows(scenario):
    from code_mortis.security_scans import engine as security_engine

    rule = {"rule_id": "fixture", "match_bytes": len(SECRET.encode()),
            "identity": security_engine.secure_digest("fixture\0" + SECRET)}
    status, report, comments = mortis.review(
        "team/project", 3, scenario["base"], scenario["head"], scenario["connection"],
        {**copy.deepcopy(CREDENTIALS), "redaction_values": ["synthetic-github-token"], "redaction_rules": [rule]},
        copy.deepcopy(scenario["options"]), "synthetic-github-token", run_id="mortis-run", claim="mortis-job:1")
    # The Engine redacts with the App key, so the saved identity of the secret matches the source text.
    assert status == "completed" and len(comments) == 1 and comments[0]["existing_code"].startswith("    return 0")
    assert SECRET not in json.dumps([scenario["wire"], report, comments], ensure_ascii=False)
    with transaction() as db:
        rows = list(db.scalars(select(AnalysisTask)))
        assert len(rows) == 3 and SECRET not in json.dumps([row.result for row in rows], ensure_ascii=False)


def test_model_cannot_read_excluded_source(scenario, monkeypatch):
    settings(scenario, exclusions="guide.md")
    route(scenario, monkeypatch, lambda path, number, body, valid: httpx.Response(200, json=wire_result(
        "openai", content=None, call=ToolCall(id="env", name="read_source",
                                              arguments={"path": ".env", "start_line": 1, "end_line": 1})))
          if number == 1 else None)
    status, _report, _comments = review(scenario)
    assert status == "completed" and len(scenario["wire"]) == 2
    answer = json.loads(scenario["wire"][1]["messages"][-1]["content"])
    assert [(item["path"], item["reason"]) for item in answer["source_read_results"]] == [(".env", "excluded")]
    assert not answer["supporting_sources"]
    assert "synthetic-unreviewable-value" not in json.dumps(scenario["wire"])


def test_worker_loss_after_a_saved_response_does_not_repeat_the_request(scenario, monkeypatch):
    record = mortis.ReviewSession.record

    def crash(self, key, outcome, discovery_pass):
        raise RuntimeError("worker lost after the durable response")

    with monkeypatch.context() as patcher:
        patcher.setattr(mortis.ReviewSession, "record", crash)
        with pytest.raises(RuntimeError, match="worker lost"):
            review(scenario)
    paid = len(scenario["wire"])
    assert 1 <= paid <= 2 and mortis.ReviewSession.record is record
    completed = review(scenario)
    assert completed[0] == "completed" and completed[1]["summary"]["total_tokens"] == 24
    assert len(scenario["wire"]) == 2
    assert review(scenario) == completed and len(scenario["wire"]) == 2


def test_github_outage_before_a_request_stops_the_job_and_leaves_no_failed_task(scenario):
    def progress(value):
        scenario["progress"].append(value)
        if "analysis_plan_id" in value:
            scenario["revoked"] = True  # The outage starts after the plan is saved.

    with pytest.raises(github.GitHubError):
        review(scenario, progress=progress)
    assert not scenario["wire"]
    with transaction() as db:
        assert db.scalar(select(AnalysisPlan)) is not None and requests_of(db) == []
    scenario["revoked"] = False
    status, report, comments = review(scenario)
    assert status == "completed" and len(scenario["wire"]) == 2 and len(comments) == 1


def test_run_of_an_earlier_review_workflow_does_not_start_analysis(scenario):
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        run.config = {**run.config, "planner_version": "mortis-pr-plan/v2"}
    with pytest.raises(ValueError, match="earlier review workflow"):
        review(scenario)
    assert not scenario["wire"]
    with transaction() as db:
        assert db.scalar(select(AnalysisPlan)) is None


def test_service_cancels_a_run_of_an_earlier_review_workflow_with_a_message(scenario):
    from code_mortis.reviews import service

    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        run.config = {**run.config, "planner_version": "mortis-pr-plan/v2"}
    service.perform_review("mortis-run", "mortis-job:1")
    assert not scenario["wire"]
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        assert run.status == "cancelled" and run.error == planning.EARLIER_FLOW_MESSAGE
        assert db.scalar(select(AnalysisPlan)) is None


def test_validated_candidates_are_listed_while_the_analysis_runs(scenario):
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        run.config = {**run.config, "assessment_policy": assessment.POLICY_VERSION}
    seen = []

    def progress(value):
        with transaction() as db:
            run = db.get(ReviewRun, "mortis-run")
            run.progress = {**run.progress, **value}
            seen.append([item.snapshot["path"] for item in candidate_list.found(db, run)])

    status, _report, comments = review(scenario, progress=progress)
    assert status == "completed" and len(comments) == 1
    # The candidate of app.py is listed as soon as its unit is validated, before the analysis is saved.
    assert seen[0] == [] and seen[-1] == ["app.py"]
    with transaction() as db:
        found = candidate_list.found(db, db.get(ReviewRun, "mortis-run"))
        assert [item.snapshot for item in found] == comments and found[0].status == "found"


def test_graph_context_reaches_the_actual_shared_provider_payload(scenario, optional_graph):
    graph, options = optional_graph
    result = review(scenario, graph_options=options)
    assert result[0] == "completed"
    assert len(scenario["wire"]) == 2
    payload = next(assigned(body) for body in scenario["wire"] if assigned(body)["assigned_units"][0]["path"] == "app.py")
    assert payload["head_sha"] == scenario["head"]
    records = payload["code_graph"]
    assert records and all(record["commit_sha"] == scenario["head"] for record in records.values())
    supporting = [source for record in records.values() for source in record["sources"]]
    assert supporting and all(source["path"] == "support.py" for source in supporting)
    assert all(source["text"] == graph["text"] for source in supporting)
    assert {unit["path"] for unit in payload["assigned_units"]} == {"app.py"}
    assert all(unit["source"] and unit["diff"] for unit in payload["assigned_units"])


def test_second_pass_runs_as_durable_requests_shares_the_budget_and_replays(scenario):
    settings(scenario, second_pass="candidates", incremental_reviews=True)
    first = review(scenario)
    status, report, comments = first
    # app.py and guide.md are separate batches; only app.py nominated a candidate.
    assert status == "completed" and len(scenario["wire"]) == 3
    second_requests = [body for body in scenario["wire"] if assigned(body).get("discovery_pass") == 2]
    assert len(second_requests) == 1
    assert report["second_pass"]["selection"] == "candidates"
    assert [unit["path"] for unit in report["second_pass"]["units"]] == ["app.py"]
    # The fixture provider repeats the first allegation, which the merge drops.
    assert report["second_pass"]["added_candidates"] == 0 and len(comments) == 1
    assert report["summary"]["total_tokens"] == 36 and "comparison" not in report
    # The first-pass coverage stays in the progress of the second pass.
    last = scenario["progress"][-1]
    assert last["discovery_pass"] == 2 and last["second_pass_units"] == {"selected": 1, "completed": 1}
    assert last["completed"] == 2 and last["failed"] == 0
    with transaction() as db:
        plan = db.scalar(select(AnalysisPlan))
        assert plan.snapshot["settings"]["second_pass"] == "candidates"
        assert not plan.snapshot["settings"].get("comparison")
        assert len(requests_of(db)) == 3 and all(task.status == "completed" for task in requests_of(db))
        assert db.get(AnalysisBudget, (plan.id, "analysis")).charged_tokens == 36
    assert review(scenario) == first and len(scenario["wire"]) == 3


def test_parallel_looks_share_the_budget_attach_related_files_and_replay(scenario, monkeypatch):
    settings(scenario, second_pass="parallel", context_package=True, token_budget=200_000, concurrency=1)
    with transaction() as db:
        run = db.get(ReviewRun, "mortis-run")
        run.config = {**run.config, "execution_limits": analysis.EXECUTION_LIMITS, "budget_schedule": analysis.ROLLING_BUDGET}
    demands, claim = [], analysis.claim_task
    monkeypatch.setattr(llm.analysis, "claim_task", lambda *args, **kwargs: (
        demands.append(kwargs.get("budget_demand")), claim(*args, **kwargs))[1])
    first = review(scenario)
    status, report, comments = first
    assert status == "completed" and len(scenario["wire"]) == 4
    # Both looks at both files share the budget from the first request.
    assert demands == [4, 3, 2, 1]
    assert report["second_pass"]["selection"] == "parallel" and len(comments) == 1
    assert report["summary"]["total_tokens"] == 48
    # A file is complete after its last look, so the progress never runs ahead of the review. The first look shows too.
    counts = [value["completed"] for value in scenario["progress"] if "completed" in value]
    assert counts == sorted(counts) and counts[-1] == 2
    assert [(value["read_once"], value["completed"]) for value in scenario["progress"] if "read_once" in value] == [
        (0, 0), (1, 0), (2, 0), (2, 1), (2, 2)]
    assert "context_package_omissions" not in report
    assert review(scenario) == first and len(scenario["wire"]) == 4


def test_a_parallel_look_covers_the_unit_that_the_other_look_failed(scenario, monkeypatch):
    settings(scenario, second_pass="parallel")
    route(scenario, monkeypatch, lambda path, number, body, valid:
          httpx.Response(400, json={"error": {"message": "invalid"}})
          if path == "app.py" and ":look:2" not in assigned(body)["task_key"] else None)
    first, requests = review(scenario), len(scenario["wire"])
    status, report, comments = first
    assert status == "partial" and [item["path"] for item in comments] == ["app.py"]
    assert review(scenario) == first and len(scenario["wire"]) == requests  # The failed look is not sent again.
    assert len(report["manifest"]["coverage"]["completed"]) == 2 and not report["manifest"]["coverage"]["failed"]
    assert [unit["path"] for unit in report["second_pass"]["units"] if "first_look_error" in unit] == ["app.py"]
    last = scenario["progress"][-1]
    assert (last["completed"], last["failed"]) == (2, 0)


def test_failed_second_pass_never_replaces_first_pass_coverage(scenario, monkeypatch):
    settings(scenario, second_pass="all")
    route(scenario, monkeypatch, lambda path, number, body, valid:
          httpx.Response(200, json=wire_result("openai", stop="length")) if assigned(body).get("discovery_pass") == 2 else None)
    first = review(scenario)
    status, report, comments = first
    # Each second-pass request and its one narrowed request reach the output limit.
    assert len(scenario["wire"]) == 6 and status == "partial"
    assert len(report["manifest"]["coverage"]["completed"]) == 2 and not report["manifest"]["coverage"]["failed"]
    assert len(comments) == 1 and comments[0]["path"] == "app.py"
    assert {unit["error"] for unit in report["second_pass"]["units"]} == {"output_limit"}
    assert review(scenario) == first and len(scenario["wire"]) == 6


def test_unknown_usage_of_one_request_does_not_stop_the_other_files_without_a_budget(scenario, monkeypatch):
    settings(scenario, token_budget=None, concurrency=1)
    route(scenario, monkeypatch, lambda path, number, body, valid:
          httpx.Response(504, json={"error": {"message": "gateway"}}) if path == "app.py" else None)
    status, report, _ = review(scenario)
    units = {unit["path"]: unit for unit in report["units"]}
    assert (status, units["app.py"]["error"], units["guide.md"]["status"]) == ("partial", "provider_http_504", "completed")
    assert report["summary"]["total_tokens"] is None  # The unknown request stays unknown, never zero.
