# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""OpenAI-compatible provider shims and registry lookup."""

from __future__ import annotations

from typing import Any

from plugin.framework.openrouter_model_id import resolve_openrouter_catalog_id
from .anthropic_shim import AnthropicShim
from .shim_helpers import openai_model_leaf, annotate_anthropic_cache
from .base_provider_shim import (
    BaseProviderShim,
    canonical_aspect_ratio,
    canonical_resolution,
    coerce_image_data_url,
    coerce_raw_b64,
    effort_value,
)
from .google_shim import GoogleShim
from .grok_shim import GrokShim
from .responses_shim import (
    is_responses_body,
    parse_responses_chunk,
    parse_responses_sync,
    responses_payload,
    uses_responses_api,
)

# api.openai.com o-series and gpt-5/6 reject max_tokens. Dated snapshots
# (o3-mini-2025-01-31, gpt-5-2025-08-07) and ft:gpt-5-... share the family prefix.
_OPENAI_REASONING_PREFIXES = ("o1", "o3", "o4", "gpt-5", "gpt-6")


def _openai_reasoning_model(model_name: str | None) -> bool:
    """True for OpenAI model families that reject ``max_tokens``."""
    name = openai_model_leaf(model_name)
    if not name:
        return False
    # ChatGPT snapshots (gpt-5-chat-latest, gpt-5.1-chat-latest,
    # gpt-5.2-chat-latest, gpt-6-chat-latest) accept max_tokens and a non-default
    # temperature. Their model pages do not list reasoning-token support; gpt-5.1 does.
    # The test is ``-chat`` anywhere after the family prefix so that
    # gpt-5.1-chat-latest is covered too.
    # https://developers.openai.com/api/docs/models/gpt-5.1-chat-latest
    if name.startswith(("gpt-5", "gpt-6")) and "-chat" in name:
        return False
    return name.startswith(_OPENAI_REASONING_PREFIXES)


def _pick_size(width: int, height: int, landscape: str, portrait: str, square: str) -> str:
    """Bucket WxH into one of three vendor sizes. Both axes must be positive or square is used."""
    ratio = (width / height) if width and height else 1.0
    if ratio > 1.2:
        return landscape
    if ratio < 0.8:
        return portrait
    return square


class OpenAIShim(BaseProviderShim):
    """Official ``api.openai.com`` chat and Images API.

    Registered only for provider ``openai``. Other hosts use
    ``BaseProviderShim`` or their own shim.

    Image edit is ``POST /v1/images/edits`` JSON ``images[].image_url``
    (https://developers.openai.com/api/reference/resources/images/methods/edit).
    GPT Image models reject ``response_format``. ``dall-e-*`` create keeps the
    legacy body; ``dall-e-*`` edit raises.
    """

    def _chat_payload(
        self, messages: list[dict[str, Any]], max_tokens: int, temperature: float | None, tools: list[dict[str, Any]] | None, stream: bool, model_name: str | None, response_format: dict[str, Any] | None, chat_extra: dict[str, Any] | None = None, tool_choice: str | None = None,
    ) -> dict[str, Any]:
        # api.openai.com Chat Completions rejects reasoning_details. The Responses
        # branch does not call this method, so that key stays on messages there.
        messages = [
            {key: value for key, value in message.items() if key != "reasoning_details"}
            if isinstance(message, dict) and "reasoning_details" in message
            else message
            for message in messages
        ]
        data = super()._chat_payload(messages, max_tokens, temperature, tools, stream, model_name, response_format, chat_extra, tool_choice=tool_choice)
        # api.openai.com o1/o3/o4 and gpt-5 reject max_tokens and any
        # temperature other than the default (1), which is HTTP 400. This
        # class is only constructed for provider openai; Groq, OpenRouter,
        # and every other host use a different shim and keep max_tokens.
        # The documented replacement is max_completion_tokens.
        if not _openai_reasoning_model(model_name):
            return data
        data["max_completion_tokens"] = data.pop("max_tokens")
        temp = data.get("temperature")
        if temp is not None and temp != 1:
            data.pop("temperature", None)
        return data

    def keeps_tool_images(self, model_name: str | None, tools: list[dict[str, Any]] | None) -> bool:
        """True when this request uses the Responses API.

        Responses ``function_call_output.output`` accepts ``input_image``
        (https://developers.openai.com/api/reference/resources/responses/methods/create,
        https://developers.openai.com/api/docs/guides/function-calling).
        Keeping the image there leaves earlier ``input`` items byte-identical
        for the prompt cache.
        """
        return uses_responses_api(model_name, tools)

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
        if uses_responses_api(model_name, tools):
            # effort_value maps our levels onto the provider's words (reasoning_provider()
            # gives OpenRouter-hosted models OpenRouter's vocabulary) and passes "none",
            # which responses_payload pairs with the temperature.
            effort = effort_value(self.reasoning_provider(), self.requested_effort_level(chat_extra))
            data = responses_payload(
                messages, max_tokens, temperature, tools, stream, model_name, response_format,
                tool_choice=tool_choice,
                parallel_tool_calls=self.parallel_tool_calls(),
                effort=effort,
            )
            headers = self._apply_cache_route(data, cache_session_id)
            return self._post(self._url("/responses"), data, headers=headers)
        return super().build_chat_request(
            messages,
            max_tokens,
            temperature,
            tools,
            stream,
            model_name,
            response_format,
            chat_extra,
            tool_choice=tool_choice,
            cache_session_id=cache_session_id,
        )

    def parse_response_chunk(
        self, chunk: dict[str, Any], stream_state: dict[str, Any] | None = None
    ) -> tuple[str, str | None, str | None, dict[str, Any]]:
        event_type = chunk.get("type")
        if isinstance(event_type, str) and event_type.startswith("response."):
            return parse_responses_chunk(chunk, stream_state)
        return super().parse_response_chunk(chunk, stream_state)

    def parse_sync_response(
        self, response_data: dict[str, Any]
    ) -> tuple[str, str | None, list[dict[str, Any]] | None, dict[str, Any], list[str], dict[str, Any]]:
        if isinstance(response_data, dict) and is_responses_body(response_data):
            return parse_responses_sync(response_data)
        return super().parse_sync_response(response_data)

    def build_image_request(self, prompt: str, model: str | None, width: int, height: int, steps: int | None = None, source_image: str | None = None, image_url: str | None = None) -> tuple[str, str, bytes, dict[str, str]]:
        # ``steps`` is on the shared signature. The OpenAI Images API has no steps field.
        ref = coerce_image_data_url(image_url, source_image)
        lower_model = str(model).lower() if model else ""
        # dall-e-2 and dall-e-3 were retired on 2026-05-12. dall-e-3 never
        # edited. dall-e-2 edits were multipart image=@file, which this client
        # does not send, so the error below names GPT Image models instead.
        # GPT Image models (the documented default when model is omitted is
        # gpt-image-2.5-sunburst) reject response_format on /images/edits with
        # HTTP 400.
        # https://developers.openai.com/api/reference/resources/images/methods/edit
        # https://developers.openai.com/api/reference/python/resources/images/methods/generate/
        if ref and lower_model.startswith("dall-e"):
            raise ValueError(f"{model} cannot edit an existing image. Pick a GPT Image model (gpt-image-… or chatgpt-image-latest).")

        url = self._url("/images/edits" if ref else "/images/generations")
        data: dict[str, Any] = {"prompt": prompt, "n": 1}
        if model:
            data["model"] = model

        if lower_model.startswith("dall-e-3"):
            # Legacy create body. Proxies that still serve the retired id
            # accept response_format and these three sizes.
            data["response_format"] = "b64_json"
            data["size"] = _pick_size(width, height, "1792x1024", "1024x1792", "1024x1024")
        elif lower_model.startswith("dall-e"):
            data["response_format"] = "b64_json"
            edge = max(width, height)
            if edge <= 256:
                data["size"] = "256x256"
            elif edge <= 512:
                data["size"] = "512x512"
            else:
                data["size"] = "1024x1024"
        else:
            # gpt-image*, chatgpt-image-latest, and an omitted or unknown name.
            # Those models always return b64_json and 400 on response_format.
            # The three sizes below are valid for every GPT Image model,
            # including gpt-image-1, which rejects arbitrary WxH.
            data["size"] = _pick_size(width, height, "1536x1024", "1024x1536", "1024x1024")

        if ref:
            data["images"] = [{"image_url": ref}]
        return self._post(url, data)


class OllamaShim(BaseProviderShim):
    """Shim for Ollama specifically (handles native /api image endpoints if needed)."""

    def build_image_request(self, prompt: str, model: str | None, width: int, height: int, steps: int | None = None, source_image: str | None = None, image_url: str | None = None) -> tuple[str, str, bytes, dict[str, str]]:
        # ``steps`` is on the shared signature. Ollama /api/generate has no steps field.
        endpoint = self.client.endpoint()
        url = f"{endpoint}/api/generate"
        eff_model = model or "flux"

        data: dict[str, Any] = {"model": eff_model, "prompt": prompt, "stream": False}
        if width:
            data["width"] = width
        if height:
            data["height"] = height
        # Ollama img2img is the generate endpoint's images[] of raw base64
        # (https://docs.ollama.com/api/generate). Top-level image_url is ignored.
        raw = coerce_raw_b64(image_url, source_image)
        if raw:
            data["images"] = [raw]
        return self._post(url, data)

    def parse_image_responses(self, response_data: dict[str, Any]) -> list[str]:
        if not isinstance(response_data, dict):
            return []
        images = response_data.get("images")
        if isinstance(images, list):
            out = [item for item in images if isinstance(item, str) and item]
            if out:
                return out
        img = response_data.get("image")
        if isinstance(img, str) and img:
            return [img]
        return super().parse_image_responses(response_data)


_ALIBABA_EXPLICIT_CACHE_IDS: frozenset[str] = frozenset({
    "deepseek/deepseek-v3.2",
    "qwen/qwen3-max",
    "qwen/qwen-plus",
    "qwen/qwen3.6-plus",
    "qwen/qwen3-coder-plus",
    "qwen/qwen3-coder-flash",
})


def _is_openrouter_anthropic_route(model_name: str | None) -> bool:
    """True when the OpenRouter model id is an anthropic/* route.

    Strip and lowercase so catalog ids such as Anthropic/Claude-Sonnet-4.5
    match the same family as anthropic/claude-sonnet-4.5.
    """
    raw = model_name.strip().lower() if isinstance(model_name, str) else ""
    return raw.startswith("anthropic/")


def openrouter_system_cache_control(model_name: str | None) -> dict[str, str] | None:
    """Return explicit cache control for OpenRouter model families that require it.

    Anthropic routes support a 1-hour system breakpoint. The six Alibaba models
    that support explicit caching receive an ephemeral breakpoint without a TTL
    parameter because OpenRouter documents only a 5-minute TTL there (a 1h value
    can cause HTTP 400).

    The Alibaba match uses an exact catalog ID lookup rather than a prefix because
    dated snapshots (such as qwen/qwen3.5-plus-02-15) and static variants (:free)
    reject explicit caching. All other models (including Gemini implicit caching
    and OpenAI) return None so requests remain unmarked.
    """
    raw = model_name.strip().lower() if isinstance(model_name, str) else ""
    if not raw:
        return None
    if _is_openrouter_anthropic_route(model_name):
        return {"type": "ephemeral", "ttl": "1h"}
    if resolve_openrouter_catalog_id(raw) in _ALIBABA_EXPLICIT_CACHE_IDS:
        return {"type": "ephemeral"}
    return None


class OpenRouterShim(BaseProviderShim):
    """Shim for OpenRouter specifically (handles dedicated /images endpoint)."""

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
        control = openrouter_system_cache_control(model_name)
        if control is not None:
            # OpenRouter keeps the opening system message in messages, so non-system roles
            # are counted to detect that a later turn exists. The last-turn marker is limited
            # to non-streaming multi-turn requests with tools so a streaming call, a
            # single-turn call, or a tool-less wrap-up does not pay for a cache write nothing
            # reads. Only anthropic/* routes get that marker; the Alibaba models keep only
            # their existing markers because last-turn caching has not been measured there.
            n_turns = sum(1 for msg in messages if msg.get("role") not in ("system", "developer"))
            messages = annotate_anthropic_cache(
                messages,
                system_cache_control=control,
                mark_last_turn=_is_openrouter_anthropic_route(model_name) and not stream and n_turns >= 2 and bool(tools),
            )
        return super().build_chat_request(
            messages,
            max_tokens,
            temperature,
            tools,
            stream,
            model_name,
            response_format,
            chat_extra,
            tool_choice=tool_choice,
            cache_session_id=cache_session_id,
        )

    def build_image_request(self, prompt: str, model: str | None, width: int, height: int, steps: int | None = None, source_image: str | None = None, image_url: str | None = None) -> tuple[str, str, bytes, dict[str, str]]:
        # ``steps`` is on the shared signature. OpenRouter /images has no steps field.
        url = self._url("/images")
        # png is the Images API default and is accepted by models that reject
        # webp (black-forest-labs/flux.2-klein-4b returns HTTP 400 for webp).
        # Include "model" only when set; OpenRouter's /images endpoint rejects
        # "model": null with HTTP 400.
        data: dict[str, Any] = {"prompt": prompt, "n": 1, "output_format": "png"}
        if model:
            data["model"] = model
        if width and height:
            # OpenRouter treats size as authoritative and 400s a paired
            # aspect_ratio it considers mismatched, so Flux works with size
            # alone. Gemini image models ignore pixel size and honor
            # aspect_ratio / resolution, so Square still comes back 4:3 when
            # only 512x512 is sent. Hint with aspect_ratio when WxH maps to a
            # standard ratio; do not also send size (HTTP 400). Fall back to
            # size for odd dimensions.
            ratio = canonical_aspect_ratio(width, height)
            if ratio:
                data["aspect_ratio"] = ratio
                # Gemini-family models ignore pixel size and honor resolution
                # tiers (512 / 1K / 2K / 4K). Pair with aspect_ratio — do not
                # also send size (HTTP 400).
                res = canonical_resolution(width, height)
                if res:
                    data["resolution"] = res
            else:
                data["size"] = f"{width}x{height}"

        # OpenRouter's /api/v1/images ignores a top-level image_url (HTTP 200,
        # prompt_tokens stay text-only), so a selected graphic is never used
        # and Flux generates a new image from the prompt. The documented field
        # is input_references
        # (https://openrouter.ai/docs/guides/overview/multimodal/image-generation);
        # flux.2-klein-4b advertises 0–4 references in supported_parameters.
        ref = coerce_image_data_url(image_url, source_image)
        if ref:
            data["input_references"] = [{"type": "image_url", "image_url": {"url": ref}}]

        return self._post(url, data)


class TogetherShim(BaseProviderShim):
    """Together Images API: Kontext uses image_url; other models use reference_images."""

    def build_image_request(self, prompt: str, model: str | None, width: int, height: int, steps: int | None = None, source_image: str | None = None, image_url: str | None = None) -> tuple[str, str, bytes, dict[str, str]]:
        url = self._url("/images/generations")
        # Start from the generic generations dict and edit it before it is encoded.
        data = self._image_payload(prompt, model, width, height, steps, source_image, image_url)
        # Together documents width/height integers (Flash Image, FLUX.2) or
        # aspect_ratio (Kontext), not OpenAI size="WxH". Unknown size is
        # ignored, so Square/16:9 never reach the model.
        # https://docs.together.ai/docs/inference/images/parameters
        data.pop("size", None)
        is_kontext = bool(model and "kontext" in model.lower())
        if is_kontext:
            ratio = canonical_aspect_ratio(width, height)
            if ratio:
                data["aspect_ratio"] = ratio
        else:
            if width:
                data["width"] = width
            if height:
                data["height"] = height
        # Together's default image model (black-forest-labs/FLUX.2-dev) and
        # other non-Kontext models only accept reference_images[]. A top-level
        # image_url is ignored or rejected, so the request would silently create
        # instead of edit. Kontext keeps the image_url ``_image_payload``
        # already set.
        # https://docs.together.ai/docs/inference/images/reference-images
        if not is_kontext and data.get("image_url"):
            data["reference_images"] = [data.pop("image_url")]
        return self._post(url, data)


# Keys are the provider ids ``get_provider_from_endpoint`` returns (xAI is ``xai``).
# ``openai`` is explicit so unknown hosts stay on the generic base body.
_SHIM_REGISTRY: dict[str, type[BaseProviderShim]] = {
    "anthropic": AnthropicShim,
    "google": GoogleShim,
    "openai": OpenAIShim,
    "xai": GrokShim,
    "ollama": OllamaShim,
    "openrouter": OpenRouterShim,
    "together": TogetherShim,
}


def get_provider_shim_class(provider: str) -> type[BaseProviderShim]:
    """Return the shim class for ``provider``.

    Unknown OpenAI-compatible hosts (DeepSeek, Mistral, Cerebras, Groq,
    NVIDIA NIM, Z.ai, custom) use ``BaseProviderShim``. ``openai`` is
    ``OpenAIShim``. Google, xAI, and Together subclass the base directly.
    """
    return _SHIM_REGISTRY.get(provider, BaseProviderShim)
