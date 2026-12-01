import base64
import json
from uuid import uuid4

import pytest
from sqlalchemy import select
from test_repository_chat import chat_api as chat_api

from code_mortis import jobs
from code_mortis.code_graph import service as graphs
from code_mortis.core.db import transaction
from code_mortis.core.workflow_inference import chat_finding_scope
from code_mortis.integrations import github
from code_mortis.models import (
    AnalysisPlan,
    AnalysisTask,
    Job,
    RepositoryChat,
    RepositoryChatTurn,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
)
from code_mortis.repository_chat.finding_context import cited_comparison
from code_mortis.schemas.code_graph import blob_sha


def test_replaying_a_chat_message_keeps_the_requested_finding(seed, github_stub, client, monkeypatch):
    monkeypatch.setattr(graphs, "default_head", lambda *args, **kwargs: "a" * 40)
    path = f"/api/v1/repositories/22/chats/{uuid4()}"
    finding = {"kind": "scan", "finding_id": str(uuid4()), "record_id": str(uuid4())}
    body = {"request_id": str(uuid4()), "question": "Explain the finding", "finding": finding}
    sent = client.post(path + "/turns", json=body)
    assert sent.status_code == 202 and sent.json()["finding"] == finding
    replay = client.post(path + "/turns", json=body)
    assert replay.status_code == 202 and replay.json()["id"] == sent.json()["id"]
    changed = {**finding, "record_id": str(uuid4())}
    assert client.post(path + "/turns", json={**body, "finding": changed}).status_code == 409
    assert client.get(path).json()["turns"][0]["finding"] == finding


@pytest.mark.parametrize("change", ["finding", "observation", "branch", "source", "revision"])
def test_finding_task_refuses_substituted_evidence(change):
    recorded, branch, unrelated = ("f" * 40, "b" * 40, "c" * 40)
    finding = {"kind": "scan", "finding_id": "finding-1", "record_id": "scan-2"}
    revisions = sorted([recorded, branch])
    job = {"resolved_finding": finding, "finding_scope": {"revision": recorded, "revisions": revisions}}
    data = {"finding_context": finding, "revision": recorded, "evidence_revisions": revisions,
            "evidence": {"source-1": {"kind": "code", "revision": recorded}, "source-2": {"kind": "code", "revision": branch}}}
    assert chat_finding_scope(job, "answer", data)["evidence_revisions"] == revisions
    if change == "finding":
        data["finding_context"] = {**finding, "record_id": "other-scan"}
    elif change == "observation":
        data["revision"] = unrelated
    elif change == "branch":
        data["evidence_revisions"] = [recorded, unrelated]
    elif change == "revision":
        del job["finding_scope"]["revision"], data["revision"]
    else:
        data["evidence"]["source-2"]["revision"] = unrelated
    with pytest.raises(ValueError):
        chat_finding_scope(job, "correct-answer", data)


def test_historical_citation_uses_only_a_saved_commit_from_the_same_chat(chat_api, client):
    path, body, _, _ = chat_api
    original, compared = "b" * 40, "c" * 40
    ref = {"kind": "scan", "record_id": "old-scan", "finding_id": "saved-finding"}
    item = {**ref, "path": "app.py", "revision": original}
    turn_id = client.post(path + "/turns", json=body).json()["id"]
    with transaction() as db:
        turn = db.get(RepositoryChatTurn, turn_id)
        job = db.get(Job, turn_id)
        job.status = "done"
        job.payload = {**job.payload, "resolved_finding": ref, "finding_scope": {"revision": original, "revisions": [original, compared]}}
        turn.sources = [{**item, "kind": "code", "id": "source-3", "revision": compared, "branch": "fix/queue"}]
        db.flush()
        chat = db.get(RepositoryChat, turn.chat_id)
        citation = {"turn_id": turn_id, "id": "source-3", "revision": compared}
        saved = cited_comparison(db, chat, item, citation)
        assert saved["role"] == "previously_cited_revision" and saved["revision"] == compared
        with pytest.raises(LookupError):
            cited_comparison(db, chat, item, {**citation, "revision": "e" * 40})
        with pytest.raises(LookupError):
            cited_comparison(db, chat, {**item, "finding_id": "other"}, citation)
        with pytest.raises(LookupError):
            cited_comparison(db, RepositoryChat(id=str(uuid4())), item, citation)


@pytest.mark.parametrize(("question", "compare"), [
    ("Explain this finding and where it was detected.", False),
    ("Compare the saved finding with the current finding branch.", True),
])
def test_finding_link_resolves_the_observed_commit_through_the_worker(chat_api, client, monkeypatch, question, compare):
    path, body, state, calls = chat_api
    scan_id, finding_id = str(uuid4()), str(uuid4())
    commit, tree, branch_head = "c" * 40, "d" * 40, "e" * 40
    content = b"def process_queue():\n    return 'recorded implementation'\n"
    blob = blob_sha(content)
    ref = {"kind": "scan", "record_id": scan_id, "finding_id": finding_id}
    if compare:
        state["finding_intent"] = "branch"
    with transaction() as db:
        db.add(SecurityScan(id=scan_id, repository_id=22, actor_id=7, request_key=scan_id,
                            branch="fix/queue", head_sha=commit, config={}, status="completed"))
        db.flush()
        db.add(SecurityFinding(id=finding_id, repository_id=22, fingerprint=finding_id, kind="code",
                               state="open", title="Missing retry", path="app.py", severity="high",
                               first_scan_id=scan_id, last_scan_id=scan_id, evidence={}))
        db.flush()
        db.add(SecurityOccurrence(scan_id=scan_id, finding_id=finding_id, outcome="present", snapshot={
            "path": "app.py", "title": "Missing retry", "state": "open", "kind": "code", "severity": "high",
            "evidence": {"source_sha": commit, "start_line": 2}}))
    loaded = []

    def read(method, url, token, **kwargs):
        assert method == "GET" and token == "fixture-read" and kwargs["max_response_bytes"] > 0
        loaded.append(url)
        objects = {
            "commits/" + commit: {"sha": commit, "tree": {"sha": tree}},
            "commits/" + branch_head: {"sha": branch_head, "tree": {"sha": tree}},
            "ref/heads/fix%2Fqueue": {"ref": "refs/heads/fix/queue", "object": {"type": "commit", "sha": branch_head}},
            "trees/" + tree: {"sha": tree, "truncated": False, "tree": [
                {"path": "app.py", "mode": "100644", "type": "blob", "sha": blob, "size": len(content)}]},
            "blobs/" + blob: {"sha": blob, "size": len(content), "encoding": "base64",
                              "content": base64.b64encode(content).decode()},
        }
        return objects[url.split("/git/")[1]]

    monkeypatch.setattr(github, "repository_read_token", lambda *args, **kwargs: "fixture-read")
    monkeypatch.setattr(github, "request", read)
    sent = client.post(path + "/turns", json={**body, "output": "auto", "question": question, "finding": ref})
    assert sent.status_code == 202
    job_id = sent.json()["id"]
    jobs.execute_job(job_id)
    detail = client.get(path).json()
    turn = detail["turns"][0]
    assert turn["status"] == "done", turn["error"]
    assert turn["finding"] == ref and detail["commit_sha"] != commit
    dispatched = [json.loads(next(msg["content"] for msg in call["messages"] if msg["role"] == "user")) for call in calls]
    assert ["source_kinds" in turn for turn in dispatched] == ([True, False] if compare else [False])
    data = dispatched[-1]
    assert data["revision"] == commit and data["finding_context"] == ref
    assert data["comparison"] == ("branch" if compare else "recorded")
    assert data["evidence_revisions"] == ([commit, branch_head] if compare else [commit])
    code, = [item for item in data["evidence"].values() if item.get("role") == "finding_revision"]
    assert code["source"]["text"] == content.decode() and code["revision"] == commit
    assert code["branch"] == "fix/queue" and code["origin"] == "github"
    assert any("/git/ref/heads/" in url for url in loaded) == compare
    with transaction() as db:
        scopes = db.scalars(select(AnalysisTask.scope).join(AnalysisPlan).where(AnalysisPlan.job_id == job_id)).all()
    assert len(scopes) == (2 if compare else 1)
    finding_scope, = [scope[0] for scope in scopes if scope[0].get("finding")]
    assert finding_scope["finding_revision"] == commit and finding_scope["finding"] == ref
