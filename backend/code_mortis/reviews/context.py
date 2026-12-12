"""Model-only context contracts; stored review results keep their existing shape."""

from types import SimpleNamespace

from mortis_engine.review.context import source_id as source_id

from code_mortis.core.errors import ReviewStopped


def sanitize(value, credentials, stopped=lambda: False, *, usage=None):
    from code_mortis.security_scans import engine as security_engine

    values = credentials.setdefault("redaction_values", [])
    values.extend(value for value in (credentials.get("api_key", ""), *credentials.get("extra_headers", {}).values())
                  if value and value not in values)

    def redact(text):
        if stopped():
            raise ReviewStopped("Review stopped before sanitization.")
        return security_engine.redact_secrets(text, values, credentials.get("redaction_rules", []), stopped=stopped)

    try:
        return security_engine.redacted_context(SimpleNamespace(redact=redact), value)
    except security_engine.verification.VerificationOutputError as exc:
        if usage is not None:
            exc.usage = usage
        raise


def execution_credentials(db, repository_id, credentials, token):
    from sqlalchemy import select

    from code_mortis.models import SecurityFinding

    rules = [dict(row.evidence, path=row.path) for row in db.scalars(select(SecurityFinding).where(
        SecurityFinding.repository_id == repository_id, SecurityFinding.kind == "secret"))]
    return {**credentials, "redaction_values": [token], "redaction_rules": rules}
