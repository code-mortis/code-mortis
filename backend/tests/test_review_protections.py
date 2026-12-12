"""Cross-stage regressions for the model-only review contract."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from mortis_engine.review import assessment as engine_assessment
from mortis_engine.review import source_lines
from mortis_engine.review import verification as engine_verification

from code_mortis.reviews import context as review_context
from code_mortis.reviews import verification


@pytest.mark.parametrize("stage", ["assessment", "verification"])
def test_repeated_empty_source_produces_correctable_feedback(stage):
    context = {"sources": {"current": {"empty.py": ""}}}
    with pytest.raises(verification.ResultValidationError) as caught:
        if stage == "assessment":
            engine_assessment.expand_context(Path("/tmp"), {}, SimpleNamespace(base_sha="a" * 40, head_sha="b" * 40, config={"settings": {}}), context, ["empty.py"], lambda: False)
        else:
            engine_verification.expand_context(Path("/tmp"), {}, context,
                [{"revision": "current", "path": "empty.py"}], {}, lambda: False)
    assert caught.value.feedback["kind"] == "evidence"
    assert "empty" in caught.value.feedback["reason"]


@pytest.mark.parametrize("credential", ["synthetic-credential", "雪🔑\nsecond line", 'quoted"\\value'])
def test_sanitization_covers_history_feedback_and_preserves_line_mapping(credential):
    import copy
    import json

    context = {"sources": {"current": {"app.py": f"first\n{credential}\nlast"}},
               "history": [{"explanation": credential}], "validation_feedback": {"reason": credential},
               "diff": credential, "finding": {"content": credential, "suggestion_code": credential}}
    original = copy.deepcopy(context)
    clean = review_context.sanitize(context, {"api_key": credential})
    assert credential not in json.dumps(clean, ensure_ascii=False)
    assert credential not in clean["sources"]["current"]["app.py"]
    assert clean["sources"]["current"]["app.py"].count("\n") == context["sources"]["current"]["app.py"].count("\n")
    assert original == context
    assert review_context.sanitize(clean, {"api_key": credential}) == clean


def test_sanitization_withholds_structural_identifiers():
    with pytest.raises(verification.VerificationOutputError) as caught:
        review_context.sanitize({"sources": {"current": {"synthetic-credential.py": "safe"}}}, {"api_key": "synthetic-credential"})
    assert caught.value.usage == {"tokens": 0} and caught.value.feedback["kind"] == "redaction"


def test_unavailable_history_commit_does_not_abort_unrelated_current_assessment(monkeypatch):
    calls, renamed = [], {}
    def git(*args, **kwargs):
        calls.append(args)
        raise ValueError("historical commit unavailable")
    monkeypatch.setattr(engine_assessment.git_source, "git", git)
    previous = {"findings": [{"id": "old", "snapshot": {"path": "unrelated.py", "existing_code": "old"},
                 "sha": "a" * 40, "fingerprint": "old"}], "prior_candidates": []}
    for _ in range(2):
        assert engine_assessment.related_history(Path("/tmp"), {}, "b" * 40,
            {"path": "current.py", "existing_code": "current", "content": "different defect"}, previous, lambda: False, renamed) == ([], [])
    assert len(calls) == 1
    assert engine_assessment.related_history(Path("/tmp"), {}, "b" * 40,
        {"path": "current.py", "existing_code": "old", "content": "same defect"}, previous, lambda: False, renamed)[0][0]["id"] == "old"


def test_historical_secret_matching_remains_in_worker_memory_and_keeps_usage():
    from code_mortis.security_scans import engine as security_engine

    credential = "arbitrary historical credential 雪"
    credentials = {"redaction_rules": [{"rule_id": "fixture", "match_bytes": len(credential.encode()),
        "identity": security_engine.secure_digest("fixture\0" + credential)}]}
    clean = review_context.sanitize({"history": [{"explanation": credential}]}, credentials)
    assert credential not in clean["history"][0]["explanation"]
    assert credentials["redaction_values"] == [credential]
    with pytest.raises(verification.VerificationOutputError) as caught:
        review_context.sanitize({"path": f"{credential}.py"}, credentials, usage={"tokens": 17})
    assert caught.value.usage == {"tokens": 17}


def test_rejected_candidate_history_follows_renames_and_connects_secondary_citations(monkeypatch):
    def git(*args, **kwargs):
        return "R100\0old.py\0new.py\0" if "--name-status" in args else ""
    monkeypatch.setattr(engine_assessment.git_source, "git", git)
    previous = {"findings": [], "prior_candidates": [{"id": "rejected", "snapshot": {
        "path": "old.py", "source_sha": "a" * 40, "existing_code": "previous"},
        "result": {"verdict": "rejected", "evidence": [{"path": "helper.py", "quote": "guard"}]}}]}
    for path in ("new.py", "helper.py"):
        findings, prior = engine_assessment.related_history(Path("/tmp"), {}, "b" * 40,
            {"path": path, "existing_code": "different", "content": "current defect"}, previous, lambda: False)
        assert findings == [] and [item["id"] for item in prior] == ["rejected"]


@pytest.mark.parametrize("stage", ["assessment", "verification"])
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("rendered", [False, True])
def test_citations_accept_compatible_line_endings_without_changing_quotes(stage, ending, rendered):
    from test_assessment import verdict
    from test_review_flow import COMMENT
    from test_verification import RESULT

    source = ending.join(['first("雪")', 'second("literal")', 'third()']) + ending
    quote = '\n'.join(source.splitlines()[:2]) if rendered else ''.join(source.splitlines(keepends=True)[:2])
    context = {"head_sha": "b" * 40, "original_sha": "a" * 40, "finding": COMMENT,
               "history": [], "sources": {"current": {COMMENT["path"]: source}}, "diff": "changed"}
    evidence = [{"revision": "current", "path": COMMENT["path"], "start_line": 1, "end_line": 2, "quote": quote}]
    result = verdict(context, evidence=evidence) if stage == "assessment" else {**RESULT, "verdict": "uncertain", "evidence": evidence}
    # Runs without the Engine line policy count every line ending, as their saved citations do.
    validator = source_lines.use(None)(
        engine_assessment.validate_result if stage == "assessment" else engine_verification.validate_result)
    assert validator(result, context)["evidence"][0]["quote"] == quote
    for changed in (quote.replace("literal", "different"), quote.replace("second", "SECOND")):
        with pytest.raises(verification.ResultValidationError):
            validator({**result, "evidence": [{**evidence[0], "quote": changed}]}, context)
