"""Mortis Engine session whose requests run as durable App tasks.

Engine workflows build, validate and repair each request. This session only dispatches it: one request is
one durable task with its reservation, fencing and authorization (`workflow_inference.execute`).
"""

import asyncio
import time

from mortis_engine.llm_http import InferenceError
from mortis_engine.schemas import Usage
from mortis_engine.security_scans import scanner
from mortis_engine.workflow import Session

from code_mortis.core import workflow_inference
from code_mortis.core.config import settings
from code_mortis.core.errors import InferenceOutputError

# Saved secret identities and redaction use the App key, not a key file in the worker's home.
scanner.use_identity_key(settings().encryption_key.encode())
# Provider failures with known usage that an Engine workflow recovers from with one more request.
RECOVERABLE = {"malformed_response", "output_limit"}


class DurableSession(Session):
    def __init__(self, connection, credentials, *, claim, stopped, stages=None, deadline=None, before=None, **owner):
        """`owner` names the run, scan or repository that owns the job, as `workflow_inference.execute` takes it.

        `stages` maps an Engine stage name to the stage of the App plan, when the names differ. `deadline` is
        the monotonic time when the work must end. `before(key, context)` runs before each request of a
        workflow, also before a repair: the host fences, authorizes and saves the request input there.
        """
        # A durable task can wait for shared capacity longer than one request may take. The transport
        # still applies the connection timeout to each request, so the Engine session sets no limit of its own.
        super().__init__({**connection, "options": {**connection.get("options", {}), "timeout_sec": float("inf")}},
                         credentials, deadline=deadline)
        self.durable_connection = connection
        self.claim, self.stopped, self.stages, self.owner = claim, stopped, stages or {}, owner
        self.before, self.context = before, None
        # Tokens of every request so far; None after a request that did not report its usage.
        self.tokens = 0
        # True when a request failed without a usage report: its reservation stands.
        self.interrupted = False

    async def __aenter__(self):
        return self  # Each durable task opens its own pinned client.

    async def __aexit__(self, *exc):
        return None

    def _charge(self, usage, key=None):
        amount = (usage or {}).get("tokens")
        known = type(amount) is int and amount >= 0 and self.tokens is not None
        self.tokens = self.tokens + amount if known else None

    def allowance(self, token_budget):
        """Tokens that the next request may use: the budget of its Engine stage, less the usage of this session."""
        return None if token_budget is None else max(0, token_budget - (self.tokens or 0))

    def task(self, stage, key):
        """The owner and plan stage of one durable task, as `workflow_inference.execute` takes them."""
        return {"stage": self.stages.get(stage, stage), **self.owner}

    async def ask(self, stage, key, *, context, **request):
        self.context = context  # The input of the requests that this call sends, also of a repair.
        return await super().ask(stage, key, context=context, **request)

    def execute(self, *args, **options):
        return workflow_inference.execute(*args, **options)

    async def send(self, stage, key, request, *, client, timeout_at, token_budget, stopped, accept):
        if time.monotonic() >= timeout_at:
            # The check of `Session._attempt`, which this method replaces: no request after the deadline.
            raise InferenceError("deadline", "The stage deadline has expired.", consumption_unknown=False)
        if self.before:
            self.before(key, self.context)
        if self.tokens is None:
            # Unknown usage is never zero: no further request, not even a repair, runs on this session.
            raise InferenceOutputError("Token usage is unknown; further inference is blocked.", {"tokens": None},
                                       code="usage_unknown")
        timeout = max(1, timeout_at - time.monotonic()) if timeout_at != float("inf") else None
        try:
            value, usage = await asyncio.to_thread(
                self.execute, self.durable_connection, self.credentials, None, instructions=None, schema=None,
                validator=None, prepared=(request, accept), claim=self.claim, task_key=key, stopped=self.stopped,
                token_budget=self.allowance(token_budget), timeout=timeout, **self.task(stage, key))
        except Exception as exc:
            self.interrupted = not hasattr(exc, "usage")
            self._charge(getattr(exc, "usage", None), key)
            tokens = (getattr(exc, "usage", None) or {}).get("tokens")
            if isinstance(exc, InferenceOutputError) and exc.code in RECOVERABLE and type(tokens) is int:
                # The Engine repairs a malformed answer and narrows an output-limit request only on its own error.
                raise InferenceError(exc.code, str(exc), usage=Usage(total_tokens=tokens), consumption_unknown=False) from exc
            raise
        self._charge(usage, key)
        return value
