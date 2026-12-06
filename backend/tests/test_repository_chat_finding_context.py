import base64
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_code_graph_workflow import graph as graph
from test_code_graph_workflow import run

from code_mortis.code_graph import service as graphs
from code_mortis.core.db import transaction
from code_mortis.integrations import github
from code_mortis.models import (
    Finding,
    Occurrence,
    Repository,
    ReviewRun,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
    User,
)
from code_mortis.repository_chat import finding_context
from code_mortis.schemas.code_graph import blob_sha

OBSERVED = "a" * 40
RUN_HEAD = "b" * 40
CURRENT = "c" * 40
REVIEW_ID = "c93b266c-adcb-42df-ab26-e12dd551709e"
SCAN_ID = "c3bc95df-d755-4d2a-a5c7-e3eb5672b846"
OTHER_ID = "cf419496-ddac-449a-807c-95c569976517"


def saved_review(db, *, path="src/worker.py", revision=OBSERVED, line=28):
    db.add(ReviewRun(id="old-review", pr_id="pr", trigger="manual", dedup_key="saved", base_sha=OBSERVED,
        head_sha=RUN_HEAD, config={"head_ref": "feature/work"}, status="completed"))
    db.flush()
    db.add(Finding(id=REVIEW_ID, pr_id="pr", fingerprint="review", path=path, content="Recorded review detail",
        start_line=line, end_line=line, severity="high", last_seen_run_id="old-review"))
    db.flush()
    db.add(Occurrence(run_id="old-review", finding_id=REVIEW_ID, snapshot={
        "source_sha": revision, "path": path, "start_line": line, "severity": "high", "content": "Saved issue in worker"}))
    db.flush()


def saved_scans(db):
    db.add(Repository(id=23, installation_id=10, full_name="team/other", enabled=True, settings={}))
    db.flush()
    db.add_all(SecurityScan(id=identity, repository_id=repository, actor_id=7, request_key=identity,
        branch="main", head_sha=sha, config={}, status="completed")
        for identity, repository, sha in (("saved-scan", 22, OBSERVED), ("latest-scan", 22, CURRENT), ("other-scan", 23, CURRENT)))
    db.flush()
    db.add_all(SecurityFinding(id=identity, repository_id=repository, fingerprint=identity,
        kind="code", state=state, severity=severity, title="Saved scan item", path="src/worker.py",
        first_scan_id=scan, last_scan_id=scan, evidence={})
        for identity, repository, state, severity, scan in (
            (SCAN_ID, 22, "open", "medium", "saved-scan"),
            ("accepted-risk", 22, "accepted_risk", "medium", "saved-scan"),
            (OTHER_ID, 23, "open", "medium", "other-scan"),
        ))
    db.flush()
    db.add_all(SecurityOccurrence(scan_id=scan, finding_id=identity, outcome=outcome, snapshot={
        "path": "src/worker.py", "title": "Saved scan item", "state": "open", "severity": "medium",
        "evidence": {"source_sha": revision, "start_line": 2, "remediation": "Validate the saved input."},
    }) for scan, identity, outcome, revision in (
        ("saved-scan", SCAN_ID, "present", OBSERVED),
        ("latest-scan", SCAN_ID, "not_observed", CURRENT),
        ("saved-scan", "accepted-risk", "present", OBSERVED),
        ("other-scan", OTHER_ID, "present", CURRENT),
    ))
    db.flush()


def github_files(monkeypatch, files, *, fork=False, mode="100644"):
    requested = []
    root, sub = "d" * 40, "e" * 40
    payloads = {}
    for revision, raw in files.items():
        expected = blob_sha(raw)
        tree = sub if revision == OBSERVED else "f" * 40
        top = root if revision == OBSERVED else "0" * 40
        payloads[f"git/commits/{revision}"] = {"sha": revision, "tree": {"sha": top}}
        payloads[f"git/trees/{top}"] = {"sha": top, "truncated": False,
            "tree": [{"path": "src", "mode": "040000", "type": "tree", "sha": tree}]}
        payloads[f"git/trees/{tree}"] = {"sha": tree, "truncated": False,
            "tree": [{"path": "worker.py", "mode": mode, "type": "blob", "sha": expected, "size": len(raw)}]}
        payloads[f"git/blobs/{expected}"] = {"sha": expected, "size": len(raw), "encoding": "base64",
                                            "content": base64.b64encode(raw).decode()}
    payloads["pulls/3"] = {"number": 3, "head": {"repo": {"id": 23 if fork else 22}, "ref": "feature/work"},
                           "base": {"repo": {"id": 22}}}
    payloads["git/ref/heads/feature%2Fwork"] = {"ref": "refs/heads/feature/work",
                                               "object": {"type": "commit", "sha": CURRENT}}

    def request(method, path, token, *, max_response_bytes):
        assert method == "GET" and token == "bounded-installation-token" and max_response_bytes > 0
        assert path.startswith("/repos/team/project/")
        endpoint = path.removeprefix("/repos/team/project/")
        requested.append(endpoint)
        return payloads[endpoint]

    monkeypatch.setattr(github, "repository_read_token", lambda db, install, repository, **_: (
        "bounded-installation-token" if (install, repository) == (10, 22) else pytest.fail("Unscoped token request")))
    monkeypatch.setattr(github, "request", request)
    return requested


def chat(**kwargs):
    return SimpleNamespace(repository_id=22, graph_enabled=False, commit_sha=CURRENT, **{"pr_id": None, **kwargs})


def test_uses_immutable_finding_revision_and_separately_compares_current_branch(seed, monkeypatch):
    previous = b"# previous\n" * 26 + b"old_value = None\n"
    latest = b"# current\n" * 26 + b"new_value = True\n"
    calls = github_files(monkeypatch, {OBSERVED: previous, CURRENT: latest})
    with transaction() as db:
        saved_review(db, line=27)
        ref = {"kind": "review", "finding_id": REVIEW_ID}
        records, sources = finding_context.load(db, chat(), db.get(User, 7), ref, compare_branch=True)
        finding_context.check(db, chat(), db.get(User, 7), {**ref, "record_id": "old-review"}, OBSERVED)
        with pytest.raises(LookupError):
            finding_context.check(db, chat(), db.get(User, 7), ref, RUN_HEAD)

    finding, before, after = records.values()
    assert finding["revision"] == OBSERVED and finding["run_revision"] == RUN_HEAD
    assert finding["branch_origin"] == "saved_review" and not finding["source_matches_run_head"]
    assert "old_value" in before["source"]["text"] and "new_value" in after["source"]["text"]
    assert before["origin"] == after["origin"] == "github"
    assert before["revision"] == OBSERVED and after["revision"] == CURRENT and after["approximate_line"]
    assert sources[0].record_id == "old-review" and sources[0].finding_id == REVIEW_ID
    assert before.get("branch") is None and after["branch"] == "feature/work"
    assert f"git/commits/{RUN_HEAD}" not in calls


def test_not_observed_verification_never_reads_a_source_and_other_repositories_are_inaccessible(seed, monkeypatch):
    calls = github_files(monkeypatch, {})
    with transaction() as db:
        saved_scans(db)
        actor = db.get(User, 7)
        records, _ = finding_context.load(db, chat(), actor, {
            "kind": "scan", "finding_id": SCAN_ID, "record_id": "latest-scan"}, compare_chat=True)
        with pytest.raises(LookupError):
            finding_context.load(db, chat(), actor, {"kind": "scan", "finding_id": OTHER_ID})
        selections = finding_context.candidates(db, chat(), actor, [], "Dame un hallazgo medio abierto")
    finding = next(iter(records.values()))
    assert finding["status"] == "open" and finding["observation_outcome"] == "not_observed"
    assert finding["source_status"] == "not_observed" and len(records) == 1
    assert not calls
    assert [(item["finding_id"], item["record_id"]) for item in selections] == [(SCAN_ID, "saved-scan")]


def test_code_scan_excerpt_uses_the_saved_citation_for_its_path_and_revision(seed, monkeypatch):
    raw = b"# earlier line\n" * 99 + b"value = queue.pop()\n"
    github_files(monkeypatch, {OBSERVED: raw})
    with transaction() as db:
        saved_scans(db)
        occurrence = db.scalar(select(SecurityOccurrence).where(
            SecurityOccurrence.scan_id == "saved-scan", SecurityOccurrence.finding_id == SCAN_ID))
        path = occurrence.snapshot["path"]
        citations = [{"revision": rev, "path": file, "start_line": line, "end_line": line, "quote": quote}
                     for rev, file, line, quote in (("current", "other.py", 2, "other"),
                         ("original", path, 1, "# earlier line"), ("current", path, 100, "value = queue.pop()"))]
        occurrence.snapshot = {**occurrence.snapshot, "evidence": {"source_sha": OBSERVED, "evidence": citations}}
        db.flush()
        records, sources = finding_context.load(db, chat(), db.get(User, 7), {"kind": "scan", "finding_id": SCAN_ID})
    finding, source = sources
    assert finding.line == source.line == 100
    assert source.revision == OBSERVED
    assert "value = queue.pop()" in records[source.id]["source"]["text"]


def test_candidate_supports_legacy_links_and_cross_repository_references_stay_hidden(seed):
    with transaction() as db:
        saved_review(db)
        saved_scans(db)
        actor = db.get(User, 7)
        legacy = {"kind": "review", "path": "src/worker.py", "record_id": "old-review"}
        found = finding_context.candidates(db, chat(), actor, [], "Explain that", [legacy])
        other = finding_context.candidates(db, chat(), actor, [], f"Explain {OTHER_ID}")
        open_high = finding_context.candidates(db, chat(), actor, [], "Show me an open high finding")
        hinted = finding_context.candidates(db, chat(), actor, [REVIEW_ID], "Explain the issue in src/worker.py")
    assert found[0]["finding_id"] == REVIEW_ID and found[0]["match"] == "prior"
    assert [item["finding_id"] for item in open_high] == [REVIEW_ID]
    assert other == []
    assert all(item["match"] != "explicit" for item in hinted)


def test_pull_request_chat_resolves_only_its_own_review_findings(seed, monkeypatch):
    github_files(monkeypatch, {})
    with transaction() as db:
        saved_review(db)
        saved_scans(db)
        actor = db.get(User, 7)
        elsewhere = chat(pr_id="other-pr")
        named = finding_context.candidates(db, elsewhere, actor, [], "Explain the finding in PR #3")
        with pytest.raises(LookupError):
            finding_context.load(db, elsewhere, actor, {"kind": "review", "finding_id": REVIEW_ID})
        scan, _ = finding_context.load(db, elsewhere, actor, {"kind": "scan", "finding_id": SCAN_ID, "record_id": "latest-scan"})
        own = finding_context.candidates(db, chat(pr_id="pr"), actor, [], f"Explain {REVIEW_ID}")
    # The review finding belongs to PR #3, so another pull request's chat does not see it; scan findings stay repository-wide.
    assert REVIEW_ID not in {item["finding_id"] for item in named}
    assert next(iter(scan.values()))["finding_id"] == SCAN_ID
    assert own[0]["finding_id"] == REVIEW_ID and own[0]["match"] == "explicit"


@pytest.mark.parametrize("mode,raw,status", [
    ("120000", b"../private.py\n", "unavailable"),
    ("100644", b"a\nb\ngithub-user-token\n", "redacted"),
])
def test_source_rejects_symlinks_and_redacts_before_excerpting(seed, monkeypatch, mode, raw, status):
    calls = github_files(monkeypatch, {OBSERVED: raw}, mode=mode)
    with transaction() as db:
        saved_review(db, line=2)
        records, _ = finding_context.load(db, chat(), db.get(User, 7), {"kind": "review", "finding_id": REVIEW_ID})
    assert next(iter(records.values()))["source_status"] == status and len(records) == 1
    assert "github-user-token" not in json.dumps(records)
    assert any(path.startswith("git/blobs/") for path in calls) == (mode == "100644")


def test_fork_head_is_not_used_for_branch_comparison(seed, monkeypatch):
    calls = github_files(monkeypatch, {OBSERVED: b"observed_revision = True\n"}, fork=True)
    with transaction() as db:
        saved_review(db, line=1)
        records, _ = finding_context.load(db, chat(), db.get(User, 7), {"kind": "review", "finding_id": REVIEW_ID},
                                          compare_branch=True)
    assert next(iter(records.values()))["comparison"]["source_status"] == "unavailable"
    assert not any(path.startswith("git/ref/") or path == f"git/commits/{CURRENT}" for path in calls)


def test_prefers_retained_graph_and_keeps_its_opt_in(graph, monkeypatch):
    old = graph["first"]
    run(graphs.enqueue_snapshot(22, old))

    def no_remote(*args, **kwargs):
        pytest.fail("An indexed historical finding did not need a GitHub read.")

    monkeypatch.setattr(github, "repository_read_token", no_remote)
    with transaction() as db:
        saved_review(db, path="a.py", revision=old, line=1)
        pinned = SimpleNamespace(repository_id=22, pr_id=None, graph_enabled=True, commit_sha=graph["second"])
        records, _ = finding_context.load(db, pinned, db.get(User, 7), {"kind": "review", "finding_id": REVIEW_ID})
    assert any(record.get("origin") == "graph" and record["revision"] == old for record in records.values())


def test_graph_revocation_does_not_fall_back_to_github(graph, monkeypatch):
    def revoked(*args):
        raise graphs.AccessLost("Graph access changed.")

    monkeypatch.setattr(finding_context.retrieval, "snapshot", revoked)
    calls = github_files(monkeypatch, {})
    with transaction() as db:
        saved_review(db, path="a.py", revision=graph["first"], line=1)
        pinned = SimpleNamespace(repository_id=22, pr_id=None, graph_enabled=True, commit_sha=graph["second"])
        with pytest.raises(graphs.AccessLost):
            finding_context.load(db, pinned, db.get(User, 7), {"kind": "review", "finding_id": REVIEW_ID})
    assert calls == []


def test_comparison_does_not_exceed_the_configured_total_source_bytes(seed, monkeypatch):
    previous, latest = b"a" * 60 + b"\n", b"b" * 60 + b"\n"
    calls = github_files(monkeypatch, {OBSERVED: previous, CURRENT: latest})
    with transaction() as db:
        db.get(Repository, 22).code_graph_limits = {"max_file_bytes": 100, "max_source_bytes": 110}
        saved_review(db, line=1)
        records, _ = finding_context.load(db, chat(), db.get(User, 7), {"kind": "review", "finding_id": REVIEW_ID},
                                          compare_chat=True)
    assert next(iter(records.values()))["comparison"]["revision"] == CURRENT
    assert len(records) == 2
    assert f"git/blobs/{blob_sha(previous)}" in calls and f"git/blobs/{blob_sha(latest)}" not in calls
