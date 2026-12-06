import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_code_graph_workflow import fixture_git, run
from test_code_graph_workflow import graph as graph

from code_mortis.code_graph import service as graphs
from code_mortis.core.db import now, transaction
from code_mortis.models import (
    Activity,
    CustomReviewRule,
    Finding,
    Installation,
    Occurrence,
    PullRequest,
    Repository,
    ReviewCandidate,
    ReviewRun,
    SecurityActivity,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
    User,
)
from code_mortis.repository_chat import evidence


def test_evidence_uses_the_pinned_graph_and_matches_a_definition_far_into_a_file(graph):
    source = graph["source"]
    prefix = "# Préfixe stays above the requested symbol.\n" * 1800
    (source / "a.py").write_text(prefix + "def locate_dispatch():\n    return 'pin checked'\n")
    (source / "redact_me.py").write_text("token = 'github-user-token'\n")
    (source / "README.md").write_text("See Develop locally later.\n" * 100 + "## Develop locally\n\nrun-dev --example\n")
    fixture_git(source, "add", ".")
    fixture_git(source, "commit", "-qm", "chat source")
    pinned = fixture_git(source, "rev-parse", "HEAD")
    run(graphs.enqueue_snapshot(22, pinned))
    run(graphs.enqueue_snapshot(22, graph["first"]))

    with transaction() as db:
        chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=True, commit_sha=pinned)
        user = db.get(User, 7)
        catalog = evidence.catalog(db, chat, user, "Explain locate_dispatch and redact_me.py")
        items, sources = evidence.collect(db, chat, user, [], "Explain locate_dispatch and redact_me.py")
        anchor = {"path": "a.py", "revision": pinned, "line": 1800}
        followup, _ = evidence.collect(db, chat, user, ["unrelated"], "What happens on the next line?",
            settings=evidence.ChatSettings(max_files=1), kinds={"code"}, cited=[anchor, {**anchor, "line": 1}])
        section, _ = evidence.collect(db, chat, user, ["README.md::develop-locally"], "How do I start it?",
            settings=evidence.ChatSettings(max_files=1), kinds={"code"})

    assert catalog["revision"] == pinned
    assert any(result["symbols"] == ["locate_dispatch"] for result in catalog["candidate_files"])
    excerpt = next(item["source"] for item in items.values() if item.get("path") == "a.py")
    assert excerpt["start_line"] == 1801 and "return 'pin checked'" in excerpt["text"]
    assert next(source for source in sources if source.path == "a.py").start_byte == len(prefix.encode())
    assert next(item for item in items.values() if item.get("path") == "redact_me.py")["source"] is None
    assert "github-user-token" not in json.dumps(items)
    assert "skip.py" not in json.dumps(items)
    assert all(source.revision == pinned for source in sources if source.kind == "code")
    file, earlier = [r for r in followup.values() if r["kind"] == "code"]
    assert file["path"] == "a.py" and file["source"]["start_line"] == 1800
    assert earlier["path"] == "a.py" and earlier["source"]["start_line"] == 1
    assert "return 'pin checked'" in file["source"]["text"]
    doc, = [r for r in section.values() if r["kind"] == "code"]
    assert doc["path"] == "README.md" and doc["source"]["start_line"] == 101
    assert "run-dev --example" in doc["source"]["text"]


def test_count_only_question_skips_graph_and_historical_records(seed, monkeypatch):
    for name in ("indexed", "recent_reviews", "recent_scans", "add_observations"):
        monkeypatch.setattr(evidence, name, lambda *a, **kw: pytest.fail("Loaded unrelated evidence"))
    with transaction() as db:
        chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=True, commit_sha="a" * 40)
        items, _ = evidence.collect(db, chat, db.get(User, 7), [], "Graph current findings", kinds={"finding_counts"})
    counts = next(r for r in items.values() if r["label"] == "Current finding counts")
    assert counts["open_review_findings"] == {"total": 0, "by_severity": {}, "truncated": False}


def test_followup_reads_the_end_of_a_named_function_and_requested_line_ranges(graph):
    lines = ["def process_event():", *["    # Some context for the event." for _ in range(100)],
             "    return persist_result()", "", "def unrelated():", "    pass", "", "def dispatch(kind):",
             "    if kind == 'event':", "        return process_event()"]
    (graph["source"] / "events.py").write_text("\n".join(lines) + "\n")
    fixture_git(graph["source"], "add", "events.py")
    fixture_git(graph["source"], "commit", "-qm", "event dispatch")
    sha = fixture_git(graph["source"], "rev-parse", "HEAD")
    run(graphs.enqueue_snapshot(22, sha))
    with transaction() as db:
        chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=True, commit_sha=sha)
        for term, start in (("events.py::process_event", 1), ("events.py:99-102", 99), ("events.py#L101-L102", 101)):
            items, _ = evidence.collect(db, chat, db.get(User, 7), [term], "Verify the last call",
                kinds={"code"}, settings=evidence.ChatSettings(max_files=1))
            record, = [r["source"] for r in items.values() if r["kind"] == "code"]
            assert (record["start_line"], record["end_line"]) == (start, 102)
            assert record["text"].splitlines() == lines[start - 1:102]
        items, _ = evidence.collect(db, chat, db.get(User, 7), ["events.py::calls:process_event"],
            "Which job calls the event handler?", kinds={"code"}, settings=evidence.ChatSettings(max_files=1))
        record, = [r["source"] for r in items.values() if r["kind"] == "code"]
        assert "def dispatch(kind):" in record["text"] and "return process_event()" in record["text"]
        assert lines[record["start_line"] - 1:record["end_line"]] == record["text"].splitlines()


def test_latest_run_orders_by_creation_even_when_older_run_matches_chat_sha(seed):
    with transaction() as db:
        pinned = "a" * 40
        current = now()
        for identity, sha, created in (("old", pinned, current - timedelta(days=1)), ("new", "b" * 40, current)):
            db.add(ReviewRun(id=identity, pr_id="pr", trigger="manual", dedup_key=identity, base_sha="c" * 40,
                             head_sha=sha, config={}, created_at=created))
            db.add(SecurityScan(id=identity, repository_id=22, actor_id=7, request_key=identity, branch="main",
                                head_sha=sha, config={}, created_at=created, status="completed"))
        db.flush()
        chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=False, commit_sha=pinned)
        records, _ = evidence.collect(db, chat, db.get(User, 7), [], "Most recent runs",
            kinds={"review_runs", "scan_runs"}, recent_first=True, settings=evidence.ChatSettings(max_runs=1))
    runs = [r for r in records.values() if r["kind"] in {"review", "scan"}]
    assert len(runs) == 2 and all(r["record_id"] == "new" and r["created_at"] == current.isoformat() for r in runs)


@pytest.mark.parametrize(("run_status", "file_result", "observation"), [
    ("partial", "failed", "unknown"),
    ("running", "completed", "unknown"),
    ("partial", "completed", "not_observed"),
    ("partial", "reused", "unknown"),
])
def test_evidence_keeps_saved_revisions_outcomes_and_current_status_separate(seed, run_status, file_result, observation):
    selected = {"item_id": "a", "path": "api.py"}
    coverage = {"selected": [selected], "completed": [], "failed": [], "reused": [], "waived": []}
    coverage[file_result].append(selected)
    with transaction() as db:
        repo = db.get(Repository, 22)
        repo.settings = {**repo.settings, "exclusions": "excluded.py", "project_summary": "Repository description.",
                         "background": "Configure the dispatcher. Never repeat provider-secret."}
        repo.scan_settings = {"exclusions": "scan_skip.yaml"}
        # A long organization context has its own limit and cannot crowd out the repository's context.
        repo.organization_context = {"background": "Organization conventions. " * 200}
        db.add_all([
            ReviewRun(id="old-run", pr_id="pr", trigger="manual", dedup_key="old",
                      base_sha="b" * 40, head_sha="a" * 40, config={}, status="completed"),
            ReviewRun(id="new-run", pr_id="pr", trigger="manual", dedup_key="new",
                      base_sha="b" * 40, head_sha="c" * 40, config={}, status=run_status,
                      report={"manifest": {"coverage": coverage}}),
            SecurityScan(id="scan", repository_id=22, actor_id=7, request_key="scan", branch="main",
                         head_sha="b" * 40, config={}, status="partial", stages={"analysis": {"completed": 2, "failed": 1}}),
        ])
        db.flush()
        db.add_all([
            Finding(id="review-item", pr_id="pr", fingerprint="finding", status="open", path="api.py",
                    content="Original retry finding", severity="high", start_line=2, end_line=2, last_seen_run_id="old-run"),
            Finding(id="review-hidden", pr_id="pr", fingerprint="hidden", path="excluded.py",
                    content="review-hidden-text", severity="critical", start_line=2, end_line=2, last_seen_run_id="old-run"),
            SecurityFinding(id="scan-item", repository_id=22, fingerprint="scan-item", kind="code", state="open",
                            title="Current title", path="api.py", severity="medium", first_scan_id="scan",
                            last_scan_id="scan", evidence={}),
            SecurityFinding(id="dependency-item", repository_id=22, fingerprint="dependency", kind="dependency", state="open",
                            title="Old package", path="web/package-lock.json", severity="low", first_scan_id="scan",
                            last_scan_id="scan", evidence={}),
            SecurityFinding(id="scan-hidden", repository_id=22, fingerprint="scan-hidden", kind="configuration",
                            title="scan-hidden-text", path="scan_skip.yaml", severity="critical", first_scan_id="scan",
                            last_scan_id="scan", evidence={}),
        ])
        db.flush()
        db.add_all([
            Occurrence(run_id="old-run", finding_id="review-item", inline_line=2,
                       snapshot={"path": "api.py", "source_sha": "f" * 40,
                                 "content": "Retry finding provider-secret", "severity": "high"}),
            Occurrence(run_id="old-run", finding_id="review-hidden",
                       snapshot={"path": "excluded.py", "content": "review-hidden-text", "severity": "critical"}),
            SecurityOccurrence(scan_id="scan", finding_id="scan-item", outcome="not_observed",
                               snapshot={"path": "api.py", "title": "Recorded title", "state": "accepted_risk",
                                         "severity": "medium", "evidence": {"remediation": "Check inputs.",
                                                                            "raw": "raw scanner payload"}}),
            SecurityOccurrence(scan_id="scan", finding_id="scan-hidden", outcome="present",
                               snapshot={"path": "scan_skip.yaml", "title": "scan-hidden-text", "severity": "critical"}),
            SecurityOccurrence(scan_id="scan", finding_id="dependency-item", outcome="present",
                               snapshot={"path": "web/package-lock.json", "title": "Old package", "severity": "low",
                                         "kind": "dependency", "evidence": {"package": "useful", "fixed_version": "2.0.1"}}),
        ])
        db.flush()
        chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=False, commit_sha="c" * 40)
        items, sources = evidence.collect(db, chat, db.get(User, 7), [], "Compare findings from old-run")

    assert list(items) == [source.id for source in sources]
    graph_status = next(item for item in items.values() if item["kind"] == "graph")
    assert graph_status["status"] == "disabled"
    review = next(item for item in items.values() if item.get("finding_id") == "review-item")
    assert review["revision"] == "f" * 40 and review["run_revision"] == "a" * 40
    saved_review = next(source for source in sources if source.id == review["id"])
    assert (saved_review.revision, saved_review.record_id, saved_review.finding_id) == ("f" * 40, "old-run", "review-item")
    assert review["current_status"] == "open" and review["reference_review_observation"] == observation
    assert review["original_description"] == "Original retry finding"
    scan = next(item for item in items.values() if item.get("finding_id") == "scan-item")
    assert scan["revision"] == "b" * 40 and scan["record_id"] == "scan"
    saved_scan = next(source for source in sources if source.id == scan["id"])
    assert (saved_scan.record_id, saved_scan.finding_id) == ("scan", "scan-item")
    assert (scan["recorded_state"], scan["current_state"], scan["outcome"]) == ("accepted_risk", "open", "not_observed")
    dependency = next(item for item in items.values() if item.get("finding_id") == "dependency-item")
    assert dependency["package"] == "useful" and dependency["fixed_version"] == "2.0.1"
    count = next(item for item in items.values() if item["label"] == "Current finding counts")
    assert count["open_review_findings"]["by_severity"] == {"high": 1}
    assert count["open_or_accepted_risk_scan_findings"]["by_severity"] == {"medium": 1, "low": 1}
    context = next(item for item in items.values() if item["label"] == "Configured project context")
    assert context["project_summary"] == "Repository description." and "revision" not in context
    assert context["background"].startswith("Configure the dispatcher.")
    assert context["organization_background"].startswith("Organization conventions.")
    assert len(context["organization_background"].encode()) <= 1400
    review_coverage = next(item["coverage"] for item in items.values() if item.get("record_id") == "new-run")
    assert (review_coverage["status"], review_coverage["selected"]) == ("incomplete", 1)
    assert review_coverage[file_result] == 1
    serialized = json.dumps(items)
    for secret in ("provider-secret", "review-hidden-text", "scan-hidden-text", "raw scanner payload"):
        assert secret not in serialized


@pytest.mark.parametrize("incomplete", ["reused", "failed", "waived"])
def test_partial_file_coverage_cannot_establish_absence(incomplete):
    first = {"item_id": "first", "path": "api.py"}
    second = {"item_id": "second", "path": "api.py"}
    coverage = {"selected": [first, second], "completed": [first], "failed": [], "reused": [], "waived": []}
    coverage[incomplete].append(second)
    assert evidence.completed_paths(SimpleNamespace(status="partial", coverage=coverage)) == set()


def test_evidence_bounds_include_serialized_output():
    book = evidence.Evidence(lambda text: text, evidence.ChatSettings(max_evidence_bytes=48000))
    for _ in range(48):
        book.add("context", "Large payload", {"text": '"😀' * 2400})
    assert 0 < len(book.items) < 32
    assert len(json.dumps(book.items, ensure_ascii=False).encode()) <= 48000


def test_default_evidence_budget_bounds_many_matching_files_and_null_removes_it():
    def fill(settings):
        book = evidence.Evidence(lambda text: text, settings)
        for index in range(200):
            book.add("code", f"src/match_{index}.py", {"source": {"text": "match = True\n" * 800, "start_line": 1}},
                     path=f"src/match_{index}.py", revision="a" * 40)
        return book

    bounded = fill(evidence.ChatSettings.model_validate({}))
    assert 0 < len(bounded.items) < 200
    assert len(json.dumps(bounded.items, ensure_ascii=False).encode()) <= 600000
    assert len(fill(evidence.ChatSettings.model_validate({"max_evidence_bytes": None})).items) == 200


def test_search_keeps_planner_terms_and_explicit_identifiers_in_a_long_question():
    filler = " ".join(f"background{index}" for index in range(35))
    terms = evidence.search_terms(f"{filler}. Could you check `locateDispatch`?", ["backend/worker.py", "shared_admission"])
    assert terms[:3] == ("backend/worker.py", "shared_admission", "locatedispatch")


def test_overview_does_not_search_every_path_containing_the_repository_name():
    terms, passages = evidence.graph_lookup("Introduce Code Mortis", ["Code Mortis", ".github/workflows/ci.yml::build"],
                                           "code-mortis/code-mortis")
    assert "mortis" not in terms and ".github/workflows/ci.yml" in terms
    assert passages == {".github/workflows/ci.yml": ["build"]}


def test_analytics_evidence_covers_only_the_chat_repository_without_a_github_listing(seed, monkeypatch):
    from test_analytics import run as review_run

    from code_mortis.integrations import github

    monkeypatch.setattr(github, "visible_repositories", lambda *a, **kw: pytest.fail("Listed GitHub repositories"))
    with transaction() as db:
        review_run(db, created_at=now() - timedelta(days=1))
        db.add(SecurityScan(id="scan", repository_id=22, actor_id=7, request_key="scan", branch="main",
                            head_sha="a" * 40, config={}, status="completed", created_at=now() - timedelta(days=1)))
        db.flush()
        chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=False, commit_sha="a" * 40)
        items, _ = evidence.collect(db, chat, db.get(User, 7), [], "How many tokens did reviews use?",
                                    kinds={"analytics"})
        default, _ = evidence.collect(db, chat, db.get(User, 7), [], "What changed?")
    record = next(r for r in items.values() if r["label"] == "Repository analytics")
    assert record["overview"]["reviewed_prs"] == 1
    assert record["reviews"]["runs"] == 1
    assert record["security"]["scans"] == 1
    assert not {"repositories", "categories"} & record["overview"].keys() and "scope" not in record["usage"]
    assert all(r["label"] != "Repository analytics" for r in default.values())


def test_overview_uses_saved_context_alone_and_falls_back_to_code_without_it(seed, monkeypatch):
    loaded = []
    monkeypatch.setattr(evidence, "add_graph", lambda *a, **kw: loaded.append("code"))
    chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=False, commit_sha="a" * 40)
    with transaction() as db:
        repo = db.get(Repository, 22)
        repo.settings = {**repo.settings, "project_summary": ""}
        db.flush()
        evidence.collect(db, chat, db.get(User, 7), [], "What is this repository about?", kinds={"context"})
        assert loaded == ["code"]
        repo.settings = {**repo.settings, "project_summary": "A review service."}
        db.flush()
        items, _ = evidence.collect(db, chat, db.get(User, 7), [], "What is this repository about?", kinds={"context"})
    assert loaded == ["code"]
    assert next(r for r in items.values() if r["label"] == "Configured project context")["project_summary"] == "A review service."
    assert all(r["kind"] == "context" for r in items.values())


def test_unlimited_file_setting_reads_one_bounded_search(graph):
    for index in range(evidence.SEARCH_FILES + 3):
        (graph["source"] / f"readme_{index:02}.md").write_text(f"Section {index}\n")
    fixture_git(graph["source"], "add", ".")
    fixture_git(graph["source"], "commit", "-qm", "many entry documents")
    sha = fixture_git(graph["source"], "rev-parse", "HEAD")
    run(graphs.enqueue_snapshot(22, sha))
    with transaction() as db:
        chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=True, commit_sha=sha)
        items, _ = evidence.collect(db, chat, db.get(User, 7), [], "What is documented?", kinds={"code"},
                                    settings=evidence.ChatSettings(max_files=None))
    summary = next(r for r in items.values() if r["label"] == "Code graph")
    assert summary["source_files_requested"] == evidence.SEARCH_FILES


def test_code_evidence_withholds_files_excluded_from_scans(graph):
    (graph["source"] / "vault").mkdir()
    (graph["source"] / "vault" / "keys.py").write_text("def rotate_vault_keys():\n    return 'vault-body'\n")
    fixture_git(graph["source"], "add", ".")
    fixture_git(graph["source"], "commit", "-qm", "vault")
    sha = fixture_git(graph["source"], "rev-parse", "HEAD")
    run(graphs.enqueue_snapshot(22, sha))

    def code():
        with transaction() as db:
            chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=True, commit_sha=sha)
            items, _ = evidence.collect(db, chat, db.get(User, 7), ["rotate_vault_keys"], "Where is rotate_vault_keys?",
                                        kinds={"code"})
        return json.dumps(items)

    assert "vault-body" in code()
    with transaction() as db:
        db.get(Repository, 22).scan_settings = {"exclusions": "vault/**"}
    assert "vault-body" not in code() and "vault/keys.py" not in code()


def test_diff_evidence_applies_the_file_policy_masks_patches_and_reports_truncation(seed, monkeypatch):
    from code_mortis.integrations import comparison
    from code_mortis.schemas.pr_code import CodeFileInfo

    files = (
        (CodeFileInfo(path="app/retry.py", change="modified", additions=2, deletions=1), "@@ -1 +1,2 @@\n+retry = 2\n"),
        (CodeFileInfo(path="app/config.py", change="modified", additions=1, deletions=0), "+token = 'github-user-token'\n"),
        (CodeFileInfo(path="node_modules/lib.js", change="added", additions=1, deletions=0), "+vendored\n"),
        (CodeFileInfo(path="app/new.py", previous_path="node_modules/old.js", change="renamed", additions=0, deletions=0), None),
        (CodeFileInfo(path="github-user-token.py", change="added", additions=1, deletions=0), "+x\n"),
    )
    loads = []
    monkeypatch.setattr(comparison, "load", lambda *args: loads.append(args) or ("d" * 40, files, True))
    monkeypatch.setattr(evidence, "source_redactor",
                        lambda *args: lambda text: text.replace("github-user-token", "[REDACTED]"))
    chat = SimpleNamespace(repository_id=22, graph_enabled=False, commit_sha="a" * 40, base_sha="b" * 40,
                           pull_number=3, branch=None, pr_id="pr")
    with transaction() as db:
        items, sources = evidence.collect(db, chat, db.get(User, 7), ["retry"], "What changed?", kinds={"diff"})

    assert loads == [(22, 10, "team/project", "b" * 40, "a" * 40, 3)]
    summary = next(item for item in items.values() if item["label"] == "Changes in PR #3")
    assert summary["comparison_truncated"] is True and summary["changed_files"] == 2
    assert summary["files_excluded_by_policy"] == 3
    assert [source.path for source in sources if source.kind == "diff"] == ["app/retry.py", "app/config.py"]
    serialized = json.dumps(items)
    assert "github-user-token" not in serialized and "node_modules" not in serialized and "vendored" not in serialized
    assert "this chat is about the changes in PR #3" in serialized


def test_unavailable_changes_are_reported_without_failing_the_answer(seed, monkeypatch):
    from code_mortis.integrations import comparison, github

    def unavailable(*args):
        raise github.GitHubError(502, "GitHub is unavailable.")

    monkeypatch.setattr(comparison, "load", unavailable)
    chat = SimpleNamespace(repository_id=22, graph_enabled=False, commit_sha="a" * 40, base_sha="b" * 40,
                           pull_number=None, branch="fix/retries", pr_id=None)
    with transaction() as db:
        items, sources = evidence.collect(db, chat, db.get(User, 7), [], "What changed?", kinds={"diff"})
    assert not [source for source in sources if source.kind == "diff"]
    assert "could not provide these changes" in next(
        item for item in items.values() if item["label"] == "Changes in branch fix/retries")["scope"]


def test_rule_evidence_holds_only_saved_repository_rules(seed):
    chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=False, commit_sha="a" * 40)
    with transaction() as db:
        user = db.get(User, 7)
        empty, _ = evidence.collect(db, chat, user, [], "Show the rules", kinds={"rules"})
        db.get(Installation, 10).account_id = 77
        # Organization and workspace rules are visible only to admins, so chat evidence leaves them out.
        db.add_all([
            CustomReviewRule(scope="repository", repository_id=22, position=0,
                             definition={"name": "Routes", "instructions": "Check input.", "globs": ["api/*.py"]}),
            CustomReviewRule(scope="repository", repository_id=22, position=1,
                             definition={"name": "Paused", "instructions": "Check.", "files": ["app.py"], "active": False}),
            CustomReviewRule(scope="organization", account_id=77, position=0, definition={"name": "Org", "instructions": "Check."}),
            CustomReviewRule(scope="workspace", position=0, definition={"name": "Workspace", "instructions": "Check."}),
        ])
        db.flush()
        items, _ = evidence.collect(db, chat, user, [], "Show the rules", kinds={"rules"})
        default, _ = evidence.collect(db, chat, user, [], "What changed?")
    assert next(r for r in empty.values() if r["label"] == "Repository custom review rules")["rules"] == []
    rules = [{key: r[key] for key in ("name", "instructions", "globs", "files", "active")}
             for r in items.values() if r["label"].startswith("Custom review rule")]
    assert all(r["rule_id"] and "redacted" not in r for r in items.values() if r["label"].startswith("Custom review rule"))
    assert rules == [{"name": "Routes", "instructions": "Check input.", "globs": ["api/*.py"], "files": [], "active": True},
                     {"name": "Paused", "instructions": "Check.", "globs": [], "files": ["app.py"], "active": False}]
    assert not any(r["label"].startswith("Custom review rule") for r in default.values())


def test_run_details_and_activity_withhold_excluded_files(seed):
    selected = [{"item_id": "a", "path": "api.py"}, {"item_id": "b", "path": "excluded.py"}]
    coverage = {"selected": selected, "completed": selected, "failed": [], "reused": [], "waived": []}
    summary = {"status": "completed", "result": {"narrative": "Touches excluded-narrative", "groups": [
        {"title": "API retries", "description": "Retry failed calls.", "paths": ["api.py"]},
        {"title": "Hidden group", "description": "hidden-group-text", "paths": ["excluded.py"]}]}}
    with transaction() as db:
        repo = db.get(Repository, 22)
        repo.settings = {**repo.settings, "exclusions": "excluded.py"}
        db.add_all([
            ReviewRun(id="run", pr_id="pr", trigger="manual", dedup_key="run", base_sha="b" * 40, head_sha="a" * 40,
                      config={}, status="completed", summary=summary, report={"manifest": {"coverage": coverage}},
                      progress={"assessment": {"candidates": 3, "rejected_candidates": 2, "note": "text"}}),
            SecurityScan(id="scan", repository_id=22, actor_id=7, request_key="scan", branch="main",
                         head_sha="a" * 40, config={}, status="completed", grade="B"),
        ])
        db.flush()
        rejected = {"verdict": "rejected", "explanation": "The input is validated upstream."}
        db.add_all([
            ReviewCandidate(run_id="run", position=0, snapshot={"path": "api.py", "content": "Unvalidated input"},
                            result=rejected, status="completed"),
            ReviewCandidate(run_id="run", position=1, snapshot={"path": "excluded.py", "content": "hidden-candidate"},
                            result=rejected, status="completed"),
            ReviewCandidate(run_id="run", position=2, snapshot={"path": "api.py", "content": "Confirmed issue"},
                            result={**rejected, "verdict": "confirmed"}, status="completed"),
            Finding(id="finding", pr_id="pr", fingerprint="finding", status="dismissed", path="api.py",
                    content="Retry finding", severity="high", start_line=2, end_line=2, last_seen_run_id="run"),
            SecurityFinding(id="scan-finding", repository_id=22, fingerprint="scan-finding", kind="code",
                            state="false_positive", title="Open redirect", path="api.py", severity="medium",
                            first_scan_id="scan", last_scan_id="scan", evidence={}),
        ])
        db.flush()
        db.add_all([
            Occurrence(run_id="run", finding_id="finding", snapshot={"path": "api.py", "content": "Retry finding"}),
            SecurityOccurrence(scan_id="scan", finding_id="scan-finding", outcome="present",
                               snapshot={"path": "api.py", "title": "Open redirect", "severity": "medium"}),
            Activity(finding_id="finding", action="dismissed", actor="octocat", source="app", reason="Covered by retries."),
            SecurityActivity(id="activity", finding_id="scan-finding", actor_id=7, action="finding_triaged",
                             detail={"state": "false_positive", "reason": "Redirects are allow-listed."}),
        ])
        db.flush()
        chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=False, commit_sha="a" * 40)
        items, _ = evidence.collect(db, chat, db.get(User, 7), [], "Why was the finding in PR #3 dismissed?",
                                    kinds={"run_details", "finding_activity"})
        # Triage history alone still reads the findings of recent runs, not only those a search term matches.
        history, _ = evidence.collect(db, chat, db.get(User, 7), [], "Who changed these and why?", kinds={"finding_activity"})

    assert {item.get("finding_id") for item in history.values()} >= {"finding", "scan-finding"}
    pull = next(item for item in items.values() if item["label"] == "Pull request #3")
    assert pull["pr_id"] == "pr" and pull["pull_request"] == 3
    details = next(item for item in items.values() if item["label"] == "Review details of PR #3")
    assert details["record_id"] == "run" and details["pr_id"] == "pr"
    assert details["change_groups"] == [{"title": "API retries", "description": "Retry failed calls."}]
    assert "narrative" not in details
    assert details["assessment_counts"] == {"candidates": 3, "rejected_candidates": 2}
    assert [c["candidate"] for c in details["unreported_candidates"]] == ["Unvalidated input"]
    scan = next(item for item in items.values() if item["label"] == "Scan details of main")
    assert scan["grade"] == "B"
    review = next(item for item in items.values() if item.get("finding_id") == "finding")
    assert review["activity"][0] | {"at": None} == {"action": "dismissed", "by": "octocat", "source": "app",
                                                    "reason": "Covered by retries.", "at": None}
    triage = next(item for item in items.values() if item.get("finding_id") == "scan-finding")
    assert triage["activity"][0]["reason"] == "Redirects are allow-listed."
    serialized = json.dumps(items)
    for hidden in ("excluded-narrative", "hidden-group-text", "hidden-candidate", "Confirmed issue"):
        assert hidden not in serialized


def test_pull_request_chat_observations_stay_on_its_pull_request(seed):
    with transaction() as db:
        db.add(PullRequest(id="other", repository_id=22, number=9, title="Other", author="owner",
                           url="https://github.com/team/project/pull/9", head_sha="c" * 40, base_sha="b" * 40, head_ref="other"))
        db.flush()
        db.add(ReviewRun(id="other-run", pr_id="other", trigger="manual", dedup_key="other-run", base_sha="b" * 40,
                         head_sha="c" * 40, config={}, status="completed"))
        db.flush()
        db.add(Finding(id="other-finding", pr_id="other", fingerprint="other", status="open", path="auth.py",
                       content="Weak auth check", severity="high", start_line=1, end_line=1, last_seen_run_id="other-run"))
        db.flush()
        db.add(Occurrence(run_id="other-run", finding_id="other-finding", snapshot={"path": "auth.py", "content": "Weak auth check"}))
        db.flush()
        found = {}
        for pr_id in (None, "pr"):
            chat = SimpleNamespace(base_sha=None, pr_id=pr_id, repository_id=22, graph_enabled=False, commit_sha="a" * 40)
            items, _ = evidence.collect(db, chat, db.get(User, 7), [], "Explain the auth check", kinds={"finding_observations"})
            found[pr_id] = {item.get("finding_id") for item in items.values()}
    # The term matches the other pull request's finding, but a pull request chat leaves it out.
    assert "other-finding" in found[None]
    assert "other-finding" not in found["pr"]


def test_summary_narrative_needs_every_summarized_path_visible(seed):
    def details(paths, exclusions):
        selected = [{"item_id": str(index), "path": path} for index, path in enumerate(paths)]
        coverage = {"selected": selected, "completed": selected, "failed": [], "reused": [], "waived": []}
        summary = {"status": "completed", "result": {"narrative": "Narrative text", "groups": []}}
        with transaction() as db:
            repo = db.get(Repository, 22)
            repo.settings = {**repo.settings, "exclusions": exclusions}
            db.query(ReviewRun).delete()
            db.add(ReviewRun(id="run", pr_id="pr", trigger="manual", dedup_key="run", base_sha="b" * 40, head_sha="a" * 40,
                             config={}, status="completed", summary=summary, report={"manifest": {"coverage": coverage}}))
            db.flush()
            chat = SimpleNamespace(base_sha=None, pr_id=None, repository_id=22, graph_enabled=False, commit_sha="a" * 40)
            items, _ = evidence.collect(db, chat, db.get(User, 7), [], "Summarize PR #3", kinds={"run_details"})
        return next(item for item in items.values() if item["label"] == "Review details of PR #3")

    assert details(["api.py"], "")["narrative"] == "Narrative text"
    # No group lists the hidden file, but the narrative may still describe it.
    assert "narrative" not in details(["api.py", "config/internal.yaml"], "config/**")
