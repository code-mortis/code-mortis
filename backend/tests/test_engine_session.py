"""The durable session gives Mortis Engine the errors that its workflows recover from."""

import asyncio
import time

import pytest
from mortis_engine.llm_http import InferenceError
from runtime_helpers import REVIEW_CONNECTION, REVIEW_CREDENTIALS

from code_mortis.core import engine_session
from code_mortis.core.errors import InferenceOutputError


def send(monkeypatch, failure, *, timeout_at=float("inf")):
    calls = []

    def execute(*args, **kwargs):
        calls.append(kwargs["task_key"])
        raise failure

    monkeypatch.setattr(engine_session.workflow_inference, "execute", execute)
    session = engine_session.DurableSession(REVIEW_CONNECTION, REVIEW_CREDENTIALS, claim="job:1", stopped=lambda: False,
                                            run_id="run")
    with pytest.raises(Exception) as caught:
        asyncio.run(session.send("assessment", "task", None, client=None, timeout_at=timeout_at, token_budget=None,
                                 stopped=lambda: False, accept=None))
    return caught.value, calls


@pytest.mark.parametrize("code", ["malformed_response", "output_limit"])
def test_recoverable_failure_with_known_usage_reaches_the_engine_as_its_error(monkeypatch, code):
    error, _ = send(monkeypatch, InferenceOutputError("failed", {"tokens": 12}, code=code))
    assert isinstance(error, InferenceError)
    assert (error.code, error.usage.total_tokens, error.consumption_unknown) == (code, 12, False)


@pytest.mark.parametrize(("code", "tokens"), [("output_limit", None), ("provider_error", 12)])
def test_other_failures_keep_the_app_error(monkeypatch, code, tokens):
    error, _ = send(monkeypatch, InferenceOutputError("failed", {"tokens": tokens}, code=code))
    assert type(error) is InferenceOutputError


def test_no_request_is_sent_after_the_deadline(monkeypatch):
    error, calls = send(monkeypatch, AssertionError("not sent"), timeout_at=time.monotonic() - 1)
    assert isinstance(error, InferenceError) and error.code == "deadline" and not error.consumption_unknown
    assert calls == []
