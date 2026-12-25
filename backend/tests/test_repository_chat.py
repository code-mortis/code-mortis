"""Exercise the browser, durable worker and Mortis HTTP transport with synthetic evidence."""

import json
from datetime import timedelta
from typing import get_args
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from runtime_helpers import edit_connection
from sqlalchemy import func, select, update
from test_llm_http import result as wire_result

from code_mortis import jobs
from code_mortis.code_graph import service as graphs
from code_mortis.core.db import now, transaction
from code_mortis.integrations import github, llm
from code_mortis.models import (
    AnalysisAttempt,
    AnalysisBudget,
    AnalysisPlan,
    AnalysisTask,
    CodeGraphRepository,
    InferenceAdmission,
    Job,
    Repository,
    RepositoryChat,
    RepositoryChatTurn,
    User,
)
from code_mortis.repository_chat import planning
from code_mortis.schemas.repository_chat import ChatDiagram, ChatSource

ROOT = "/api/v1/repositories/22/chats"
SHA = "a" * 40
FINDING_SHA = "b" * 40
BRANCH_SHA = "c" * 40


RULE = {"name": "Validate route input", "instructions": "Check that each route validates its input.", "glob": "",
        "files": [], "globs": ["*.py"], "active": True, "rationale": "Routes are registered in app.py.", "citations": ["source-1"]}


def plan(title="Add search"):
    return {
        "title": title,
        "goal": "Add a search endpoint.",
        "out_of_scope": ["Hosting a search cluster."],
        "current_behavior": [{"summary": "The application registers routes in app.py.", "citations": ["source-1"]}],
        "decisions": ["Reuse the application router."],
        "interfaces": ["GET /search accepts q and returns matching rows."],
        "steps": [{"title": "Register search", "action": "Validate q and return a bounded response.",
                   "files": [{"path": "app.py", "change": "existing", "symbol": None, "source_id": "source-1"}]}],
        "rollout": [],
        "verification": [{"check": "Call GET /search with a known query", "expected": "Matching rows are returned."}],
        "acceptance": ["A search result never includes another repository."],
        "assumptions": [],
    }


@pytest.fixture
def chat_api(seed, github_stub, client, monkeypatch):
    from code_mortis.repository_chat import evidence

    calls = []
    state = {"bad_citation": False, "status": 200, "revoke": False, "id": 22, "keys": set()}

    def authorize(db, actor, name, *args, **kwargs):
        if state["revoke"]:
            raise github.GitHubError(403, "Repository access denied.")
        return {"id": state["id"], "default_branch": "main", "permissions": {"pull": True}}

    monkeypatch.setattr(github, "authorize_repo", authorize)
    monkeypatch.setattr(graphs, "default_head", lambda repo, remote, **kwargs: SHA)
    monkeypatch.setattr(evidence, "catalog", lambda *args: {"candidate_files": [{"path": "app.py"}]})
    source = ChatSource(id="source-1", kind="code", label="app.py", path="app.py", revision=SHA)
    second = ChatSource(id="source-1", kind="code", label="tests/test_app.py", path="tests/test_app.py", revision=SHA)

    def collect(db, chat, actor, terms, question, **kwargs):
        state.setdefault("lookups", []).append((terms, kwargs))
        state.setdefault("questions", []).append(question)
        ref = second if terms == ["tests/test_app.py"] else source
        return {"source-1": {**ref.model_dump(), "source": {"text": "app starts here"}}}, [ref]

    monkeypatch.setattr(evidence, "collect", collect)

    def transport(request):
        assert request.url.host == "example.com"
        payload = json.loads(request.content)
        calls.append(payload)
        state["keys"].add(request.headers["authorization"])
        context = json.loads(next(m["content"] for m in payload["messages"] if m["role"] == "user"))
        bad_citation = state["bad_citation"] or (state.get("correct_once") and "validation_feedback" not in context)
        output = {"message": "Start with app.py [source-1].", "citations": ["unknown" if bad_citation else "source-1"],
                  "artifacts": [], "questions": [], "suggestions": state.get("suggestions", []), "plan": None, "output_blocker": None}
        if "source_kinds" in context:
            mode = state.get("route", "plan" if state.get("auto_plan") else "repository")
            output = {"mode": mode, "language": state.get("language", "en"), "terms": [] if mode == "conversation" else ["app.py"], "questions": [],
                      "finding_intent": state.get("finding_intent", "none"), "finding_followup": state.get("finding_followup", False),
                      "trace_code": state.get("trace_code", False), "evidence_kinds": state.get("evidence_kinds", []),
                      "recent_runs_first": state.get("recent_runs_first", False),
                      "rules_request": state.get("rules_request", False),
                      "title": state.get("title", ""),
                      "message": state.get("conversation_answer", "A queue is a way to hold work until it can run.")
                      if mode == "conversation" else ""}
        elif "first_pass" in context:
            output = {"terms": ["tests/test_app.py"]}
        elif state.get("ask"):
            output["questions"] = [{"prompt": "Who should be able to search?",
                "options": [{"label": "Members", "description": "Only signed-in repository members can search."},
                            {"label": "Public", "description": "Anyone can search public repositories."}],
                "recommended_index": 0}]
        elif state.get("blocker"):
            output["output_blocker"] = {"kind": "missing_repository_evidence",
                                        "detail": "Index the repository before I can verify where to add the search route."}
        elif "validation_feedback" in context and "repair_artifact" in state:
            output["artifacts"] = [state["repair_artifact"]]
        elif "first_artifact" in state:
            output["artifacts"] = [state["first_artifact"]]
        elif context["planning"] and not state.get("vague_plan"):
            output["plan"] = plan(state.get("plan_title", "Add search"))
            if "finding_context" in context:
                output["plan"]["steps"][0]["files"][0]["source_id"] = "source-2"
        if state.get("answer_only_code") and "finding_context" in context:
            output["message"] = "Start with app.py [source-2]."
            output["citations"] = ["source-2"]
        if state.get("cite_comparison") and "finding_context" in context:
            output["message"] = "Compare the saved code with [source-3]."
            output["citations"] = ["source-2", "source-3"]
        if state.get("revoke_after_call"):
            state["revoke"] = True
        return httpx.Response(state["status"], json=wire_result("openai", content=json.dumps(output)))

    monkeypatch.setattr(llm, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport), trust_env=False))
    path = f"{ROOT}/{uuid4()}"
    body = {"request_id": str(uuid4()), "question": "Plan a feature", "output": "plan"}
    return path, body, state, calls


def submit(client, path, body):
    response = client.post(path + "/turns", json=body)
    assert response.status_code == 202, response.text
    return response.json()["id"]


def test_chat_inference_history_artifacts_and_replay(chat_api, client):
    path, body, _, calls = chat_api
    with transaction() as db:
        db.add(CodeGraphRepository(repository_id=22, enabled=True, default_sha=SHA))
        # An explicit null removes the default message token budget.
        db.get(Repository, 22).chat_settings = {"token_budget": None}
    turn = submit(client, path, body)
    assert submit(client, path, body) == turn
    assert client.post(path + "/turns", json={**body, "request_id": str(uuid4())}).status_code == 409
    assert client.post(path + "/turns", json={**body, "question": "Different"}).status_code == 409
    assert jobs.job_queue("repository_chat") == "chat"
    jobs.execute_job(turn)
    jobs.execute_job(turn)
    chat = client.get(path).json()
    assert chat["turns"][0]["status"] == "done", chat
    assert chat["turns"][0]["usage"]["model"] == "test-model"
    assert chat["turns"][0]["usage"]["tokens"] > 0
    with transaction() as db:
        db.execute(update(AnalysisAttempt).where(AnalysisAttempt.task_id.in_(
            select(AnalysisTask.id).join(AnalysisPlan, AnalysisPlan.id == AnalysisTask.plan_id)
            .where(AnalysisPlan.job_id == turn))).values(usage_state="unknown"))
    assert client.get(path).json()["turns"][0]["usage"]["tokens"] is None
    assert chat["commit_sha"] == SHA
    assert chat["turns"][0]["sources"][0]["revision"] == SHA
    filename = chat["turns"][0]["answer"]["artifacts"][0]["filename"]
    assert filename == f"add-search-{turn.split('-')[0]}.md"
    assert "## Acceptance criteria" in chat["turns"][0]["answer"]["artifacts"][0]["content"]
    assert client.get(ROOT).json()[0]["id"] == chat["id"]
    assert len(calls) == 3
    assert all("max_tokens" not in call for call in calls)
    assert "tests/test_app.py" in json.dumps(calls[-1]["messages"])
    with transaction() as db:
        assert db.scalar(select(AnalysisBudget.charged_tokens)) == 36
    follow = submit(client, path, {**body, "request_id": str(uuid4()), "question": "Explain the plan"})
    jobs.execute_job(follow)
    assert filename in json.dumps(calls[-1]["messages"])
    assert len(client.get(path).json()["turns"]) == 2


def test_router_output_fits_the_saved_turn_budget(chat_api, client):
    path, body, state, calls = chat_api
    with transaction() as db:
        repo = db.get(Repository, 22)
        repo.chat_settings = {"token_budget": 9000}
    state["route"] = "conversation"
    turn = submit(client, path, {**body, "output": "auto", "question": "What can you tell me about this repository’s queues?"})
    jobs.execute_job(turn)
    assert client.get(path).json()["turns"][0]["status"] == "done"
    request, = calls
    assert 512 < request["max_tokens"] < 9000
    with transaction() as db:
        assert db.scalar(select(AnalysisBudget.charged_tokens)) == 12


def test_cited_code_is_retrieved_again_even_when_router_suggests_conversation(chat_api, client):
    path, body, state, _ = chat_api
    body = {**body, "output": "auto", "question": "Explain app.py"}
    jobs.execute_job(submit(client, path, body))
    state.update(route="conversation")
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "question": "Check source-1 again"}))
    _, lookup = state["lookups"][-1]
    assert lookup["kinds"] == {"code"}
    assert [(s["path"], s["revision"]) for s in lookup["cited"]] == [("app.py", SHA)]
    turn = client.get(path).json()["turns"][-1]
    assert turn["status"] == "done" and turn["sources"][0]["path"] == "app.py"
    assert turn["finished_at"] >= turn["created_at"]


def test_cited_review_run_does_not_enter_single_finding_flow(chat_api, client):
    path, body, state, _ = chat_api
    body = {**body, "output": "auto", "question": "Summarize recent reviews"}
    first = submit(client, path, body)
    jobs.execute_job(first)
    with transaction() as db:
        db.get(RepositoryChatTurn, first).sources = [
            {"id": "source-1", "kind": "review", "record_id": "run-1", "label": "PR review", "revision": SHA}]
    state["route"] = "conversation"
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "question": "Explain source-1"}))
    terms, lookup = state["lookups"][-1]
    assert lookup["kinds"] == {"review_runs"} and terms[0] == "run-1"
    assert client.get(path).json()["turns"][-1]["status"] == "done"


def test_trace_follows_up_on_missing_code_in_a_regular_answer(chat_api, client):
    path, body, state, calls = chat_api
    with transaction() as db:
        db.add(CodeGraphRepository(repository_id=22, enabled=True, default_sha=SHA))
    state.update(trace_code=True, evidence_kinds=["code"])
    jobs.execute_job(submit(client, path, {**body, "output": "auto", "question": "Trace startup across the application"}))
    data = provider_context(calls)
    assert not data["planning"]
    assert {s["path"] for s in data["evidence"].values()} == {"app.py", "tests/test_app.py"}
    assert [lookup["kinds"] for _, lookup in state["lookups"]] == [{"code"}, {"code"}]


def test_chat_uses_selected_model_and_hides_credentials(chat_api, client):
    path, body, _, calls = chat_api
    with transaction() as db:
        repo = db.get(Repository, 22)
        repo.settings = {**repo.settings, "model": "chosen-model", "summary_token_budget": None}
    turn = submit(client, path, {**body, "question": "Read this provider-secret and github-user-token"})
    with transaction() as db:
        assert db.get(Job, turn).payload["limits"]["token_budget"] == 1000000
    jobs.execute_job(turn)
    assert calls[0]["model"] == "chosen-model"
    transcript = client.get(path)
    assert transcript.json()["turns"][0]["status"] == "done", transcript.text
    for secret in ("provider-secret", "github-user-token"):
        assert secret not in transcript.text and secret not in json.dumps(calls)


@pytest.mark.parametrize("change", ["model", "api_key", "base_url", "options"])
def test_a_new_default_model_does_not_stop_a_message(chat_api, client, monkeypatch, change):
    path, body, state, calls = chat_api
    turn = submit(client, path, body)
    edit_connection(monkeypatch, change)
    jobs.execute_job(turn)
    # A queued message reads the current key; another endpoint or other provider options stop it.
    assert client.get(path).json()["turns"][0]["status"] == ("done" if change in {"model", "api_key"} else "failed")
    assert {call["model"] for call in calls} == ({"test-model"} if change in {"model", "api_key"} else set())
    if change == "api_key":
        assert state["keys"] == {"Bearer another-synthetic-key"}


@pytest.mark.parametrize("problem", ["policy", "revoke", "connection", "changed_identity", "private_chat"])
def test_chat_loses_authority_before_dispatch(chat_api, client, problem):
    path, body, state, calls = chat_api
    turn = submit(client, path, body)
    with transaction() as db:
        repo = db.get(Repository, 22)
        if problem == "policy":
            repo.settings = {**repo.settings, "exclusions": "app.py"}
        elif problem == "connection":
            repo.connection_id = None
        elif problem == "private_chat":
            db.add(User(id=9, login="another-person"))
            db.flush()
            db.get(RepositoryChat, path.rsplit("/", 1)[-1]).actor_id = 9
        elif problem == "changed_identity":
            state["id"] = 123
        else:
            state["revoke"] = True
    jobs.execute_job(turn)
    assert not calls
    with transaction() as db:
        assert db.get(Job, turn).status == "failed"
    if problem != "connection":
        assert client.get(path).status_code in {403, 404}


@pytest.mark.parametrize("problem", ["bad_citation", "provider_failure", "permission_after_response"])
def test_chat_rejects_unverified_answers(chat_api, client, problem):
    path, body, state, calls = chat_api
    state.update(bad_citation=problem == "bad_citation", revoke_after_call=problem == "permission_after_response",
                 status=401 if problem == "provider_failure" else 200)
    turn = submit(client, path, body)
    jobs.execute_job(turn)
    state["revoke"] = False
    row = client.get(path).json()["turns"][0]
    assert row["status"] == "failed", row
    assert row["answer"] is None and row["sources"] == []
    assert len(calls) == (3 if problem == "bad_citation" else 1)


def test_chat_repairs_a_bad_citation_once(chat_api, client):
    path, body, state, calls = chat_api
    state["correct_once"] = True
    jobs.execute_job(submit(client, path, body))
    assert client.get(path).json()["turns"][0]["status"] == "done"
    assert len(calls) == 3
    with transaction() as db:
        assert db.scalar(select(AnalysisBudget.charged_tokens)) == 36


@pytest.mark.parametrize("artifact", [
    {"kind": "file", "filename": "report.txt", "content": "Results"},
    {"kind": "chart", "title": "Totals", "unit": "files", "points": [{"label": "Python", "value": 1}]},
    {"kind": "diagram", "title": "Flow", "nodes": ["Start"], "edges": []},
    {"kind": "rules", "title": "Proposed rules", "rules": [RULE], "changes": []},
])
def test_empty_artifact_reply_requires_repair(chat_api, client, artifact):
    path, body, state, calls = chat_api
    state["repair_artifact"] = artifact
    jobs.execute_job(submit(client, path, {**body, "output": artifact["kind"]}))
    turn = client.get(path).json()["turns"][0]
    # Saved rules omit an empty file list, as stored review rules do.
    saved = {**artifact, "rules": [{k: v for k, v in RULE.items() if k != "files"}]} if artifact["kind"] == "rules" else artifact
    assert turn["status"] == "done" and turn["answer"]["artifacts"] == [saved]
    assert len(calls) == 3


@pytest.mark.parametrize("change", [{"citations": ["source-9"]}, {"files": ["missing.py"]}, {"files": ["./app.py"]}])
def test_rule_proposals_must_use_turn_evidence(chat_api, client, change):
    path, body, state, calls = chat_api
    repaired = {"kind": "rules", "title": "Proposed rules", "rules": [{**RULE, "files": ["app.py"]}], "changes": []}
    state.update(first_artifact={**repaired, "rules": [{**RULE, **change}]}, repair_artifact=repaired)
    jobs.execute_job(submit(client, path, {**body, "output": "rules", "question": "Propose review rules."}))
    turn = client.get(path).json()["turns"][0]
    assert turn["status"] == "done" and turn["answer"]["artifacts"] == [repaired]
    data = provider_context(calls)
    assert "validation_feedback" in data and "Return one rules artifact" in calls[-1]["messages"][0]["content"]
    assert "rules" in state["lookups"][-1][1]["kinds"]


def test_rules_followup_returns_the_saved_rules_instead_of_a_plan(chat_api, client):
    path, body, state, calls = chat_api
    second = {**RULE, "name": "Check tests", "globs": ["tests/*.py"]}
    state.update(first_artifact={"kind": "rules", "title": "Proposed rules", "rules": [RULE, second], "changes": []})
    jobs.execute_job(submit(client, path, {**body, "output": "rules", "question": "Propose review rules for this repository."}))
    # The rule request words do not drive retrieval; the lookup terms do.
    assert state["questions"][-1] == "app.py" and {"context", "finding_observations", "code"} <= state["lookups"][-1][1]["kinds"]
    del state["first_artifact"]
    state["route"] = "plan"
    jobs.execute_job(submit(client, path, {**body, "output": "auto", "request_id": str(uuid4()),
                                           "question": "Of those, which do you recommend most?"}))
    data = provider_context(calls)
    assert data["output"] == "auto" and not data["planning"]
    state["first_artifact"] = {"kind": "rules", "title": "Top rule", "rules": [second], "changes": []}
    jobs.execute_job(submit(client, path, {**body, "output": "auto", "request_id": str(uuid4()),
                                           "question": "Give me the second one with the add button."}))
    _, recommend, selected = client.get(path).json()["turns"]
    data = provider_context(calls)
    assert recommend["status"] == "done" and not recommend["answer"]["artifacts"]
    assert data["output"] == "rules" and not data["planning"]
    assert [rule["name"] for rule in data["recent_history"][0]["saved_artifact"]["rules"]] == [RULE["name"], "Check tests"]
    assert selected["answer"]["artifacts"][0]["rules"][0]["name"] == "Check tests"


def test_the_router_turns_an_unmatched_rules_request_into_a_rules_turn(chat_api, client):
    path, body, state, calls = chat_api
    # "this repo rules" matches no word pattern; the router recognizes the request.
    assert planning.requested_output("auto", "evaluate this repo rules") == "auto"
    state.update(rules_request=True, route="conversation", first_artifact={
        "kind": "rules", "title": "Rule fixes", "rules": [RULE], "changes": []})
    jobs.execute_job(submit(client, path, {**body, "output": "auto", "question": "evaluate this repo rules"}))
    turn = client.get(path).json()["turns"][0]
    data = provider_context(calls)
    assert turn["status"] == "done" and turn["answer"]["artifacts"][0]["kind"] == "rules"
    assert data["output"] == "rules" and "Return one rules artifact" in calls[-1]["messages"][0]["content"]
    assert {"code", "rules"} <= state["lookups"][-1][1]["kinds"]


def test_a_router_rules_followup_replays_the_saved_rules(chat_api, client):
    path, body, state, calls = chat_api
    state["first_artifact"] = {"kind": "rules", "title": "Proposed rules", "rules": [RULE], "changes": []}
    jobs.execute_job(submit(client, path, {**body, "output": "rules", "question": "Propose review rules for this repository."}))
    question = "I like the first one, keep that"
    assert planning.requested_output("auto", question) == "auto"
    state.update(rules_request=True, route="plan")
    jobs.execute_job(submit(client, path, {**body, "output": "auto", "request_id": str(uuid4()), "question": question}))
    data = provider_context(calls)
    assert data["output"] == "rules" and not data["planning"]
    assert data["recent_history"][0]["saved_artifact"]["rules"][0]["name"] == RULE["name"]


def test_a_question_about_rules_loads_the_saved_rules_with_the_default_evidence(chat_api, client):
    path, body, state, _ = chat_api
    jobs.execute_job(submit(client, path, {**body, "output": "auto", "question": "Show all custom rules."}))
    assert state["lookups"][-1][1]["kinds"] == set(get_args(planning.EvidenceKind)) - planning.ON_REQUEST_KINDS | {"rules"}


def test_explicit_markdown_quickstart_overrides_incorrect_plan_route(chat_api, client):
    path, body, state, calls = chat_api
    artifact = {"kind": "file", "filename": "quickstart.md", "content": "Start the app."}
    state.update(route="plan", repair_artifact=artifact)
    jobs.execute_job(submit(client, path, {**body, "output": "auto", "question": "Create a downloadable Markdown quickstart."}))
    assert client.get(path).json()["turns"][0]["answer"]["artifacts"] == [artifact]
    data = provider_context(calls)
    assert data["output"] == "file" and not data["planning"]


def test_file_followup_receives_the_saved_text_only_when_referenced(chat_api, client):
    path, body, state, calls = chat_api
    artifact = {"kind": "file", "filename": "guide.md", "content": "## Check\n\nRun the saved example."}
    state.update(repair_artifact=artifact)
    jobs.execute_job(submit(client, path, {**body, "output": "file", "question": "Create a Markdown guide."}))
    state.update(route="conversation")
    for question, expected in (("What did the file you just created say?", artifact), ("Thanks for the walkthrough.", None)):
        jobs.execute_job(submit(client, path, {**body, "output": "auto", "request_id": str(uuid4()), "question": question}))
        history = provider_context(calls)["recent_history"]
        assert history[0].get("saved_artifact") == expected


@pytest.mark.parametrize("outcome", ["ask", "blocker"])
def test_explicit_artifact_can_request_clarification_or_explain_a_blocker(chat_api, client, outcome):
    path, body, state, calls = chat_api
    state[outcome] = True
    jobs.execute_job(submit(client, path, {**body, "output": "chart"}))
    turn = client.get(path).json()["turns"][0]
    assert turn["status"] == "done" and turn["answer"]["artifacts"] == []
    assert len(calls) == 2
    if outcome == "ask":
        assert turn["answer"]["questions"]
    else:
        assert "Index the repository" in turn["answer"]["message"]


@pytest.mark.parametrize("unknown", [True, False])
def test_chat_settles_timed_out_attempt_and_preserves_prior_usage(chat_api, client, monkeypatch, unknown):
    path, body, _, calls = chat_api
    send = llm.send

    async def timeout_on_answer(*args, **kwargs):
        if not calls:
            return await send(*args, **kwargs)
        with transaction() as db:
            expired = now() - timedelta(seconds=1)
            db.scalar(select(AnalysisAttempt).where(AnalysisAttempt.status == "running")).lease_until = expired
            db.scalar(select(InferenceAdmission).where(InferenceAdmission.status == "active")).lease_until = expired
        raise llm.InferenceError("timeout", "Inference timed out.", consumption_unknown=unknown)

    monkeypatch.setattr(llm, "send", timeout_on_answer)
    jobs.execute_job(submit(client, path, body))
    assert client.get(path).json()["turns"][0]["status"] == "failed"
    with transaction() as db:
        first, last = db.scalars(select(AnalysisAttempt).order_by(AnalysisAttempt.started_at)).all()
        assert first.status == "completed" and first.usage_tokens == 12
        assert last.usage_state == ("unknown" if unknown else "known")
        assert last.usage_tokens == (None if unknown else 0)
        assert last.finished_at and db.get(AnalysisTask, last.task_id).status == "cancelled"
        assert db.scalar(select(AnalysisBudget.charged_tokens)) == 12 + (last.reserved_tokens if unknown else 0)


@pytest.mark.parametrize(("question", "greeting"), [
    ("Hi!", "Hi!"), ("¡Hola! ¿Qué tal?", "¡Hola!"), ("Thank you.", "You're welcome!"),
    ("¿Qué puedes hacer?", "Puedo explicar el código"),
])
def test_social_chat_does_not_search_or_call_the_provider(chat_api, client, monkeypatch, question, greeting):
    from code_mortis.repository_chat import evidence, worker

    path, body, _, calls = chat_api
    phases = []
    monkeypatch.setattr(evidence, "collect", lambda *a, **k: pytest.fail("Social reply searched the repository"))
    monkeypatch.setattr(evidence, "catalog", lambda *a, **k: pytest.fail("Social reply read the catalog"))
    monkeypatch.setattr(worker.ChatProgress, "phase", lambda _, phase: phases.append(phase))
    body = {**body, "question": question, "output": "auto"}
    submitted = client.post(path + "/turns", json=body)
    assert submitted.status_code == 202
    reply = submitted.json()
    assert reply["status"] == "done" and greeting in reply["answer"]["message"]
    assert client.post(path + "/turns", json=body).json() == reply
    jobs.execute_job(reply["id"])
    response = client.get(path).json()["turns"][0]
    assert greeting in response["answer"]["message"]
    assert response["sources"] == [] and not calls and "researching" not in phases
    with transaction() as db:
        assert db.scalar(select(AnalysisBudget)) is None
        assert db.get(Job, reply["id"]).attempts == 0


def test_semantic_conversation_answers_without_reading_repository_evidence(chat_api, client, monkeypatch):
    from code_mortis.repository_chat import evidence, worker

    path, body, state, calls = chat_api
    state["route"] = "conversation"
    phases = []
    monkeypatch.setattr(evidence, "collect", lambda *a, **k: pytest.fail("Conversation searched the repository"))
    monkeypatch.setattr(evidence, "catalog", lambda *a, **k: pytest.fail("Conversation read the catalog"))
    monkeypatch.setattr(worker.ChatProgress, "phase", lambda _, phase: phases.append(phase))
    jobs.execute_job(submit(client, path, {**body, "question": "Can you explain the work queue from our previous discussion?", "output": "auto"}))
    response = client.get(path).json()["turns"][0]
    assert response["answer"]["message"].startswith("A queue is")
    assert response["sources"] == [] and len(calls) == 1
    assert "researching" not in phases


def test_plan_mode_repairs_empty_plan_result_and_can_report_a_concrete_blocker(chat_api, client):
    path, body, state, calls = chat_api
    state["vague_plan"] = True
    jobs.execute_job(submit(client, path, body))
    assert client.get(path).json()["turns"][0]["status"] == "failed"
    assert len(calls) == 3
    state["blocker"] = True
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4())}))
    blocked = client.get(path).json()["turns"][1]["answer"]
    assert "Index the repository" in blocked["message"]
    assert blocked["artifacts"] == [] and blocked["questions"] == []


def test_chat_clarifies_then_completes_auto_detected_plan(chat_api, client):
    path, body, state, calls = chat_api
    with transaction() as db:
        db.add(CodeGraphRepository(repository_id=22, enabled=True, default_sha=SHA))
    state.update(auto_plan=True, ask=True)
    job_id = submit(client, path, {**body, "question": "How should we add search?", "output": "auto"})
    jobs.execute_job(job_id)
    first = client.get(path).json()["turns"][0]["answer"]
    assert first["questions"][0]["recommended_index"] == 0
    assert first["artifacts"] == []
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "question": "Thanks!", "output": "auto"}))
    state.update(auto_plan=False, ask=False)
    follow = submit(client, path, {**body, "request_id": str(uuid4()), "question": "Members", "output": "auto"})
    jobs.execute_job(follow)
    second = client.get(path).json()["turns"][2]["answer"]
    assert second["questions"] == []
    assert second["artifacts"][0]["kind"] == "plan"
    final = json.loads(next(item["content"] for item in calls[-1]["messages"] if item["role"] == "user"))
    assert final["recent_history"][-1]["questions"][0]["prompt"] == "Who should be able to search?"
    assert "tests/test_app.py" in json.dumps(final["evidence"])


def test_chat_reopens_exact_older_plan_and_preserves_selection_for_clarification(chat_api, client):
    path, body, state, calls = chat_api
    jobs.execute_job(submit(client, path, body))
    old = client.get(path).json()["turns"][0]["answer"]["artifacts"][0]
    for _ in range(4):
        state["plan_title"] = "Another feature"
        jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4())}))
    state["ask"] = True
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "output": "auto",
                                           "question": f"Revise {old['filename']}\nAdd an API example."}))
    first = json.loads(next(item["content"] for item in calls[-1]["messages"] if item["role"] == "user"))
    assert first["saved_plan"]["filename"] == old["filename"]
    assert "## Acceptance criteria" in first["saved_plan"]["content"]
    state["ask"] = False
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "output": "auto", "question": "Members"}))
    second = json.loads(next(item["content"] for item in calls[-1]["messages"] if item["role"] == "user"))
    assert second["saved_plan"] == first["saved_plan"]


@pytest.fixture
def finding_chat(chat_api, monkeypatch):
    from code_mortis.repository_chat import evidence, finding_context

    path, body, state, calls = chat_api
    ref = {"kind": "review", "finding_id": "finding-1", "record_id": "run-1"}
    first = {**ref, "label": "Missing repository scope", "path": "app.py", "branch": "feature/search",
             "status": "open", "severity": "high", "revision": FINDING_SHA, "match": "search"}
    second = {**first, "finding_id": "finding-2", "record_id": "run-2", "label": "Missing query bounds"}
    state.update(loads=[], candidate_calls=[], candidates=[first, second], checks=[], cited_loads=[])

    def candidates(db, chat, actor, terms, question, *, prior_sources=(), any_finding=False, max_findings=None):
        state["candidate_calls"].append((question, any_finding, prior_sources))
        return state["candidates"]

    def load(db, chat, actor, selected, *, compare_branch, compare_chat, stopped, cited_source=None, settings=None):
        result = {**selected, "record_id": selected.get("record_id") or ref["record_id"]}
        state["loads"].append((result, compare_branch, compare_chat))
        if cited_source:
            state["cited_loads"].append(cited_source)
        observation = ChatSource(id="source-1", kind=result["kind"], path="app.py", label="Saved finding",
            finding_id=result["finding_id"], record_id=result["record_id"], revision=FINDING_SHA, branch="feature/search")
        code = ChatSource(id="source-2", kind="code", path=observation.path, label="app.py at saved commit",
            finding_id=result["finding_id"], record_id=result["record_id"], revision=FINDING_SHA, origin="github")
        records = {observation.id: {**observation.model_dump(), "role": "observed_finding",
                                    "observed": True, "source_status": "available"},
                   code.id: {**code.model_dump(), "role": "finding_revision", "source": {"text": "old code"}}}
        sources = [observation, code]
        if compare_branch or compare_chat or (cited_source and not state.get("cited_unavailable")):
            role = "current_finding_branch" if compare_branch else "chat_revision" if compare_chat else "cited_revision"
            revision = state.get("branch_sha", BRANCH_SHA) if compare_branch else SHA if compare_chat else cited_source["revision"]
            head = code.model_copy(update={"id": "source-3", "revision": revision})
            records[observation.id]["comparison"] = {"role": role, "revision": head.revision, "source_status": "available"}
            records[head.id] = {**head.model_dump(), "role": role, "source": {"text": "new code"}}
            sources.append(head)
        if state.get("missing"):
            raise LookupError("Unavailable")
        return records, sources

    def check(db, chat, actor, selected, revision):
        state["checks"].append((selected, revision))
        assert revision == FINDING_SHA

    monkeypatch.setattr(finding_context, "candidates", candidates)
    monkeypatch.setattr(finding_context, "load", load)
    monkeypatch.setattr(finding_context, "check", check)
    monkeypatch.setattr(evidence, "collect", lambda *a, **k: pytest.fail("Searched chat revision for a finding"))
    return path, {**body, "output": "auto"}, state, calls, ref


def provider_context(calls):
    return json.loads(next(item["content"] for item in calls[-1]["messages"] if item["role"] == "user"))


def test_open_high_example_and_followup_stay_on_recorded_commit(finding_chat, client):
    path, body, state, calls, ref = finding_chat
    state.update(finding_intent="any", answer_only_code=True)
    turn = submit(client, path, {**body, "question": "Show me an open high finding"})
    jobs.execute_job(turn)
    assert state["candidate_calls"][0][1] and state["loads"] == [(ref, False, False)]
    answer = client.get(path).json()["turns"][0]
    assert answer["finding"] == ref and {source["revision"] for source in answer["sources"]} == {FINDING_SHA}
    assert set(answer["answer"]["citations"]) == {"source-1", "source-2"}
    assert provider_context(calls)["revision"] == FINDING_SHA
    assert provider_context(calls)["finding_context"] == ref
    with transaction() as db:
        assert db.get(Job, turn).payload["finding_scope"] == {"revision": FINDING_SHA, "revisions": [FINDING_SHA]}
    assert state["checks"] and all(item == (ref, FINDING_SHA) for item in state["checks"])

    state.update(finding_intent="none", route="conversation")
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "question": "How should I fix it?"}))
    assert len(state["candidate_calls"]) == 1 and state["loads"][-1] == (ref, False, False)
    assert provider_context(calls)["revision"] == FINDING_SHA


@pytest.mark.parametrize(("intent", "question", "extra"), [
    ("recorded", "Plan the remediation", None),
    ("branch", "Show me the current code on that branch", BRANCH_SHA),
    ("chat", "Use the chat revision", SHA),
    ("branch", "Plan the remediation", None),
])
def test_linked_finding_plan_uses_explicit_revision_scope_only(finding_chat, client, intent, question, extra):
    path, body, state, calls, ref = finding_chat
    state["finding_intent"] = intent
    jobs.execute_job(submit(client, path, {**body, "finding": ref, "question": question, "output": "plan"}))
    answer = client.get(path).json()["turns"][0]
    assert answer["status"] == "done", answer
    assert FINDING_SHA in answer["answer"]["artifacts"][0]["content"]
    assert state["loads"] == [(ref, extra == BRANCH_SHA, extra == SHA)]
    data = provider_context(calls)
    assert data["evidence_revisions"] == sorted({FINDING_SHA, extra} if extra else {FINDING_SHA})
    assert not state["candidate_calls"]


def test_finding_ambiguity_uses_real_choices_and_remembers_selected_run(finding_chat, client):
    path, body, state, _, _ = finding_chat
    state["finding_intent"] = "recorded"
    jobs.execute_job(submit(client, path, {**body, "question": "Explain the finding about search"}))
    chat = client.get(path).json()
    clarification = chat["turns"][0]["answer"]["questions"][0]
    assert len(clarification["options"]) == 2 and state["loads"] == []
    answer = f"{clarification['prompt']}\n{clarification['options'][1]['label']}"
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "question": answer}))
    assert state["loads"] == [({"kind": "review", "finding_id": "finding-2", "record_id": "run-2"}, False, False)]
    assert len(state["candidate_calls"]) == 1


@pytest.mark.parametrize("unavailable", [False, True])
def test_comparison_citation_resolves_its_saved_sha_after_branch_moves(finding_chat, client, unavailable):
    path, body, state, calls, ref = finding_chat
    state.update(finding_intent="branch", cite_comparison=True)
    old = submit(client, path, {**body, "finding": ref, "question": "Compare with the current finding branch"})
    jobs.execute_job(old)
    assert provider_context(calls)["evidence_revisions"] == [FINDING_SHA, BRANCH_SHA]
    state.update(finding_intent="recorded", branch_sha="d" * 40, cited_unavailable=unavailable)
    job = submit(client, path, {**body, "request_id": str(uuid4()), "question": "Explain source-3"})
    jobs.execute_job(job)
    assert state["cited_loads"][0]["revision"] == BRANCH_SHA
    assert state["cited_loads"][0]["turn_id"] == old and state["cited_loads"][0]["kind"] == "code"
    reply = client.get(path).json()["turns"][1]
    if unavailable:
        assert BRANCH_SHA in reply["answer"]["message"] and FINDING_SHA in reply["answer"]["message"]
        assert not reply["sources"] and reply["answer"]["questions"]
    else:
        data = provider_context(calls)
        assert data["comparison"] == "cited" and data["evidence_revisions"] == [FINDING_SHA, BRANCH_SHA]
        assert any(source["revision"] == BRANCH_SHA for source in reply["sources"])


def test_model_cannot_choose_any_for_an_ambiguous_specific_finding(finding_chat, client):
    path, body, state, _, _ = finding_chat
    state["finding_intent"] = "any"
    jobs.execute_job(submit(client, path, {**body, "question": "Explain the access check finding"}))
    answer = client.get(path).json()["turns"][0]["answer"]
    assert state["candidate_calls"][0][1] is False and not state["loads"]
    assert len(answer["questions"][0]["options"]) == 2


def test_legacy_finding_citation_resolves_by_record_and_path(finding_chat, client):
    path, body, state, _, ref = finding_chat
    state["route"] = "conversation"
    old = submit(client, path, {**body, "question": "Can you explain the work queue from our previous discussion?"})
    jobs.execute_job(old)
    with transaction() as db:
        db.get(RepositoryChatTurn, old).sources = [{"id": "source-2", "kind": "review", "label": "Old finding",
            "path": "app.py", "record_id": "run-1", "revision": FINDING_SHA}]
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "question": "Explain source-2"}))
    assert state["loads"] == [(ref, False, False)]
    assert state["candidate_calls"][0][2][0]["record_id"] == "run-1"


def test_missing_saved_finding_requests_clarification_without_other_revision(finding_chat, client):
    path, body, state, calls, ref = finding_chat
    state["missing"] = True
    jobs.execute_job(submit(client, path, {**body, "finding": ref, "question": "Explain this finding"}))
    answer = client.get(path).json()["turns"][0]
    assert answer["status"] == "done"
    assert "saved run" in answer["answer"]["message"]
    assert not answer["sources"] and len(calls) == 1


def test_finding_capability_question_explains_scope_without_fetching_findings(finding_chat, client):
    path, body, state, calls, _ = finding_chat
    state.update(route="conversation", conversation_answer="Yes. I use the saved finding commit and recorded branch.")
    question = "Can I ask you for an open finding? Which branch will you use?"
    jobs.execute_job(submit(client, path, {**body, "question": question}))
    answer = client.get(path).json()["turns"][0]["answer"]
    assert "recorded branch" in answer["message"] and not answer["citations"]
    assert not state["loads"] and not state["candidate_calls"] and len(calls) == 1
    assert "exact saved observation commit" in json.dumps(calls[0]["messages"])


@pytest.mark.parametrize("output", ["auto", "plan", "file"])
def test_off_topic_request_returns_only_repository_scope(chat_api, client, monkeypatch, output):
    from code_mortis.repository_chat import evidence

    path, body, state, calls = chat_api
    state["route"] = "out_of_scope"
    monkeypatch.setattr(evidence, "collect", lambda *args, **kwargs: pytest.fail("Unrelated request read source"))
    jobs.execute_job(submit(client, path, {**body, "output": output, "question": "How do I make bread?"}))
    turn = client.get(path).json()["turns"][0]
    assert turn["status"] == "done" and len(calls) == 1
    assert "choose out_of_scope" in json.dumps(calls[0]["messages"]).lower()
    assert "repository" in turn["answer"]["message"] and turn["answer"]["artifacts"] == []
    assert not turn["sources"] and not turn["answer"]["questions"]


def test_chat_configuration_is_independent_and_survives_disabling(chat_api, client):
    from code_mortis.models import Connection

    path, body, _, calls = chat_api
    with transaction() as db:
        default = db.get(Connection, "connection")
        db.add(Connection(id="chat-api", name="Chat API", kind="api", provider=default.provider,
                          protocol=default.protocol, base_url=default.base_url, model="native-chat-model",
                          options=default.options, secret=default.secret))
    def configure(**changes):
        return client.put("/api/v1/repositories/22", json={"enabled": False, "chat_settings": changes})
    assert configure(connection_id="nonexistent").status_code == 422
    assert configure(max_turns=0).status_code == 422
    assert configure(connection_id="chat-api", model="custom-model", max_output_tokens=700,
                     max_question_chars=20, max_turns=1, max_active_turns=1).status_code == 200
    assert client.post(path + "/turns", json={**body, "question": "x" * 21}).status_code == 422
    turn = submit(client, path, body)
    other = f"{ROOT}/{uuid4()}"
    assert client.post(other + "/turns", json=body).status_code == 409
    with transaction() as db:
        saved = db.get(Job, turn).payload
        assert saved["connection_id"] == "chat-api" and saved["expires_at"] is None
    jobs.execute_job(turn)
    assert calls and all(c["model"] == "custom-model" and c["max_tokens"] == 700 for c in calls)
    assert client.post(path + "/turns", json={**body, "request_id": str(uuid4())}).status_code == 409
    queued = submit(client, other, body)
    assert client.delete("/api/v1/connections/chat-api").status_code == 409
    assert configure(enabled=False).status_code == 200
    assert client.get(path).status_code == 403
    assert client.post(other + "/turns", json=body).status_code == 403
    with transaction() as db:
        assert db.get(Job, queued).status == "cancelled"
    assert configure(enabled=True, max_turns=None, max_question_chars=None).status_code == 200
    assert configure(connection_id=None, model="").json()["chat_settings"]["connection_id"] is None
    assert client.delete("/api/v1/connections/chat-api").status_code == 200
    assert configure().status_code == 200
    assert client.put("/api/v1/repositories/22", json={"enabled": False, "connection_id": "connection"}).status_code == 200
    assert client.get(path).json()["turns"][0]["id"] == turn
    submit(client, path, {**body, "request_id": str(uuid4()), "question": "x" * 3001})


def test_queued_message_starts_dispatch_immediately(chat_api, client, dispatched):
    path, body, _, _ = chat_api
    submit(client, path, body)
    assert dispatched == [{"queue": "dispatch", "retry": False}]


def test_message_chooses_connection_and_model(chat_api, client):
    from code_mortis.models import Connection

    path, body, _, calls = chat_api
    with transaction() as db:
        default = db.get(Connection, "connection")
        db.add(Connection(id="other-api", name="Other API", kind="api", provider=default.provider,
                          protocol=default.protocol, base_url=default.base_url, model="other-default",
                          options=default.options, secret=default.secret))
    assert client.post(path + "/turns", json={**body, "connection_id": "missing"}).status_code == 422
    assert client.post(path + "/turns", json={**body, "effort": "max"}).status_code == 422
    chosen = {**body, "connection_id": "other-api", "model": "picked-model", "effort": "high"}
    turn = submit(client, path, chosen)
    assert client.post(path + "/turns", json={**chosen, "model": "another"}).status_code == 409
    assert client.post(path + "/turns", json={**chosen, "effort": "low"}).status_code == 409
    with transaction() as db:
        assert db.get(Job, turn).payload["connection_id"] == "other-api"
    jobs.execute_job(turn)
    assert len(calls) > 1 and all(c["model"] == "picked-model" for c in calls)
    assert "source_kinds" in calls[0]["messages"][-1]["content"] and calls[0]["reasoning_effort"] == "low"
    assert all(c["reasoning_effort"] == "high" for c in calls[1:])
    calls.clear()
    jobs.execute_job(submit(client, path, {**body, "request_id": str(uuid4()), "connection_id": "other-api"}))
    assert calls and all(c["model"] == "other-default" for c in calls)


def test_chat_cancel_and_session_boundaries(chat_api, client):
    path, body, _, calls = chat_api
    assert client.post(path + "/turns", json=body, headers={"x-csrf-token": "wrong"}).status_code == 403
    assert client.get(ROOT, headers={"Authorization": "Bearer other"}).status_code == 401
    turn = submit(client, path, body)
    assert client.post(f"{path}/turns/{turn}/cancel").json()["status"] == "cancelled"
    jobs.execute_job(turn)
    assert not calls
    with transaction() as db:
        db.get(Repository, 22).connection_id = None
    assert client.post(path + "/turns", json={**body, "request_id": str(uuid4())}).status_code == 422


def test_expired_chat_queue_releases_next_turn(chat_api, client, monkeypatch):
    path, body, _, _ = chat_api
    turn = submit(client, path, body)
    with transaction() as db:
        job = db.get(Job, turn)
        job.payload = {**job.payload, "expires_at": 1}
    monkeypatch.setattr(jobs.execute_job, "apply_async", lambda *args, **kwargs: pytest.fail("Expired job dispatched"))
    jobs.dispatch()
    assert client.get(path).json()["turns"][0]["status"] == "failed"
    assert submit(client, path, {**body, "request_id": str(uuid4())}) != turn


def test_diagram_references_existing_nodes():
    with pytest.raises(ValueError, match="existing nodes"):
        ChatDiagram(kind="diagram", title="Flow", nodes=["Read"], edges=[{"source": 0, "target": 1}])


def test_graph_disable_while_github_is_checking_hides_saved_chat(chat_api, client, monkeypatch):
    path, body, _, _ = chat_api
    with transaction() as db:
        db.add(CodeGraphRepository(repository_id=22, enabled=True, default_sha=SHA))
    submit(client, path, body)

    def changed(*args, **kwargs):
        with transaction() as db:
            db.get(CodeGraphRepository, 22).enabled = False
        return {"id": 22}

    monkeypatch.setattr(github, "authorize_repo", changed)
    assert client.get(path).status_code == 404
    assert client.get(ROOT).json() == []


def test_file_policy_change_during_predispatch_check_withholds_evidence(chat_api, client, monkeypatch):
    path, body, _, calls = chat_api
    turn = submit(client, path, body)
    checks = 0

    def changed(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks == 2:  # first worker read, then the permission check just before HTTP dispatch
            with transaction() as db:
                repo = db.get(Repository, 22)
                repo.settings = {**repo.settings, "exclusions": "app.py"}
        return {"id": 22}

    monkeypatch.setattr(github, "authorize_repo", changed)
    jobs.execute_job(turn)
    assert checks == 2 and not calls
    with transaction() as db:
        assert db.get(Job, turn).status == "failed"


def test_chat_belongs_to_its_actor_and_repository(chat_api, client, monkeypatch):
    from fastapi.testclient import TestClient

    from code_mortis.core.security import digest
    from code_mortis.main import app
    from code_mortis.models import LoginSession, Membership

    path, body, _, _ = chat_api
    turn = submit(client, path, body)
    chat_id = path.rsplit("/", 1)[-1]
    with transaction() as db:
        db.add_all([User(id=8, login="member", role="member"), Membership(github_id=8, login="member", role="member"),
                    Repository(id=23, installation_id=10, full_name="team/other", connection_id="connection", enabled=True)])
        db.flush()
        db.add(LoginSession(token_hash=digest("other-session"), user_id=8, csrf="other", expires_at=now() + timedelta(days=1)))
    monkeypatch.setattr(github, "authorize_repo", lambda db, actor, name, *args, **kwargs: {
        "id": 23 if name == "team/other" else 22, "default_branch": "main", "permissions": {"pull": True}})
    events, stop = f"{path}/turns/{turn}/events", f"{path}/turns/{turn}/cancel"
    with TestClient(app) as other:
        other.cookies.set("cm_session", "other-session")
        other.headers["x-csrf-token"] = "other"
        assert other.get(path).status_code == 404
        assert other.get(events).status_code == 404
        assert other.post(stop).status_code == 404
        assert other.post(path + "/turns", json={**body, "request_id": str(uuid4())}).status_code == 404
        assert other.patch(path, json={"title": "Taken"}).status_code == 404
        assert other.delete(path).status_code == 404
        assert other.get("/api/v1/repositories/22/chat-artifacts").json()["items"] == []
        assert other.get("/api/v1/repositories/22/chat-search", params={"query": "Plan"}).json()["items"] == []
    elsewhere = f"/api/v1/repositories/23/chats/{chat_id}"
    assert client.get(elsewhere).status_code == 404
    assert client.get(f"{elsewhere}/turns/{turn}/events").status_code == 404
    assert client.post(f"{elsewhere}/turns/{turn}/cancel").status_code == 404
    assert client.post(elsewhere + "/turns", json={**body, "request_id": str(uuid4())}).status_code == 404
    assert client.get(events, headers={"Authorization": "Bearer other"}).status_code == 401
    with transaction() as db:
        assert db.get(Job, turn).status == "queued"
        assert db.scalar(select(func.count()).select_from(RepositoryChatTurn)) == 1


def test_question_limit_defaults_and_has_a_hard_request_limit(chat_api, client):
    path, body, _, _ = chat_api
    assert client.post(path + "/turns", json={**body, "question": "x" * 50001}).status_code == 422
    with transaction() as db:
        db.get(Repository, 22).chat_settings = {"max_question_chars": None}
    assert client.post(path + "/turns", json={**body, "question": "x" * 100001}).status_code == 422
    turn = submit(client, path, {**body, "question": "x" * 50001})
    with transaction() as db:
        limits = db.get(Job, turn).payload["limits"]
    assert limits["max_question_chars"] is None
    assert (limits["token_budget"], limits["timeout_seconds"], limits["max_active_turns"], limits["max_evidence_bytes"]) == (
        1000000, 1800, 5, 600000)
    assert limits["max_files"] is None and limits["max_turns"] is None


def test_saved_chat_withholds_a_credential_recorded_after_the_answer(chat_api, client):
    from code_mortis.models import SecurityFinding, SecurityScan
    from code_mortis.security_scans.engine import secure_digest

    path, body, _, _ = chat_api
    secret, rule = "opaque later credential 9f2e1", "fixture-rule"
    turn = submit(client, path, {**body, "question": "Where is " + secret + " used?"})
    jobs.execute_job(turn)
    with transaction() as db:
        saved = db.get(RepositoryChatTurn, turn)
        saved.answer = {**saved.answer, "message": "It is " + secret + " [source-1]."}
        saved.sources = [{**saved.sources[0], "label": "config " + secret}]
    shown = json.dumps(client.get(path).json())
    assert secret in shown
    with transaction() as db:
        db.add(SecurityScan(id="later-scan", repository_id=22, actor_id=7, request_key="later-scan",
                            branch="main", head_sha=SHA, config={}, status="completed"))
        db.flush()
        db.add(SecurityFinding(repository_id=22, fingerprint="d" * 64, kind="secret", severity="high", title="Credential",
                               path="config", first_scan_id="later-scan", last_scan_id="later-scan",
                               evidence={"identity": secure_digest(f"{rule}\0{secret}"),
                                         "match_bytes": len(secret.encode()), "rule_id": rule}))
    chat = client.get(path).json()
    assert secret not in json.dumps(chat)
    assert "[redacted]" in chat["turns"][0]["answer"]["message"] and "[redacted]" in chat["turns"][0]["question"]
    assert "[redacted]" in chat["turns"][0]["sources"][0]["label"]
    assert secret not in json.dumps(client.get(ROOT).json())


def test_upgrade_turns_chat_off_for_existing_repositories_only(seed):
    from alembic import command
    from alembic.config import Config

    from code_mortis.repository_chat import service
    from code_mortis.schemas.common import ChatSettings

    with transaction() as db:
        db.add(Repository(id=23, installation_id=10, full_name="team/tuned", chat_settings={"max_turns": 3}))
    config = Config("alembic.ini")
    try:
        command.downgrade(config, "20261128_chat_settings")
    finally:
        command.upgrade(config, "head")
    with transaction() as db:
        db.add(Repository(id=24, installation_id=10, full_name="team/new"))
        db.flush()
        assert db.get(Repository, 22).chat_settings == {"enabled": False}
        assert db.get(Repository, 23).chat_settings == {"max_turns": 3}
        assert db.get(Repository, 24).chat_settings == {}
        with pytest.raises(HTTPException):
            service.require_enabled(db.get(Repository, 22))
        service.require_enabled(db.get(Repository, 24))
    assert ChatSettings().enabled and ChatSettings().max_files is None and ChatSettings().max_question_chars == 50000


def test_dispatch_shares_chat_slots_across_repositories(seed, monkeypatch):
    start = now() - timedelta(minutes=10)
    with transaction() as db:
        for index in range(2):
            db.add(Job(id=f"busy-{index}", kind="repository_chat", payload={"repository_id": 1}, status="running",
                       lease_until=now() + timedelta(minutes=5)))
        rows = [("wait-1", 1), ("first-2", 2), ("second-2", 2), ("third-2", 2), ("wait-3", 3)]
        for index, (job_id, repository_id) in enumerate(rows):
            db.add(Job(id=job_id, kind="repository_chat", payload={"repository_id": repository_id},
                       available_at=start + timedelta(seconds=index)))
        db.add(Job(id="summary", kind="generate_summary", payload={}, available_at=start))
    sent = []
    monkeypatch.setattr(jobs.execute_job, "apply_async", lambda **kw: sent.append((kw["args"][0], kw["queue"])))
    jobs.dispatch()
    # Repository 1 is full, repository 2 takes its two slots, and the worker then has no free slot for repository 3.
    assert sorted(sent) == [("first-2", "chat"), ("second-2", "chat"), ("summary", "summaries")]
    sent.clear()
    jobs.dispatch()
    assert sent == []
    with transaction() as db:
        db.get(Job, "busy-0").status = "done"
        db.get(Job, "first-2").status = "done"
    jobs.dispatch()
    assert sorted(sent) == [("third-2", "chat"), ("wait-1", "chat")]


def test_chats_can_be_renamed_searched_and_deleted(chat_api, client, monkeypatch):
    from code_mortis.api.routers import repository_chat as routes

    path, body, _, _ = chat_api
    chat_id = path.rsplit("/", 1)[-1]
    turn = submit(client, path, {**body, "question": "Why does 100%_done fail with hunter2?"})
    assert client.patch(path, json={"title": "  "}).status_code == 422
    renamed = client.patch(path, json={"title": "  Release notes  "})
    assert renamed.status_code == 200 and renamed.json()["title"] == "Release notes"
    # Title and question both match; LIKE wildcards are literal.
    search = "/api/v1/repositories/22/chat-search"

    def found(query):
        return [row["id"] for row in client.get(search, params={"query": query}).json()["items"]]

    assert found("release") == [chat_id]
    assert found("100%_done") == [chat_id]
    assert found("100%Xdone") == []
    assert client.get(search).status_code == 422
    # A credential configured after the message is masked on read and cannot be found by search.
    monkeypatch.setattr(routes, "source_redactor", lambda *args: lambda text: text.replace("hunter2", "[REDACTED]"))
    assert found("hunter2") == []

    assert client.delete(path).status_code == 204
    with transaction() as db:
        job = db.get(Job, turn)
        assert job.status == "cancelled" and job.error == "The chat was deleted."
        assert db.get(RepositoryChat, chat_id) is None
        assert db.get(RepositoryChatTurn, turn) is None
    assert client.get(path).status_code == 404
    assert client.delete(path).status_code == 404
    assert client.get(ROOT).json() == []


def test_file_policy_change_locks_a_chat_until_the_policy_returns(chat_api, client):
    path, body, _, _ = chat_api
    chat_id = path.rsplit("/", 1)[-1]
    turn = submit(client, path, {**body, "question": "Explain the retry flow"})
    jobs.execute_job(turn)
    assert client.patch(path, json={"title": "Release notes"}).status_code == 200

    def found(query):
        items = client.get("/api/v1/repositories/22/chat-search", params={"query": query}).json()["items"]
        return [(row["id"], row["locked"]) for row in items]

    def exclude(value):
        with transaction() as db:
            repo = db.get(Repository, 22)
            repo.settings = {**repo.settings, "exclusions": value}

    assert found("retry flow") == found("release") == [(chat_id, False)]
    exclude("app.py")
    listed = client.get(ROOT).json()
    assert [(row["id"], row["title"], row["locked"]) for row in listed] == [(chat_id, "Release notes", True)]
    # Only the title of a locked chat is available: its messages can quote files that are now excluded.
    assert found("release") == [(chat_id, True)]
    assert found("retry flow") == []
    assert client.get(path).status_code == 404
    assert client.get(path + "/revision").status_code == 404
    assert client.get(f"{path}/turns/{turn}/events").status_code == 404
    assert client.patch(path, json={"title": "Other"}).status_code == 404
    assert client.post(path + "/turns", json={**body, "request_id": str(uuid4())}).status_code == 404
    assert client.get("/api/v1/repositories/22/chat-artifacts").json()["items"] == []

    exclude("")
    assert client.get(ROOT).json()[0]["locked"] is False
    assert client.get(path).json()["turns"][0]["status"] == "done"
    exclude("app.py")
    assert client.delete(path).status_code == 204
    assert client.get(ROOT).json() == []


def test_artifacts_page_lists_saved_artifacts_of_visible_chats(chat_api, client):
    path, body, _, _ = chat_api
    artifacts = "/api/v1/repositories/22/chat-artifacts"
    queued = submit(client, f"{ROOT}/{uuid4()}", {**body, "request_id": str(uuid4())})
    turn = submit(client, path, body)
    jobs.execute_job(turn)
    page = client.get(artifacts).json()
    chat_id = path.rsplit("/", 1)[-1]
    assert (page["total"], page["page"], page["page_size"]) == (1, 1, 25)
    assert [(item["id"], item["chat_id"], item["turn_id"], item["index"], item["kind"]) for item in page["items"]] == [
        (f"{turn}-0", chat_id, turn, 0, "plan")]
    assert page["items"][0]["name"].endswith(".md") and "content" not in page["items"][0]
    assert queued not in json.dumps(page)
    assert client.get(artifacts, params={"kind": "chart"}).json() == {"items": [], "total": 0, "page": 1, "page_size": 25}
    assert client.get(artifacts, params={"page": 0}).status_code == 422
    assert client.get(artifacts, params={"kind": "other"}).status_code == 422
    with transaction() as db:
        saved = db.get(RepositoryChatTurn, turn)
        saved.answer = {**saved.answer, "artifacts": [{"kind": "rules", "title": "Proposed rules", "rules": [RULE]}]}
    assert [(item["kind"], item["name"]) for item in client.get(artifacts, params={"kind": "rules"}).json()["items"]] == [
        ("rules", "Proposed rules")]
    # A file policy change locks older chats and hides their artifacts.
    with transaction() as db:
        db.get(RepositoryChat, chat_id).policy_digest = "0" * 64
    assert client.get(artifacts).json()["items"] == []


def test_revision_reports_the_head_a_new_chat_would_use(chat_api, client, monkeypatch):
    path, body, _, _ = chat_api
    submit(client, path, body)
    assert client.get(path + "/revision").json() == {"pinned_sha": SHA, "latest_sha": SHA}
    monkeypatch.setattr(graphs, "default_head", lambda repo, remote, **kwargs: BRANCH_SHA)
    assert client.get(path + "/revision").json()["latest_sha"] == BRANCH_SHA

    def unavailable(*args, **kwargs):
        raise github.GitHubError(502, "GitHub is unavailable.")

    monkeypatch.setattr(graphs, "default_head", unavailable)
    assert client.get(path + "/revision").json() == {"pinned_sha": SHA, "latest_sha": None}
    assert client.get(f"{ROOT}/{uuid4()}/revision").status_code == 404


def test_pull_request_chat_pins_the_pr_head_and_rechecks_the_pr(chat_api, client):
    from code_mortis.models import PullRequest

    path, body, state, _ = chat_api
    pr_body = {**body, "output": "auto", "question": "What changed?", "pull_request_id": "pr"}
    assert client.post(f"{ROOT}/{uuid4()}/turns", json={**pr_body, "pull_request_id": "missing"}).status_code == 404
    assert client.post(path + "/turns", json={**pr_body, "branch": "fix/retries"}).status_code == 422
    state["evidence_kinds"] = ["code"]
    turn = submit(client, path, pr_body)
    with transaction() as db:
        chat = db.get(RepositoryChat, path.rsplit("/", 1)[-1])
        assert (chat.commit_sha, chat.base_sha, chat.pr_id, chat.pull_number, chat.branch) == (
            "a" * 40, "b" * 40, "pr", 3, None)
    jobs.execute_job(turn)
    assert "diff" in state["lookups"][-1][1]["kinds"]
    saved = client.get(path).json()
    assert saved["pull_number"] == 3 and saved["branch"] is None
    assert client.get(ROOT).json()[0]["pull_number"] == 3
    assert client.get(path + "/revision").json() == {"pinned_sha": "a" * 40, "latest_sha": "a" * 40}

    later = {**body, "output": "auto", "question": "And the tests?", "request_id": str(uuid4())}
    assert client.post(path + "/turns", json={**later, "branch": "other"}).status_code == 409
    with transaction() as db:
        db.get(PullRequest, "pr").head_sha = BRANCH_SHA
    assert client.get(path + "/revision").json()["latest_sha"] == BRANCH_SHA
    with transaction() as db:
        db.get(PullRequest, "pr").ignored = True
    assert client.post(path + "/turns", json=later).status_code == 404
    assert client.get(path + "/revision").json()["latest_sha"] is None


def test_branch_chat_compares_the_branch_head_with_the_default_head(chat_api, client, monkeypatch):
    path, body, _, _ = chat_api
    requests = []

    def request(method, url, token, **kwargs):
        requests.append(url)
        if url.endswith("/branches?per_page=100"):
            return [{"name": "main"}, {"name": "fix/retries"}, {"name": "-bad"}, {"name": "leak-hunter2"}, {}]
        if url.endswith("/branches/fix%2Fretries"):
            return {"commit": {"sha": BRANCH_SHA}}
        if url.endswith("/branches/odd"):
            return {"commit": "not-an-object"}
        raise github.GitHubError(404, "Not Found")

    monkeypatch.setattr(github, "request", request)
    monkeypatch.setattr(github, "repository_read_token", lambda *args, **kwargs: "read-token")
    from code_mortis.api.routers import repository_chat as routes
    monkeypatch.setattr(routes, "source_redactor", lambda *args: lambda text: text.replace("hunter2", "[REDACTED]"))
    assert client.get("/api/v1/repositories/22/chat-branches").json() == ["fix/retries"]

    branch_body = {**body, "output": "auto", "question": "What changed?"}
    assert client.post(path + "/turns", json={**branch_body, "branch": "main"}).status_code == 422
    assert client.post(path + "/turns", json={**branch_body, "branch": "gone"}).status_code == 404
    assert client.post(path + "/turns", json={**branch_body, "branch": "-x"}).status_code == 422
    assert client.post(path + "/turns", json={**branch_body, "branch": "odd"}).status_code == 422
    submit(client, path, {**branch_body, "branch": "fix/retries"})
    with transaction() as db:
        chat = db.get(RepositoryChat, path.rsplit("/", 1)[-1])
        assert (chat.commit_sha, chat.base_sha, chat.branch, chat.pull_number) == (BRANCH_SHA, SHA, "fix/retries", None)
    assert client.get(path).json()["branch"] == "fix/retries"
    assert client.get(path + "/revision").json() == {"pinned_sha": BRANCH_SHA, "latest_sha": BRANCH_SHA}


def test_search_reads_past_masked_matches_and_reports_the_next_offset(chat_api, client, monkeypatch):
    from code_mortis.api.routers import repository_chat as routes
    from code_mortis.repository_chat import service

    with transaction() as db:
        digest = service.policy(db.get(Repository, 22))
        older = now() - timedelta(days=1)
        db.add(RepositoryChat(id=str(uuid4()), repository_id=22, actor_id=7, title="Rotate the deploy key", commit_sha=SHA,
                              graph_enabled=False, policy_digest=digest, created_at=older))
        db.add_all(RepositoryChat(id=str(uuid4()), repository_id=22, actor_id=7, title=f"key hunter2 {index}",
                                  commit_sha=SHA, graph_enabled=False, policy_digest=digest) for index in range(30))
    monkeypatch.setattr(routes, "source_redactor", lambda *args: lambda text: text.replace("hunter2", "[REDACTED]"))
    page = client.get("/api/v1/repositories/22/chat-search", params={"query": "deploy"}).json()
    assert [row["title"] for row in page["items"]] == ["Rotate the deploy key"] and page["next_offset"] is None
    first = client.get("/api/v1/repositories/22/chat-search", params={"query": "key"}).json()
    assert len(first["items"]) == 25 and first["next_offset"] == 25
    rest = client.get("/api/v1/repositories/22/chat-search", params={"query": "key", "offset": 25}).json()
    assert len(rest["items"]) == 6 and rest["next_offset"] is None


def test_search_keeps_unread_rows_of_a_short_batch_after_a_full_page(chat_api, client, monkeypatch):
    from code_mortis.api.routers import repository_chat as routes
    from code_mortis.repository_chat import service

    titles = ["secret-ab"] + [f"ab {index}" for index in range(32)]
    with transaction() as db:
        digest, start = service.policy(db.get(Repository, 22)), now()
        db.add_all(RepositoryChat(id=str(uuid4()), repository_id=22, actor_id=7, title=title, commit_sha=SHA,
                                  graph_enabled=False, policy_digest=digest, created_at=start - timedelta(seconds=index))
                   for index, title in enumerate(titles))
    monkeypatch.setattr(routes, "source_redactor", lambda *args: lambda text: text.replace("secret-ab", "[REDACTED]"))
    url = "/api/v1/repositories/22/chat-search"
    first = client.get(url, params={"query": "ab"}).json()
    assert len(first["items"]) == 25 and first["next_offset"] == 26
    rest = client.get(url, params={"query": "ab", "offset": 26}).json()
    assert [row["title"] for row in rest["items"]] == [f"ab {index}" for index in range(25, 32)] and rest["next_offset"] is None


def test_scope_input_rejects_invalid_branches_and_foreign_pull_requests(chat_api, client):
    from code_mortis.models import PullRequest

    path, body, _, _ = chat_api
    with transaction() as db:
        db.add(Repository(id=23, installation_id=10, full_name="team/other", connection_id="connection", enabled=True))
        db.flush()
        db.add(PullRequest(id="foreign", repository_id=23, number=9, title="Elsewhere", author="owner", url="u",
                           head_sha="c" * 40, base_sha="d" * 40))
    scoped = {**body, "output": "auto", "question": "What changed?"}
    for name in (".", "..", "a..b", "x.lock", "a@{1}", "/a", "a/", "a//b", ".hidden"):
        assert client.post(path + "/turns", json={**scoped, "branch": name}).status_code == 422, name
    assert client.post(path + "/turns", json={**scoped, "pull_request_id": "foreign"}).status_code == 404


def test_ignoring_the_pull_request_stops_its_turn_and_keeps_replays(chat_api, client):
    from code_mortis.models import PullRequest

    path, body, _, _ = chat_api
    pr_body = {**body, "output": "auto", "question": "What changed?", "pull_request_id": "pr"}
    turn = submit(client, path, pr_body)
    with transaction() as db:
        db.get(PullRequest, "pr").ignored = True
    jobs.execute_job(turn)
    with transaction() as db:
        assert db.get(Job, turn).status != "done"
        assert db.get(RepositoryChatTurn, turn).answer is None
    # A retry of the saved message returns it; a new message is refused.
    assert client.post(path + "/turns", json=pr_body).json()["id"] == turn
    assert client.post(path + "/turns", json={**pr_body, "request_id": str(uuid4())}).status_code == 404


def test_first_answer_names_the_chat_until_the_user_renames_it(chat_api, client, monkeypatch):
    from code_mortis.api.routers import repository_chat as routes
    from code_mortis.repository_chat import worker

    path, body, state, _ = chat_api
    state["title"] = "Search endpoint for hunter2 rows"
    monkeypatch.setattr(worker, "source_redactor", lambda *args: lambda text: text.replace("hunter2", "[REDACTED]"))
    monkeypatch.setattr(routes, "source_redactor", lambda *args: lambda text: text)
    first = submit(client, path, {**body, "output": "auto", "question": "How would I add search to this app?"})
    jobs.execute_job(first)
    assert client.get(path).json()["title"] == "Search endpoint for [REDACTED] rows"

    # Later answers do not rename a chat that already has a generated or chosen title.
    state["title"] = "Something else"
    second = submit(client, path, {**body, "output": "auto", "question": "And tests?", "request_id": str(uuid4())})
    jobs.execute_job(second)
    assert client.get(path).json()["title"] == "Search endpoint for [REDACTED] rows"

    other = f"{ROOT}/{uuid4()}"
    third = submit(client, other, {**body, "output": "auto", "question": "Explain the queue", "request_id": str(uuid4())})
    assert client.patch(other, json={"title": "My queue notes"}).status_code == 200
    jobs.execute_job(third)
    assert client.get(other).json()["title"] == "My queue notes"


def test_artifacts_are_paged_one_artifact_at_a_time(chat_api, client):
    from code_mortis.repository_chat import service

    with transaction() as db:
        digest = service.policy(db.get(Repository, 22))
        chat_id = str(uuid4())
        db.add(RepositoryChat(id=chat_id, repository_id=22, actor_id=7, title="Charts", commit_sha=SHA,
                              graph_enabled=False, policy_digest=digest))
        for index in range(14):
            job = Job(kind="repository_chat", status="done", payload={})
            db.add(job)
            db.flush()
            chart = {"kind": "chart", "title": f"Chart {index}", "unit": "Runs", "points": [{"label": "A", "value": 1}]}
            db.add(RepositoryChatTurn(job_id=job.id, chat_id=chat_id, request_id=str(uuid4()), question="q", output="auto",
                                      answer={"message": "m", "citations": [], "questions": [], "artifacts": [
                                          chart, {"kind": "file", "filename": f"f{index}.txt", "content": "x"},
                                          # Malformed saved elements are skipped, not a failed page.
                                          *(["junk", None, {"title": "no kind"}, {"kind": "video"}] if index == 0 else [])]},
                                      sources=[], created_at=now() + timedelta(seconds=index)))
    url = "/api/v1/repositories/22/chat-artifacts"
    first = client.get(url).json()
    assert first["total"] == 28 and len(first["items"]) == 25
    assert [item["name"] for item in first["items"][:2]] == ["Chart 13", "f13.txt"]
    last = client.get(url, params={"page": 2}).json()
    assert [item["name"] for item in last["items"]] == ["f1.txt", "Chart 0", "f0.txt"]
    charts = client.get(url, params={"kind": "chart", "page": 1}).json()
    assert charts["total"] == 14 and {item["kind"] for item in charts["items"]} == {"chart"}


def test_actions_resolve_their_target_from_evidence_and_answers_keep_suggestions(chat_api, client):
    path, body, state, calls = chat_api
    review = {"kind": "action", "action": "start_review", "title": "Review PR #3", "target": None, "status": None,
              "rationale": "This pull request has no review yet.",
              "resolved": {"pull_request_id": "forged", "pull_number": 99, "finding_id": None, "finding_kind": None,
                           "record_id": None, "label": "Forged", "path": None, "severity": None}}
    state.update(suggestions=["Which files changed?"], repair_artifact=review, first_artifact={
        **review, "action": "set_finding_status", "target": "source-1", "status": "dismissed"})
    question = {**body, "output": "auto", "question": "Start a review of this pull request", "pull_request_id": "pr"}
    jobs.execute_job(submit(client, path, question))
    turn = client.get(path).json()["turns"][0]
    assert turn["status"] == "done", turn["error"]
    action, = turn["answer"]["artifacts"]
    assert action["resolved"] == {"pull_request_id": "pr", "pull_number": 3, "finding_id": None,
                                  "finding_kind": None, "record_id": None, "label": None, "path": None, "severity": None}
    assert turn["answer"]["suggestions"] == ["Which files changed?"]
    # The code source cannot be a finding, so the first answer was repaired.
    assert len(calls) == 3 and "validation_feedback" in provider_context(calls)
    assert client.get("/api/v1/repositories/22/chat-artifacts").json()["total"] == 0


def test_action_targets_come_only_from_matching_evidence():
    from code_mortis.repository_chat.worker import action_target
    from code_mortis.reviews.verification import ResultValidationError
    from code_mortis.schemas.repository_chat import ChatAction

    evidence = {"source-1": {"kind": "scan", "finding_id": "f", "record_id": "scan", "label": "Open redirect",
                             "path": "api.py", "severity": "high"},
                "source-2": {"kind": "review", "pr_id": "pr", "pull_request": 3},
                "source-3": {"kind": "code", "path": "app.py"}}

    def action(**fields):
        return ChatAction(kind="action", title="Act", rationale="Because.", **fields)

    triage = action_target(action(action="set_finding_status", target="source-1", status="false_positive"), evidence, None)
    assert (triage.finding_id, triage.finding_kind, triage.record_id) == ("f", "scan", "scan")
    assert (triage.label, triage.path, triage.severity) == ("Open redirect", "api.py", "high")
    assert action_target(action(action="start_review", target="source-2"), evidence, None).pull_request_id == "pr"
    assert action_target(action(action="start_scan"), evidence, None).model_dump(exclude_none=True) == {}
    # A pull request chat changes only its own pull request's review findings.
    evidence["source-4"] = {"kind": "review", "finding_id": "r", "record_id": "run", "pull_request": 9}
    with pytest.raises(ResultValidationError):
        action_target(action(action="set_finding_status", target="source-4", status="dismissed"), evidence, {"id": "pr", "number": 3})
    assert action_target(action(action="set_finding_status", target="source-4", status="dismissed"), evidence,
                         {"id": "pr-9", "number": 9}).finding_id == "r"
    for invalid in (action(action="set_finding_status", target="source-1", status="dismissed"),
                    action(action="set_finding_status", target="source-3", status="open"),
                    action(action="start_review", target="source-3"), action(action="start_review")):
        with pytest.raises(ResultValidationError):
            action_target(invalid, evidence, None)
    with pytest.raises(ValueError):
        action(action="start_scan", target="source-1")
    with pytest.raises(ValueError):
        action(action="start_review", status="open")
