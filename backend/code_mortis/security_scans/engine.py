"""App access to the Mortis Engine security scan: the fetch, the Trivy installation and the redaction key."""

import base64
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from mortis_engine.security_scans import engine as native
from mortis_engine.security_scans import scanner

from code_mortis.core import process
from code_mortis.core import source as git_source
from code_mortis.core.config import settings
from code_mortis.core.errors import engine_stopped
from code_mortis.core.security import clean_text, safe_repo_name
from code_mortis.reviews import verification
from code_mortis.schemas.security import (
    SecurityCitation,
)
from code_mortis.security_scans import policy

POLICY, SEVERITIES = native.POLICY, native.SEVERITIES
TASK_CONTRACT = policy.TASK_CONTRACT


def secure_digest(value):
    return native.secure_digest(value, settings().encryption_key.encode())


def redact_secrets(text, values, rules=(), stopped=None):
    key = settings().encryption_key.encode()
    check_stopped = (lambda: engine_stopped(stopped)) if stopped else None
    if "ghs_" in text:
        # Discover historical matches on the original bytes. The app's renderer also
        # preserves empty lines in multiline credentials that overlap a token.
        if rules:
            native.redact_secrets(text, values, rules, check_stopped, key=key)
        return clean_text(text, values, preserve_lines=True)
    return native.redact_secrets(text, values, rules, check_stopped, key=key)


def redacted_context(item, value, structural=False):
    try:
        return native.redacted_context(item, value, structural=structural)
    except native.ResultValidationError as exc:
        # App callers settle a withheld task with its usage.
        raise verification.VerificationOutputError(str(exc), {"tokens": 0}, feedback=exc.feedback) from exc


@contextmanager
def fetched(full_name, sha, previous_shas, token, stopped):
    """A private local repository with the scanned commit and the commits of earlier findings."""
    safe_repo_name(full_name)
    if any(not re.fullmatch(r"[0-9a-f]{40}", value) for value in [sha, *previous_shas]):
        raise ValueError("Security scan commit references are invalid.")
    with tempfile.TemporaryDirectory(prefix="mortis-security-", dir=settings().work_dir) as temp:
        root, env = Path(temp), process.child_environment()
        git_source.git(root, env, "init", "--quiet", stopped=stopped)
        authorization = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        fetch_env = {**env, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
                     "GIT_CONFIG_VALUE_0": f"Authorization: Basic {authorization}"}
        git_source.git(root, fetch_env, "fetch", "--no-tags", "--depth=1", f"https://github.com/{full_name}.git", sha, stopped=stopped)
        for old in set(previous_shas) - {sha}:
            try:
                git_source.git(root, fetch_env, "fetch", "--no-tags", "--depth=1", f"https://github.com/{full_name}.git", old, stopped=stopped)
            except ValueError:
                pass  # Unavailable original evidence prevents resolution, not the new scan.
        yield root


def trivy(item, timeout, stopped):
    """Mortis Engine runs the Trivy installation of the App."""
    config, environment = settings(), process.child_environment()
    # The Engine makes a relative name absolute from the current folder, so a bare `trivy` is looked up in PATH first.
    binary = shutil.which(config.trivy_binary, path=environment.get("PATH")) or config.trivy_binary
    return scanner.trivy(item, timeout, stopped, binary=binary, version=config.trivy_version,
                         cache_dir=config.trivy_cache_dir,
                         env={key: environment[key] for key in ("LANG", "SSL_CERT_FILE", "SSL_CERT_DIR") if key in environment})


def validate_citations(evidence, sources, *, field="evidence", recoveries=None):
    try:
        return native.validate_citations(evidence, sources, field=field, recoveries=recoveries)
    except native.ResultValidationError as exc:
        raise verification.ResultValidationError(str(exc), exc.feedback) from exc


def historical_evidence(item, finding):
    # Older model prose may have drawn on uncited files outside the new policy.
    evidence = finding.get("evidence", {})
    sha = evidence.get("source_sha") if isinstance(evidence, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None
    try:
        citations = [SecurityCitation.model_validate(citation, strict=True).model_dump()
                     for citation in evidence.get("evidence", [])]
        if not citations or any(citation["revision"] != "current" for citation in citations):
            return None
        sources = {path: item.source(path, sha) for path in {citation["path"] for citation in citations}}
        validate_citations(citations, {"current": sources})
    except TimeoutError:
        # A source read can time out independently of the scan.
        engine_stopped(item.stopped)
        return None
    except (ValueError, KeyError, TypeError):
        return None
    return {**{key: finding[key] for key in ("id", "state", "kind", "severity", "path") if key in finding},
            "evidence": {"source_sha": sha, "evidence": citations}}
