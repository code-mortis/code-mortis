"""Local evidence-transfer and compatibility checks; no model-quality assertions."""


import pytest
from sqlalchemy import select
from test_mortis_security import scan_workflow as scan_workflow

from code_mortis.core.db import transaction
from code_mortis.models import SecurityScan
from code_mortis.security_scans import policy, service


@pytest.mark.parametrize("selected", ["ocr", "mortis"])
def test_new_scan_pins_mortis_policy_and_refuses_ocr(scan_workflow, seed, monkeypatch, selected):
    from code_mortis.core.db import uid
    from code_mortis.models import Repository
    from code_mortis.schemas.security import SecurityScanInput

    with transaction() as db:
        db.get(SecurityScan, scan_workflow["scan_id"]).status = "completed"
        repo = db.get(Repository, seed["repo"].id)
        repo.settings = {**repo.settings, "analysis_engine": selected}
        if selected == "ocr":
            with pytest.raises(ValueError, match="This saved review engine is retired"):
                service.create_scan(db, repo, seed["user"], SecurityScanInput(
                    connection_id="connection", request_key=uid()))
            assert len(list(db.scalars(select(SecurityScan)))) == 1
            return
        scan = service.create_scan(db, repo, seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid()))
        assert scan.config["analysis_engine"] == "mortis"
        assert scan.config["task_contract"] == policy.TASK_CONTRACT


@pytest.mark.parametrize("contract", [None, "security-task/v3", policy.TASK_CONTRACT])
def test_retry_keeps_original_policy(scan_workflow, seed, monkeypatch, contract):
    from code_mortis.core.db import uid
    from code_mortis.schemas.security import SecurityScanInput

    with transaction() as db:
        parent = db.get(SecurityScan, scan_workflow["scan_id"])
        parent.status = "partial"
        parent.config = {key: value for key, value in parent.config.items() if key != "task_contract"}
        if contract is not None:
            parent.config = {**parent.config, "task_contract": contract}
        retry = service.create_scan(db, seed["repo"], seed["user"], SecurityScanInput(
            connection_id="connection", request_key=uid(), concurrency=1, token_budget=200_000), parent=parent)
        assert retry.config == parent.config
        assert retry.config.get("task_contract") == contract
