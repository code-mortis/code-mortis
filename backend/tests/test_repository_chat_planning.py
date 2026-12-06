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


RULES_CHAT = [{"artifacts": [{"kind": "file", "filename": "a.md"}]}, {"artifacts": []}, {"artifacts": [{"kind": "rules", "title": "R"}]}]


@pytest.mark.parametrize(("question", "history", "expected"), [
    ("Propose review rules for this repository.", [], "rules"),
    ("dame las reglas", [], "rules"),
    ("Which rules do you recommend?", [], "rules"),
    ("How are review rules applied?", [], "auto"),
    ("List the rules", [], "auto"),
    ("Review the custom rules I have on this repo", [], "rules"),
    ("Delete rule 2", [], "rules"),
    ("Merge the duplicated rules", [], "rules"),
    ("revisa mis reglas", [], "rules"),
    ("Evaluate the rules on this chat", [], "rules"),
    # Code questions that mention a rule keep their normal answer.
    ("Fix the firewall rule bug", [], "auto"),
    ("Remove the deprecated validation rules from parser.py", [], "auto"),
    ("How do I apply this rule to tests?", [], "auto"),
    ("Corrige la regla de validacion en app.py", [], "auto"),
    ("fix our firewall rules in nginx.conf", [], "auto"),
    ("create validation rules for the signup form", [], "auto"),
    ("write a parser for the rules file", [], "auto"),
    ("remove these eslint rules that fail", [], "auto"),
    ("review the rules engine module", [], "auto"),
    ("Suggest a few rules", [], "rules"),
    ("clean up my rules", [], "rules"),
    ("Propose custom review rules for this repository", [], "rules"),
    ("Suggest a set of rules for the API", [], "rules"),
    ("Remove those two rules", [], "rules"),
    ("Fix the rules in nginx.conf", [], "auto"),
    ("Remove all rules from the firewall config", [], "auto"),
    ("Generate the rules for eslint", [], "auto"),
    ("What rules engine do you recommend?", [], "auto"),
    ("Suggest review rules, e.g. for error handling", [], "rules"),
    ("Propose review rules, i.e. checks for migrations", [], "rules"),
    ("damelo actualizado en el artefacto para agregarlos", RULES_CHAT, "rules"),
    ("the rules with the buttons, give me these 3", RULES_CHAT, "rules"),
    ("Explain rule 3", RULES_CHAT, "auto"),
    ("Create a plan to implement these rules", RULES_CHAT, "plan"),
    ("Plan how to implement these rules", RULES_CHAT, "plan"),
    ("haz un plan para estas reglas", RULES_CHAT, "plan"),
    # Only the newest saved artifacts count: an older rule set does not capture a later artifact.
    ("Update the artifact", [*RULES_CHAT, {"artifacts": [{"kind": "diagram", "title": "D"}]}], "auto"),
])
def test_rules_requests_and_followups_select_rules_output(question, history, expected):
    output = planning.requested_output("auto", question, history)
    assert ("plan" if planning.wants_plan(output, question, history) else output) == expected


def test_replayed_rule_files_stay_valid_without_new_evidence():
    rule = {"name": "Check", "instructions": "Check it.", "glob": "", "files": ["old.py"], "globs": [], "active": True,
            "rationale": "It matters.", "citations": ["source-1"]}
    reply = {"message": "Here.", "citations": [], "artifacts": [{"kind": "rules", "title": "Rules", "rules": [rule]}]}
    context = {"evidence": {"source-1": {"path": "app.py"}}}
    with pytest.raises(ResultValidationError):
        validate_answer(reply, context)
    context["recent_history"] = [{"saved_artifact": {"kind": "rules", "title": "Rules", "rules": [rule]}}]
    assert validate_answer(reply, context)["citations"] == ["source-1"]
    # The new rule of a replayed edit was also checked against the evidence of its own turn.
    edited = {key: value for key, value in rule.items() if key not in {"rationale", "citations"}}
    context["recent_history"] = [{"saved_artifact": {"kind": "rules", "title": "Rules", "rules": [], "changes": [
        {"operation": "edit", "rule": edited, "rationale": "It matters.", "citations": ["source-1"]}]}}]
    assert validate_answer(reply, context)["citations"] == ["source-1"]


def test_rule_changes_target_saved_rules_and_copy_them_from_evidence():
    saved = {"kind": "rule", "label": "Custom review rule 1: Old", "name": "Old", "instructions": "Check old.",
             "globs": ["a/*.py"], "files": ["a/x.py"], "active": True, "position": 1, "rule_id": "r-1"}
    context = {"evidence": {"source-1": {"kind": "code", "path": "app.py"}, "source-2": saved}}
    new = {"name": "Old", "instructions": "Check old and new.", "glob": "", "files": ["a/x.py"], "globs": [], "active": True}
    edit = {"operation": "edit", "target": "source-2", "rule": new, "rationale": "Merge.", "citations": ["source-1"], "saved": None}
    copy = {"name": "Old", "instructions": "Check old.", "globs": ["a/*.py"], "files": ["a/x.py"], "rule_id": "r-1"}

    def reply(*changes):
        return {"message": "Here.", "citations": [], "artifacts": [{"kind": "rules", "title": "T", "rules": [], "changes": list(changes)}]}

    result = validate_answer(reply(edit), context)
    # The server fills its copy of the target; a repeated change keeps the copy only if it names the same rule.
    assert result["artifacts"][0]["changes"][0]["saved"] == copy and result["citations"] == ["source-1"]
    assert validate_answer(reply({**edit, "saved": copy}), context)["artifacts"][0]["changes"][0]["saved"] == copy
    # A change repeated from an answer saved before rule IDs still names the same rule.
    legacy = {key: value for key, value in copy.items() if key != "rule_id"}
    assert validate_answer(reply({**edit, "saved": legacy}), context)["artifacts"][0]["changes"][0]["saved"] == copy
    # Masked rule text cannot match the stored rule, and an edit would save the mask.
    with pytest.raises(ResultValidationError, match="cannot change"):
        validate_answer(reply(edit), {"evidence": {**context["evidence"], "source-2": {**saved, "redacted": True}}})
    delete = {**edit, "operation": "delete", "rule": None}
    for changes in ([{**edit, "target": "source-9"}], [{**edit, "target": "source-1"}], [edit, delete],
                    [{**edit, "saved": {**copy, "name": "Other rule"}}], [{**edit, "saved": {**copy, "rule_id": "r-2"}}],
                    [{**edit, "rule": None}], [{**delete, "rule": new}]):
        with pytest.raises(ResultValidationError):
            validate_answer(reply(*changes), context)
    with pytest.raises(ResultValidationError):
        validate_answer({"message": "Here.", "citations": ["source-1"], "artifacts": [{"kind": "rules", "title": "T", "rules": []}]}, context)


def test_a_later_action_does_not_hide_the_saved_rules():
    from code_mortis.repository_chat import planning

    history = [{"artifacts": [{"kind": "rules", "title": "Proposed rules"}]},
               {"artifacts": [{"kind": "action", "title": "Run scan"}]}]
    assert planning.latest_rules(history)
    assert planning.requested_output("auto", "Which of those rules matter most?", history) == "rules"
    assert not planning.latest_rules([*history, {"artifacts": [{"kind": "file", "filename": "notes.md"}]}])
