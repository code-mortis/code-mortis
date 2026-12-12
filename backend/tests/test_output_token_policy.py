"""Provider-free response allowance, immutable request and packing contracts."""


import pytest

from code_mortis.core import analysis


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
