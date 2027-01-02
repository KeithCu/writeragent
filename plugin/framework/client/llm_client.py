# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""LLM API client for WriterAgent.

Builds provider-aware LLM payloads and delegates chat HTTP execution to
``http_transport``. Transient 429/503 and connection errors get up to three total attempts
(OpenClaw packages/retry) with jittered abortable backoff (Retry-After
honoured) unless stream tokens already reached the UI. Request assembly still owns leaked chat-template token
stripping, dev/release system prefix, date prefix on first system message,
Anthropic/Gemini shims, OpenRouter merge (``merge_openrouter_chat_extra``), and
logging redaction. Takes a config dict from ``get_api_config`` and UNO ``ctx``.
Hosted providers with an empty API key raise ``AuthError`` from ``resolve_auth``
(do not catch it into ``{}``: the client would then look like ``custom`` and
the user would see a generic HTTP 401). Local/Ollama and ``header_style=none`` keep empty keys.

Concurrency: construct a **new** ``LlmClient`` for each job (sidebar send,
grammar worker, Calc ``=PROMPT()``, smol/web-research). The persistent HTTP
connection and provider shims (``_shims``) live on that instance only, so
chat and grammar hitting the same Ollama at once use two sockets, not one
shared conn. There is no process-wide client singleton. ``stop()`` (wired
from the sidebar Stop button via ``SendCancellation``) closes the socket
while the worker thread may still be reading the response — that is how a
hung stream is aborted, not a race to mutex away.
"""

from __future__ import annotations

import base64
import collections
import json
import logging
import os
import re
import uuid
from typing import TYPE_CHECKING, Any, Callable, NoReturn, cast

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .base_provider_shim import BaseProviderShim

# LiteLLM: streaming_handler.py ~L198 safety_checker(), issue #5158
REPEATED_STREAMING_CHUNK_LIMIT = 20
# After finish_reason or [DONE], only optional tail lines (usage, [DONE],
# final chunk marker) remain. Bound that wait so a stalled or broken tail
# keeps the completed reply instead of timing out or retrying.
STREAM_TAIL_TIMEOUT_SEC = 5.0

from .response_normalizers import normalize_message_content, prepare_chat_messages, strip_leaked_chat_template_control_tokens

# accumulate_delta merges streaming deltas into message_snapshot; coalesce_split_tool_calls repairs OpenRouter empty-name split tool_calls.
from plugin.framework.stream_delta import accumulate_delta, coalesce_split_tool_calls
from plugin.framework.constants import USER_AGENT
from plugin.framework.config import fill_api_key
from plugin.framework.i18n import _
from plugin.framework.send_cancellation import SendCancellation, get_current_send_cancellation, is_cancelled
from plugin.framework.tool_schema import normalize_outbound_tool_calls

from plugin.framework.logging import redact_sensitive_payload_for_log
from plugin.framework.client.auth import AuthError, resolve_auth_for_config, build_auth_headers
from plugin.framework.errors import NetworkError, ToolExecutionError, WriterAgentException, is_disposal
from plugin.framework.url_utils import get_api_version_suffix, get_url_path_and_query, normalize_endpoint_url

from plugin.framework.errors import format_error_message
from .errors import (
    format_http_error_response,
    log_chat_request_body_diag,
    log_http_500_request_diag,
    parse_provider_envelope,
    append_zai_unknown_model_hint,
    stream_error_is_overload,
    stream_error_message,
)
from .http_security import log_target, public_target, redact_secrets, secrets_from_target
from .http_transport import LlmHttpTransport, parse_strict_json
from .request_controls import (
    CONNECTION_ERRORS,
    RetryBudget,
    StreamOverload,
    request_model_from_body,
    stopped_error,
)
from .stream_normalizer import (
    THINKING_DELTA_KEYS,
    SurrogateJoiner,
    ThinkTagStreamSplitter,
    accumulate_streaming_thinking,
    extract_reasoning_replay_from_response,
    has_surrogate_escape,
    iterate_sse,
    new_streaming_thinking_meta,
    normalize_delta,
    strip_think_tags,
)
from . import model_fetcher
from .base_provider_shim import (
    LOWEST_SENTINEL,
    accepted_effort_body,
    closest_named_aspect,
    effort_omit_body,
    effort_parameter_unsupported,
    effort_retry_bodies,
    remember_accepted_effort,
)

from .openai_shim import get_provider_shim_class
from .provider_detection import is_openrouter_endpoint
from .shim_helpers import (
    TRUNCATED_FINISH_REASONS,
    anthropic_response_cache_facts,
    cache_read_count,
    is_anthropic_message_id,
)

# Requests already at or below low gain nothing from the low-effort retry.
_LOW_OR_LESS: frozenset[str] = frozenset({"none", LOWEST_SENTINEL, "low"})

log = logging.getLogger(__name__)

# Anthropic Messages SSE has no OpenAI ``choices`` array. These event types
# still carry text, tool_use, stop_reason, or usage. message_start nests
# input-token usage under message.usage; the shim reads it. ping is keepalive.
_ANTHROPIC_STREAM_TYPES = frozenset({"message_start", "content_block_start", "content_block_delta", "message_delta", "message_stop", "message"})


def _chunk_should_parse(chunk: dict[str, Any]) -> bool:
    """True when a stream JSON object should be handed to the provider shim."""
    choices = chunk.get("choices")
    if isinstance(choices, list) and choices:
        return True
    event_type = chunk.get("type")
    if isinstance(event_type, str) and event_type.startswith("response."):
        return True
    return event_type in _ANTHROPIC_STREAM_TYPES


def _raise_unexpected(exc: Exception, path: str, log_msg: str, *, code: str | None = None) -> NoReturn:
    """Re-raise ``exc`` as ``NetworkError`` unless it is already classified.

    ``WriterAgentException`` (``AuthError``, ``NetworkError`` and the rest) and
    document disposal propagate unchanged, so their codes reach the caller.
    Anything else is logged with its traceback and becomes a ``NetworkError``
    whose details carry the public request target. Call it from an ``except``.
    """
    if isinstance(exc, WriterAgentException) or is_disposal(exc):
        raise exc
    log.exception(log_msg)
    raise NetworkError(format_error_message(exc), code=code, details={"url": public_target(path)}) from exc


def _accepted_value_lists(param: str, error_text: str) -> list[list[str]] | None:
    """Accepted-value lists for one rejected param, or None when the error does not name it.

    A line with no ``Accepted:`` list is an empty list. Trailing JSON punctuation
    is excluded so ``Accepted: 1:1"}`` does not become part of the token.
    """
    pattern = rf"\b{param}\b: not supported\.(?: Accepted: ([^|}}\n\"]+))?"
    matches = list(re.finditer(pattern, error_text))
    if not matches:
        return None
    lists: list[list[str]] = []
    for match in matches:
        accepted_str = match.group(1)
        if accepted_str:
            lists.append([item.strip() for item in accepted_str.split(",") if item.strip()])
        else:
            lists.append([])
    return lists


def _common_accepted(lists: list[list[str]]) -> list[str]:
    """Values every non-empty Accepted list shares, in the first list's order.

    A line that names no values is ignored when another line does, so one
    provider omitting the list does not erase the other's hint. An empty
    result means the lists disagree or nobody named a value.
    """
    named = [items for items in lists if items]
    if not named:
        return []
    common = set(named[0])
    for items in named[1:]:
        common.intersection_update(items)
    return [item for item in named[0] if item in common]


def adjust_image_body_for_rejection(body: bytes, error_text: str) -> bytes | None:
    """Adjust an image request after ``param: not supported``.

    ``resolution``, ``size``, and ``output_format`` are dropped. Remapping
    ``512`` to the first ``Accepted:`` token could pick ``4K`` or ``webp``
    (Flux Klein rejects webp). The provider default is the value that works
    (``1K`` for gemini-3.1-flash-lite-image).

    ``aspect_ratio`` is remapped to the closest accepted ratio. Dropping it
    turns a 16:9 request into a square. Unknown tokens and disagreeing lists
    delete the field instead.

    Returns the new body bytes, or None if nothing changed.
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    changed = False
    # Example: "resolution: not supported. Accepted: 1K | Google AI Studio: resolution: not supported. Accepted: 1K"
    for param in ("resolution", "aspect_ratio", "size", "output_format"):
        if param not in data:
            continue
        accepted_lists = _accepted_value_lists(param, error_text)
        if accepted_lists is None:
            continue
        if param != "aspect_ratio":
            del data[param]
            changed = True
            continue
        # Keep list order so an equal distance uses the earlier accepted token.
        new_val = closest_named_aspect(str(data.get(param) or ""), _common_accepted(accepted_lists))
        if new_val and new_val != data.get(param):
            data[param] = new_val
        else:
            # Same value, or no known ratio: a retry of the rejected body would 400 again.
            del data[param]
        changed = True

    if changed:
        return json.dumps(data).encode("utf-8")
    return None


class LlmClient:
    """LLM API client. Takes config dict from get_api_config() and UNO ctx."""

    config: dict[str, Any]
    ctx: Any
    _transport: LlmHttpTransport
    _owned: SendCancellation

    def __init__(
        self,
        config: dict[str, Any],
        ctx: Any,
        cancel: SendCancellation | None = None,
        *,
        register_with_send: bool = True,
        anthropic_prev_message_ids: dict[str, str] | None = None,
    ) -> None:
        self.config = config
        self.ctx = ctx
        self._transport = LlmHttpTransport(self.endpoint, self._timeout, openrouter_getter=lambda: bool(self.config.get("is_openrouter")))
        self._shims: dict[str, BaseProviderShim] = {}
        self._anthropic_prev_message_id: dict[str, str] = (
            dict(anthropic_prev_message_ids) if anthropic_prev_message_ids else {}
        )
        # Stop before the first byte: close() alone is a no-op when sock is None;
        # the worker must not open a new connection (B13 / llm_request_lane).
        self._owned = SendCancellation()
        scope = cancel
        if scope is None and register_with_send:
            scope = get_current_send_cancellation()
        if scope is not None and register_with_send:
            scope.register_client(self)

    def stopped(self) -> bool:
        return self._owned.is_cancelled()

    def _stop_latched(self, cancel: SendCancellation | None) -> bool:
        return is_cancelled(cancel) or self.stopped()

    def _request_scope(self, cancel: SendCancellation | None) -> tuple[SendCancellation, SendCancellation]:
        """Link caller's cancellation scope with this client's owned scope.

        Returns ``(active, owned)`` so ``_release_request_scope`` unregisters
        from the exact owned scope that was linked, even if ``clear_stop()``
        replaces ``self._owned`` before the request unwinds.
        """
        owned = self._owned
        if cancel is None or cancel is owned:
            return owned, owned
        # stop() cancels owned. The hook below cancels the caller's scope in that
        # same cancel(), including when stop() already ran (late hook).
        # Do not register self.stop on cancel: scope.cancel() must not latch the client.
        owned.register_on_cancel(cancel.cancel)
        if owned.is_cancelled():
            return owned, owned
        return cancel, owned

    def _release_request_scope(self, cancel: SendCancellation | None, owned: SendCancellation) -> None:
        """Unregister caller cancellation hook from the owned scope it was linked to."""
        if cancel is not None and cancel is not owned:
            owned.unregister_on_cancel(cancel.cancel)

    def _effort_on_bad_request(self, scope: SendCancellation, slot: dict[str, Any]) -> Callable[[bytes, BaseException], bytes | None]:
        """On HTTP 400 that names effort, return the next fallback body, or None to keep the error."""
        def on_bad_request(body_bytes: bytes, exc: BaseException) -> bytes | None:
            if scope.is_cancelled():
                return None
            if slot["pending"] is None:
                if effort_parameter_unsupported(str(exc)):
                    slot["unsupported"] = True
                    omitted = effort_omit_body(body_bytes)
                    slot["pending"] = [omitted] if omitted is not None else []
                else:
                    slot["unsupported"] = False
                    slot["pending"] = effort_retry_bodies(self._get_shim().reasoning_provider(), body_bytes)
            if not slot["pending"]:
                return None
            if slot["unsupported"]:
                log.warning("HTTP 400: model does not support the effort parameter; retrying without it")
            else:
                log.warning("HTTP 400 rejected reasoning effort; retrying with another effort")
            slot["used"] = True
            next_body = slot["pending"].pop(0)
            slot["body"] = next_body
            return next_body

        return on_bad_request

    def _get_shim(self) -> BaseProviderShim:
        """Get the provider shim for this client."""
        provider = self.provider()
        endpoint = self.endpoint()
        shim_key = f"{provider}:{endpoint}"
        if shim_key not in self._shims:
            shim_cls = get_provider_shim_class(provider)
            self._shims[shim_key] = shim_cls(self)
        return self._shims[shim_key]

    def close_connection(self) -> None:
        self._transport.close()

    def _close_if_connection_close(self, response: Any) -> None:
        """Drop the keep-alive socket when the server sent ``Connection: close``.

        Call only after the body is fully read. Stop already closed the socket;
        a later ``read()`` would block until ``request_timeout`` and hold
        ``llm_request_lane``.
        """
        if self.stopped():
            return
        conn_hdr = (response.getheader("Connection") or "").strip().lower()
        if conn_hdr == "close":
            self.close_connection()

    def _observe_provider_http_error(self, response: Any, err_body: str, path: str, body: Any) -> str:
        """Chat-only ERROR line and llama-server 500 shape. Redaction is the transport's."""
        request_model = request_model_from_body(body)
        api_key = str(self.config.get("api_key") or "").strip()
        secrets = [api_key, *secrets_from_target(path)]
        # Never echo the key if a provider or proxy reflected it in the error
        # text; a leftover ?key= or opaque path secret must not land in the log.
        safe_path = redact_secrets(public_target(path), [api_key])
        st = response.status
        provider = self.provider()
        log.error("Provider API Error %s: %s (provider=%s path=%s request_model=%r)", st, redact_secrets(str(err_body), secrets), provider, safe_path, request_model)
        n_ctx = None
        if st == 500:
            n_ctx = model_fetcher.peek_live_ollama_num_ctx(self)
            log_http_500_request_diag(self, response, path, body, err_body, n_ctx=n_ctx)
        err_msg = format_http_error_response(st, response.reason or "", err_body, context_window=n_ctx)
        return append_zai_unknown_model_hint(err_msg, err_body, path, provider, request_model)

    def _wire_secrets(self) -> list[str]:
        api_key = str(self.config.get("api_key") or "").strip()
        return [api_key] if api_key else []

    def stop(self) -> None:
        """Abort the in-flight request: latch + close socket (even if not open yet).

        Packet B13: Stop can fire before ``get_connection``. Without a latched
        scope, the worker opens a fresh socket and holds ``llm_request_lane`` until timeout.
        """
        log.debug("LlmClient.stop() called")
        self._owned.cancel()
        self.close_connection()

    def clear_stop(self) -> None:
        """Reset the stop latch on a client reused sequentially after the prior call finished."""
        self._owned = SendCancellation()

    def endpoint(self) -> str:
        raw = self.config.get("endpoint", "http://localhost:11434")
        return normalize_endpoint_url(raw, is_openwebui=self.config.get("is_openwebui", False))

    def api_path(self) -> str:
        return get_api_version_suffix(self.endpoint(), is_openwebui=self.config.get("is_openwebui"))

    def headers(self) -> dict[str, str]:
        """
        Build HTTP headers for API requests, including provider-aware auth.
        """
        h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        h.update(build_auth_headers(self.resolve_auth()))
        return h

    def resolve_auth(self) -> dict[str, Any]:
        """Resolve auth info from config, propagating any AuthError."""
        return resolve_auth_for_config(self.config)

    def provider(self) -> str:
        """Get the provider ID from resolved auth."""
        return self.resolve_auth()["provider"]

    def anthropic_message_ids(self) -> dict[str, str]:
        """Return a snapshot of recorded Anthropic message IDs keyed by cache session ID."""
        return dict(self._anthropic_prev_message_id)

    def anthropic_previous_message_id(self, cache_session_id: str | None) -> str | None:
        """Return the most recent Anthropic message ID recorded for this session ID, or None."""
        if self.provider() != "anthropic":
            return None
        if not cache_session_id or not isinstance(cache_session_id, str):
            return None
        return self._anthropic_prev_message_id.get(cache_session_id)

    def remember_anthropic_message_id(self, cache_session_id: str | None, message_id: str | None) -> None:
        """Store the Anthropic message ID for the given session ID when running on native Anthropic."""
        if self.provider() != "anthropic":
            return
        if not cache_session_id or not isinstance(cache_session_id, str):
            return
        if not is_anthropic_message_id(message_id):
            return
        self._anthropic_prev_message_id[cache_session_id] = message_id

    def _note_anthropic_cache_facts(self, source: Any, cache_session_id: str | None) -> Any:
        """Record the Anthropic message ID and return any cache diagnostics object."""
        facts = anthropic_response_cache_facts(source)
        if facts is None:
            return None
        msg_id, diag = facts
        if msg_id is not None:
            self.remember_anthropic_message_id(cache_session_id, msg_id)
        return diag

    def _log_anthropic_cache_diagnostics(self, diag: Any, usage: Any) -> None:
        """Log Anthropic cache diagnostics and token metrics if available."""
        cache_miss_reason = diag.get("cache_miss_reason") if isinstance(diag, dict) else None
        usage_dict = usage if isinstance(usage, dict) else {}
        log.info(
            "Anthropic cache diagnostics: cache_miss_reason=%s cache_read_input_tokens=%s cache_creation_input_tokens=%s cache_read=%s",
            cache_miss_reason,
            usage_dict.get("cache_read_input_tokens"),
            usage_dict.get("cache_creation_input_tokens"),
            cache_read_count(usage_dict),
        )

    def _timeout(self) -> int | float:
        """Settings read/stall budget. Connect uses ``LLM_CONNECT_TIMEOUT_SEC``."""
        return self.config.get("request_timeout", 120)

    def _send_request(self, method: str, path: str, body: Any, headers: dict[str, str], *, cancel: SendCancellation | None = None, status_callback: Any = None) -> Any:
        """Send through the transport with cancellation scope."""
        # The caller already resolved the scope; a second _request_scope registers
        # the hook twice and the inner finally drops one copy.
        if self._stop_latched(cancel):
            raise stopped_error()

        return self._transport.send(method, path, body, headers, cancel=cancel, status_callback=status_callback)

    def make_chat_request(
        self,
        messages: list[Any],
        max_tokens: int = 512,
        tools: Any = None,
        stream: bool = False,
        model: str | None = None,
        response_format: Any = None,
        chat_extra: Any = None,
        tool_choice: str | None = None,
        *,
        cache_session_id: str | None = None,
        prepend_dev_build_system_prefix: bool = True,
    ) -> tuple[str, str, Any, dict[str, str]]:
        """Build a chat completions request from a full messages array (provider-aware)."""
        try:
            max_tokens = int(max_tokens)
        except (TypeError, ValueError):
            max_tokens = 512

        provider = self.provider()
        model_name = model or self.config.get("model", "")
        shim = self._get_shim()
        messages = prepare_chat_messages(
            messages,
            tool_images_in_place=shim.keeps_tool_images(model_name, tools),
            prepend_dev_build_system_prefix=prepend_dev_build_system_prefix,
        )
        # One allow-list, including properties {}, runs here before any shim
        # builds the request. Otherwise each shim would forward the model's tool
        # call unchanged, and hallucinated kwargs on a no-arg tool would stay in
        # the request until execute. OpenAI and Anthropic then format the
        # same checked call.
        messages = normalize_outbound_tool_calls(messages, tools)

        # Missing key (settings default -1) means omit from the request so the
        # provider uses its own default. Explicit 0.0 from Settings still sends.
        temperature = self.config.get("temperature")

        method, path, body, headers = shim.build_chat_request(
            messages, max_tokens, temperature, tools, stream, model_name, response_format, chat_extra, tool_choice=tool_choice, cache_session_id=cache_session_id,
        )

        log.debug("=== Chat Request (provider=%s, tools=%s, stream=%s) ===", provider, bool(tools), stream)
        # bare path: see log_target
        log.debug("URL: %s", log_target(path))
        if log.isEnabledFor(logging.DEBUG):
            log.debug("Messages: %s", json.dumps(redact_sensitive_payload_for_log(messages), indent=2))
        log_chat_request_body_diag(self, path, body, tools)

        return method, path, body, headers

    def _exchange_json(
        self,
        method: str,
        path: str,
        body: bytes,
        headers: dict[str, str],
        *,
        cancel: SendCancellation | None = None,
        status_callback: Any = None,
        retry_log_message: str,
        on_retry: Any = None,
        wrap_unexpected: bool = False,
        failure_log: str = "JSON request failed",
    ) -> dict[str, Any]:
        """One non-streaming JSON exchange with the shared retry budget."""
        active, owned = self._request_scope(cancel)
        try:
            if is_cancelled(active):
                self.close_connection()
                raise stopped_error()
            api_key = str(self.config.get("api_key") or "").strip()
            first_body = body
            slot: dict[str, Any] = {"pending": None, "body": body, "used": False, "unsupported": False}
            on_bad_request = self._effort_on_bad_request(active, slot)

            try:
                # Same exchange as catalog and speech. Stop, timeout, retry, and
                # redaction are not a second loop here.
                result = self._transport.exchange(
                    method,
                    path,
                    body,
                    headers,
                    cancel=active,
                    status_callback=status_callback,
                    parse_json=False,
                    sender=self._send_request,
                    secrets=self._wire_secrets(),
                    on_retry=on_retry,
                    after_read=self._close_if_connection_close,
                    observe_http_error=self._observe_provider_http_error,
                    retry_log_message=retry_log_message,
                    on_bad_request=on_bad_request,
                )
            except Exception as exc:
                if not wrap_unexpected:
                    raise
                _raise_unexpected(exc, path, failure_log)
            if slot["used"]:
                remember_accepted_effort(self.endpoint(), first_body, slot["body"], parameter_unsupported=slot["unsupported"])
            return parse_provider_envelope(result.body, path, api_key=api_key)
        finally:
            self._release_request_scope(cancel, owned)

    def _request_json(self, method: str, path: str, body: bytes, headers: dict[str, str], *, cancel: SendCancellation | None = None, status_callback: Any = None) -> dict[str, Any]:
        """Blocking JSON call on the persistent transport.

        Image and speech share the chat transport so ``stop()`` closes the
        socket and 429/503 get the shared backoff. ``cancel`` / ``status_callback``
        match the sync chat path: a 429 wait ends when the caller stops, and
        the sidebar sees the retry line.
        """
        return self._exchange_json(
            method,
            path,
            body,
            headers,
            cancel=cancel,
            status_callback=status_callback,
            retry_log_message="Retrying JSON request on fresh connection",
        )

    def image_completion(self, prompt: str, model: str | None = None, width: int = 1024, height: int = 1024, steps: int | None = None, source_image: str | None = None, image_url: str | None = None, *, cancel: SendCancellation | None = None, status_callback: Any = None) -> Any:
        """Generate images using the configured provider.

        Returns base64 strings, or absolute image URLs that the caller downloads
        (see ``parse_image_responses``).
        """
        shim = self._get_shim()
        method, path, body, headers = shim.build_image_request(prompt, model, width, height, steps=steps, source_image=source_image, image_url=image_url)

        log.debug("=== Image Request ===")
        # bare path: see log_target
        log.debug("URL: %s", log_target(path))

        # Persistent transport supports cancellation and 429/503 retries.
        try:
            res = self._request_json(method, path, body, headers, cancel=cancel, status_callback=status_callback)
        except NetworkError as e:
            if "not supported" in str(e):
                new_body = adjust_image_body_for_rejection(body, str(e))
                if new_body and not is_cancelled(cancel):
                    # The adjusted body is multi-MB base64. Log a 500-character
                    # preview plus the total length, not the whole payload.
                    body_text = new_body.decode("utf-8", errors="replace")
                    body_preview = f"{body_text[:500]}... [total {len(body_text)} chars]" if len(body_text) > 500 else body_text
                    log.warning("Image API rejected params, retrying with adjusted body: %s", body_preview)
                    res = self._request_json(method, path, new_body, headers, cancel=cancel, status_callback=status_callback)
                else:
                    raise
            else:
                raise

        if not res:
            return []

        return shim.parse_image_responses(res)

    def transcribe_audio(self, wav_path: str, model: str | None = None, *, cancel: SendCancellation | None = None, status_callback: Any = None) -> str:
        """Transcribe audio via POST /v1/audio/transcriptions (or chat if STT model supports input_audio).

        STT-only models use the transcription endpoint only; chat+audio STT models may
        try chat completions first. See docs/chat/audio-architecture.md.
        """
        # Determine model
        # Client dict may carry the Speech-tab key or the legacy top-level key.
        model_name = model or self.config.get("audio.stt_model") or self.config.get("stt_model") or "whisper-1"

        # 1. Check if the STT model itself supports native audio.
        # None means unknown, which ``has_native_audio`` documents as "try
        # native", so only an explicit False skips the chat attempt.
        if model_fetcher.has_native_audio(model_name, self.endpoint()) is not False:
            log.info("Trying multimodal chat for transcription (model: %s)", model_name)
            try:
                with open(wav_path, "rb") as f:
                    audio_b64 = base64.b64encode(f.read()).decode("utf-8")

                messages = [{"role": "user", "content": [{"type": "text", "text": "Transcribe this audio exactly. Output ONLY the transcript. No preamble, no markers."}, {"type": "input_audio", "input_audio": {"data": audio_b64, "format": "wav"}}]}]

                # Using synchronous chat completion with model override.
                # Pass status_callback so 429 waits are visible on this path too.
                return self.chat_completion_sync(
                    messages,
                    max_tokens=16384,
                    model=model_name,
                    cancel=cancel,
                    status_callback=status_callback,
                )
            except AuthError:
                raise
            except NetworkError as e:
                if self.stopped() or e.code == "STOPPED":
                    raise
                # Only a transport failure is a reason to try
                # /audio/transcriptions. chat_completion_sync raises ValueError,
                # JSONDecodeError, or other non-network errors before an HTTP
                # failure; treating those as "this model cannot take
                # input_audio" would POST the transcription endpoint for a
                # bug. AuthError is re-raised above. A Stop is re-raised here
                # by its ``STOPPED`` code; ``USER_STOPPED`` is a
                # ``ToolExecutionError`` and propagates. Any other exception
                # propagates too.
                log.exception("Multimodal transcription failed; falling back to stt endpoint")

        endpoint = self.endpoint()
        api_path = self.api_path()
        url = endpoint + api_path + "/audio/transcriptions"
        headers = self.headers()

        # OpenRouter STT uses JSON + base64 input_audio, not OpenAI-style multipart/form-data.
        if is_openrouter_endpoint(endpoint, explicit_is_openrouter=self.config.get("is_openrouter")):
            with open(wav_path, "rb") as f:
                audio_b64 = base64.b64encode(f.read()).decode("utf-8")
            body_bytes = json.dumps({"model": model_name, "input_audio": {"data": audio_b64, "format": "wav"}}).encode("utf-8")
        else:
            # Standard multipart fallback (OpenAI Whisper, local servers, etc.)
            boundary = "Boundary-%s" % uuid.uuid4().hex
            parts = []
            filename = os.path.basename(wav_path)
            parts.append(("--%s" % boundary).encode("utf-8"))
            parts.append(('Content-Disposition: form-data; name="file"; filename="%s"' % filename).encode("utf-8"))
            parts.append(b"Content-Type: audio/wav")
            parts.append(b"")
            with open(wav_path, "rb") as f:
                parts.append(f.read())
            parts.append(("--%s" % boundary).encode("utf-8"))
            parts.append(('Content-Disposition: form-data; name="model"').encode("utf-8"))
            parts.append(b"")
            parts.append(model_name.encode("utf-8"))
            parts.append(("--%s--" % boundary).encode("utf-8"))
            parts.append(b"")
            headers["Content-Type"] = "multipart/form-data; boundary=%s" % boundary
            body_bytes = b"\r\n".join(parts)

        # Same transport as chat so Stop closes the socket and 429/503 retries.
        # Passing api_path alone drops the endpoint's own path prefix.
        # get_url_path_and_query keeps both.
        req_path = get_url_path_and_query(url)
        log.debug("=== STT Request ===")
        # bare path: see log_target
        log.debug("URL: %s", log_target(req_path))
        log.debug("STT Model: %s", model_name)
        res = self._request_json("POST", req_path, body_bytes, headers, cancel=cancel, status_callback=status_callback)
        return res.get("text", "")

    def stream_completion(self, prompt: str, system_prompt: str, max_tokens: int, append_callback: Any, append_thinking_callback: Any = None, cancel: SendCancellation | None = None, status_callback: Any = None) -> str | None:
        """Stream a chat completions response via callbacks; returns finish_reason."""
        # Extend/Edit and /formula build this client on the UI thread without a key.
        # A stopped run must not open the keyring's unlock prompt.
        if self._stop_latched(cancel):
            raise stopped_error()
        fill_api_key(self.config, cancel)
        if self._stop_latched(cancel):
            raise stopped_error()
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        # request_with_tools retries once at low effort when thinking used the whole cap.
        result = self.stream_request_with_tools(
            messages,
            max_tokens,
            append_callback=append_callback,
            append_thinking_callback=append_thinking_callback,
            cancel=cancel,
            status_callback=status_callback,
        )
        return result["finish_reason"]

    def _run_streaming_loop(
        self,
        method: str,
        path: str,
        body: bytes,
        headers: dict[str, str],
        on_content: Any,
        on_thinking: Any = None,
        on_delta: Any = None,
        cancel: SendCancellation | None = None,
        status_callback: Any = None,
        reset_unemitted_attempt: Any = None,
        *,
        cache_session_id: str | None = None,
    ) -> Any:
        """Common low-level streaming engine."""
        log.info("=== Starting streaming loop (persistent) ===")
        # bare path: see log_target
        log.debug("Request Path: %s", log_target(path))

        # Do not clear cancellation here — that races with stop() on another thread
        # (B13). Sidebar sends construct a fresh LlmClient per send; synchronous
        # reused callers (such as =PROMPT()) call clear_stop() between calls.
        active, owned = self._request_scope(cancel)

        first_body = body
        slot: dict[str, Any] = {"pending": None, "body": body, "used": False, "unsupported": False}
        on_bad_request = self._effort_on_bad_request(active, slot)

        def consume(response: Any, budget: RetryBudget) -> str | None:
            # on_delta writes role, usage, and a buffered "<think" prefix into
            # the caller's snapshot before any callback runs. emitted_any stays
            # false for a usage-only chunk and a partial tag, so an overload or
            # connection retry would call accumulate_delta again and add
            # prompt_tokens / completion_tokens and concatenate that prefix.
            # Drop only that attempt, and only while nothing has been shown.
            # Once emitted_any is set this does not run, so shown text stays.
            # The first call clears an empty snapshot; a later call drops the
            # failed attempt before the next send.
            if not budget.emitted_any and reset_unemitted_attempt is not None:
                reset_unemitted_attempt()
            last_finish_reason: str | None = None
            # clean_finish is set when the loop ends without an error or Stop.
            # tail_broken marks an error or timeout after finish_reason or [DONE];
            # the body is then half-read, so the finally block closes the socket.
            clean_finish = False
            tail_broken = False
            try:
                # Use a flag to stop logical processing but keep reading to exhaust the stream
                content_finished = False
                tail_timeout_set = False
                # LiteLLM: streaming_handler.py ~L198 safety_checker(), issue #5158
                last_contents: collections.deque[str] = collections.deque(maxlen=REPEATED_STREAMING_CHUNK_LIMIT)
                think_tag_splitter = ThinkTagStreamSplitter()
                surrogate_joiner = SurrogateJoiner()
                requested_model = request_model_from_body(body)
                used_model = None
                native_anthropic = provider == "anthropic"
                stream_state: dict[str, Any] = {}
                last_usage_obj: dict[str, Any] | None = None
                last_diagnostics: Any = None

                def _iter_payloads() -> Iterator[str]:
                    nonlocal tail_timeout_set, tail_broken
                    sse_iter = iterate_sse(response)
                    while True:
                        if not tail_timeout_set and (content_finished or last_finish_reason):
                            tail_timeout_set = True
                            self._transport.set_socket_timeout(STREAM_TAIL_TIMEOUT_SEC)
                        try:
                            yield next(sse_iter)
                        except StopIteration:
                            return
                        except CONNECTION_ERRORS as exc:
                            if not (content_finished or last_finish_reason):
                                raise
                            if not self._stop_latched(active):
                                log.info(
                                    "streaming_loop: ignoring tail error after completion (%s): %s",
                                    type(exc).__name__,
                                    exc,
                                )
                            tail_broken = True
                            return

                for payload in _iter_payloads():
                    # stop() cancels the scope and closes the socket, which can
                    # leave buffered SSE lines or a half-received JSON line.
                    # Check Stop before parsing so a cut line is not logged as a
                    # decode error and buffered lines do not reach on_content.
                    if self._stop_latched(active):
                        log.debug("streaming_loop: Stop requested.")
                        last_finish_reason = "stop"
                        # Close connection immediately on stop so reading the stream does not block.
                        self.close_connection()
                        break

                    if payload == "[DONE]":
                        log.info("streaming_loop: [DONE] received")
                        content_finished = True
                        continue

                    try:
                        # Same strict parser as sync chat and catalog. A
                        # truncated SSE line is skipped, not repaired into
                        # a finished chunk.
                        chunk = parse_strict_json(payload)
                        if type(chunk) is dict and (has_surrogate_escape(payload) or surrogate_joiner.has_pending):
                            chunk = surrogate_joiner.clean(chunk)
                    except NetworkError as decode_err:
                        if decode_err.code != "BAD_RESPONSE":
                            raise
                        if payload and payload != "{}":
                            log.exception("streaming_loop: JSON decode error in payload: %s", payload)
                        continue

                    # Valid JSON that is not an object (array / string / number) is not a
                    # chat chunk. .get would raise and abort the stream; skip so later
                    # well-formed chunks can still apply.
                    if type(chunk) is not dict:
                        continue

                    if native_anthropic:
                        diag = self._note_anthropic_cache_facts(chunk, cache_session_id)
                        if diag is not None:
                            last_diagnostics = diag

                    chunk_model = chunk.get("model")
                    if chunk_model and used_model is None:
                        used_model = str(chunk_model)
                        log.info("LLM response stream started: provider=%s requested_model=%r used_model=%r", provider, requested_model, used_model)

                    usage_obj = chunk.get("usage")
                    if not isinstance(usage_obj, dict) or not usage_obj:
                        usage_obj = None
                    else:
                        log.debug("streaming_loop: received usage: %s", usage_obj)

                    if content_finished:
                        continue

                    # Check for mid-stream provider error objects inside a 200 stream.
                    stream_err = stream_error_message(chunk)
                    if stream_err is not None:
                        stream_err = redact_secrets(stream_err, [*self._wire_secrets(), *secrets_from_target(path)])
                        if (not budget.emitted_any) and stream_error_is_overload(chunk) and budget.sends_left > 1:
                            self.close_connection()
                            raise StreamOverload(stream_err)
                        raise NetworkError(stream_err, code="STREAM_ERROR", details={"url": public_target(path)})

                    # An OpenAI-style usage chunk (stream_options.include_usage) has an
                    # empty choices list and the whole request's usage at top level.
                    # Anthropic SSE events have no choices array; _chunk_should_parse lets
                    # them through to the shim by event type. A usage-only chunk is not
                    # emitted text: it updates the finish log's usage and reaches on_delta
                    # so request_with_tools can fill its usage field.
                    if not _chunk_should_parse(chunk):
                        if usage_obj:
                            last_usage_obj = {**(last_usage_obj or {}), **usage_obj}
                            if on_delta:
                                on_delta({"usage": usage_obj})
                        continue

                    content, finish_reason, thinking, delta = shim.parse_response_chunk(chunk, stream_state)
                    # Keep the provider's parsed SSE shape before normalization. Some
                    # OpenAI-compatible routes have appeared to continue one function's
                    # arguments under a new tool-call index; the completed snapshot alone
                    # cannot tell whether that index came from the wire or our accumulator.
                    # Replace function.arguments with its length because split argument
                    # fragments cannot be redacted per record; joined arguments are logged below.
                    raw_tool_calls = delta.get("tool_calls")
                    if raw_tool_calls is not None and log.isEnabledFor(logging.DEBUG):
                        summarized = []
                        for tc in raw_tool_calls:
                            if not isinstance(tc, dict):
                                summarized.append(tc)
                                continue
                            entry = {k: v for k, v in tc.items() if k != "function"}
                            fn = tc.get("function")
                            if isinstance(fn, dict):
                                fn_summary: dict[str, Any] = {k: v for k, v in fn.items() if k != "arguments"}
                                if "arguments" in fn:
                                    args = fn["arguments"]
                                    fn_summary["arguments_len"] = len(args) if isinstance(args, str) else args
                                entry["function"] = fn_summary
                            summarized.append(entry)
                        log.debug(
                            "streaming_loop: raw tool_call delta route_provider=%s chunk_provider=%r chunk_model=%r chunk_id=%r tool_calls=%s",
                            provider,
                            chunk.get("provider"),
                            chunk.get("model"),
                            chunk.get("id"),
                            json.dumps(summarized, ensure_ascii=False),
                        )

                    # LiteLLM: streaming_handler.py ~L736 "finish_reason: error, no content string given"
                    if finish_reason == "error":
                        raise NetworkError(_("Stream ended with finish_reason=error"), code="STREAM_ERROR")

                    if thinking:
                        # A reasoning delta still reaches on_delta even when
                        # on_thinking is missing. Count those bytes, or a
                        # socket drop retries text the UI already has.
                        budget.emitted_any = True
                        if on_thinking:
                            on_thinking(thinking)
                    if content:
                        pieces = think_tag_splitter.feed(content)
                        for is_think, text_piece in pieces:
                            if is_think:
                                # <think> text must set emitted_any. A drop during
                                # the reasoning block would otherwise retry
                                # and duplicate it.
                                if text_piece:
                                    budget.emitted_any = True
                                    if on_thinking:
                                        on_thinking(text_piece)
                            else:
                                if text_piece:
                                    budget.emitted_any = True
                                if on_content:
                                    on_content(text_piece)
                                # LiteLLM: streaming_handler.py ~L198 safety_checker(), issue #5158
                                last_contents.append(text_piece)
                                if (
                                    len(last_contents) == REPEATED_STREAMING_CHUNK_LIMIT
                                    and len(text_piece) > 2
                                    and all(c == last_contents[0] for c in last_contents)
                                ):
                                    raise NetworkError(
                                        _("The model is repeating the same chunk (infinite loop). Try again or use a different model."),
                                        code="INFINITE_LOOP",
                                    )
                    if raw_tool_calls:
                        # Tool-call deltas still call on_delta, and
                        # accumulate_delta concatenates function.arguments
                        # onto a snapshot created outside the
                        # retry loop. A socket drop after those chunks would
                        # merge a second copy of the call. Count tool-call
                        # bytes like emitted text so the retry branch raises
                        # CONNECTION_LOST. Do not clear or replay the
                        # snapshot; callbacks have already run.
                        budget.emitted_any = True
                    outgoing: dict[str, Any] = delta
                    # Preserve normalized usage already present on the delta before checking chunk usage.
                    shim_usage = outgoing.get("usage")
                    if usage_obj and not (isinstance(shim_usage, dict) and shim_usage):
                        outgoing = dict(outgoing)
                        outgoing["usage"] = usage_obj
                    cur_usage = outgoing.get("usage")
                    if not isinstance(cur_usage, dict):
                        cur_usage = usage_obj
                    if isinstance(cur_usage, dict):
                        if last_usage_obj is None:
                            last_usage_obj = dict(cur_usage)
                        else:
                            last_usage_obj.update(cur_usage)
                    if outgoing and on_delta:
                        # on_delta receives this normalized delta; do not normalize twice.
                        normalize_delta(outgoing)
                        if chunk_model and "model" not in outgoing:
                            outgoing["model"] = str(chunk_model)
                        on_delta(outgoing)

                    if self._stop_latched(active):
                        log.debug("streaming_loop: Stop requested after delta.")
                        last_finish_reason = "stop"
                        self.close_connection()
                        break

                    if finish_reason:
                        log.debug("streaming_loop: logical finish_reason=%s", finish_reason)
                        last_finish_reason = finish_reason

                # iterate_sse finishes quietly on EOF, so a missing [DONE] and
                # finish_reason is the only sign of a dropped socket. Raise a
                # real connection error so the outer loop can retry (if nothing
                # was emitted) or surface CONNECTION_LOST.
                if not content_finished and not last_finish_reason:
                    if self._stop_latched(active):
                        last_finish_reason = "stop"
                    else:
                        raise ConnectionResetError("Stream truncated without [DONE] or finish_reason")

                log.info(
                    "LLM response stream finished: provider=%s requested_model=%r used_model=%r finish_reason=%s cache_read=%s",
                    provider,
                    requested_model,
                    used_model or requested_model,
                    last_finish_reason,
                    cache_read_count(last_usage_obj),
                )
                if native_anthropic:
                    self._log_anthropic_cache_diagnostics(last_diagnostics, last_usage_obj)

                # A clean finish flushes the splitter's held text, which may be an
                # open-tag prefix like "<thi" or, before any <think>, the whole
                # tail ending in a </think> prefix. On Stop that text is still
                # unclassified (it could be reasoning), so it is discarded rather
                # than painted as content; the returned message still comes from
                # the raw on_delta snapshot.
                if not self._stop_latched(active):
                    for is_think, text_piece in think_tag_splitter.flush():
                        if is_think and text_piece:
                            budget.emitted_any = True
                            if on_thinking:
                                on_thinking(text_piece)
                        elif not is_think and on_content:
                            if text_piece:
                                budget.emitted_any = True
                            on_content(text_piece)
                clean_finish = not self._stop_latched(active)
            finally:
                # iterate_sse already reads to EOF on a clean finish. Only reuse
                # the keep-alive socket when both clean_finish holds and the
                # tail completed intact; every other exit (stream errors,
                # broken or timed-out tail, Stop) closes the connection, because
                # reading the rest would wait out the generation (up to
                # request_timeout) while holding llm_request_lane.
                if clean_finish and not tail_broken:
                    # Before CPython 3.11.8 / 3.12.2, readline leaves a finished
                    # Content-Length response open, and the next getresponse() on
                    # this connection would raise ResponseNotReady.
                    response.close()
                    # Honor Connection: close so we don't try to reuse when the server closed.
                    self._close_if_connection_close(response)
                else:
                    self.close_connection()
            if slot["pending"] is not None:
                remember_accepted_effort(self.endpoint(), first_body, slot["body"], parameter_unsupported=slot["unsupported"])
            if self._stop_latched(active):
                last_finish_reason = "stop"
            return last_finish_reason

        try:
            # Resolving the provider and shim reads auth and can raise
            # AuthError. Doing it inside this try lets the finally release the
            # cancel hook _request_scope registered above; consume reads shim,
            # provider and body only once the transport calls it.
            provider = self.provider()
            shim = self._get_shim()
            body = accepted_effort_body(shim.reasoning_provider(), self.endpoint(), body)
            return self._transport.stream(
                method,
                path,
                body,
                headers,
                consume,
                cancel=active,
                status_callback=status_callback,
                secrets=self._wire_secrets(),
                on_bad_request=on_bad_request,
            )
        except NetworkError as exc:
            if exc.code == "STOPPED":
                log.debug("streaming_loop: Stop requested")
                return "stop"
            raise
        except Exception as e:
            if not isinstance(e, WriterAgentException) and not is_disposal(e) and self._stop_latched(active):
                log.debug("streaming_loop: Stop requested during %s", type(e).__name__, exc_info=True)
                return "stop"
            _raise_unexpected(e, path, "streaming_loop: Unexpected error")
        finally:
            self._release_request_scope(cancel, owned)


    def stream_chat_response(
        self,
        messages: list[Any],
        max_tokens: int,
        append_callback: Any,
        append_thinking_callback: Any = None,
        cancel: SendCancellation | None = None,
        status_callback: Any = None,
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        prepend_dev_build_system_prefix: bool = True,
        cache_session_id: str | None = None,
    ) -> str | None:
        """Stream a chat response using the messages array; returns finish_reason."""
        method, path, body, headers = self.make_chat_request(
            messages,
            max_tokens,
            tools=tools,
            tool_choice=tool_choice,
            stream=True,
            prepend_dev_build_system_prefix=prepend_dev_build_system_prefix,
            cache_session_id=cache_session_id,
        )
        return self._run_streaming_loop(
            method,
            path,
            body,
            headers,
            on_content=append_callback,
            on_thinking=append_thinking_callback,
            cancel=cancel,
            status_callback=status_callback,
            cache_session_id=cache_session_id,
        )

    def request_with_tools(
        self,
        messages: list[Any],
        max_tokens: int = 512,
        tools: Any = None,
        append_callback: Any = None,
        append_thinking_callback: Any = None,
        cancel: SendCancellation | None = None,
        status_callback: Any = None,
        body_override: Any = None,
        model: str | None = None,
        stream: bool = False,
        response_format: Any = None,
        chat_extra: Any = None,
        prepend_dev_build_system_prefix: bool = True,
        *,
        cache_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Chat request with support for tools and streaming.

        If stream=True, uses callbacks to stream deltas & accumulates tool_calls.
        If stream=False, makes a standard blocking call.

        Returns a dict: {role, content, tool_calls, finish_reason, images, usage}
        """
        requested_model = model or self.config.get("model") or "default"
        stopped_result: dict[str, Any] = {"role": "assistant", "content": "", "tool_calls": None, "finish_reason": "stop", "images": [], "usage": {}, "model": requested_model}
        # =PROMPT() builds this client on the recalc thread without a key and
        # still waits on this worker (pump_idle=False); filling here keeps the
        # keystore read on the worker alongside the HTTP request, and a stopped
        # run must not open the keyring's unlock prompt or resolve auth.
        if not self._stop_latched(cancel):
            fill_api_key(self.config, cancel)
        if self._stop_latched(cancel):
            # Link caller scope briefly so a pre-called client.stop() also cancels it.
            _active, owned = self._request_scope(cancel)
            self._release_request_scope(cancel, owned)
            log.debug("request_with_tools: Stop already requested before connect")
            self.close_connection()
            return stopped_result
        n_tool_defs = len(tools) if isinstance(tools, list) else 0
        provider = self.provider()
        log.info("Sending LLM chat request: provider=%s requested_model=%r stream=%s n_messages=%d n_tool_defs=%d", provider, requested_model, stream, len(messages), n_tool_defs)
        method, path, body, headers = self.make_chat_request(messages, max_tokens, tools=tools, stream=stream, model=model, response_format=response_format, chat_extra=chat_extra, prepend_dev_build_system_prefix=prepend_dev_build_system_prefix, cache_session_id=cache_session_id)
        if body_override is not None:
            body = body_override.encode("utf-8") if isinstance(body_override, str) else body_override

        thinking_parts: list[str] = []
        thinking_meta = new_streaming_thinking_meta()
        message_snapshot: dict[str, Any] = {}
        content = ""
        tool_calls = None
        images: list[Any] = []
        usage: dict[str, Any] = {}
        used_model: str = requested_model

        if stream:
            append_callback = append_callback or (lambda t: None)
            append_thinking_callback = append_thinking_callback or (lambda t: None)

            def on_delta(d: dict[object, object]) -> None:
                accumulate_streaming_thinking(thinking_parts, thinking_meta, cast("dict[str, Any]", d))
                d_for_snapshot = {k: v for k, v in d.items() if k not in THINKING_DELTA_KEYS}
                # Anthropic message_delta.usage is a cumulative total (platform
                # streaming docs: message_start.output_tokens is 1, the final
                # event is 15). accumulate_delta adds numbers, which would
                # report 16. Replace each usage key instead of summing it. One
                # OpenAI usage chunk still lands unchanged.
                usage_update = d_for_snapshot.pop("usage", None)
                accumulate_delta(message_snapshot, d_for_snapshot)
                if isinstance(usage_update, dict) and usage_update:
                    prev_usage = message_snapshot.get("usage")
                    merged_usage = dict(prev_usage) if isinstance(prev_usage, dict) else {}
                    merged_usage.update(cast("dict[str, Any]", usage_update))
                    message_snapshot["usage"] = merged_usage
                if "model" in d and "model" not in message_snapshot:
                    message_snapshot["model"] = d["model"]

            def _reset_unemitted_attempt() -> None:
                # on_delta also fills thinking meta from a reasoning_details
                # chunk that had no display text. That is the same unsent
                # attempt. Do not call this after a token was shown.
                message_snapshot.clear()
                thinking_parts.clear()
                thinking_meta.clear()
                thinking_meta.update(new_streaming_thinking_meta())

            log.debug("stream_request_with_tools: starting stream (%d messages)", len(messages))
            # _run_streaming_loop already turns unexpected errors into NetworkError.
            last_finish_reason = self._run_streaming_loop(
                method,
                path,
                body,
                headers,
                on_content=append_callback,
                on_thinking=append_thinking_callback,
                on_delta=on_delta,
                cancel=cancel,
                status_callback=status_callback,
                reset_unemitted_attempt=_reset_unemitted_attempt,
                cache_session_id=cache_session_id,
            )
            if last_finish_reason is None and self._stop_latched(cancel):
                last_finish_reason = "stop"

            raw_content = message_snapshot.get("content")
            normalized_content = normalize_message_content(raw_content)
            content, extracted_thinking = strip_think_tags(normalized_content)
            if extracted_thinking and not thinking_parts:
                thinking_parts.append(extracted_thinking)
            tool_calls = message_snapshot.get("tool_calls")
            usage = cast("dict[str, Any]", message_snapshot.get("usage", {}))
            used_model = str(message_snapshot.get("model") or requested_model)
            reasoning_replay = extract_reasoning_replay_from_response(streaming_text="".join(thinking_parts), streaming_meta=thinking_meta)
        else:
            # Sync path (nested smol / specialized). Same Stop-before-connect latch as stream.
            if self._stop_latched(cancel):
                log.debug("request_with_tools sync: Stop already requested before connect")
                self.close_connection()
                return stopped_result
            def _log_outgoing_on_retry() -> None:
                if not log.isEnabledFor(logging.DEBUG):
                    return
                try:
                    redacted_msgs = redact_sensitive_payload_for_log(messages)
                    log.debug("request_with_tools outgoing messages (redacted): %s", json.dumps(redacted_msgs, indent=2, ensure_ascii=False))
                except Exception as log_exc:
                    log.warning("Could not log redacted outgoing messages: %s", log_exc)

            shim = self._get_shim()
            body = accepted_effort_body(shim.reasoning_provider(), self.endpoint(), body)
            try:
                result = self._exchange_json(
                    method,
                    path,
                    body,
                    headers,
                    cancel=cancel,
                    status_callback=status_callback,
                    retry_log_message="Retrying request_with_tools on fresh connection",
                    on_retry=_log_outgoing_on_retry,
                    wrap_unexpected=True,
                    failure_log="request_with_tools failed",
                )
            except NetworkError as exc:
                if exc.code == "STOPPED":
                    return stopped_result
                raise

            if log.isEnabledFor(logging.DEBUG):
                log.debug("=== Sync response: %s", json.dumps(redact_sensitive_payload_for_log(result), indent=2))

            used_model = str(result.get("model") or requested_model)

            native_anthropic = provider == "anthropic"
            sync_diag = self._note_anthropic_cache_facts(result, cache_session_id) if native_anthropic else None

            # Use unified extraction for shims/native providers
            try:
                raw_parsed_content, last_finish_reason, tool_calls, usage, images, message = shim.parse_sync_response(result)
            except Exception as e:
                # A malformed envelope (missing keys, wrong shape) raises
                # KeyError/TypeError/AttributeError from the shim. They become
                # NetworkError(code="BAD_RESPONSE") so callers that handle
                # NetworkError see them.
                _raise_unexpected(e, path, "parse_sync_response failed", code="BAD_RESPONSE")

            log.info("LLM sync response received: provider=%s requested_model=%r used_model=%r cache_read=%s", provider, requested_model, used_model, cache_read_count(usage))
            if native_anthropic:
                self._log_anthropic_cache_diagnostics(sync_diag, usage)
            content, extracted_thinking = strip_think_tags(raw_parsed_content)
            if extracted_thinking and "reasoning" not in message:
                message["reasoning"] = extracted_thinking
            message["content"] = content
            reasoning_replay = extract_reasoning_replay_from_response(sync_message=message)

        # Shared post-processing.
        # A model that finishes with stop plus a complete tool_calls list
        # remaps to tool_calls. When the request scope is cancelled (caller
        # cancel= or this client's owned scope), Stop overrides every finish
        # reason to "stop" and drops all tool_calls (partial deltas as well as
        # complete calls from finish_reason="tool_calls" or "length") because
        # no tool may run after Stop. The text fallback is skipped on Stop and
        # on finish_reason="length" or "content_filter" because the Hermes parser
        # (returned for any model id) accepts an unclosed <tool_call> and repairs
        # truncated JSON, which would turn stopped or cut-off text into a tool call.
        request_cancelled = self._stop_latched(cancel)
        # Coalesce before the stop->tool_calls remap and the parser gate so an
        # all-phantom list becomes None. The stream debug log also runs on the
        # coalesced list so split argument fragments are joined before redaction.
        if tool_calls is not None:
            tool_calls = coalesce_split_tool_calls(tool_calls) or None
            if stream and tool_calls is not None and log.isEnabledFor(logging.DEBUG):
                log.debug("streaming_loop: accumulated tool_calls model=%r tool_calls=%s", requested_model, json.dumps(redact_sensitive_payload_for_log(tool_calls), ensure_ascii=False))
        if request_cancelled:
            tool_calls = None
            last_finish_reason = "stop"
        elif last_finish_reason == "stop" and tool_calls:
            last_finish_reason = "tool_calls"

        if content:
            cleaned = strip_leaked_chat_template_control_tokens(content)
            if cleaned != content:
                log.info("Stripped leaked <|...|> chat-template tokens from assistant content (model=%s, original_len=%d, cleaned_len=%d)", requested_model, len(content), len(cleaned))
                log.debug("Stripped leaked chat-template control tokens from model content. original=%r cleaned=%r", content, cleaned)
                content = cleaned

        if not request_cancelled and not tool_calls and content and last_finish_reason not in TRUNCATED_FINISH_REASONS:
            from plugin.contrib.tool_call_parsers import get_parser_for_model

            parser = get_parser_for_model(requested_model)
            if parser:
                p_content, p_tool_calls = parser.parse(content)
                if p_tool_calls:
                    content = p_content or ""
                    # The Hermes parser accepts an empty "name" and parser names still need
                    # the template-suffix strip, so parser output gets its own pass.
                    p_tool_calls = coalesce_split_tool_calls(p_tool_calls) or None
                    if p_tool_calls:
                        tool_calls = p_tool_calls
                        last_finish_reason = "tool_calls"

        # A provider can send finish_reason="tool_calls" whose calls were all phantoms,
        # or with no calls at all; no caller should see tool_calls without calls.
        if last_finish_reason == "tool_calls" and not tool_calls:
            last_finish_reason = "stop"

        out: dict[str, Any] = {"role": "assistant", "content": content, "tool_calls": tool_calls, "finish_reason": last_finish_reason, "images": images, "usage": usage, "model": used_model}
        out.update(reasoning_replay)

        # A reply cut off by max_tokens with no text and no tool call spent the whole
        # budget on hidden reasoning (thinking counts toward max_tokens:
        # platform.claude.com/docs/en/build-with-claude/thinking-troubleshooting).
        # Retry once at low effort; the retried call asks for low, so it never retries again.
        # Returned usage covers the retried call only.
        if (
            body_override is None
            and not request_cancelled
            and last_finish_reason == "length"
            and not tool_calls
            and not content.strip()
            and self._get_shim().requested_effort_level(chat_extra) not in _LOW_OR_LESS
        ):
            log.warning("Reasoning used all %d output tokens with no reply; retrying once at low reasoning effort", max_tokens)
            low_extra = {**chat_extra, "reasoning": {"effort": "low"}} if isinstance(chat_extra, dict) else {"reasoning": {"effort": "low"}}
            return self.request_with_tools(
                messages,
                max_tokens,
                tools=tools,
                append_callback=append_callback,
                append_thinking_callback=append_thinking_callback,
                cancel=cancel,
                status_callback=status_callback,
                model=model,
                stream=stream,
                response_format=response_format,
                chat_extra=low_extra,
                prepend_dev_build_system_prefix=prepend_dev_build_system_prefix,
                cache_session_id=cache_session_id,
            )

        return out

    def stream_request_with_tools(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Streaming chat request with tools. Wrapper around request_with_tools."""
        kwargs["stream"] = True
        return self.request_with_tools(*args, **kwargs)

    def chat_completion_sync(
        self,
        messages: list[Any],
        max_tokens: int = 512,
        model: str | None = None,
        response_format: Any = None,
        chat_extra: Any = None,
        *,
        prepend_dev_build_system_prefix: bool = True,
        cancel: SendCancellation | None = None,
        status_callback: Any = None,
        completion_out: dict[str, Any] | None = None,
    ) -> str:
        """
        Synchronous chat completion (no streaming, no tools).
        Returns the assistant message content string.

        ``finish_reason == "stop"`` is a normal completion. When
        a cancellation scope is passed, a user stop raises
        ``ToolExecutionError(code="USER_STOPPED")`` instead of ``""``.
        Callers that omit the scope keep the string return.
        When ``completion_out`` is passed, it receives ``finish_reason``
        on completion.
        """
        result = self.request_with_tools(
            messages,
            max_tokens=max_tokens,
            tools=None,
            model=model,
            response_format=response_format,
            chat_extra=chat_extra,
            prepend_dev_build_system_prefix=prepend_dev_build_system_prefix,
            cancel=cancel,
            status_callback=status_callback,
        )
        # request_with_tools reports Stop as an empty assistant message whose
        # finish_reason is also "stop" — the same finish_reason a normal
        # completion uses. A caller such as deep-research planning must not
        # take that "" for a finished answer. Only the cancel scope or the
        # client latch means the user stopped. With no cancel scope (grammar,
        # forms) the content string is returned, including "".
        if cancel is not None and self._stop_latched(cancel):
            raise ToolExecutionError("LLM request stopped by user.", code="USER_STOPPED")
        if completion_out is not None:
            completion_out["finish_reason"] = result.get("finish_reason")
        return result.get("content") or ""
