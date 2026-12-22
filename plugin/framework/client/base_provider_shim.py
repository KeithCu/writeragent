# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Base provider shim interface with default OpenAI-compatible API implementation."""

from __future__ import annotations

import copy
import json
import logging
from typing import Any

from plugin.framework.config_schema import WriterAgentConfig
from plugin.framework.errors import NetworkError
from plugin.framework.i18n import _
from plugin.framework.url_utils import get_url_path_and_query

from .response_normalizers import normalize_message_content
from .shim_helpers import dict_parts
from .stream_normalizer import extract_thinking_from_delta, normalize_delta

log = logging.getLogger(__name__)

# Keys WriterAgent builds; openrouter_chat_extra must not replace these.
# Lives here so chat payload assembly does not import llm_client (that
# module imports this package's registry at load time).
OPENROUTER_CHAT_EXTRA_BLOCKLIST: frozenset[str] = frozenset({"messages", "tools", "tool_choice", "stream"})

# Hosts whose Chat Completions docs list stream_options.include_usage. OpenAI,
# Ollama, Hugging Face and xAI send no usage on a stream without it; DeepSeek
# documents it and sends usage either way. OpenRouter always sends usage and
# calls the field a no-op. Mistral, Cerebras, Z.ai, LM Studio, Groq, Gemini
# and Together do not document it, and NVIDIA NIM's request schema forbids
# unknown fields, so it is not sent there.
# https://developers.openai.com/api/reference/resources/chat
# https://docs.ollama.com/api/openai-compatibility
# https://huggingface.co/docs/inference-providers/tasks/chat-completion
# https://docs.grok.com/developers/rest-api-reference/inference/chat-completions
# https://api-docs.deepseek.com/api/create-chat-completion
_STREAM_USAGE_PROVIDERS: frozenset[str] = frozenset({"openai", "ollama", "huggingface", "xai", "deepseek"})

OUR_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
# Grammar chat_extra only. Not a sidebar value. Means "lowest documented value".
LOWEST_SENTINEL = "minimal"


# Ascending effort words each provider's current API accepts, per its docs.
# Per provider, not per model: a model that rejects a specific value gets HTTP 400
# and effort_retry_bodies walks to the next value. When a model rejects the effort
# parameter entirely, that parameter is dropped immediately without walking the ladder.
# Unlisted providers (custom, LM Studio, DeepSeek, Groq, Ollama, ...) get our levels unchanged.
# DeepSeek's chat reasoning_effort maps requested medium/xhigh to high server-side,
# so leaving it on OUR_EFFORTS preserves its medium -> high mapping rather than stepping medium down to low:
# https://api-docs.deepseek.com/guides/thinking_mode/
# https://platform.claude.com/docs/en/build-with-claude/effort
# https://ai.google.dev/gemini-api/docs/openai (Gemini 4 Argon / 3.8 Flash reject minimal)
# https://docs.mistral.ai/inference/conversations/reasoning ("none" turns thinking off; lists values documented on Mistral models, not unused API-wide enum values)
# https://docs.together.ai/docs/inference/chat/reasoning (low/medium/high; GLM-5.3 also accepts max)
_PROVIDER_EFFORTS: dict[str, tuple[str, ...]] = {
    "openrouter": ("minimal", "low", "medium", "high", "xhigh", "max"),
    "openai": ("minimal", "low", "medium", "high", "xhigh", "max"),
    "anthropic": ("low", "medium", "high", "xhigh", "max"),
    "google": ("low", "medium", "high"),
    "xai": ("low", "medium", "high", "xhigh"),
    "mistral": ("none", "low", "medium", "high", "max"),
    "together": ("low", "medium", "high", "max"),
}
# Providers whose docs omit "none" for reasoning effort:
# https://platform.claude.com/docs/en/build-with-claude/effort
# https://docs.together.ai/reference/chat-completions
# Other providers receive "none" unchanged, and a model that rejects it gets the 400 ladder.
_NO_EFFORT_NONE: frozenset[str] = frozenset({"anthropic", "together"})
# Values that turn thinking off. A named level never steps down to one.
# LOWEST_SENTINEL sends one where it is the provider's lowest word, and a
# requested "none" goes out unchanged (see _NO_EFFORT_NONE).
_THINKING_OFF: frozenset[str] = frozenset({"none", "minimal"})
_RANK: tuple[str, ...] = ("none", LOWEST_SENTINEL, *OUR_EFFORTS)


def _provider_efforts(provider: str | None) -> tuple[str, ...]:
    return _PROVIDER_EFFORTS.get(str(provider or "").strip().lower(), OUR_EFFORTS)


def _effort_order(vocab: tuple[str, ...], req: str) -> list[str]:
    """Values to try for *req*: itself, then lower levels, then higher ones.

    Lower skips thinking-off values unless *req* is one, so a rejected
    low/medium moves up to a level that still thinks instead of turning it off.
    """
    rank = _RANK.index(req)
    lower = [v for v in reversed(vocab) if _RANK.index(v) < rank and (req in _THINKING_OFF or v not in _THINKING_OFF)]
    higher = [v for v in vocab if _RANK.index(v) > rank]
    return ([req] if req in vocab else []) + lower + higher


def effort_value(provider: str | None, level: str) -> str:
    """Mapped effort word for *provider* and *level*, or '' when no effort is sent.

    *level* is already stripped and lower-cased by requested_effort_level.
    No provider documents a numeric effort, so numbers and unknown words are
    warned and dropped.
    """
    if not level:
        return ""
    prov = str(provider or "").strip().lower()
    vocab = _provider_efforts(prov)
    if level == LOWEST_SENTINEL:
        return vocab[0]
    if level in OUR_EFFORTS:
        return _effort_order(vocab, level)[0]
    if level == "none" and prov not in _NO_EFFORT_NONE:
        return "none"
    log.warning("Reasoning effort %r is not a value %s documents; sending no effort", level, prov or "this endpoint")
    return ""


def effort_payload(provider: str | None, level: str) -> dict[str, Any]:
    """Fragment to merge into the chat JSON body. {} sends no effort field."""
    value = effort_value(provider, level)
    if not value:
        return {}
    prov = str(provider or "").strip().lower()
    if prov == "openrouter":
        return {"reasoning": {"effort": value}}
    if prov == "anthropic":
        return {"output_config": {"effort": value}}
    return {"reasoning_effort": value}


def _effort_holder(body: bytes | str) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    """(parsed body, dict holding the effort, its key), or None when no effort is sent."""
    raw = body.decode("utf-8") if isinstance(body, bytes) else str(body)
    if "effort" not in raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    for name in ("output_config", "reasoning"):
        obj = data.get(name)
        if isinstance(obj, dict) and isinstance(obj.get("effort"), str):
            return data, obj, "effort"
    if isinstance(data.get("reasoning_effort"), str):
        return data, data, "reasoning_effort"
    return None


# Anthropic returns "The model does not support the effort parameter." (HTTP 400)
# when output_config.effort is sent to models that do not support reasoning (e.g. Haiku).
# https://platform.claude.com/docs/en/build-with-claude/effort
def effort_parameter_unsupported(message: str) -> bool:
    """True if *message* indicates the model rejects the effort parameter entirely."""
    return "does not support the effort parameter" in str(message or "").lower()


def _pop_effort(data: dict[str, Any], holder: dict[str, Any], key: str) -> bytes:
    holder.pop(key, None)
    for name in ("output_config", "reasoning"):
        if data.get(name) == {}:
            data.pop(name)
    return json.dumps(data).encode("utf-8")


def effort_omit_body(body: bytes | str) -> bytes | None:
    """Same JSON with the effort field removed, or None when no effort is sent."""
    found = _effort_holder(body)
    if found is None:
        return None
    data, holder, key = found
    return _pop_effort(data, holder, key)


def effort_retry_bodies(provider: str | None, body: bytes | str) -> list[bytes]:
    """Bodies to try after HTTP 400 rejected the sent effort, in order; the last omits it."""
    found = _effort_holder(body)
    if found is None:
        return []
    data, holder, key = found

    sent = holder[key]
    vocab = _provider_efforts(provider)
    others = [v for v in _effort_order(vocab, sent) if v != sent] if sent in _RANK else []
    out: list[bytes] = []
    for value in others:
        holder[key] = value
        out.append(json.dumps(data).encode("utf-8"))
    out.append(_pop_effort(data, holder, key))
    return out


# (endpoint, model, effort first sent) -> effort a retry got accepted, or None
# when only the body without effort worked for that level. A model that rejects
# the effort parameter entirely is recorded in _EFFORT_UNSUPPORTED across all levels.
# Process lifetime only, so later requests skip the 400s; a restart forgets both.
_ACCEPTED_EFFORT: dict[tuple[str, str, str], str | None] = {}
# Dict used as an insertion-ordered set for FIFO eviction via next(iter(_EFFORT_UNSUPPORTED)).
_EFFORT_UNSUPPORTED: dict[tuple[str, str], None] = {}
_ACCEPTED_EFFORT_MAX = 64


def _sent_effort(body: bytes | str) -> str | None:
    found = _effort_holder(body)
    return found[1][found[2]] if found else None


def _effort_key(endpoint: str, body: bytes | str) -> tuple[str, str, str] | None:
    found = _effort_holder(body)
    if found is None:
        return None
    data, holder, key = found
    return (endpoint, str(data.get("model") or ""), holder[key])


def accepted_effort_body(provider: str | None, endpoint: str, body: bytes) -> bytes:
    """*body* with the effort a retry earlier found accepted for this endpoint and model."""
    if not _ACCEPTED_EFFORT and not _EFFORT_UNSUPPORTED:
        return body
    key = _effort_key(endpoint, body)
    if key is None:
        return body
    endpoint_val, model_val, _effort_val = key
    if (endpoint_val, model_val) in _EFFORT_UNSUPPORTED:
        omitted = effort_omit_body(body)
        return omitted if omitted is not None else body
    if key not in _ACCEPTED_EFFORT:
        return body
    want = _ACCEPTED_EFFORT[key]
    for retry in effort_retry_bodies(provider, body):
        if _sent_effort(retry) == want:
            return retry
    return body


def remember_accepted_effort(
    endpoint: str,
    first_body: bytes | str,
    body: bytes | str,
    *,
    parameter_unsupported: bool = False,
) -> None:
    """Record that *body* succeeded after *first_body*'s effort got HTTP 400."""
    key = _effort_key(endpoint, first_body)
    if key is None:
        return
    if parameter_unsupported:
        model_key = (key[0], key[1])
        if model_key not in _EFFORT_UNSUPPORTED and len(_EFFORT_UNSUPPORTED) >= _ACCEPTED_EFFORT_MAX:
            _EFFORT_UNSUPPORTED.pop(next(iter(_EFFORT_UNSUPPORTED)), None)
        _EFFORT_UNSUPPORTED[model_key] = None
        return
    if key not in _ACCEPTED_EFFORT and len(_ACCEPTED_EFFORT) >= _ACCEPTED_EFFORT_MAX:
        _ACCEPTED_EFFORT.pop(next(iter(_ACCEPTED_EFFORT)), None)
    _ACCEPTED_EFFORT[key] = _sent_effort(body)


def merge_openrouter_chat_extra(base: dict[str, Any], extra: dict[str, Any] | None) -> None:
    """Merge *extra* into *base* in place. Skips blocklisted keys; recurses into dict values."""
    if not extra:
        return
    for key, val in extra.items():
        if key in OPENROUTER_CHAT_EXTRA_BLOCKLIST:
            continue
        if key in base and isinstance(base[key], dict) and isinstance(val, dict):
            merge_openrouter_chat_extra(base[key], val)
        elif isinstance(val, dict):
            base[key] = copy.deepcopy(val)
        else:
            base[key] = val


def cache_route(provider: str, session_id: str | None) -> tuple[dict[str, Any], dict[str, str]]:
    """(body fields, extra headers) for sticky routing. ({}, {}) when unset or undocumented.

    Docs:
    - OpenRouter: https://openrouter.ai/docs/guides/best-practices/prompt-caching
    - xAI: https://docs.x.ai/developers/advanced-api-usage/prompt-caching/maximizing-cache-hits
    - OpenAI: https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create/
    - Cerebras: https://inference-docs.cerebras.ai/api-reference/chat-completions

    Unknown or unlisted providers return ({}, {}) because undocumented routing fields
    can cause HTTP 400 rejection or are not supported for sticky cache routing.
    """
    if not isinstance(session_id, str):
        return {}, {}
    token = session_id.strip()
    if not token:
        return {}, {}
    if provider == "openrouter":
        return {"session_id": token[:256]}, {}
    if provider == "openai":
        return {"prompt_cache_key": token}, {}
    if provider == "cerebras":
        return {"prompt_cache_key": token[:1024]}, {}
    if provider == "xai":
        if all(32 <= ord(c) <= 126 for c in token):
            return {}, {"x-grok-conv-id": token}
        return {}, {}
    return {}, {}


# Named UI / tool values → OpenRouter / Gemini aspect_ratio strings.
_NAMED_ASPECT_RATIOS: dict[str, str] = {
    "square": "1:1",
    "landscape_16_9": "16:9",
    "portrait_9_16": "9:16",
    "landscape_3_2": "3:2",
    "portrait_2_3": "2:3",
}

# Closest-match table for WxH. min() picks the nearest ratio, so order
# matters only when two ratios are exactly the same distance.
_PIXEL_ASPECT_RATIOS: tuple[tuple[str, float], ...] = (("1:1", 1.0), ("16:9", 16 / 9), ("9:16", 9 / 16), ("4:3", 4 / 3), ("3:4", 3 / 4), ("3:2", 1.5), ("2:3", 2 / 3), ("21:9", 21 / 9), ("4:5", 4 / 5), ("5:4", 5 / 4))

# Named wire strings ("16:9", "4:3", …) match the pixel-table labels.
# image_generate sends those with no width/height; they must return themselves.
_ASPECT_RATIO_LABELS: frozenset[str] = frozenset(label for label, _ratio in _PIXEL_ASPECT_RATIOS)


def _positive_size(width: int | None, height: int | None) -> tuple[int, int] | None:
    if not width or not height or width < 1 or height < 1:
        return None
    return width, height


def closest_aspect_label(width: int | None = None, height: int | None = None) -> str | None:
    """Closest standard ratio for WxH, including ratios outside the 7% wire window.

    ``canonical_aspect_ratio`` returns None past that window so create can send
    the raw pixel size. An edit must not: a 1:2 photo or a ~510px frame is not
    a size any image API accepts.
    """
    size = _positive_size(width, height)
    if size is None:
        return None
    ratio = size[0] / size[1]
    label, _expected = min(_PIXEL_ASPECT_RATIOS, key=lambda item: abs(ratio - item[1]))
    return label


def _aspect_ratio_value(label: str) -> float | None:
    key = str(label).strip()
    for name, value in _PIXEL_ASPECT_RATIOS:
        if name == key:
            return value
    return None


def closest_named_aspect(current: str, accepted: list[str]) -> str | None:
    """Accepted ratio closest to ``current``. Unknown tokens are skipped.

    Ties keep the earlier accepted token.
    """
    current_ratio = _aspect_ratio_value(current)
    if current_ratio is None:
        return None
    best: str | None = None
    best_dist: float | None = None
    for token in accepted:
        value = _aspect_ratio_value(token)
        if value is None:
            continue
        dist = abs(current_ratio - value)
        if best_dist is None or dist < best_dist:
            best = token
            best_dist = dist
    return best


def canonical_aspect_ratio(width: int | None = None, height: int | None = None, named: str | None = None) -> str | None:
    """Return a provider aspect-ratio hint (``1:1``, ``16:9``, …) or None.

    Named UI/tool values win. Pixel WxH maps to the closest standard ratio
    within about 7% so 64-pixel rounding (``896x512``) still yields ``16:9``.
    The window is relative (7% of the ratio) so that ``512x1024`` (1:2) and
    ``1024x512`` (2:1) are both left unmapped and the caller sends the pixel size.
    """
    if named:
        key = str(named).strip().lower().replace(" ", "_").replace("(", "").replace(")", "")
        if key in _ASPECT_RATIO_LABELS:
            return key
        mapped = _NAMED_ASPECT_RATIOS.get(key.replace(":", "_"))
        if mapped:
            return mapped
    size = _positive_size(width, height)
    if size is None:
        return None
    ratio = size[0] / size[1]
    label, expected = min(_PIXEL_ASPECT_RATIOS, key=lambda item: abs(ratio - item[1]))
    if abs(ratio / expected - 1) <= 0.07:
        return label
    return None


def canonical_resolution(width: int | None = None, height: int | None = None, *, family: str = "standard") -> str | None:
    """Map max(width, height) to a vendor resolution tier.

    The tier follows the longest edge, so 1536×1024 is ``1K`` (1536, and the
    ``1K`` bucket runs through 1536). Standard (OpenRouter ``/images``
    resolution, Google native): ``512``, ``1K``, ``2K``, ``4K``. OpenRouter
    chat ``image_config.image_size`` uses ``0.5K`` for the low tier
    (``family="openrouter_chat"``). Grok only documents ``1k`` / ``2k``.
    Imagen only documents ``1K`` / ``2K``.
    """
    size = _positive_size(width, height)
    if size is None:
        return None
    edge = max(size)
    if edge <= 768:
        tier = "512"
    elif edge <= 1536:
        tier = "1K"
    elif edge <= 3072:
        tier = "2K"
    else:
        tier = "4K"
    if family == "grok":
        return "2k" if tier in ("2K", "4K") else "1k"
    if family == "imagen":
        if tier == "512":
            return "1K"
        if tier == "4K":
            return "2K"
        return tier
    # OpenRouter chat modalities path rejects "512"; enum is 0.5K|1K|2K|4K.
    if family == "openrouter_chat":
        return "0.5K" if tier == "512" else tier
    return tier


def coerce_image_data_url(image_url: str | None = None, source_image: str | None = None) -> str | None:
    """Normalize a source image to a data URL or http(s) URL for JSON image APIs."""
    ref = image_url or source_image
    if not ref:
        return None
    # Any data: URL is already labeled and is returned unchanged; wrapping it
    # again would nest two data: prefixes. Raw selection bytes stay PNG:
    # get_selected_image_base64 always exports PNG, and raw base64 has no MIME
    # to sniff.
    if ref.startswith(("data:", "http://", "https://")):
        return ref
    return "data:image/png;base64," + ref


def coerce_raw_b64(image_url: str | None = None, source_image: str | None = None) -> str | None:
    """Normalize a source image to raw base64 (Ollama ``images`` / Gemini ``inlineData``)."""
    ref = image_url or source_image
    if not ref:
        return None
    # Ollama's REST ``images[]`` and Gemini ``inlineData.data`` are raw base64.
    # Refuse http(s) URLs as these routes require base64 or data URLs.
    # https://docs.ollama.com/api/generate
    # https://ai.google.dev/gemini-api/docs/generate-content/image-understanding
    if ref.startswith(("http://", "https://")):
        raise ValueError("Ollama and Gemini image edits need raw base64 or a data URL, not an http(s) URL.")
    # A data URL with no comma stays the whole string. Stripping at the first
    # comma is the only split; Anthropic skips that shape before calling here.
    if ref.startswith("data:") and "," in ref:
        return ref.split(",", 1)[1]
    return ref


def inline_image_mime(image_url: str | None = None, source_image: str | None = None) -> str:
    """MIME type for an inline image part; default png when the source is raw base64."""
    ref = image_url or source_image
    if ref and ref.startswith("data:") and ";" in ref:
        mime = ref[5:].split(";", 1)[0]
        if mime:
            return mime
    return "image/png"


class BaseProviderShim:
    """Base provider shim implementing standard OpenAI-compatible API format by default."""

    client: Any

    def __init__(self, client: Any) -> None:
        self.client = client

    def reasoning_provider(self) -> str:
        if self._openrouter_chat():
            return "openrouter"
        return self.client.provider()

    def _client_config(self) -> dict[str, Any]:
        config = getattr(self.client, "config", None)
        return config if isinstance(config, dict) else {}

    def parallel_tool_calls(self) -> bool:
        """The parallel_tool_calls setting. get_api_config always copies it; a client
        config built elsewhere (eval harness, probe script) has no key and gets the
        WriterAgentConfig default."""
        return bool(self._client_config().get("parallel_tool_calls", WriterAgentConfig.parallel_tool_calls))

    def requested_effort_level(self, chat_extra: dict[str, Any] | None) -> str:
        """Normalized effort text from chat_extra or config, or ''.

        chat_extra wins over config. Numbers are converted to text so
        effort_value can log them once per request, and the result is
        lower-cased once here.
        """
        reasoning = chat_extra.get("reasoning") if isinstance(chat_extra, dict) else None
        raw = reasoning.get("effort") if isinstance(reasoning, dict) else None
        if raw is None or not str(raw).strip():
            raw = self._client_config().get("reasoning_effort")
        return "" if raw is None else str(raw).strip().lower()

    def _openrouter_chat(self) -> bool:
        return bool(self._client_config().get("is_openrouter"))

    def _url(self, suffix: str) -> str:
        """``endpoint + api_path + suffix``. Ollama and Google build their own URLs."""
        return self.client.endpoint() + self.client.api_path() + suffix

    def _post(self, url: str, data: dict[str, Any], headers: dict[str, str] | None = None) -> tuple[str, str, bytes, dict[str, str]]:
        path = get_url_path_and_query(url)
        return "POST", path, json.dumps(data).encode("utf-8"), headers if headers is not None else self.client.headers()

    def _chat_payload(
        self, messages: list[dict[str, Any]], max_tokens: int, temperature: float | None, tools: list[dict[str, Any]] | None, stream: bool, model_name: str | None, response_format: dict[str, Any] | None, chat_extra: dict[str, Any] | None = None, tool_choice: str | None = None,
    ) -> dict[str, Any]:
        # Omit top_p so models that reject temperature and top_p together use server default.
        data: dict[str, Any] = {"messages": messages, "max_tokens": max_tokens, "stream": stream}
        # Only with stream: DeepSeek returns HTTP 400 for stream_options without stream=true.
        if stream and self.client.provider() in _STREAM_USAGE_PROVIDERS:
            data["stream_options"] = {"include_usage": True}
        if temperature is not None:
            data["temperature"] = temperature
        if model_name:
            data["model"] = model_name
        if tools:
            data["tools"] = tools
            data["tool_choice"] = tool_choice if tool_choice is not None else "auto"
            # Sent in both states: OpenAI and OpenRouter treat a missing field as true.
            data["parallel_tool_calls"] = self.parallel_tool_calls()
        if response_format:
            data["response_format"] = response_format

        if self._openrouter_chat():
            extra = self._client_config().get("openrouter_chat_extra")
            if isinstance(extra, dict) and extra:
                merge_openrouter_chat_extra(data, extra)

        # effort_payload maps effort level per provider format.
        level = self.requested_effort_level(chat_extra)
        if level:
            fragment = effort_payload(self.reasoning_provider(), level)
            if "reasoning" in fragment:
                reasoning = data.get("reasoning")
                if isinstance(reasoning, dict):
                    reasoning["effort"] = fragment["reasoning"]["effort"]
                else:
                    data["reasoning"] = dict(fragment["reasoning"])
            elif "reasoning_effort" in fragment:
                data["reasoning_effort"] = fragment["reasoning_effort"]
        if isinstance(chat_extra, dict) and (payload_extra := {k: v for k, v in chat_extra.items() if k != "reasoning"}):
            merge_openrouter_chat_extra(data, payload_extra)
        return data

    def _apply_cache_route(self, data: dict[str, Any], cache_session_id: str | None) -> dict[str, str] | None:
        """Apply sticky routing body fields to *data* and return merged headers, or None."""
        body_fields, extra_headers = cache_route(self.client.provider(), cache_session_id)
        if body_fields:
            data.update(body_fields)
        if extra_headers:
            headers = dict(self.client.headers())
            headers.update(extra_headers)
            return headers
        return None

    def keeps_tool_images(self, model_name: str | None, tools: list[dict[str, Any]] | None) -> bool:
        """True when this request's wire format accepts images inside a tool result.

        Chat Completions tool messages are text-only ("For tool messages, only type
        text is supported", https://developers.openai.com/api/reference/resources/chat),
        so by default normalize_multimodal_messages moves tool images to the preceding user message.
        """
        return False

    def build_chat_request(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float | None,
        tools: list[dict[str, Any]] | None,
        stream: bool,
        model_name: str | None,
        response_format: dict[str, Any] | None,
        chat_extra: dict[str, Any] | None = None,
        tool_choice: str | None = None,
        *,
        cache_session_id: str | None = None,
    ) -> tuple[str, str, bytes, dict[str, str]]:
        data = self._chat_payload(messages, max_tokens, temperature, tools, stream, model_name, response_format, chat_extra, tool_choice=tool_choice)
        # The chat session id is the routing key for this request; message text is not rewritten.
        headers = self._apply_cache_route(data, cache_session_id)
        return self._post(self._url("/chat/completions"), data, headers=headers)

    def parse_response_chunk(self, chunk: dict[str, Any], stream_state: dict[str, Any] | None = None) -> tuple[str, str | None, str | None, dict[str, Any]]:
        choices = chunk.get("choices", [])
        # Ignore malformed choices schema so subsequent valid chunks apply.
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        delta_raw = choice.get("delta", {})
        delta = delta_raw if isinstance(delta_raw, dict) else {}

        finish_reason = choice.get("finish_reason") or chunk.get("finish_reason") or chunk.get("done_reason")
        if not finish_reason and isinstance(choices, list) and choices:
            for c in choices:
                if isinstance(c, dict) and c.get("finish_reason"):
                    finish_reason = c.get("finish_reason")
                    break

        # Some OpenAI-compatible hosts send delta.content as a list of parts.
        # ``normalize_message_content`` flattens it to the string
        # ``ThinkTagStreamSplitter.feed`` expects, the same as the sync parse.
        raw_content = delta.get("content")
        content = normalize_message_content(raw_content) or ""
        thinking = extract_thinking_from_delta(chunk)
        return content, finish_reason, thinking, delta

    def parse_sync_response(self, response_data: dict[str, Any]) -> tuple[str, str | None, list[dict[str, Any]] | None, dict[str, Any], list[str], dict[str, Any]]:
        # Local models (Ollama) can return {"done_reason": "stop", "message": ...}
        # with no top-level "choices". Prefer choices[0] when present, and fall
        # back to the top-level message / done_reason so content is kept.
        choices = response_data.get("choices")
        choice = choices[0] if (isinstance(choices, list) and choices and isinstance(choices[0], dict)) else {}
        message = choice.get("message") or response_data.get("message") or {}
        if not isinstance(message, dict):
            message = {}
        normalize_delta(message)
        finish_reason = choice.get("finish_reason") or response_data.get("finish_reason") or response_data.get("done_reason")
        err_obj = choice.get("error") or response_data.get("error")
        if finish_reason == "error" or err_obj:
            err_msg = ""
            if isinstance(err_obj, dict):
                err_msg = str(err_obj.get("message") or err_obj.get("type") or "").strip()
            elif isinstance(err_obj, str):
                err_msg = err_obj.strip()
            if not err_msg:
                err_msg = _("Stream ended with finish_reason=error")
            # The streaming loop raises NetworkError on finish_reason == 'error'
            # and choices[0].error. The sync path must do the same, or an empty
            # body looks like a successful reply and the caller burns turns.
            raise NetworkError(err_msg, code="STREAM_ERROR")

        raw_content = message.get("content")
        content = normalize_message_content(raw_content) or ""
        # Ensure images is a list of strings.
        images = raw_img if isinstance(raw_img := message.get("images"), list) else []
        # Normalize non-list tool_calls to None so parse_sync_response returns list | None to its typed caller.
        tool_calls = raw_tc if isinstance(raw_tc := message.get("tool_calls"), list) else None
        # Ensure usage is a dict.
        usage = raw_us if isinstance(raw_us := response_data.get("usage"), dict) else {}

        return content, finish_reason, tool_calls, usage, images, message

    def _image_payload(self, prompt: str, model: str | None, width: int, height: int, steps: int | None = None, source_image: str | None = None, image_url: str | None = None) -> dict[str, Any]:
        """Generic OpenAI-compatible generations body. Official OpenAI overrides the request."""
        data: dict[str, Any] = {"prompt": prompt, "n": 1, "response_format": "b64_json"}
        # image_generate floors with (n // 64) * 64 and keeps an explicit 0.
        # "0x512" is not a size any host accepts. Omit the field and let the
        # server default apply. OpenAI buckets sizes itself; Together drops size.
        if width > 0 and height > 0:
            data["size"] = f"{width}x{height}"
        if model:
            data["model"] = model
        if steps:
            data["steps"] = steps

        ref = coerce_image_data_url(image_url, source_image)
        if ref:
            data["image_url"] = ref
        return data

    def build_image_request(self, prompt: str, model: str | None, width: int, height: int, steps: int | None = None, source_image: str | None = None, image_url: str | None = None) -> tuple[str, str, bytes, dict[str, str]]:
        """Build an image generation request (standard OpenAI format)."""
        # Generic OpenAI-compatible /images/generations servers are create-only
        # and ignore unknown keys like image_url, returning HTTP 200 with a new
        # image that would silently replace the selected graphic. Keep
        # _image_payload unchanged for subclasses (e.g. TogetherShim) that
        # build their own edit body from it.
        if source_image or image_url:
            raise ValueError(_("This provider cannot edit an existing image. Clear the image selection to generate a new image, or switch to a provider that supports image edits."))
        data = self._image_payload(prompt, model, width, height, steps, source_image, image_url)
        return self._post(self._url("/images/generations"), data)

    def parse_image_responses(self, response_data: dict[str, Any]) -> list[str]:
        """Extract base64 image strings or absolute http(s) image URLs from an OpenAI-format response.

        Returns ``b64_json`` values when present, and falls back to absolute http(s) ``data[].url``
        strings for items without ``b64_json``. ``EndpointImageProvider`` downloads returned URLs.
        """
        if not isinstance(response_data, dict):
            return []
        out: list[str] = []
        # Z.ai and the HF Diffusers example server return data[].url even when b64_json is requested.
        for it in dict_parts(response_data.get("data")):
            if b64 := it.get("b64_json"):
                out.append(b64)
            elif isinstance(url := it.get("url"), str) and url.startswith(("http://", "https://")):
                out.append(url)
        return out
