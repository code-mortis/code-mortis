"""Independent cross-file fixtures; no pilot source, truth, or provider access."""

import json
import time
from contextlib import nullcontext
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Lock, Thread
from types import SimpleNamespace

import pytest
from runtime_helpers import scan_repository, use_scan_repository
from sqlalchemy import select

from code_mortis.api_tokens.provenance import TransientAuthorizationError
from code_mortis.core.analysis import engine_snapshot
from code_mortis.core.config import settings
from code_mortis.core.db import now, transaction, uid
from code_mortis.models import (
    AnalysisAttempt,
    AnalysisBudget,
    Job,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
)
from code_mortis.schemas.security import SecurityScanInput
from code_mortis.security_scans import engine, service


@pytest.fixture
def delayed_security_provider(seed, github_stub, tmp_path, monkeypatch):
    root, (sha,) = scan_repository(tmp_path, {"alpha.py": "return alpha_store[request.alpha]\n",
                                              "beta.py": "return beta_store[request.beta]\n"})
    state = {"active": 0, "peak": 0, "calls": [], "finished": {}, "fault": None, "usage": {},
             "after_response": None, "persisted": []}
    lock, barrier = Lock(), Barrier(2)

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            content = body["messages"][-1]["content"]
            metadata = json.JSONDecoder().raw_decode(content.split("\n\n", 1)[1])[0]
            task = "assessment" if "proposal" in metadata else "analysis"
            path = metadata["proposal"]["path"] if task == "assessment" else metadata["assigned_path"]
            reference = next(key for key, value in metadata["citation_sources"].items() if value["path"] == path)
            evidence = [{"source_id": reference, "start_line": 1, "end_line": 1}]
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                state["calls"].append((task, path, time.monotonic()))
            barrier.wait(timeout=10)
            # Reverse completion order while preserving source-order persistence.
            time.sleep(0.08 if path == "alpha.py" else 0.01)
            result = {"findings": [{"title": "Unowned " + path, "category": "authorization", "severity": "high",
                "path": path, "explanation": "The route selects private records without checking their owner.",
                "trigger": "An authenticated user supplies a different owner's key.", "impact": "Private record disclosure.",
                "remediation": "Check the record owner.", "verification": "Try another owner's key.", "evidence": evidence}],
                "required_paths": []} if task == "analysis" else {"verdict": "confirmed", "finding_id": None,
                "explanation": "Authentication does not check record ownership.", "evidence": evidence, "required_paths": []}
            if task == "analysis" and state["after_response"]:
                state["after_response"]()
            tokens = state["usage"].get((task, path), 12)
            response = json.dumps({"id": uid(), "choices": [{"message": {"role": "assistant", "content": json.dumps(result)},
                "finish_reason": "stop"}], "usage": {} if state["fault"] == "unknown" else {
                    "prompt_tokens": tokens - 5, "completion_tokens": 5, "total_tokens": tokens}}).encode()
            with lock:
                state["active"] -= 1
                state["finished"][task, path] = time.monotonic()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(settings(), "allow_private_endpoints", True)
    monkeypatch.setenv("CM_ALLOW_PRIVATE_ENDPOINTS", "true")
    use_scan_repository(monkeypatch, root, sha)
    state["root"] = root
    observe = service.observe

    def observed(db, scan, evidence, existing_id=None):
        state["persisted"].append(evidence["path"])
        return observe(db, scan, evidence, existing_id)

    monkeypatch.setattr(service, "observe", observed)
    with transaction() as db:
        connection = db.get(type(seed["connection"]), "connection")
        connection.base_url = f"http://127.0.0.1:{server.server_port}/v1"
        scan = service.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid(), concurrency=2, token_budget=200_000))
        scan.config = {**scan.config, **engine_snapshot({"analysis_engine": "mortis"})}
        job = db.scalar(select(Job).where(Job.kind == "security_scan"))
        job.status, job.attempts, job.lease_until = "running", 1, now() + timedelta(minutes=10)
        state.update(scan_id=scan.id, claim=f"{job.id}:1")
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_independent_security_assessments_overlap_and_persist_deterministically(delayed_security_provider):
    state = delayed_security_provider
    service.perform(state["scan_id"], state["claim"])
    with transaction() as db:
        scan = db.get(SecurityScan, state["scan_id"])
        assert scan.status == "completed", scan.error
        assert scan.progress["tokens"] == 48
        assert scan.stages["analysis"]["completed"] == scan.stages["assessment"]["completed"] == 2
        assert sorted(row["path"] for row in scan.report["findings"]) == ["alpha.py", "beta.py"]
        assert db.scalar(select(AnalysisBudget)).charged_tokens == 48
        assert all(row.usage_state == "known" for row in db.scalars(select(AnalysisAttempt)))
        assert len(list(db.scalars(select(SecurityFinding)))) == len(list(db.scalars(select(SecurityOccurrence)))) == 2
    assert state["peak"] == 2
    # Mortis Engine saves each independent assessment when it completes.
    assert sorted(state["persisted"]) == ["alpha.py", "beta.py"]
    assessments = [started for task, _, started in state["calls"] if task == "assessment"]
    assert len(assessments) == 2
    assert max(assessments) < min(state["finished"]["assessment", path] for path in ("alpha.py", "beta.py"))
    assert len(state["calls"]) == 4


def test_scan_timeout_counts_only_active_work_after_requeue(delayed_security_provider, monkeypatch):
    state = delayed_security_provider
    clock = [100]
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def temporarily_unauthorized(*args):
        clock[0] += 30
        raise TransientAuthorizationError("Temporary test outage")

    with transaction() as db:
        scan = db.get(SecurityScan, state["scan_id"])
        scan.config = {**scan.config, "limits": {**scan.config["limits"], "timeout_seconds": 120}}
    monkeypatch.setattr(engine, "fetched", temporarily_unauthorized)
    with pytest.raises(TransientAuthorizationError):
        service.perform(state["scan_id"], state["claim"])

    clock[0] += 3600
    job_id, _ = state["claim"].rsplit(":", 1)
    with transaction() as db:
        scan = db.get(SecurityScan, state["scan_id"])
        assert scan.progress["execution_seconds"] == 30
        db.get(Job, job_id).attempts = 2
    monkeypatch.setattr(engine, "fetched", lambda *args: nullcontext(state["root"]))
    seen = []

    def scanner(item, seconds, stopped):
        seen.append(seconds)
        raise TimeoutError("End synthetic timing check")

    monkeypatch.setattr(engine, "trivy", scanner)
    service.perform(state["scan_id"], f"{job_id}:2")
    # The time limit of the scan counts the 30 seconds of the first attempt, not the wait in the queue.
    assert seen == [90]


@pytest.mark.parametrize("fault", ["unknown", "cancel", "revoke"])
def test_parallel_security_halts_after_unknown_usage_cancel_or_revocation(delayed_security_provider, fault):
    from code_mortis.models import User

    state = delayed_security_provider
    state["fault"] = fault

    def revoke():
        with transaction() as db:
            if fault == "cancel":
                db.get(SecurityScan, state["scan_id"]).cancel_requested = True
            else:
                db.get(User, 7).enabled = False

    state["after_response"] = revoke if fault != "unknown" else None
    service.perform(state["scan_id"], state["claim"])
    with transaction() as db:
        scan = db.get(SecurityScan, state["scan_id"])
        assert scan.status != "completed"
        assert not list(db.scalars(select(SecurityFinding)))
        if fault == "unknown":
            assert scan.progress["tokens"] is None
            assert all(row.usage_state == "unknown" for row in db.scalars(select(AnalysisAttempt)))
    assert len(state["calls"]) == 2
