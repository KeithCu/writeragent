# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Provider-aware auth helpers for LLM HTTP clients.

This module centralizes how we:
- identify a provider from an endpoint URL / config flags
- turn an API key into the correct auth headers
- declare model ID conventions (slug vs bare) for combobox filtering

Model ID styles:
- ``slug``: OpenRouter and Together AI (``org/model`` ids)
- ``bare``: all other registered providers (``gpt-4o``, ``glm-5.2``, ``deepseek-flash``, …)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from plugin.framework.constants import APP_REFERER, APP_TITLE
from plugin.framework.url_utils import normalize_endpoint_url
from plugin.framework.client.http_security import log_target
from plugin.framework.log_redaction import register_known_secret
from plugin.framework.client.provider_detection import get_provider_from_endpoint, is_openrouter_endpoint
from plugin.framework.errors import ConfigError
from plugin.framework.deal_shim import DEAL_MAX_TOKEN, str_bounded, deal


class AuthError(ConfigError):
    """Structured auth error for provider/endpoint configuration problems."""

    provider: str

    def __init__(self, message: str, *, provider: str = "", code: str = "AUTH_ERROR") -> None:
        super().__init__(message, code=code, details={"provider": provider})
        self.provider = provider


@dataclass(frozen=True)
class ProviderConfig:
    """Describes a simple API-key based provider."""

    id: str
    # Header style controls how the API key is attached:
    # - "bearer"   -> Authorization: Bearer <key> (key required)
    # - "x-api-key" -> x-api-key: <key> (key required)
    # - "none"     -> key not required; empty key sends no auth header; a non-empty key becomes Authorization: Bearer in build_auth_headers (Ollama, LM Studio)
    header_style: str = "bearer"
    # Optional static headers that should always be sent for this provider.
    # Host matching lives in provider_detection. This table is auth behavior only.
    extra_headers: dict[str, str] = field(default_factory=dict)
    # Model list / request ``model`` field style: ``bare`` (vendor id) or ``slug`` (org/model).
    model_id_style: str = "bare"


PROVIDERS: dict[str, ProviderConfig] = {
    "openrouter": ProviderConfig(id="openrouter", model_id_style="slug", extra_headers={"HTTP-Referer": APP_REFERER, "X-Title": APP_TITLE}),
    "together": ProviderConfig(id="together", model_id_style="slug"),
    "mistral": ProviderConfig(id="mistral"),
    "openai": ProviderConfig(id="openai"),
    "deepseek": ProviderConfig(id="deepseek"),
    "groq": ProviderConfig(id="groq"),
    "cerebras": ProviderConfig(id="cerebras"),
    "xai": ProviderConfig(id="xai"),
    "anthropic": ProviderConfig(id="anthropic", header_style="x-api-key", extra_headers={"anthropic-version": "2023-06-01"}),
    # Google's official OpenAI-compatible endpoint (/v1beta/openai) requires
    # standard "Authorization: Bearer ***" headers.
    "google": ProviderConfig(id="google"),
    "ollama": ProviderConfig(id="ollama", header_style="none"),
    # Local LM Studio accepts an empty key the way Ollama does. A key, when
    # set, still becomes Authorization: Bearer via build_auth_headers.
    "lmstudio": ProviderConfig(id="lmstudio", header_style="none"),
    "zai": ProviderConfig(id="zai"),
    "nvidia": ProviderConfig(id="nvidia"),
    "huggingface": ProviderConfig(id="huggingface"),
    # Fallback for endpoints we don't recognize explicitly.
    "custom": ProviderConfig(id="custom"),
}


def _deal_provider_id_ok_pytest(provider_id: object) -> bool:
    return provider_id is None or str_bounded(provider_id, DEAL_MAX_TOKEN)


_deal_provider_id_ok = _deal_provider_id_ok_pytest


@deal.pre(lambda provider_id: _deal_provider_id_ok(provider_id))
@deal.post(lambda result: isinstance(result, bool))
def provider_requires_api_key(provider_id: str | None) -> bool:
    """True when a known provider expects an API key (Bearer / x-api-key), not local/anonymous."""
    cfg = PROVIDERS.get(provider_id or "")
    return bool(cfg and provider_id != "custom" and cfg.header_style != "none")


@deal.pre(lambda provider_id: _deal_provider_id_ok(provider_id))
@deal.post(lambda result: isinstance(result, bool))
def provider_requires_slug_model_id(provider_id: str | None) -> bool:
    """True when combobox / LRU entries must use org/model slugs (OpenRouter, Together)."""
    cfg = PROVIDERS.get(provider_id or "")
    return bool(cfg and cfg.model_id_style == "slug")


def _provider_id_for_endpoint(endpoint: str, explicit_is_openrouter: Any) -> str:
    if is_openrouter_endpoint(endpoint, explicit_is_openrouter=explicit_is_openrouter):
        return "openrouter"
    # Match provider by hostname equality, not substring.
    return get_provider_from_endpoint(endpoint) or "custom"


def provider_id_for_config(api_config: dict[str, Any]) -> str:
    """Return the canonical provider id (or ``"custom"``) for *api_config*."""
    endpoint = normalize_endpoint_url(
        str(api_config.get("endpoint") or ""),
        is_openwebui=api_config.get("is_openwebui", False),
    )
    return _provider_id_for_endpoint(endpoint, api_config.get("is_openrouter"))


def resolve_auth_for_config(api_config: dict[str, Any]) -> dict[str, Any]:
    """
    Resolve auth information from an API config dict.

    Design note: this function is intentionally similar in spirit to the
    provider resolution logic in Hermes Agent's auth module:
      https://github.com/NousResearch/hermes-agent/blob/main/hermes-agent/hermes_cli/auth.py
    If Hermes evolves its provider registry or detection heuristics, check
    that file when updating this helper so fixes can be ported across.

    The config is expected to come from plugin.framework.config.get_api_config()
    and must contain at least:
      - endpoint: str
      - api_key: str (may be empty)

    Returns a dict:
      {
        "provider": "<id>",
        "endpoint": "<normalized endpoint>",
        "api_key": "<api key>",
        "header_style": "<style>",
        "headers": { ... provider-specific static headers ... },
      }
    """
    # crosshair: off
    endpoint_raw = str(api_config.get("endpoint") or "")
    is_owu = api_config.get("is_openwebui", False)
    endpoint = normalize_endpoint_url(endpoint_raw, is_openwebui=is_owu)
    api_key = str(api_config.get("api_key") or "").strip()
    # Register here too (dialog overrides can bypass config.py) so RedactingFormatter masks echoed keys.
    register_known_secret(api_key)

    if not endpoint:
        raise AuthError("No endpoint configured.", provider="", code="missing_endpoint")

    provider_id = _provider_id_for_endpoint(endpoint, api_config.get("is_openrouter"))
    provider_cfg = PROVIDERS[provider_id]

    # For well-known hosted providers (OpenRouter, OpenAI, etc.), an API key
    # is required and missing keys are treated as configuration errors.
    if not api_key and provider_requires_api_key(provider_cfg.id):
        # Layering: auth stays a leaf; config pulls in uno_context/queue_executor/keystore, needed only on this missing-key path.
        from plugin.framework.config import api_key_locked_for_endpoint

        # Keys are stored under the endpoint normalized without the Open WebUI rule.
        if api_key_locked_for_endpoint(endpoint_raw):
            raise AuthError("The system keyring is locked. Unlock it to use the saved API key.", provider=provider_id, code="keyring_locked")
        raise AuthError(f"No API key configured for endpoint '{log_target(endpoint)}'.", provider=provider_id, code="missing_api_key")

    return {"provider": provider_cfg.id, "endpoint": endpoint, "api_key": api_key, "header_style": provider_cfg.header_style, "headers": dict(provider_cfg.extra_headers)}


def build_auth_headers(auth_info: dict[str, Any]) -> dict[str, str]:
    """
    Convert a resolved auth descriptor into concrete HTTP headers.

    Does NOT add WriterAgent-specific identification headers (those remain
    the responsibility of the caller, so they can be shared between API and
    other HTTP clients).
    """
    # crosshair: off
    headers: dict[str, str] = {}
    style = (auth_info.get("header_style") or "bearer").lower().strip()
    api_key = str(auth_info.get("api_key") or "").strip()
    if api_key:
        # API key must consist of printable ASCII characters (33 to 126).
        if any(ord(c) < 33 or ord(c) > 126 for c in api_key):
            raise AuthError("API key must be printable ASCII", code="invalid_api_key")
        if style == "x-api-key":
            headers["x-api-key"] = api_key
        else:
            # Send Authorization header across all HTTP paths when an API key is provided.
            headers["Authorization"] = f"Bearer {api_key}"

    # Merge any provider-specific static headers (e.g., version pins).
    extra = auth_info.get("headers") or {}
    existing = {h.lower() for h in headers}
    for k, v in extra.items():
        # Do not overwrite explicitly set auth headers.
        if str(k).lower() in existing:
            continue
        headers[str(k)] = str(v)
        existing.add(str(k).lower())

    return headers
