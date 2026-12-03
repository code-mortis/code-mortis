"""Trusted worker transport and validation against the submitted snapshot manifest."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress

from mortis_engine.code_graph.validation import validate_result

from code_mortis.code_graph import errors
from code_mortis.schemas.code_graph import (
    EXTRACTION_SECONDS,
    MAX_REQUEST_BYTES,
    MAX_RESULT_BYTES,
    CodeGraphRequest,
    CodeGraphResult,
)


class ParserUnavailable(errors.GraphError):
    def __init__(self, *, code="parser_unavailable"):
        super().__init__(code, "parser", *errors.PARSER_ERRORS[code])


class ExtractionCancelled(ValueError):
    pass


def _run(body, stopped, deadline):
    with tempfile.TemporaryFile() as request, tempfile.TemporaryFile() as result:
        request.write(body)
        request.seek(0)
        with subprocess.Popen(
            [sys.executable, "-IB", "-m", "code_mortis.code_graph.sandbox", str(os.getpid())],
            env={}, cwd="/", stdin=request, stdout=result, stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            try:
                while True:
                    if stopped():
                        raise ExtractionCancelled("Code graph extraction cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Code graph extraction exceeded the deadline")
                    try:
                        status = process.wait(timeout=min(0.1, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
        if status != 0:
            code = {2: "parser_invalid_request", 3: "parser_invalid_result", 4: "parser_storage_limit",
                    5: "parser_unavailable", -signal.SIGXFSZ: "parser_storage_limit"}.get(status, "parser_terminated")
            raise ParserUnavailable(code=code)
        result.seek(0)
        data = result.read(MAX_RESULT_BYTES + 1)
        if len(data) > MAX_RESULT_BYTES:
            raise ParserUnavailable(code="parser_invalid_result")
        return data


def extract(payload: CodeGraphRequest, stopped=lambda: False) -> CodeGraphResult:
    # Revalidate callers' models too: Pydantic model_copy/model_construct can bypass validators.
    payload = CodeGraphRequest.model_validate(payload.model_dump())
    body = payload.model_dump_json().encode()
    if len(body) > MAX_REQUEST_BYTES:
        raise errors.failure("transport_limit")
    if stopped():
        raise ExtractionCancelled("Code graph extraction cancelled")
    deadline = time.monotonic() + EXTRACTION_SECONDS
    try:
        raw = _run(body, stopped, deadline)
        result = CodeGraphResult.model_validate_json(raw)
        if not {"schema_version", "extractor_version"} <= result.model_fields_set:
            raise ParserUnavailable(code="parser_invalid_result")
        result = validate_result(payload, result)
        if stopped():
            raise ExtractionCancelled("Code graph extraction cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("Parser validation exceeded the deadline")
        return result
    except (ExtractionCancelled, errors.GraphError):
        raise
    except TimeoutError:
        raise ParserUnavailable(code="parser_timeout") from None
    except OSError:
        raise ParserUnavailable() from None
    except ValueError:
        raise ParserUnavailable(code="parser_invalid_result") from None
