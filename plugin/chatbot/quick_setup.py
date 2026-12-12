"""Endpoint connection check for Settings (Test Connection)."""

from __future__ import annotations

import time

from plugin.framework.client.auth import AuthError
from plugin.framework.client.model_fetcher import (
    fetch_catalog_json,
    parse_v1_models_response,
    v1_models_request,
)
from plugin.framework.errors import NetworkError
from plugin.framework.i18n import _


# Test Connection should answer quickly; it is not the 10 s catalog fetch.
_CHECK_TIMEOUT_SEC = 3.5


def _network_error_result(e: NetworkError) -> tuple[bool, str, list[str]]:
    """Map a transport NetworkError to the UI status tuple."""
    if e.code == "HTTP_ERROR":
        status = e.details.get("status")
        if status == 401:
            return False, _("Authentication failed (401 Unauthorized). Please check your API key."), []
        if status == 404:
            return False, _("Models endpoint not found (404). Check the endpoint URL."), []
        if status is not None:
            return False, e.message, []
    elif e.code in ("CONNECTION_ERROR", "CONNECTION_LOST"):
        return False, _("Connection failed: {0}").format(e.message), []
    return False, _("Error: {0}").format(e.message), []


def check_endpoint_connection(endpoint: str, api_key: str = "") -> tuple[bool, str, list[str]]:
    """Test connection to endpoint and return (success, message, models_list)."""
    if not endpoint:
        return False, _("Endpoint URL cannot be empty."), []

    # The GET goes through fetch_catalog_json, the same owner as the catalog fetches.
    built = v1_models_request(endpoint)
    if built is None:
        return False, _("Invalid endpoint URL."), []
    models_url = built[1]

    start_time = time.monotonic()
    try:
        data = fetch_catalog_json(
            endpoint,
            models_url,
            api_key,
            timeout=_CHECK_TIMEOUT_SEC,
            connect_timeout=_CHECK_TIMEOUT_SEC,
            shared=False,
        )
        elapsed_ms = int((time.monotonic() - start_time) * 1000)
        models = parse_v1_models_response(data) or []

        msg = _("✓ Connected successfully! ({0}ms, {1} models available)").format(elapsed_ms, len(models))
        return True, msg, models
    except AuthError:
        return False, _("Authentication setup failed. Check the API key."), []
    except NetworkError as e:
        return _network_error_result(e)
