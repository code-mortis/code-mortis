"""Read model metadata without sending inference requests or exposing credentials."""

import json

from mortis_engine.discovery import DiscoveryError, list_models

from code_mortis.core.security import safe_endpoint, share_endpoint_policy, unseal
from code_mortis.schemas.common import ModelCatalog, ModelChoice


def credentials_for(body, connection=None):
    old = json.loads(unseal(connection.secret)) if connection else {}
    # A draft can point anywhere an admin allows, but saved secrets belong to one endpoint.
    # Amazon Bedrock has no endpoint of its own to compare; a stored key is dropped when the connection moves to it.
    url, saved_url = (("" if item.protocol == "anthropic-bedrock" else item.base_url.rstrip("/")) if item else None
                      for item in (body, connection))
    if connection and url != saved_url:
        if url and body.api_key is None and old.get("api_key"):
            raise ValueError("Enter a replacement API key before using a different endpoint.")
        if url and body.extra_headers is None and old.get("extra_headers"):
            raise ValueError(
                "Replace or clear stored headers before using a different endpoint."
            )
        old = {}
    return {
        "api_key": body.api_key if body.api_key is not None else old.get("api_key", ""),
        "extra_headers": body.extra_headers
        if body.extra_headers is not None
        else old.get("extra_headers", {}),
    }


def api_models(connection, credentials):
    """Mortis Engine reads the catalog; an endpoint that the App refuses is a validation error."""
    if connection.protocol != "anthropic-bedrock":
        safe_endpoint(connection.base_url)
    share_endpoint_policy()
    try:
        models = list_models({"protocol": connection.protocol, "base_url": connection.base_url,
                              "options": connection.options}, credentials)
    except DiscoveryError as exc:
        return ModelCatalog(source="provider", status=exc.status, message=str(exc))
    return ModelCatalog(source="provider", models=[ModelChoice(id=identity, name=name) for identity, name in models])
