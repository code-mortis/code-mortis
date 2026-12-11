import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from mortis_engine.security import clean_text as clean_text
from mortis_engine.security import digest as digest

from code_mortis.core.config import settings


def seal(value: str) -> str:
    return Fernet(settings().encryption_key.encode()).encrypt(value.encode()).decode()


def unseal(value: str) -> str:
    return Fernet(settings().encryption_key.encode()).decrypt(value.encode()).decode() if value else ""


def valid_signature(body: bytes, signature: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def safe_endpoint(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise ValueError("Enter a complete provider URL starting with https:// or http://.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Provider URLs cannot contain credentials, query parameters, or fragments")
    config = settings()
    trusted = {h.strip().lower() for h in config.trusted_endpoint_hosts.split(",") if h.strip()}
    explicitly_trusted = parsed.hostname.lower() in trusted
    if parsed.scheme != "https" and not (config.allow_private_endpoints or explicitly_trusted):
        raise ValueError("This server does not allow unencrypted HTTP provider URLs. Use HTTPS or ask the administrator to review CM_ALLOW_PRIVATE_ENDPOINTS for a trusted local provider.")
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80),
                                       type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("The provider address could not be found. Check the URL and ask the administrator to check server DNS if it is correct.") from exc
    if not addresses:
        raise ValueError("The provider address could not be found. Check the URL and server DNS.")
    if explicitly_trusted:
        return url.rstrip("/")
    for entry in addresses:
        address = ipaddress.ip_address(entry[4][0])
        if address.is_link_local or address.is_unspecified or address.is_multicast:
            raise ValueError("This provider URL points to a protected system or local-network address. Choose a different provider URL.")
        if not address.is_global and not config.allow_private_endpoints:
            raise ValueError("This server does not allow private-network provider addresses. Use an allowed provider or ask the administrator to review CM_ALLOW_PRIVATE_ENDPOINTS for your trusted provider.")
        if parsed.scheme == "http" and not (address.is_private or address.is_loopback):
            raise ValueError("Public provider addresses require HTTPS or explicit trust through CM_TRUSTED_ENDPOINT_HOSTS.")
    return url.rstrip("/")


def share_endpoint_policy():
    """The Engine reads the endpoint policy from the environment. The App also accepts .env settings."""
    config = settings()
    if config.allow_private_endpoints:
        os.environ.setdefault("CM_ALLOW_PRIVATE_ENDPOINTS", "true")
    if config.trusted_endpoint_hosts:
        os.environ.setdefault("CM_TRUSTED_ENDPOINT_HOSTS", config.trusted_endpoint_hosts)


def safe_repo_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
        raise ValueError("Enter a GitHub repository in owner/repository format.")
    return value


def redact_saved_credentials(db, text, repository_ids=None):
    return saved_credential_redactor(db, repository_ids)(text)


def saved_credential_redactor(db, repository_ids=None):
    from sqlalchemy import select

    from code_mortis.models import Connection, SecurityFinding
    from code_mortis.security_scans import engine as security_engine

    credentials = []
    for connection in db.scalars(select(Connection)):
        if connection.secret:
            saved = json.loads(unseal(connection.secret))
            credentials.extend([saved.get("api_key", ""), *saved.get("extra_headers", {}).values()])
    query = select(SecurityFinding.evidence).where(SecurityFinding.kind == "secret")
    if repository_ids is not None:
        query = query.where(SecurityFinding.repository_id.in_(repository_ids))
    evidence = list(db.scalars(query))
    # The engine validates the complete metadata before redacting any text.
    longest_match = max((rule["match_bytes"] for rule in evidence
                         if isinstance(rule, dict) and type(rule.get("match_bytes")) is int), default=0)

    def redact(text):
        return clean_text(security_engine.redact_secrets(text, credentials, evidence))

    def preview_end(text):
        # Historical scan matches are fingerprinted and can span whitespace. Keep enough
        # lookahead to recognize the entire value before exposing its first character.
        return min(max(0, len(text) - longest_match), credential_prefix_end(text, credentials))

    redact.preview_end = preview_end
    return redact


def credential_prefix_end(text, credentials):
    """End of text that cannot be the start of an incomplete known credential."""
    end = len(text)
    for value in filter(None, credentials):
        start = text.find(value[0], max(0, len(text) - len(value) + 1))
        while start >= 0:
            if value.startswith(text[start:]):
                end = min(end, start)
                break
            start = text.find(value[0], start + 1)
    return end
