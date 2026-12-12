"""Provider-free response allowance, immutable request and packing contracts."""


import pytest
from test_pr_engine import CONNECTION, CREDENTIALS, OPTIONS, final, plan, response, run

from code_mortis.core import analysis
from code_mortis.integrations import llm
from code_mortis.reviews import engine


@pytest.mark.parametrize(("snapshot", "policy", "limit"), [
    (None, analysis.OUTPUT_TOKEN_POLICY, 16384),
    ({"versions": {}}, None, 8192),
    ({"versions": {"output_tokens": analysis.OUTPUT_TOKEN_POLICY}}, analysis.OUTPUT_TOKEN_POLICY, 16384),
])
def test_policy_is_new_only_for_new_plans(snapshot, policy, limit):
    assert analysis.output_token_policy(snapshot) == policy
    assert analysis.output_token_limit(policy) == limit


def test_unknown_policy_fails_closed():
    with pytest.raises(ValueError, match="unsupported"):
        analysis.output_token_policy({"versions": {"output_tokens": "future-policy"}})


@pytest.mark.parametrize("policy", [None, analysis.OUTPUT_TOKEN_POLICY])
def test_pr_request_and_continuation_keep_the_pinned_allowance(monkeypatch, policy):
    from test_pr_engine import install_source_reads, tool_response

    install_source_reads(monkeypatch)
    value = plan()
    batches = engine.prepare_batches(value, CONNECTION, OPTIONS, CREDENTIALS, output_token_policy=policy)
    legacy = engine.prepare_batches(value, CONNECTION, OPTIONS, CREDENTIALS, output_token_policy=None)[0]
    expected = analysis.output_token_limit(policy)
    assert batches[0].request.model_copy(update={"max_output_tokens": 8192}) == legacy.request
    assert llm.input_fingerprint(batches[0].request.model_copy(update={"max_output_tokens": 8192})) == legacy.spec.input_hash
    result, ledger = run(monkeypatch, value, batches, [tool_response(), response(final(batches[0]))])
    assert result[0] == "completed" and len(ledger.calls) == 2
    assert all(request.max_output_tokens == expected for request in ledger.calls)
    # Settled replay does not issue or charge another request.
    replay, _ = run(monkeypatch, value, batches, [], ledger=ledger)
    assert replay == result and len(ledger.calls) == 2


