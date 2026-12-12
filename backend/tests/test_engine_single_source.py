"""The App calls Mortis Engine logic and keeps no copy of it."""

import ast
import json
import re
from importlib.util import find_spec
from pathlib import Path

from mortis_engine import gateway
from mortis_engine.http_transport import PinnedAsyncHTTPTransport
from mortis_engine.providers import PRESETS

from code_mortis.integrations import llm
from code_mortis.reviews import assessment, verification

APP = Path(__file__).parents[1] / "code_mortis"
ENGINE = Path(find_spec("mortis_engine").origin).parent
KNOWN = Path(__file__).parent / "fixtures/engine_duplicates.json"


def functions(root):
    found = {}
    for path in sorted(root.rglob("*.py")):
        source = path.read_text()
        lines = source.splitlines()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno - node.lineno >= 4:
                body = tuple(re.sub(r"\s+", " ", line.split("  #")[0].strip())
                             for line in lines[node.lineno - 1:node.end_lineno]
                             if line.strip() and not line.strip().startswith("#"))
                found.setdefault(body, []).append(f"{path.relative_to(root)}:{node.name}")
    return found


def test_the_app_adds_no_copy_of_an_engine_function():
    engine = functions(ENGINE)
    copies = sorted(name for body, names in functions(APP).items() if body in engine for name in names)
    # Import the Engine function instead of copying it. Remove an entry here when its copy is gone or has diverged.
    assert copies == json.loads(KNOWN.read_text())


def test_model_results_are_checked_by_the_engine():
    # The Engine workflows validate each result; the App keeps no validator of its own.
    assert not any(hasattr(module, name) for module in (verification, assessment)
                   for name in ("validate_response", "validate_result", "exact_repeat"))


def test_provider_requests_use_the_engine_pinned_client():
    assert llm.http_client.__module__ == llm.__name__
    client = llm.http_client()
    assert isinstance(client._transport, PinnedAsyncHTTPTransport) and type(client) is type(gateway.http_client())


def test_provider_catalog_takes_endpoints_from_the_engine(seed, client):
    rows = {row["name"]: row for row in client.get("/api/v1/providers").json()}
    assert set(rows) == set(PRESETS)
    assert all(row["baseUrl"] == PRESETS[name].base_url and row["protocol"] == PRESETS[name].protocol
               for name, row in rows.items())
    # The App keeps its own display names, and falls back to the Engine label.
    assert rows["openai"]["displayName"] == "OpenAI API" and rows["bedrock"]["ambientAuth"] is True
    assert rows["opencode-go"]["displayName"] == PRESETS["opencode-go"].label


def test_connection_options_follow_the_engine_rules(seed, client, monkeypatch):
    from code_mortis.api.routers import connections

    monkeypatch.setattr(connections, "safe_endpoint", lambda url: url)
    body = {"name": "Chat", "provider": "custom", "protocol": "openai", "model": "model",
            "base_url": "https://example.com/v1", "api_key": "12345678"}
    for extra in ({"tool_choice": "none"}, {"store": True}, {"messages.0": 1}, {"prompt_cache_key": "key"}):
        rejected = client.post("/api/v1/connections", json={**body, "options": {"extra_body": extra}})
        assert rejected.status_code == 422, extra
        assert "extra_body cannot replace protected inference inputs" in rejected.json()["detail"]
    accepted = client.post("/api/v1/connections", json={**body, "options": {"extra_body": {"temperature": 0}}})
    assert accepted.status_code == 201, accepted.text


def test_a_run_without_policy_markers_keeps_engine_policies_off():
    from mortis_engine.review import planning as engine_planning

    from code_mortis.reviews import planning

    unmarked = planning.engine_options({})
    # The Engine default for a missing marker is on; an App run without it predates the policy.
    assert not engine_planning.reviews_tests(unmarked) and not engine_planning.supports_test_evidence(unmarked)
    assert unmarked["_assessment_attribution"] is None and unmarked["_trusted_rule_path"] == planning.TRUSTED_RULE_PATH
    assert engine_planning.reviews_tests(planning.engine_options({"_test_target_policy": engine_planning.TEST_TARGET_POLICY}))
