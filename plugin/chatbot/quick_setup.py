"""Endpoint connection check for Settings (Test Connection)."""

from __future__ import annotations

import logging
import time

from plugin.framework.client.model_fetcher import (
    model_fetch_auth_headers,
    parse_v1_models_response,
    v1_models_request,
)
from plugin.framework.client.provider_detection import is_openrouter_endpoint, is_openwebui_endpoint
from plugin.framework.client.requests import sync_request
from plugin.framework.config import get_config
from plugin.framework.constants import USER_AGENT
from plugin.framework.errors import NetworkError
from plugin.framework.i18n import _


log = logging.getLogger(__name__)

# Test Connection should answer quickly; it is not the 10 s catalog fetch.
_CHECK_TIMEOUT_SEC = 3.5
# OpenRouter's full catalog is a few MB; 16 MiB caps a runaway body.
_MODELS_MAX_BYTES = 16 * 1024 * 1024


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

    # Same model-list URL and auth headers as fetch_available_models.
    built = v1_models_request(endpoint)
    if built is None:
        return False, _("Invalid endpoint URL."), []
    base, models_url = built

    auth_headers = model_fetch_auth_headers(
        base,
        api_key,
        models_url,
        is_openwebui=is_openwebui_endpoint(endpoint, explicit_is_openwebui=bool(get_config("is_openwebui"))),
        is_openrouter=is_openrouter_endpoint(base, explicit_is_openrouter=bool(get_config("is_openrouter"))),
        log_label="check_endpoint_connection",
    )
    if auth_headers is None:
        return False, _("Authentication setup failed. Check the API key."), []
    headers = {"User-Agent": USER_AGENT, **auth_headers}

    start_time = time.monotonic()
    try:
        # Uses the transport's shared retry budget (same retry as catalog fetches).
        data = sync_request(
            models_url,
            headers=headers,
            parse_json=True,
            timeout=_CHECK_TIMEOUT_SEC,
            connect_timeout=_CHECK_TIMEOUT_SEC,
            max_bytes=_MODELS_MAX_BYTES,
            shared=False,
        )
        elapsed_ms = int((time.monotonic() - start_time) * 1000)
        models = parse_v1_models_response(data) or []

        msg = _("✓ Connected successfully! ({0}ms, {1} models available)").format(elapsed_ms, len(models))
        return True, msg, models
    except NetworkError as e:
        return _network_error_result(e)
    except (OSError, ValueError) as e:
        return False, _("Error: {0}").format(e), []
