"""Pure tests for the evidence contract and exported plans."""

import pytest
from pydantic import ValidationError

from code_mortis.repository_chat import planning
from code_mortis.repository_chat.worker import validate_answer
from code_mortis.reviews.verification import ResultValidationError
from code_mortis.schemas.repository_chat import ChatAnswer, ChatQuestion, ChatSource

REVISION = "a" * 40
TURN = "12ab34cd-01ab-4900-9abc-1234567890ab"


def code(identity, path, symbol):
    source = ChatSource(id=identity, label=path, kind="code", path=path, revision=REVISION, line=18)
    return {identity: {**source.model_dump(), "definitions": [{"name": symbol}]}}, [source]


def feature():
    return planning.FeaturePlan.model_validate({
        "title": "Consistent search",
        "goal": "Return repository-scoped search results.",
        "out_of_scope": ["A public search API."],
        "current_behavior": [{"summary": "The handler is registered at startup.", "citations": ["source-1"]}],
        "decisions": ["Use the existing repository permission check."],
        "interfaces": ["Add a repository-scoped search route."],
        "steps": [{"title": "Integrate search", "action": "Update the router and use the repository loader.",
                   "files": [{"path": "web/router.py", "change": "existing", "symbol": "register_search",
                              "source_id": "source-1"},
                             {"path": "tests/test_search.py", "change": "new", "symbol": None, "source_id": None}]}],
        "rollout": ["Publish the new route behind the existing feature switch."],
        "verification": [{"check": "Test search as a repository member", "expected": "Return only that repository."}],
        "acceptance": ["Search never returns rows from a different repository."],
        "assumptions": ["Existing search tables can support the query."],
    })


def test_plan_contains_verified_changes_and_validation():
    records, sources = code("source-1", "web/router.py", "register_search")
    doc, cited = planning.draft(feature(), records, sources, REVISION, TURN)
    assert cited == {"source-1"}
    assert doc.filename == "consistent-search-12ab34cd.md"
    assert f"Repository revision `{REVISION}`" in doc.content
    assert "Update `web/router.py` in `register_search` [source-1]" in doc.content
    assert "Add (proposed) `tests/test_search.py`" in doc.content
    assert "Expected result: Return only that repository." in doc.content
    assert "## Acceptance criteria" in doc.content and "line 18" in doc.content


@pytest.mark.parametrize("problem", ["path", "symbol", "source", "excluded_new_path"])
def test_plan_rejects_unsupported_existing_paths_and_symbols(problem):
    plan = feature()
    records, sources = code("source-1", "web/router.py", "register_search")
    file = plan.steps[0].files[0]
    policy = None
    if problem == "path":
        file.path = "web/invented.py"
    elif problem == "symbol":
        file.symbol = "invented_handler"
    elif problem == "source":
        plan.current_behavior[0].citations = ["source-9"]
    else:
        policy = {"exclusions": ["tests/**"]}
    with pytest.raises(ResultValidationError):
        planning.draft(plan, records, sources, REVISION, TURN, policy)


def test_lookup_merges_and_rekeys_new_evidence_without_duplicate_citations():
    first = code("source-1", "web/router.py", "register_search")
    records, refs = planning.merge_evidence(first, first)
    assert list(records) == [refs[0].id] == ["source-1"]
    extra = code("source-1", "tests/test_existing.py", "check_search")
    records, refs = planning.merge_evidence(first, extra)
    assert list(records) == [ref.id for ref in refs] == ["source-1", "source-2"]
    assert records["source-2"]["id"] == "source-2"
    assert records["source-2"]["path"] == "tests/test_existing.py"


def test_clarification_supports_free_form_and_preserves_old_chat_answers():
    old_reply = ChatAnswer.model_validate({"message": "Example", "citations": [], "artifacts": []})
    assert old_reply.questions == []
    assert ChatQuestion(prompt="How long should results be retained?", options=[]).recommended_index is None
    with pytest.raises(ValidationError):
        ChatQuestion(prompt="How long?", options=[], recommended_index=0)


def test_known_inline_citation_is_linked_even_when_the_model_omits_its_list_entry():
    reply = {"message": "See the definition [source-2].", "citations": ["source-1"], "artifacts": []}
    result = validate_answer(reply, {"evidence": {"source-1": {}, "source-2": {}}})
    assert result["citations"] == ["source-1", "source-2"]
    with pytest.raises(ResultValidationError):
        validate_answer(reply, {"evidence": {"source-1": {}}})


def test_clarification_uses_original_search_intent():
    history = [{"questions": [{}], "planning": True, "question": "Plan retention changes for web/cache.py"}]
    assert planning.wants_plan("auto", "Keep it for 30 days", history)
    assert "web/cache.py" in planning.retrieval_question("Keep it for 30 days", history)
    assert planning.named_plans("Revise `consistent-search-12ab34cd.md`")
    assert planning.wants_plan("auto", "Revise consistent-search-12ab34cd.md", [])
    assert planning.wants_plan("plan", "Add favorites for search results", [])
    assert not planning.wants_plan("auto", "Explain the pricing plan", [])


@pytest.mark.parametrize(("question", "expected"), [
    ("Create a downloadable Markdown quickstart for a contributor.", "file"),
    ("Draw a Mermaid diagram of the workflow.", "diagram"),
    ("¿Cómo funciona el gráfico?", "auto"),
    ("Crea un gráfico de los hallazgos.", "chart"),
    ("Create a Markdown parser for the frontend.", "auto"),
    ("Create a file watcher for this service.", "auto"),
    ("Write a Markdown implementation plan.", "plan"),
])
def test_requested_artifact_format_is_distinct_from_its_subject(question, expected):
    assert planning.requested_output("auto", question) == expected
    assert planning.requested_output("file", question) == "file"
