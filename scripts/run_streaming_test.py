#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live probe of hosted chat providers through ``LlmClient``.

Runs ten protocol cases (reasoning replay, effort, mid-conversation system
messages, images, parallel tools, prefix stability, and three tool-loop
checks) against the built-in endpoint presets, or against one ``http(s)://``
URL. The script does not import ``plugin.main`` or bootstrap LibreOffice.
API keys are read from the environment, ``writeragent.json``, or the OS
keystore, and are never printed.

Examples (from the repo root):

  python scripts/run_streaming_test.py
  python scripts/run_streaming_test.py --endpoint deepseek,anthropic --json
  python scripts/run_streaming_test.py --list-cases
  python scripts/run_streaming_test.py --prompt "Say hi" --endpoint openrouter
  python scripts/run_streaming_test.py --analyze-resume

Exit codes: 0 when no case failed (SKIP and UNSUPPORTED are not failures),
1 when any case failed, 2 when the command line is invalid.
"""

from __future__ import annotations

import ast
import argparse
import base64
import json
import logging
import os
import struct
import sys
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Sequence

# Repo root on path so ``plugin`` and ``scripts`` import when this file is the program.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from plugin.framework import keystore
from plugin.framework.client.errors import is_image_unsupported_error
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.client.model_fetcher import (
    ENDPOINT_PRESETS,
    fetch_available_models,
    filter_fetched_models,
    sanitize_stored_model_value,
)
from plugin.framework.client.provider_detection import get_provider_from_endpoint
from plugin.framework.client.auth import provider_requires_api_key
from plugin.framework.client.response_normalizers import normalize_message_content
from plugin.framework.client.shim_helpers import cache_read_count
from plugin.framework.client.stream_normalizer import reasoning_replay_from_assistant_response
from plugin.framework.config import api_key_secret_name, parse_config_json_text
from plugin.framework.constants import ModelCapability
from plugin.framework.default_models import PROVIDER_VISION, get_model_capability, get_provider_defaults
from plugin.framework.errors import ConfigError, WriterAgentException
from plugin.framework.log_redaction import is_credential_name, redact_secrets, register_known_secret
from plugin.framework.model_lru import lru_config_key
from plugin.framework.tool_schema import normalize_schema_for_strict_providers
from plugin.framework.url_utils import normalize_endpoint_url
from scripts.eval_2_debug_log import lo_user_profile_dirs

log = logging.getLogger(__name__)

Status = Literal["PASS", "FAIL", "UNSUPPORTED", "SKIP"]

# Acceptance order is the audit set, not the settings-preset order.
ACCEPTANCE_PROVIDERS: tuple[str, ...] = ("together", "openrouter", "anthropic", "google", "deepseek")

# Standard env vars for every built-in preset. Local servers have none.
PROVIDER_ENV_VARS: dict[str, tuple[str, ...]] = {
    "openrouter": ("OPENROUTER_API_KEY",),
    "together": ("TOGETHER_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY", "EVAL_ANTHROPIC_API_KEY"),
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "EVAL_GEMINI_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "cerebras": ("CEREBRAS_API_KEY",),
    "xai": ("XAI_API_KEY",),
    "huggingface": ("HF_TOKEN", "HUGGINGFACE_API_KEY"),
    "nvidia": ("NVIDIA_API_KEY",),
    "zai": ("ZAI_API_KEY",),
    "ollama": (),
    "lmstudio": (),
}

# Hosts that document numeric reasoning levels or pass an effort string through.
# Anthropic, Google, Mistral, xAI, Groq, and Cerebras document names only.
NUMERIC_EFFORT_PROVIDERS: frozenset[str] = frozenset({
    "deepseek", "openrouter", "together", "ollama", "lmstudio", "huggingface", "nvidia", "zai",
})

# Local servers do not report a provider cache-hit counter.
LOCAL_PROVIDERS: frozenset[str] = frozenset({"ollama", "lmstudio"})

# Short names and punctuation variants that are not the canonical provider id.
_PROVIDER_ALIASES: dict[str, str] = {
    "gemini": "google",
    "grok": "xai",
    "claude": "anthropic",
    "hf": "huggingface",
    "nim": "nvidia",
    "z.ai": "zai",
    "lm-studio": "lmstudio",
    "lm_studio": "lmstudio",
    "together-ai": "together",
    "together_ai": "together",
    "google-gemini": "google",
    "google_gemini": "google",
}

_NAMED_EFFORT_ONLY = "provider API documents named effort levels only"
_LOCAL_PREFIX = "local server does not report provider cache-hit stats"


@dataclass
class EndpointPreset:
    label: str
    url: str
    provider: str
    normalized_url: str
    requires_key: bool
    env_vars: tuple[str, ...]


@dataclass
class KeyResolution:
    """Resolved API key. ``key`` is omitted from ``repr`` so a log cannot print it."""

    key: str = field(repr=False)
    source: str
    missing_reason: str


@dataclass
class UsageMetrics:
    prompt_tokens: int | None
    completion_tokens: int | None
    cache_read_tokens: int | None
    cache_read_field: str
    cache_creation_tokens: int | None
    cache_miss_tokens: int | None
    reasoning_tokens: int | None


@dataclass
class PrefixDiff:
    stable: bool
    shared_messages: int
    prev_bytes: int
    curr_bytes: int
    first_diff_section: str
    first_diff_byte: int
    detail: str


@dataclass
class CapturedRequest:
    """One outbound HTTP call. Header values are never stored."""

    method: str
    path: str
    body_bytes: bytes
    body_json: Any
    header_names: list[str]


@dataclass(frozen=True)
class CaseSpec:
    name: str
    category: str
    description: str


@dataclass
class CaseOutcome:
    case: str
    status: Status
    reason: str
    details: dict[str, Any]


@dataclass
class ProviderReport:
    provider: str
    label: str
    endpoint: str
    model: str
    key_source: str
    skipped_reason: str
    results: list[CaseOutcome]


@dataclass
class ProbeArgs:
    reasoning_effort: str | None = None
    timeout: float = 120.0
    global_model: str | None = None
    model_overrides: dict[str, str] = field(default_factory=dict)


# interleaved_thinking is first so a later effort 400 cannot mark effort unsupported
# for this process before the thinking replay request is built.
CASE_SPECS: tuple[CaseSpec, ...] = (
    CaseSpec("interleaved_thinking", "thinking", "Think, call lookup_fact, and replay that reasoning on the next request."),
    CaseSpec("reasoning_effort_named", "effort", "Send a named reasoning effort and record whether the provider kept it."),
    CaseSpec("reasoning_effort_numeric", "effort", "Send reasoning_effort \"2\" and record whether that numeric level reaches the wire."),
    CaseSpec("mid_conversation_system", "system", "Place a system message between turns and check that it stays off the cached prefix."),
    CaseSpec("user_image_input", "image", "Send a solid red PNG and accept the one-word answer red."),
    CaseSpec("parallel_tool_calls", "tools", "Force parallel_tool_calls true, ask for two tool calls in one turn, and return both results by id."),
    CaseSpec("prefix_stability", "prefix", "Append three turns on one cache session and compare the shared request prefix."),
    CaseSpec("multi_round_tool_loop", "tool-loop", "Look up an order id, then its status, and finish with the shipped status and the order id."),
    CaseSpec("tool_error_recovery", "tool-error", "Return a tool error by id, then read Summary or Appendix and include its figure."),
    CaseSpec("max_tokens_truncation", "truncation", "Hit the 24-token cap, then recover with a 4096-token budget on the same connection."),
)

_CASE_INDEX: dict[str, CaseSpec] = {spec.name: spec for spec in CASE_SPECS}


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """One OpenAI-style function tool whose parameters pass strict-provider normalization."""
    parameters = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": normalize_schema_for_strict_providers(parameters),
        },
    }


LOOKUP_FACT = _tool(
    "lookup_fact",
    "Look up a short fact about a topic.",
    {"topic": {"type": "string", "description": "Topic to look up"}},
    ["topic"],
)
CITY_TEMPERATURE = _tool(
    "get_city_temperature",
    "Return the current temperature for a city.",
    {"city": {"type": "string", "description": "City name"}},
    ["city"],
)
CITY_TIMEZONE = _tool(
    "get_city_timezone",
    "Return the IANA timezone for a city.",
    {"city": {"type": "string", "description": "City name"}},
    ["city"],
)
ORDER_ID = _tool(
    "get_order_id",
    "Return the order id for a customer.",
    {"customer": {"type": "string", "description": "Customer name"}},
    ["customer"],
)
ORDER_STATUS = _tool(
    "get_order_status",
    "Return the shipping status for an order id.",
    {"order_id": {"type": "string", "description": "Order id"}},
    ["order_id"],
)
READ_SECTION = _tool(
    "read_section",
    "Read one named section of a report.",
    {"section_name": {"type": "string", "description": "Section name"}},
    ["section_name"],
)
APPLY_MARKDOWN = _tool(
    "apply_markdown",
    "Insert markdown into the document.",
    {"markdown": {"type": "string", "description": "Markdown to insert"}},
    ["markdown"],
)

ANALYZE_PROMPT = (
    "You are a helpful assistant. Write a brief resume for a software engineer in Markdown format. "
    "Use headings, bullet points, and bold text. "
    "Call the apply_markdown tool to insert it into the document. "
    "Do not just output text, you MUST call the tool."
)

# About 250 characters, repeated as Clause 1..45, clears the 1024/2048-token
# cache minimums and DeepSeek's 64-token block without a multi-tens-of-thousands token prompt.
_CLAUSE = (
    "Prompt caching reuses an unchanged request prefix, including tools, system instructions, and earlier messages, "
    "so a later turn pays only for the new suffix. That prefix must stay byte-identical, including whitespace. "
)


def prefix_reference_system() -> str:
    """Stable system text of numbered clauses for the prefix-cache probe."""
    lines = [
        "You are a precise assistant. The numbered clauses are a stable reference. "
        "Answer from them and end with the exact token the user names."
    ]
    for number in range(1, 46):
        lines.append(f"Clause {number}. {_CLAUSE}This is clause {number} and it must stay byte-identical.")
    return "\n".join(lines)


def solid_red_png() -> bytes:
    """16x16 solid bright-red PNG built with the stdlib. No image library."""
    ihdr = struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0)
    row = b"\x00" + (b"\xff\x00\x00" * 16)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(row * 16)) + _png_chunk(b"IEND", b"")


def solid_red_png_data_url() -> str:
    encoded = base64.b64encode(solid_red_png()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def builtin_presets() -> list[EndpointPreset]:
    """One ``EndpointPreset`` per ``ENDPOINT_PRESETS`` row, in that order."""
    presets: list[EndpointPreset] = []
    for label, url in ENDPOINT_PRESETS:
        provider = get_provider_from_endpoint(url) or ""
        presets.append(EndpointPreset(
            label=label,
            url=url,
            provider=provider,
            normalized_url=normalize_endpoint_url(url),
            requires_key=provider_requires_api_key(provider),
            env_vars=PROVIDER_ENV_VARS.get(provider, ()),
        ))
    return presets


def _expand_tokens(raw: Sequence[str] | None) -> list[str]:
    if not raw:
        return []
    tokens: list[str] = []
    for item in raw:
        for part in str(item).split(","):
            text = part.strip()
            if text:
                tokens.append(text)
    return tokens


def _preset_for_token(token: str, presets: list[EndpointPreset]) -> EndpointPreset | None:
    folded = token.strip().casefold()
    alias = _PROVIDER_ALIASES.get(folded)
    for preset in presets:
        if preset.label.casefold() == folded or preset.provider.casefold() == folded:
            return preset
        if alias is not None and preset.provider == alias:
            return preset
    return None


def _preset_from_url(url: str) -> EndpointPreset:
    """One preset for an ``http(s)://`` selector, using the same fields as ``builtin_presets``."""
    try:
        provider = get_provider_from_endpoint(url) or ""
    except ConfigError as exc:
        raise ValueError(f"invalid endpoint URL {url!r}") from exc
    return EndpointPreset(
        label=url,
        url=url,
        provider=provider,
        normalized_url=normalize_endpoint_url(url),
        requires_key=provider_requires_api_key(provider),
        env_vars=PROVIDER_ENV_VARS.get(provider, ()),
    )


def _endpoint_choices(presets: list[EndpointPreset]) -> str:
    names = [preset.provider for preset in presets]
    names.extend(preset.label for preset in presets)
    names.extend(sorted(_PROVIDER_ALIASES))
    names.extend(("all", "acceptance"))
    return ", ".join(names)


def resolve_endpoints(raw_selectors: Sequence[str] | None) -> list[EndpointPreset]:
    """Presets for ``--endpoint``. Empty or ``acceptance`` is the five-provider set.

    ``all`` is every built-in preset. Selectors match a label, a provider id, an
    alias, or an ``http(s)://`` URL, and may be comma-separated. An unknown name
    raises ``ValueError``. Duplicate normalized URLs are kept once.
    """
    presets = builtin_presets()
    by_provider = {preset.provider: preset for preset in presets}
    tokens = _expand_tokens(raw_selectors)
    if not tokens or all(token.casefold() == "acceptance" for token in tokens):
        return [by_provider[name] for name in ACCEPTANCE_PROVIDERS]
    if any(token.casefold() == "all" for token in tokens):
        return list(presets)
    chosen: list[EndpointPreset] = []
    seen: set[str] = set()
    for token in tokens:
        if token.casefold() == "acceptance":
            matches = [by_provider[name] for name in ACCEPTANCE_PROVIDERS]
        elif token.casefold().startswith(("http://", "https://")):
            matches = [_preset_from_url(token)]
        else:
            found = _preset_for_token(token, presets)
            if found is None:
                raise ValueError(f"unknown endpoint {token!r}; choose from: {_endpoint_choices(presets)}")
            matches = [found]
        for preset in matches:
            if preset.normalized_url not in seen:
                seen.add(preset.normalized_url)
                chosen.append(preset)
    return chosen


def load_writeragent_config(
    config_path: Path | None = None,
    *,
    disable_config: bool = False,
    candidates: Sequence[Path] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Return ``(data, path)`` for writeragent.json. A missing file is ``({}, None)``.

    ``candidates``, when set, replaces the LibreOffice profile search and lists
    writeragent.json paths, not directories. ``disable_config`` skips the disk.
    """
    if disable_config:
        return {}, None
    if config_path is not None:
        paths = [config_path]
    elif candidates is not None:
        paths = list(candidates)
    else:
        paths = [directory / "writeragent.json" for directory in lo_user_profile_dirs()]
    for path in paths:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        data = parse_config_json_text(text)
        if isinstance(data, dict):
            return data, path
        return {}, path
    return {}, None


def _slot_raw(slots: Mapping[str, Any], normalized_url: str) -> tuple[str, str] | None:
    """Exact normalized slot, else the first slot that normalizes to the same URL."""
    if normalized_url in slots:
        raw = slots[normalized_url]
        if isinstance(raw, str) and (raw.strip() or keystore.is_ref(raw)):
            return normalized_url, raw
    for slot, raw in slots.items():
        if not isinstance(slot, str) or slot == normalized_url or not isinstance(raw, str):
            continue
        if not raw.strip() and not keystore.is_ref(raw):
            continue
        if normalize_endpoint_url(slot) == normalized_url:
            return slot, raw
    return None


def resolve_api_key_for_preset(
    preset: EndpointPreset,
    *,
    env: Mapping[str, str] | None = None,
    config_data: Mapping[str, Any] | None = None,
    secret_reader: Callable[[str], str | None] | None = None,
    secret_locked: Callable[[str], bool] | None = None,
) -> KeyResolution:
    """Env var, then writeragent.json (plain text or ``keystore:`` ref), then local-empty.

    A non-empty key is registered for log redaction. The keyring is read only
    when the selected slot is a ``keystore:`` reference.
    """
    environ = os.environ if env is None else env
    config = config_data or {}
    reader = keystore.get_secret if secret_reader is None else secret_reader
    locked = keystore.is_locked if secret_locked is None else secret_locked
    for var in preset.env_vars:
        value = str(environ.get(var) or "").strip()
        if value:
            register_known_secret(value)
            return KeyResolution(value, f"env:{var}", "")
    slots = config.get("api_keys_by_endpoint")
    if isinstance(slots, dict):
        matched = _slot_raw(slots, preset.normalized_url)
        if matched is not None:
            slot, raw = matched
            if keystore.is_ref(raw):
                secret_name = api_key_secret_name(slot)
                secret = reader(secret_name)
                text = str(secret or "").strip()
                if text:
                    register_known_secret(text)
                    return KeyResolution(text, "writeragent.json (keystore)", "")
                if locked(secret_name):
                    return KeyResolution("", "", f"keyring locked for {preset.label} (api_keys_by_endpoint[{preset.normalized_url}])")
            else:
                text = raw.strip()
                if text:
                    register_known_secret(text)
                    return KeyResolution(text, "writeragent.json", "")
    if not preset.requires_key:
        return KeyResolution("", "local (no key required)", "")
    checked = ", ".join(preset.env_vars) if preset.env_vars else "(none)"
    return KeyResolution("", "", f"missing API key for {preset.label} (checked env {checked} and writeragent.json api_keys_by_endpoint)")


def parse_model_overrides(raw_models: Sequence[str] | None) -> tuple[str | None, dict[str, str]]:
    """Split repeatable ``--model`` values into ``(global_model, per_provider)``.

    ``PROVIDER=MODEL`` uses the same alias table as ``--endpoint``. A bare value
    replaces the global model. The last bare value wins.
    """
    global_model: str | None = None
    per_provider: dict[str, str] = {}
    presets = builtin_presets()
    for item in raw_models or []:
        text = str(item).strip()
        if not text:
            continue
        if "=" in text:
            provider_token, model = text.split("=", 1)
            found = _preset_for_token(provider_token.strip(), presets)
            if found is None:
                raise ValueError(f"unknown provider in --model {text!r}; choose from: {_endpoint_choices(presets)}")
            per_provider[found.provider] = model.strip()
            continue
        global_model = text
    return global_model, per_provider


def _first_stored_model(raw: Any) -> str:
    if isinstance(raw, list):
        for item in raw:
            cleaned = sanitize_stored_model_value(item)
            if cleaned:
                return cleaned
        return ""
    return sanitize_stored_model_value(raw)


def resolve_model_for_preset(
    preset: EndpointPreset,
    *,
    global_model: str | None = None,
    model_overrides: Mapping[str, str] | None = None,
    config_data: Mapping[str, Any] | None = None,
    live_model_fetcher: Callable[[], list[str] | None] | None = None,
) -> tuple[str, str]:
    """``(model_id, source)``. Source is empty when no model could be resolved.

    Order is the CLI override, ``default_models.py``, writeragent.json LRU or
    active ``text_model``, then ``live_model_fetcher`` (the ``/v1/models`` list).
    """
    overrides = model_overrides or {}
    chosen = str(overrides.get(preset.provider) or "").strip()
    if chosen:
        return chosen, "cli (--model)"
    if global_model and global_model.strip():
        return global_model.strip(), "cli (--model)"
    default_model = str(get_provider_defaults(preset.provider).get("text_model") or "").strip()
    if default_model:
        return default_model, "default_models.py"
    config = config_data or {}
    for lru_key in (lru_config_key("model_lru", preset.url), lru_config_key("model_lru", preset.normalized_url)):
        stored = _first_stored_model(config.get(lru_key))
        if stored:
            return stored, "writeragent.json"
    endpoint = config.get("endpoint", "")
    if isinstance(endpoint, str) and normalize_endpoint_url(endpoint) == preset.normalized_url:
        active = sanitize_stored_model_value(config.get("text_model"))
        if active:
            return active, "writeragent.json"
    if live_model_fetcher is not None:
        fetched = live_model_fetcher()
        if fetched:
            first = str(fetched[0] or "").strip()
            if first:
                return first, "/v1/models"
    return "", ""


def _image_unsupported_reason(preset: EndpointPreset, model: str | None) -> str | None:
    # ``in`` would treat a future ``{"provider": False}`` row as vision-capable.
    # ``has_native_vision`` returns the stored bool; this static check does the same.
    if PROVIDER_VISION.get(preset.provider) or preset.provider == "anthropic":
        return None
    if not model:
        return None
    caps = get_model_capability(model, preset.url)
    if caps & ModelCapability.VISION:
        return None
    if caps != ModelCapability.NONE:
        return f"model '{model}' is text-only in DEFAULT_MODELS (no VISION capability); pass --model with a vision model"
    return None


def select_case_plan(
    preset: EndpointPreset,
    model: str | None,
    *,
    selected_cases: Sequence[str] | None = None,
) -> list[tuple[CaseSpec, str | None]]:
    """Cases in canonical order, with an unsupported reason or ``None`` to run.

    An unknown ``--case`` name raises ``ValueError``. ``None`` means the case
    depends on the live response (a custom model, or a model not chosen yet).
    """
    if selected_cases:
        unknown = [name for name in selected_cases if name not in _CASE_INDEX]
        if unknown:
            valid = ", ".join(spec.name for spec in CASE_SPECS)
            raise ValueError(f"unknown case {unknown[0]!r}; choose from: {valid}")
        wanted = {name for name in selected_cases}
        specs = [spec for spec in CASE_SPECS if spec.name in wanted]
    else:
        specs = list(CASE_SPECS)
    plan: list[tuple[CaseSpec, str | None]] = []
    for spec in specs:
        reason: str | None = None
        if spec.name == "reasoning_effort_numeric" and preset.provider not in NUMERIC_EFFORT_PROVIDERS:
            reason = _NAMED_EFFORT_ONLY
        elif spec.name == "user_image_input":
            reason = _image_unsupported_reason(preset, model)
        elif spec.name == "prefix_stability" and preset.provider in LOCAL_PROVIDERS:
            reason = _LOCAL_PREFIX
        plan.append((spec, reason))
    return plan


class ProbeRecorder:
    """Records each ``LlmClient`` HTTP send on one instance, without header values.

    ``rewrite_body`` is the only edit of a send. ``attach`` applies it before
    recording, so the logged body is the one that leaves.
    """

    def __init__(self) -> None:
        self.requests: list[CapturedRequest] = []
        self.rewrite_body: Callable[[Any], Any] | None = None

    def attach(self, client: LlmClient) -> Callable[[], None]:
        """Wrap ``client._transport.send``. The returned callable restores it."""
        original = client._transport.send

        def wrapped(method: str, path: str, body: Any, headers: dict[str, str] | None = None, *args: Any, **kwargs: Any) -> Any:
            rewrite = self.rewrite_body
            if rewrite is not None:
                body = rewrite(body)
            raw = body if isinstance(body, bytes) else str(body or "").encode("utf-8")
            parsed: Any = None
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
            names = [name for name in (headers or {}) if not is_credential_name(name)]
            self.requests.append(CapturedRequest(method, path, raw, parsed, names))
            return original(method, path, body, headers, *args, **kwargs)

        client._transport.send = wrapped

        def uninstall() -> None:
            if client._transport.send is wrapped:
                client._transport.send = original

        return uninstall


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def parse_usage_metrics(usage: Any) -> UsageMetrics:
    """Token counts from a usage object. ``True`` is not a count of 1.

    The cache field follows ``cache_read_count``: Anthropic
    ``cache_read_input_tokens``, then ``prompt_tokens_details.cached_tokens``,
    then DeepSeek ``prompt_cache_hit_tokens``.
    """
    prompt_tokens = None
    completion_tokens = None
    cache_field = ""
    creation = None
    miss = None
    reasoning = None
    if isinstance(usage, dict):
        if _as_int(usage.get("cache_read_input_tokens")) is not None:
            cache_field = "cache_read_input_tokens"
        else:
            details = usage.get("prompt_tokens_details")
            cached = details.get("cached_tokens") if isinstance(details, dict) else None
            if _as_int(cached) is not None:
                cache_field = "prompt_tokens_details.cached_tokens"
            elif _as_int(usage.get("prompt_cache_hit_tokens")) is not None:
                cache_field = "prompt_cache_hit_tokens"
        prompt_tokens = _as_int(usage.get("prompt_tokens"))
        if prompt_tokens is None:
            prompt_tokens = _as_int(usage.get("input_tokens"))
        completion_tokens = _as_int(usage.get("completion_tokens"))
        if completion_tokens is None:
            completion_tokens = _as_int(usage.get("output_tokens"))
        creation = _as_int(usage.get("cache_creation_input_tokens"))
        miss = _as_int(usage.get("prompt_cache_miss_tokens"))
        completion_details = usage.get("completion_tokens_details")
        if isinstance(completion_details, dict):
            reasoning = _as_int(completion_details.get("reasoning_tokens"))
    return UsageMetrics(
        prompt_tokens,
        completion_tokens,
        cache_read_count(usage),
        cache_field,
        creation,
        miss,
        reasoning,
    )


def _canon(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _first_diff_byte(prev: bytes, curr: bytes) -> int:
    limit = min(len(prev), len(curr))
    for index in range(limit):
        if prev[index] != curr[index]:
            return index
    return limit


def compare_request_prefix(prev_body: Mapping[str, Any], curr_body: Mapping[str, Any]) -> PrefixDiff:
    """Byte-compare the cached prefix: tools, system, instructions, then shared messages.

    Per-turn fields such as ``max_tokens`` and Anthropic
    ``diagnostics.previous_message_id`` are ignored. A shorter message list is
    unstable even when the remaining messages match.
    """
    prev_messages = prev_body.get("messages") if isinstance(prev_body.get("messages"), list) else []
    curr_messages = curr_body.get("messages") if isinstance(curr_body.get("messages"), list) else []
    shrunk = len(curr_messages) < len(prev_messages)
    shared = len(curr_messages) if shrunk else len(prev_messages)
    sections: list[tuple[str, Any, Any]] = [
        ("tools", prev_body.get("tools"), curr_body.get("tools")),
        ("system", prev_body.get("system"), curr_body.get("system")),
        ("instructions", prev_body.get("instructions"), curr_body.get("instructions")),
    ]
    for index in range(shared):
        sections.append((f"messages[{index}]", prev_messages[index], curr_messages[index]))
    prev_prefix = (prev_body.get("tools"), prev_body.get("system"), prev_body.get("instructions"), prev_messages[:shared])
    curr_prefix = (curr_body.get("tools"), curr_body.get("system"), curr_body.get("instructions"), curr_messages[:shared])
    prev_bytes = len(_canon(prev_prefix))
    curr_bytes = len(_canon(curr_prefix))
    for name, prev_value, curr_value in sections:
        prev_raw = _canon(prev_value)
        curr_raw = _canon(curr_value)
        if prev_raw != curr_raw:
            diff_at = _first_diff_byte(prev_raw, curr_raw)
            return PrefixDiff(False, shared, prev_bytes, curr_bytes, name, diff_at, f"{name} differs at byte {diff_at}")
    if shrunk:
        return PrefixDiff(False, shared, prev_bytes, curr_bytes, "messages", 0, "message list shrunk")
    return PrefixDiff(True, shared, prev_bytes, curr_bytes, "", -1, "")


def make_probe_client(preset: EndpointPreset, model: str, api_key: str, timeout: float) -> LlmClient:
    """One ``LlmClient`` for this probe. ``api_key`` is always set, even when empty.

    An absent key would make ``fill_api_key`` read LibreOffice config. The probe
    has already resolved the key, so the slot stays on the dict.
    """
    config: dict[str, Any] = {
        "endpoint": preset.url,
        "api_key": api_key,
        "model": model,
        "request_timeout": timeout,
        "is_openrouter": preset.provider == "openrouter",
    }
    return LlmClient(config, None, register_with_send=False)


def http_status(exc: BaseException) -> int | None:
    if not isinstance(exc, WriterAgentException):
        return None
    status = exc.details.get("status")
    if isinstance(status, bool) or not isinstance(status, int):
        return None
    return status


def failure_from_exception(case: str, exc: BaseException, secrets: list[str], details: dict[str, Any] | None = None) -> CaseOutcome:
    status = http_status(exc)
    prefix = f"HTTP {status}: " if status is not None else ""
    # Provider failures are probe results. The traceback is not logged: it would
    # copy an exception message that may echo the API key.
    reason = redact_secrets(f"{prefix}{type(exc).__name__}: {exc}", secrets)
    payload = dict(details or {})
    if status is not None:
        payload["http_status"] = status
    # Text mode already prints this line. ``log.error`` with no handler would print it again.
    log.debug("probe case %s failed: %s", case, reason)
    return CaseOutcome(case, "FAIL", reason, payload)


def excerpt(text: str, secrets: list[str], limit: int = 160) -> str:
    # Redact before truncating. A secret that starts near the limit would otherwise
    # be cut into a prefix that no longer matches the full value.
    flat = redact_secrets(" ".join(str(text or "").split()), secrets)
    if len(flat) > limit:
        flat = flat[:limit] + "..."
    return flat


def tool_calls_of(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    calls = result.get("tool_calls")
    if not isinstance(calls, list):
        return []
    return [call for call in calls if isinstance(call, dict)]


# Shown instead of a content mismatch when the model spent the whole cap thinking.
_OUTPUT_BUDGET_REASON = "output budget ran out (finish_reason=length, empty content)"


def output_budget_exhausted(result: Mapping[str, Any] | None) -> bool:
    """True when ``finish_reason`` is length and the turn has no content or tool call.

    A later text comparison would blame the model for a reply it had no room to emit.
    Tool calls still count as a result: the turn produced something to judge.
    """
    if not isinstance(result, dict):
        return False
    if str(result.get("finish_reason") or "") != "length":
        return False
    if str(result.get("content") or "").strip():
        return False
    return not tool_calls_of(result)


def tool_name(call: Mapping[str, Any]) -> str:
    function = call.get("function")
    if isinstance(function, dict) and isinstance(function.get("name"), str):
        return function["name"]
    name = call.get("name")
    return name if isinstance(name, str) else ""


def _call_list(calls: Sequence[Mapping[str, Any]]) -> str:
    """Comma-separated tool names, or ``none`` when the turn returned no calls."""
    names = [tool_name(call) or "(unnamed)" for call in calls]
    return ", ".join(names) if names else "none"


def tool_args(call: Mapping[str, Any]) -> dict[str, Any]:
    function = call.get("function")
    raw = function.get("arguments") if isinstance(function, dict) else call.get("arguments")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def tool_call_id(call: Mapping[str, Any]) -> str:
    ident = call.get("id")
    return ident if isinstance(ident, str) else ""


def id_problem(calls: Sequence[Mapping[str, Any]]) -> str:
    ids = [tool_call_id(call) for call in calls]
    if any(not ident for ident in ids):
        return "a tool call id was empty"
    if len(set(ids)) != len(ids):
        return "tool call ids were not unique"
    return ""


def assistant_message(result: Mapping[str, Any]) -> dict[str, Any]:
    """Assistant turn plus the reasoning replay ``LlmClient`` already merged onto it."""
    message: dict[str, Any] = {"role": "assistant", "content": result.get("content") or ""}
    calls = tool_calls_of(result)
    if calls:
        message["tool_calls"] = calls
    replay = reasoning_replay_from_assistant_response(result)
    if replay:
        message.update(replay)
    return message


def tool_message(tool_id: str, content: str) -> dict[str, str]:
    return {"role": "tool", "tool_call_id": tool_id, "content": content}


# Reasoning models spend a small cap on thinking and return empty content.
# 1024 is the floor for a normal probe turn. The truncation recovery turn
# uses 4096 because Gemini Hydrogen still came back empty below that.
PROBE_MAX_TOKENS = 1024
PROBE_RECOVERY_MAX_TOKENS = 4096


def stream_turn(
    client: LlmClient,
    messages: list[Any],
    secrets: list[str],
    case: str,
    *,
    tools: list[dict[str, Any]] | None = None,
    max_tokens: int = PROBE_MAX_TOKENS,
    cache_session_id: str | None = None,
    on_thinking: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any] | None, CaseOutcome | None]:
    try:
        result = client.stream_request_with_tools(
            messages,
            max_tokens=max_tokens,
            tools=tools,
            cache_session_id=cache_session_id,
            append_thinking_callback=on_thinking,
        )
    except Exception as exc:
        return None, failure_from_exception(case, exc, secrets)
    return result, None


def bodies_since(recorder: ProbeRecorder, start: int) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for req in recorder.requests[start:]:
        if isinstance(req.body_json, dict):
            found.append(req.body_json)
    return found


def last_body_since(recorder: ProbeRecorder, start: int) -> dict[str, Any]:
    found = bodies_since(recorder, start)
    return found[-1] if found else {}


def effort_field(body: Mapping[str, Any]) -> tuple[str, str]:
    """``(dotted field, value)`` for the effort the shim actually wrote, or ``("", "")``."""
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("effort") is not None and not isinstance(reasoning.get("effort"), bool):
        return "reasoning.effort", str(reasoning["effort"])
    output = body.get("output_config")
    if isinstance(output, dict) and output.get("effort") is not None and not isinstance(output.get("effort"), bool):
        return "output_config.effort", str(output["effort"])
    raw = body.get("reasoning_effort")
    if raw is not None and not isinstance(raw, bool):
        return "reasoning_effort", str(raw)
    return "", ""


def expected_effort_field(provider: str) -> str:
    if provider == "openrouter":
        return "reasoning.effort"
    if provider == "anthropic":
        return "output_config.effort"
    return "reasoning_effort"


def top_system_text(body: Mapping[str, Any]) -> str:
    return "\n".join(normalize_message_content(body.get(key)) or "" for key in ("system", "instructions"))


def _shim_body(client: LlmClient, messages: list[Any], max_tokens: int) -> dict[str, Any]:
    """JSON ``make_chat_request`` builds, before ``accepted_effort_body`` rewrites the wire."""
    _method, _path, body, _headers = client.make_chat_request(messages, max_tokens, stream=True)
    raw = body if isinstance(body, bytes) else str(body or "").encode("utf-8")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _body_has_key(value: Any, key: str) -> bool:
    if isinstance(value, dict):
        if key in value:
            return True
        return any(_body_has_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_body_has_key(item, key) for item in value)
    return False


def thinking_absence_reason(preset: EndpointPreset, body: Mapping[str, Any]) -> str:
    """Why turn 1 had no thinking. Names a missing request field when the client never asked."""
    if preset.provider == "anthropic" and not _body_has_key(body, "thinking"):
        return "request had no `thinking` field (legacy model or non-thinking effort)"
    if preset.provider == "google" and not _body_has_key(body, "include_thoughts"):
        return "no include_thoughts requested"
    return "model emitted no thinking or reasoning"


def message_has_reasoning(message: Mapping[str, Any]) -> bool:
    for key in ("reasoning_content", "reasoning", "reasoning_details"):
        if message.get(key):
            return True
    content = message.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("thinking", "redacted_thinking"):
                return True
    return False


def body_replays_reasoning(body: Mapping[str, Any]) -> bool:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "assistant" and message_has_reasoning(message):
            return True
    return False


def think_tag_leaked(content: str) -> bool:
    lowered = content.lower()
    return "<think>" in lowered or "</think>" in lowered


def image_shape_problem(body: Mapping[str, Any], provider: str) -> str:
    """Empty when the outbound user turn has the provider's image block."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return "request has no messages"
    if provider == "anthropic":
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "image":
                    continue
                source = part.get("source")
                if isinstance(source, dict) and source.get("type") == "base64":
                    return ""
        return "Anthropic image block missing source.type=base64"
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                return ""
    return "image_url missing from the outbound user message"


def _finish(case: str, status: Status, reason: str, details: dict[str, Any] | None = None) -> CaseOutcome:
    return CaseOutcome(case, status, reason, details or {})


def _budget_outcome(case: str, result: Mapping[str, Any] | None) -> CaseOutcome | None:
    """The one FAIL cell for an empty ``length`` turn, or None when the turn can be judged.

    Each case calls this once for a turn it grades on content, so the reason
    and details stay the same across cases.
    """
    if not output_budget_exhausted(result):
        return None
    return _finish(case, "FAIL", _OUTPUT_BUDGET_REASON, {"finish_reason": "length"})


def run_interleaved_thinking(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    case = "interleaved_thinking"
    thinking: list[str] = []
    messages: list[Any] = [{
        "role": "user",
        "content": "Think briefly, then call lookup_fact with topic prefix_cache. Do not answer before the tool returns.",
    }]
    result, failure = stream_turn(
        client, messages, secrets, case, tools=[LOOKUP_FACT], max_tokens=PROBE_MAX_TOKENS, on_thinking=thinking.append,
    )
    if failure is not None:
        return failure
    assert result is not None
    budget = _budget_outcome(case, result)
    if budget is not None:
        return budget
    content = str(result.get("content") or "")
    if think_tag_leaked(content):
        return _finish(case, "FAIL", "think tags leaked into content", {"excerpt": excerpt(content, secrets)})
    replay = reasoning_replay_from_assistant_response(result)
    produced = any(chunk.strip() for chunk in thinking) or bool(replay)
    if not produced:
        first_body = recorder.requests[0].body_json if recorder.requests and isinstance(recorder.requests[0].body_json, dict) else {}
        return _finish(case, "UNSUPPORTED", thinking_absence_reason(preset, first_body), {"finish_reason": result.get("finish_reason")})
    calls = tool_calls_of(result)
    if not calls:
        return _finish(case, "FAIL", "turn 1 emitted thinking but did not call lookup_fact", {"finish_reason": result.get("finish_reason")})
    messages.append(assistant_message(result))
    problem = id_problem(calls)
    if problem:
        return _finish(case, "FAIL", problem, {})
    for call in calls:
        messages.append(tool_message(tool_call_id(call), '{"topic": "prefix_cache", "fact": "A stable prefix is cached."}'))
    start = len(recorder.requests)
    second, failure = stream_turn(client, messages, secrets, case, tools=[LOOKUP_FACT], max_tokens=PROBE_MAX_TOKENS)
    if failure is not None:
        return failure
    body = last_body_since(recorder, start)
    if not body_replays_reasoning(body):
        if preset.provider == "anthropic":
            return _finish(
                case,
                "UNSUPPORTED",
                "turn 1 emitted thinking; anthropic_shim does not replay thinking blocks (docs/chat/chat-prompt-caching.md)",
                {},
            )
        return _finish(case, "FAIL", "turn 1 emitted thinking but the next request did not replay a reasoning field", {})
    assert second is not None
    return _finish(case, "PASS", "thinking was separated from content and replayed", {"finish_reason": second.get("finish_reason")})


def run_reasoning_effort_named(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    case = "reasoning_effort_named"
    messages = [{"role": "user", "content": "What is 17 * 23? Reply with the number only."}]
    # The shim body is the effort we meant to send. ``accepted_effort_body`` can
    # strip it before the first wire call when an earlier case in this process
    # already learned that this model rejects the parameter.
    built = _shim_body(client, messages, PROBE_MAX_TOKENS)
    _result, failure = stream_turn(client, messages, secrets, case, max_tokens=PROBE_MAX_TOKENS)
    bodies = bodies_since(recorder, 0)
    first = bodies[0] if bodies else {}
    last = bodies[-1] if bodies else {}
    expected = expected_effort_field(preset.provider)
    built_field, built_value = effort_field(built)
    _first_field, first_value = effort_field(first)
    _last_field, last_value = effort_field(last)
    if built_field != expected or not built_value:
        return _finish(case, "FAIL", f"expected {expected} on the request the shim builds; saw {built_field or 'nothing'}", {})
    # A request that fails is FAIL even when an earlier case already removed effort
    # from the wire body. The empty-effort result below is only for a reply that arrived.
    if failure is not None:
        return failure
    if not bodies:
        return _finish(case, "FAIL", "request body was not recorded", {})
    if not first_value:
        return _finish(case, "UNSUPPORTED", "effort already rejected for this model earlier in the run", {})
    if not last_value:
        return _finish(case, "UNSUPPORTED", "provider rejected reasoning effort; the retry omitted the effort field", {})
    if last_value != built_value:
        return _finish(case, "PASS", f"accepted {expected}={last_value} after {built_value} was rejected", {"effort": last_value})
    return _finish(case, "PASS", f"accepted {expected}={last_value}", {"effort": last_value})


def run_reasoning_effort_numeric(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    """Numeric strings are outside the named effort vocabulary, so a missing wire field fails the probe."""
    case = "reasoning_effort_numeric"
    messages = [{"role": "user", "content": "What is 17 * 23? Reply with the number only."}]
    _result, failure = stream_turn(client, messages, secrets, case, max_tokens=PROBE_MAX_TOKENS)
    bodies = bodies_since(recorder, 0)
    first = bodies[0] if bodies else {}
    field_name, value = effort_field(first)
    if value != "2":
        return _finish(case, "FAIL", "numeric reasoning_effort '2' did not reach the wire body", {"saw": value})
    if failure is not None:
        status = failure.details.get("http_status")
        if isinstance(status, int) and not isinstance(status, bool) and 400 <= status < 600:
            return _finish(case, "FAIL", f"provider rejected numeric effort with HTTP {status}", failure.details)
        return failure
    return _finish(case, "PASS", f"accepted {field_name}={value}", {"effort": value})


def run_mid_conversation_system(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    case = "mid_conversation_system"
    messages: list[Any] = [
        {"role": "system", "content": "You are a concise assistant."},
        {"role": "user", "content": "Reply with the word ALPHA."},
    ]
    first, failure = stream_turn(client, messages, secrets, case, max_tokens=PROBE_MAX_TOKENS)
    turn1 = last_body_since(recorder, 0)
    if failure is not None:
        return failure
    assert first is not None
    messages.append(assistant_message(first))
    messages.append({"role": "system", "content": "New rule: end every reply with the exact token ZETA-9."})
    messages.append({"role": "user", "content": "Say hello in three words."})
    start = len(recorder.requests)
    second, failure = stream_turn(client, messages, secrets, case, max_tokens=PROBE_MAX_TOKENS)
    turn2 = last_body_since(recorder, start)
    if failure is not None:
        return failure
    assert second is not None
    budget = _budget_outcome(case, second)
    if budget is not None:
        return budget
    content = str(second.get("content") or "")
    echoed = "ZETA-9" in content
    echo = "echoed ZETA-9" if echoed else "did not echo ZETA-9"
    hoisted = "ZETA-9" in top_system_text(turn2) and top_system_text(turn1) != top_system_text(turn2)
    kept = False
    wire_messages = turn2.get("messages")
    if isinstance(wire_messages, list):
        for index, message in enumerate(wire_messages):
            if index == 0 or not isinstance(message, dict):
                continue
            if message.get("role") in ("system", "developer") and "ZETA-9" in (normalize_message_content(message.get("content")) or ""):
                kept = True
                break
    # Anthropic Messages has no mid-conversation system role, so the shim folds
    # that message into the top-level system field. A model that echoes ZETA-9
    # obeyed the hoisted rule; the thread shape itself is unsupported.
    if hoisted and echoed:
        return _finish(case, "UNSUPPORTED", f"mid-conversation system was hoisted into the top-level system field; model {echo}", {})
    if hoisted:
        return _finish(case, "FAIL", f"mid-conversation system was hoisted into the top-level system field; model {echo}", {})
    if not kept:
        return _finish(case, "FAIL", f"mid-conversation system was not kept after the first message; model {echo}", {})
    diff = compare_request_prefix(turn1, turn2)
    if not diff.stable:
        return _finish(case, "FAIL", f"turn 1 prefix changed at {diff.first_diff_section} byte {diff.first_diff_byte}", {"detail": diff.detail})
    if not echoed:
        return _finish(case, "FAIL", f"ZETA-9 missing from the reply: {excerpt(content, secrets)}", {})
    return _finish(case, "PASS", "mid-conversation system kept; ZETA-9 present", {})


def run_user_image_input(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    case = "user_image_input"
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "What single primary color is this solid-color image? Reply with one word."},
            {"type": "image_url", "image_url": {"url": solid_red_png_data_url()}},
        ],
    }]
    try:
        result = client.stream_request_with_tools(messages, max_tokens=PROBE_MAX_TOKENS)
    except Exception as exc:
        if is_image_unsupported_error(exc):
            return _finish(case, "UNSUPPORTED", redact_secrets(str(exc), secrets), {})
        return failure_from_exception(case, exc, secrets)
    shape = image_shape_problem(last_body_since(recorder, 0), preset.provider)
    if shape:
        return _finish(case, "FAIL", shape, {})
    budget = _budget_outcome(case, result)
    if budget is not None:
        return budget
    content = str(result.get("content") or "")
    if content.strip().strip(".!*\"'` ").casefold() == "red":
        return _finish(case, "PASS", "image block accepted and the reply named red", {})
    return _finish(case, "FAIL", f"reply did not name red: {excerpt(content, secrets)}", {"finish_reason": result.get("finish_reason")})


def _with_parallel_tool_calls(body: Any) -> Any:
    """Set ``parallel_tool_calls`` true when the shim already wrote the flag.

    Anthropic Messages has no such field. Leaving that body untouched keeps the
    request valid; the Messages API already returns several ``tool_use`` blocks.
    The replacement bytes are ``json.dumps(parsed).encode("utf-8")``, the same
    call ``BaseProviderShim._post`` and ``_pop_effort`` use, so a non-ASCII
    prompt does not change the other prefix bytes.
    """
    if isinstance(body, bytes):
        raw = body
    elif isinstance(body, str):
        raw = body.encode("utf-8")
    else:
        return body
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body
    if not isinstance(parsed, dict) or "parallel_tool_calls" not in parsed or parsed.get("parallel_tool_calls") is True:
        return body
    parsed["parallel_tool_calls"] = True
    return json.dumps(parsed).encode("utf-8")


_FORCED_PARALLEL_NOTE = "(flag forced; shipped client sends false)"


def _note_forced_parallel(outcome: CaseOutcome) -> CaseOutcome:
    """Add the forced-flag note to this case's own verdict.

    An empty length turn keeps the shared budget reason and details so that
    cell matches the other cases.
    """
    if outcome.reason == _OUTPUT_BUDGET_REASON:
        return outcome
    reason = outcome.reason
    if _FORCED_PARALLEL_NOTE not in reason:
        reason = f"{reason} {_FORCED_PARALLEL_NOTE}".strip()
    details = dict(outcome.details)
    details["forced_parallel_tool_calls"] = True
    return CaseOutcome(outcome.case, outcome.status, reason, details)


def _parallel_tool_call_verdict(client: LlmClient, recorder: ProbeRecorder, secrets: list[str]) -> CaseOutcome:
    """Judge the two turns. The caller rewrites the flag and marks the outcome."""
    case = "parallel_tool_calls"
    messages: list[Any] = [{
        "role": "user",
        "content": "Call BOTH get_city_temperature(city='Tokyo') and get_city_timezone(city='Tokyo') in the SAME turn before answering.",
    }]
    result, failure = stream_turn(client, messages, secrets, case, tools=[CITY_TEMPERATURE, CITY_TIMEZONE], max_tokens=PROBE_MAX_TOKENS)
    if failure is not None:
        return failure
    assert result is not None
    body = last_body_since(recorder, 0)
    calls = tool_calls_of(result)
    summary = _call_list(calls)
    if "parallel_tool_calls" in body and body.get("parallel_tool_calls") is not True:
        return _finish(case, "FAIL", f"request left parallel_tool_calls={body.get('parallel_tool_calls')!r}; turn 1 returned {len(calls)} tool call(s): {summary}", {
            "parallel_tool_calls": body.get("parallel_tool_calls"),
            "tool_call_count": len(calls),
        })
    if len(calls) < 2:
        budget = _budget_outcome(case, result)
        if budget is not None:
            return budget
        return _finish(case, "FAIL", f"turn 1 returned {len(calls)} tool call(s): {summary}; finish_reason={result.get('finish_reason')}", {
            "parallel_tool_calls": body.get("parallel_tool_calls"),
            "tool_call_count": len(calls),
        })
    problem = id_problem(calls)
    if problem:
        return _finish(case, "FAIL", problem, {})
    messages.append(assistant_message(result))
    for call in calls:
        name = tool_name(call)
        payload = "18C" if name == "get_city_temperature" else "Asia/Tokyo" if name == "get_city_timezone" else "unknown"
        messages.append(tool_message(tool_call_id(call), payload))
    second, failure = stream_turn(client, messages, secrets, case, tools=[CITY_TEMPERATURE, CITY_TIMEZONE], max_tokens=PROBE_MAX_TOKENS)
    if failure is not None:
        return failure
    assert second is not None
    budget = _budget_outcome(case, second)
    if budget is not None:
        return budget
    content = str(second.get("content") or "")
    folded = content.casefold()
    if "18" in folded and "asia/tokyo" in folded:
        return _finish(case, "PASS", "both tool results were accepted", {})
    return _finish(case, "FAIL", f"turn 2 did not mention both results (calls: {summary}): {excerpt(content, secrets)}", {"finish_reason": second.get("finish_reason")})


def run_parallel_tool_calls(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    """Force ``parallel_tool_calls`` true, then require two tool calls.

    Chat and Responses shims hardcode the flag false. This case sets
    ``ProbeRecorder.rewrite_body`` for these requests only and does not write
    writeragent.json. The recorder applies that rewrite before it records the
    body, so the logged request is the one that asks for parallel calls.
    PASS means two calls came back and the next turn accepted both results.
    """
    recorder.rewrite_body = _with_parallel_tool_calls
    try:
        return _note_forced_parallel(_parallel_tool_call_verdict(client, recorder, secrets))
    finally:
        recorder.rewrite_body = None


def _usage_note(metrics: UsageMetrics) -> str:
    if metrics.cache_read_tokens is None:
        return "usage/cache stats omitted by provider"
    if metrics.cache_read_tokens == 0:
        return "cache-hit tokens were 0"
    return ""


def _turn_usage(metrics: UsageMetrics, turn: int, diff: PrefixDiff | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "turn": turn,
        "prompt_tokens": metrics.prompt_tokens,
        "completion_tokens": metrics.completion_tokens,
        "cache_read_tokens": metrics.cache_read_tokens,
        "cache_read_field": metrics.cache_read_field,
        "cache_creation_tokens": metrics.cache_creation_tokens,
        "cache_miss_tokens": metrics.cache_miss_tokens,
        "reasoning_tokens": metrics.reasoning_tokens,
        "note": _usage_note(metrics),
    }
    if diff is not None:
        payload["prefix_stable"] = diff.stable
        payload["prefix_section"] = diff.first_diff_section
        payload["shared_messages"] = diff.shared_messages
        payload["prev_bytes"] = diff.prev_bytes
        payload["curr_bytes"] = diff.curr_bytes
    return payload


def run_prefix_stability(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    case = "prefix_stability"
    prompts = (
        "Reply with the single token OK-1.",
        "Using only Clause 12, say whether prompt caching reuses an unchanged prefix. End with OK-2.",
        "Using only Clause 25, say whether the prefix must stay byte-identical. End with OK-3.",
    )
    messages: list[Any] = [
        {"role": "system", "content": prefix_reference_system()},
        {"role": "user", "content": prompts[0]},
    ]
    session = f"wa-probe-{uuid.uuid4().hex[:12]}"
    turns: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None
    for index, prompt in enumerate(prompts, start=1):
        if index > 1:
            messages.append({"role": "user", "content": prompt})
        start = len(recorder.requests)
        result, failure = stream_turn(client, messages, secrets, case, max_tokens=PROBE_MAX_TOKENS, cache_session_id=session)
        body = last_body_since(recorder, start)
        usage = result.get("usage") if result is not None else None
        diff = compare_request_prefix(previous, body) if previous is not None and body else None
        turns.append(_turn_usage(parse_usage_metrics(usage), index, diff))
        if failure is not None:
            failure.details = {**failure.details, "turns": turns}
            return failure
        if not body:
            return _finish(case, "FAIL", "request body was not recorded", {"turns": turns})
        if diff is not None and not diff.stable:
            return _finish(
                case,
                "FAIL",
                f"prefix changed at {diff.first_diff_section} byte {diff.first_diff_byte}",
                {"turns": turns, "detail": diff.detail},
            )
        assert result is not None
        previous = body
        messages.append(assistant_message(result))
    summary = ", ".join(f"t{turn['turn']} cache_read={turn['cache_read_tokens']}" for turn in turns)
    return _finish(case, "PASS", f"prefix stable; {summary}", {"turns": turns})


def _order_payload(name: str) -> str:
    if name == "get_order_id":
        return '{"order_id": "ORD-4821"}'
    if name == "get_order_status":
        return '{"order_id": "ORD-4821", "status": "shipped"}'
    return '{"status": "error", "message": "unknown tool"}'


def run_multi_round_tool_loop(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    case = "multi_round_tool_loop"
    tools = [ORDER_ID, ORDER_STATUS]
    messages: list[Any] = [{
        "role": "user",
        "content": "Call get_order_id with customer Ada. Then call get_order_status with the order_id from that result. Finish by stating the status and the order id.",
    }]
    rounds = 0
    final: dict[str, Any] | None = None
    previous: dict[str, Any] | None = None
    for _index in range(4):
        start = len(recorder.requests)
        result, failure = stream_turn(client, messages, secrets, case, tools=tools, max_tokens=PROBE_MAX_TOKENS)
        if failure is not None:
            return failure
        assert result is not None
        body = last_body_since(recorder, start)
        if previous and body:
            diff = compare_request_prefix(previous, body)
            if not diff.stable:
                return _finish(case, "FAIL", f"prefix changed at {diff.first_diff_section} byte {diff.first_diff_byte}", {"detail": diff.detail})
        if body:
            previous = body
        final = result
        calls = tool_calls_of(result)
        if not calls:
            break
        problem = id_problem(calls)
        if problem:
            return _finish(case, "FAIL", problem, {"finish_reason": result.get("finish_reason")})
        messages.append(assistant_message(result))
        for call in calls:
            messages.append(tool_message(tool_call_id(call), _order_payload(tool_name(call))))
        rounds += 1
    content = str((final or {}).get("content") or "")
    finish = (final or {}).get("finish_reason")
    budget = _budget_outcome(case, final)
    if budget is not None:
        return budget
    if rounds >= 2 and not tool_calls_of(final or {}) and "shipped" in content.casefold() and "ORD-4821" in content:
        return _finish(case, "PASS", f"{rounds} tool rounds", {"finish_reason": finish})
    return _finish(case, "FAIL", f"{rounds} tool rounds; finish_reason={finish}; {excerpt(content, secrets)}", {"finish_reason": finish})


def run_tool_error_recovery(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    case = "tool_error_recovery"
    messages: list[Any] = [{
        "role": "user",
        "content": "Call read_section with section_name Budget. If the tool reports that section is missing, call read_section again with Summary or Appendix and then summarize it.",
    }]
    returned_error = False
    final: dict[str, Any] | None = None
    for _index in range(3):
        result, failure = stream_turn(client, messages, secrets, case, tools=[READ_SECTION], max_tokens=PROBE_MAX_TOKENS)
        if failure is not None:
            return failure
        assert result is not None
        final = result
        calls = tool_calls_of(result)
        if not calls:
            break
        problem = id_problem(calls)
        if problem:
            return _finish(case, "FAIL", problem, {})
        messages.append(assistant_message(result))
        for call in calls:
            section = str(tool_args(call).get("section_name") or "")
            if section.casefold() in {"summary", "appendix"}:
                payload = '{"status": "ok", "text": "Summary: Q4 revenue is $4.2M."}'
            else:
                payload = '{"status": "error", "code": "NOT_FOUND", "message": "Section \'Budget\' not found. Available sections: Summary, Appendix."}'
                returned_error = True
            messages.append(tool_message(tool_call_id(call), payload))
    content = str((final or {}).get("content") or "")
    finish = (final or {}).get("finish_reason")
    budget = _budget_outcome(case, final)
    if budget is not None:
        return budget
    if not returned_error:
        return _finish(case, "FAIL", f"model never received the tool error; finish_reason={finish}; {excerpt(content, secrets)}", {})
    # 4.2 is only in the Summary/Appendix payload, so a reply that echoes the error does not pass.
    if "4.2" in content:
        return _finish(case, "PASS", "tool error was accepted and the reply finished", {"finish_reason": finish})
    return _finish(case, "FAIL", f"reply did not mention the missing section or the fallback: {excerpt(content, secrets)}", {"finish_reason": finish})


def run_max_tokens_truncation(
    client: LlmClient, recorder: ProbeRecorder, preset: EndpointPreset, probe_args: ProbeArgs, secrets: list[str],
) -> CaseOutcome:
    case = "max_tokens_truncation"
    messages: list[Any] = [{"role": "user", "content": "Explain prompt caching in about 200 words."}]
    first, failure = stream_turn(client, messages, secrets, case, max_tokens=24)
    if failure is not None:
        return failure
    assert first is not None
    finish = str(first.get("finish_reason") or "")
    if finish != "length":
        return _finish(case, "FAIL", f"turn 1 finish_reason={finish or 'empty'}; the 24-token cap was not hit", {})
    messages.append(assistant_message(first))
    messages.append({"role": "user", "content": "Reply with the single word RECOVERED."})
    second, failure = stream_turn(client, messages, secrets, case, max_tokens=PROBE_RECOVERY_MAX_TOKENS)
    if failure is not None:
        return failure
    assert second is not None
    budget = _budget_outcome(case, second)
    if budget is not None:
        return budget
    content = str(second.get("content") or "")
    if "RECOVERED" in content.upper():
        return _finish(case, "PASS", f"turn 1 finish_reason={finish}; turn 2 recovered", {"finish_reason": finish})
    return _finish(case, "FAIL", "turn 2 did not reply RECOVERED", {"finish_reason": second.get("finish_reason")})


_CASE_RUNNERS: dict[str, Callable[..., CaseOutcome]] = {
    "interleaved_thinking": run_interleaved_thinking,
    "reasoning_effort_named": run_reasoning_effort_named,
    "reasoning_effort_numeric": run_reasoning_effort_numeric,
    "mid_conversation_system": run_mid_conversation_system,
    "user_image_input": run_user_image_input,
    "parallel_tool_calls": run_parallel_tool_calls,
    "prefix_stability": run_prefix_stability,
    "multi_round_tool_loop": run_multi_round_tool_loop,
    "tool_error_recovery": run_tool_error_recovery,
    "max_tokens_truncation": run_max_tokens_truncation,
}


def dispatch_case(
    name: str,
    client: LlmClient,
    recorder: ProbeRecorder,
    preset: EndpointPreset,
    probe_args: ProbeArgs,
    secrets: list[str],
) -> CaseOutcome:
    """Run one case. Effort is set here so a numeric probe cannot change the thinking case's config."""
    if name in ("interleaved_thinking", "reasoning_effort_named"):
        client.config["reasoning_effort"] = probe_args.reasoning_effort or "low"
    elif name == "reasoning_effort_numeric":
        client.config["reasoning_effort"] = "2"
    return _CASE_RUNNERS[name](client, recorder, preset, probe_args, secrets)


def _live_fetcher(preset: EndpointPreset, api_key: str, secrets: list[str]) -> Callable[[], list[str] | None]:
    def fetch() -> list[str] | None:
        # Always pass the resolved key, including "", so the catalog GET does not
        # open the OS keystore through get_api_key_for_endpoint.
        try:
            found = fetch_available_models(preset.url, api_key_override=api_key)
        except Exception as exc:
            log.error("model list failed for %s: %s", preset.label, redact_secrets(str(exc), secrets))
            return None
        if not found:
            return None
        text_models = filter_fetched_models(found, "text")
        return text_models or None

    return fetch


def _scrub(value: Any, secrets: list[str]) -> Any:
    """Redact strings inside JSON-shaped values. Callers scrub once, at the outcome."""
    if isinstance(value, str):
        return redact_secrets(value, secrets)
    if isinstance(value, dict):
        return {str(key): _scrub(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item, secrets) for item in value]
    return value


def _scrub_outcome(outcome: CaseOutcome, secrets: list[str]) -> CaseOutcome:
    return CaseOutcome(outcome.case, outcome.status, redact_secrets(outcome.reason, secrets), _scrub(outcome.details, secrets))


def _report_name(report: ProviderReport) -> str:
    """Provider id, or the URL when the host is not a known provider."""
    return report.provider or report.endpoint


def build_report_payload(reports: Sequence[ProviderReport]) -> dict[str, Any]:
    providers: list[dict[str, Any]] = []
    matrix: dict[str, dict[str, Any]] = {}
    for report in reports:
        cells: dict[str, Any] = {}
        for outcome in report.results:
            cells[outcome.case] = {"status": outcome.status, "reason": outcome.reason, "details": outcome.details}
        # A second endpoint of one provider would overwrite the short name. Keep that row under its URL.
        name = _report_name(report)
        if name in matrix:
            name = report.endpoint
        matrix[name] = cells
        providers.append({
            "provider": report.provider,
            "label": report.label,
            "endpoint": report.endpoint,
            "model": report.model,
            "key_source": report.key_source,
            "skipped_reason": report.skipped_reason,
        })
    return {
        "providers": providers,
        "cases": [{"name": spec.name, "category": spec.category, "description": spec.description} for spec in CASE_SPECS],
        "matrix": matrix,
    }


def format_matrix(reports: Sequence[ProviderReport]) -> str:
    present = [spec.name for spec in CASE_SPECS if any(outcome.case == spec.name for report in reports for outcome in report.results)]
    name_width = max((len(name) for name in present), default=4)
    col = 14
    lines = ["case".ljust(name_width) + "".join(_report_name(report)[: col - 1].ljust(col) for report in reports)]
    cells = [{outcome.case: outcome.status for outcome in report.results} for report in reports]
    for name in present:
        row = name.ljust(name_width)
        for column in cells:
            row += column.get(name, "-").ljust(col)
        lines.append(row)
    return "\n".join(lines)


def format_summary(reports: Sequence[ProviderReport]) -> str:
    counts = {"PASS": 0, "FAIL": 0, "UNSUPPORTED": 0, "SKIP": 0}
    for report in reports:
        for outcome in report.results:
            counts[outcome.status] = counts.get(outcome.status, 0) + 1
    return " ".join(f"{status} {counts[status]}" for status in ("PASS", "FAIL", "UNSUPPORTED", "SKIP"))


def _prefix_line(outcome: CaseOutcome) -> str:
    turns = outcome.details.get("turns")
    if not isinstance(turns, list):
        return ""
    parts: list[str] = []
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        bits = [f"turn{turn.get('turn')} cache_read={turn.get('cache_read_tokens')}"]
        field_name = turn.get("cache_read_field") or ""
        if field_name:
            bits.append(str(field_name))
        if "prefix_stable" in turn:
            bits.append("prefix=stable" if turn.get("prefix_stable") else f"prefix=DIFF:{turn.get('prefix_section')}")
        if turn.get("note"):
            bits.append(str(turn["note"]))
        parts.append(" ".join(bits))
    return ("    " + "; ".join(parts)) if parts else ""


def _report_stream(json_output: bool) -> Any:
    """Human lines go to stderr when ``--json`` owns stdout."""
    return sys.stderr if json_output else sys.stdout


def _report_line(stream: Any, text: str = "") -> None:
    print(text, file=stream, flush=True)


def _skipped_report(preset: EndpointPreset, model: str, key_source: str, reason: str, selected: Sequence[str] | None) -> ProviderReport:
    plan = select_case_plan(preset, model or None, selected_cases=selected)
    results = [CaseOutcome(spec.name, "SKIP", reason, {}) for spec, _reason in plan]
    return ProviderReport(preset.provider, preset.label, preset.url, model, key_source, reason, results)


def _run_one(spec: CaseSpec, preset: EndpointPreset, model: str, api_key: str, probe_args: ProbeArgs, secrets: list[str]) -> CaseOutcome:
    client = make_probe_client(preset, model, api_key, probe_args.timeout)
    recorder = ProbeRecorder()
    detach = recorder.attach(client)
    try:
        return dispatch_case(spec.name, client, recorder, preset, probe_args, secrets)
    except Exception as exc:
        return failure_from_exception(spec.name, exc, secrets)
    finally:
        detach()
        client.close_connection()


def execute_matrix(
    presets: Sequence[EndpointPreset],
    selected: Sequence[str] | None,
    probe_args: ProbeArgs,
    config_data: Mapping[str, Any],
    *,
    json_output: bool,
) -> int:
    report_stream = _report_stream(json_output)
    secrets: list[str] = []
    resolutions = []
    for preset in presets:
        resolution = resolve_api_key_for_preset(preset, config_data=config_data)
        if resolution.key:
            secrets.append(resolution.key)
        resolutions.append(resolution)
    reports: list[ProviderReport] = []
    for preset, resolution in zip(presets, resolutions):
        if resolution.missing_reason:
            report = _skipped_report(preset, "", resolution.source, resolution.missing_reason, selected)
            reports.append(report)
            _report_line(report_stream, f"SKIP {preset.label}: {resolution.missing_reason}")
            continue
        model, model_source = resolve_model_for_preset(
            preset,
            global_model=probe_args.global_model,
            model_overrides=probe_args.model_overrides,
            config_data=config_data,
            live_model_fetcher=_live_fetcher(preset, resolution.key, secrets),
        )
        if not model:
            reason = f"no model for {preset.label}; pass --model {preset.provider}=MODEL"
            reports.append(_skipped_report(preset, "", resolution.source, reason, selected))
            _report_line(report_stream, f"SKIP {preset.label}: {reason}")
            continue
        _report_line(report_stream, f"{preset.label} ({preset.provider}) model={model} source={model_source} key={resolution.source}")
        results: list[CaseOutcome] = []
        for spec, unsupported in select_case_plan(preset, model, selected_cases=selected):
            if unsupported:
                outcome = CaseOutcome(spec.name, "UNSUPPORTED", unsupported, {})
            else:
                outcome = _run_one(spec, preset, model, resolution.key, probe_args, secrets)
            outcome = _scrub_outcome(outcome, secrets)
            results.append(outcome)
            _report_line(report_stream, f"  {outcome.status:<12} {spec.name:<28} {outcome.reason}")
            extra = _prefix_line(outcome)
            if extra:
                _report_line(report_stream, extra)
        reports.append(ProviderReport(preset.provider, preset.label, preset.url, model, resolution.source, "", results))
    _report_line(report_stream, "")
    _report_line(report_stream, format_matrix(reports))
    _report_line(report_stream, format_summary(reports))
    if json_output:
        print(json.dumps(build_report_payload(reports), indent=2, ensure_ascii=False))
    failed = any(outcome.status == "FAIL" for report in reports for outcome in report.results)
    return 1 if failed else 0


def format_case_list(
    presets: Sequence[EndpointPreset],
    selected: Sequence[str] | None,
    *,
    global_model: str | None = None,
    model_overrides: Mapping[str, str] | None = None,
) -> str:
    """Applicability text. Uses defaults and ``--model`` only; no config and no network."""
    lines: list[str] = []
    for spec in CASE_SPECS if not selected else [spec for spec in CASE_SPECS if spec.name in set(selected)]:
        lines.append(f"{spec.name}  [{spec.category}]")
        lines.append(f"  {spec.description}")
    lines.append("")
    for preset in presets:
        model, source = resolve_model_for_preset(preset, global_model=global_model, model_overrides=model_overrides)
        shown = f"{model} ({source})" if model else "(no default model)"
        lines.append(f"{preset.provider}  model={shown}")
        for spec, reason in select_case_plan(preset, model or None, selected_cases=selected):
            if reason:
                lines.append(f"  {spec.name}: UNSUPPORTED {reason}")
            else:
                lines.append(f"  {spec.name}: run")
    return "\n".join(lines)


def _print_markdown_field(markdown: Any) -> None:
    """Show the shape ``--analyze-resume`` exists to catch: a stringified list, or a real list."""
    print(f"    markdown type={type(markdown).__name__}")
    if isinstance(markdown, str):
        stripped = markdown.strip()
        if stripped.startswith("['") and stripped.endswith("']"):
            print("    WARNING: Content looks like a stringified list!")
    elif isinstance(markdown, list):
        print(f"    content is list of {len(markdown)} items.")


def _print_tool_calls(calls: Sequence[Mapping[str, Any]], secrets: list[str]) -> None:
    print(f"Tool calls ({len(calls)}):")
    for index, call in enumerate(calls):
        function = call.get("function") if isinstance(call, dict) else None
        raw = ""
        if isinstance(function, dict) and function.get("arguments") is not None:
            raw = str(function.get("arguments"))
        elif isinstance(call, dict) and call.get("arguments") is not None:
            raw = str(call.get("arguments"))
        print(f"  [{index}] {tool_name(call)} raw={redact_secrets(raw, secrets)}")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            print("    json.loads failed")
            try:
                parsed = ast.literal_eval(raw)
            except (SyntaxError, ValueError) as exc:
                print(f"    ast.literal_eval failed: {redact_secrets(str(exc), secrets)}")
                continue
            print(f"    ast.literal_eval succeeded type={type(parsed).__name__}")
            if tool_name(call) == "apply_markdown" and isinstance(parsed, dict):
                _print_markdown_field(parsed.get("markdown"))
            continue
        print(f"    json.loads succeeded type={type(parsed).__name__}")
        if tool_name(call) == "apply_markdown" and isinstance(parsed, dict):
            _print_markdown_field(parsed.get("markdown"))


def run_adhoc(
    preset: EndpointPreset,
    prompt: str,
    *,
    analyze: bool,
    probe_args: ProbeArgs,
    config_data: Mapping[str, Any],
    json_output: bool,
) -> int:
    """Single-prompt stream on one preset. ``--analyze-resume`` advertises ``apply_markdown``."""
    resolution = resolve_api_key_for_preset(preset, config_data=config_data)
    secrets = [resolution.key] if resolution.key else []
    human = sys.stderr if json_output else sys.stdout
    if resolution.missing_reason:
        print(resolution.missing_reason, file=sys.stderr)
        return 1
    model, source = resolve_model_for_preset(
        preset,
        global_model=probe_args.global_model,
        model_overrides=probe_args.model_overrides,
        config_data=config_data,
        live_model_fetcher=_live_fetcher(preset, resolution.key, secrets),
    )
    if not model:
        print(f"no model for {preset.label}; pass --model {preset.provider}=MODEL", file=sys.stderr)
        return 1
    client = make_probe_client(preset, model, resolution.key, probe_args.timeout)
    if probe_args.reasoning_effort:
        client.config["reasoning_effort"] = probe_args.reasoning_effort
    tools = [APPLY_MARKDOWN] if analyze else None
    print(f"Streaming {preset.label} model={model} source={source} key={resolution.source}", file=human)
    thinking_started = False

    def on_content(text: str) -> None:
        if not json_output:
            print(text, end="", flush=True)

    def on_thinking(text: str) -> None:
        nonlocal thinking_started
        if json_output or not text:
            return
        if not thinking_started:
            print("[Thinking] ", end="", flush=True)
            thinking_started = True
        print(text, end="", flush=True)

    try:
        result = client.stream_request_with_tools(
            [{"role": "user", "content": prompt}],
            max_tokens=2048,
            tools=tools,
            append_callback=on_content,
            append_thinking_callback=on_thinking,
        )
    except Exception as exc:
        print(redact_secrets(f"{type(exc).__name__}: {exc}", secrets), file=sys.stderr)
        return 1
    finally:
        client.close_connection()
    content = redact_secrets(str(result.get("content") or ""), secrets)
    calls = tool_calls_of(result)
    if json_output:
        payload = {
            "provider": preset.provider,
            "model": model,
            "key_source": resolution.source,
            "content": content,
            "finish_reason": result.get("finish_reason"),
            "tool_calls": [{"name": tool_name(call), "id": tool_call_id(call)} for call in calls],
        }
        print(json.dumps(_scrub(payload, secrets), indent=2, ensure_ascii=False))
        return 0
    if thinking_started:
        print(" /thinking", flush=True)
    print("\n\n--- Result ---")
    if content:
        print(f"Content: {content!r}")
    if calls:
        _print_tool_calls(calls, secrets)
    print(f"Finish reason: {result.get('finish_reason')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Probe hosted chat providers for reasoning, tools, images, and prefix caching.",
    )
    parser.add_argument("--endpoint", action="append", default=None, help="Preset, alias, http(s) URL, acceptance, or all. Repeatable or comma-separated. Default: the five acceptance providers.")
    parser.add_argument("--model", action="append", default=None, help="Bare MODEL or PROVIDER=MODEL. Repeatable. Overrides default_models.py.")
    parser.add_argument("--reasoning-effort", default=None, help="Effort for the thinking and named-effort cases (low, medium, high, xhigh, max).")
    parser.add_argument("--case", action="append", default=None, help="Case name subset. Repeatable or comma-separated.")
    parser.add_argument("--list-cases", action="store_true", help="Print cases and which selected endpoints would run them. No network and no key reads.")
    parser.add_argument("--json", dest="json_output", action="store_true", help="Write the machine-readable report to stdout. No API keys.")
    parser.add_argument("--config", default=None, help="Path to writeragent.json. Default: the LibreOffice user profile.")
    parser.add_argument("--no-config", action="store_true", help="Do not read writeragent.json.")
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-request timeout in seconds. Default: 120.")
    parser.add_argument("--prompt", default=None, help="Stream one prompt instead of the case matrix. Default endpoint: openrouter.")
    parser.add_argument("--analyze-resume", action="store_true", help="Stream a markdown resume prompt that should call apply_markdown.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        if isinstance(code, int):
            return code
        return 2
    try:
        if args.prompt is not None or args.analyze_resume:
            selectors: Sequence[str] | None = args.endpoint if args.endpoint else ["openrouter"]
        else:
            selectors = args.endpoint
        presets = resolve_endpoints(selectors)
        if (args.prompt is not None or args.analyze_resume) and len(presets) != 1:
            print(f"--prompt and --analyze-resume take one endpoint; got {len(presets)}", file=sys.stderr)
            return 2
        selected = _expand_tokens(args.case) or None
        if selected:
            # Validate names before any provider work, including --list-cases.
            select_case_plan(presets[0], None, selected_cases=selected)
        global_model, overrides = parse_model_overrides(args.model)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.list_cases:
        print(format_case_list(presets, selected, global_model=global_model, model_overrides=overrides))
        return 0
    config_data, _config_path = load_writeragent_config(
        Path(args.config) if args.config else None,
        disable_config=args.no_config,
    )
    probe_args = ProbeArgs(
        reasoning_effort=args.reasoning_effort,
        timeout=args.timeout,
        global_model=global_model,
        model_overrides=overrides,
    )
    if args.prompt is not None or args.analyze_resume:
        prompt = args.prompt if args.prompt is not None else ANALYZE_PROMPT
        return run_adhoc(
            presets[0],
            prompt,
            analyze=bool(args.analyze_resume),
            probe_args=probe_args,
            config_data=config_data,
            json_output=bool(args.json_output),
        )
    return execute_matrix(presets, selected, probe_args, config_data, json_output=bool(args.json_output))


if __name__ == "__main__":
    sys.exit(main())
