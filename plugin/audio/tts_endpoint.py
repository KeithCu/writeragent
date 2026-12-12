# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Endpoint HTTP text-to-speech synthesis (/v1/audio/speech)."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import struct
import time
import urllib.parse
from typing import Any, Callable

from plugin.framework.send_cancellation import SendCancellation, is_cancelled

from plugin.audio.tts_models import notify_tts_status
from plugin.audio.tts_voices import canonical_voice_id, clean_voice_name, get_voice_family, provider_or_none
from plugin.audio.voice_catalog import KOKORO_FALLBACK_VOICE
from plugin.framework.client.http_security import log_target, origin_and_path
from plugin.framework.errors import ConfigError, NetworkError
from plugin.framework.i18n import _

log = logging.getLogger(__name__)

_PCM_RATE_RE = re.compile(r"rate\s*=\s*(\d+)", re.IGNORECASE)
_DEFAULT_PCM_RATE = 24000
_SPEECH_RESPONSE_MAX_BYTES = 32 * 1024 * 1024
_TTS_FORMAT_WORDS_RE = re.compile(r"\b(mp3|pcm|wav)\b")
# Local playback rate range every player supports with pitch kept:
# ffmpeg atempo (0.5-2.0), AudioQueue/afplay, and WMP's documented examples.
_LOCAL_RATE_MIN = 0.5
_LOCAL_RATE_MAX = 2.0
# OpenAI documents speed 0.25-4.0 on /audio/speech, and Featherless returns 422 above 4.0 for Kokoro.
_SPEECH_API_MAX_SPEED = 4.0
DEFAULT_ENDPOINT_TTS_MODEL = "hexgrad/Kokoro-82M"


def endpoint_honors_speed(endpoint_url: str, model: str) -> bool:
    """True when this server applies the request's speed field itself.

    Live checks at 1.5x vs 1.0x: OpenRouter Kokoro (4.656s -> 3.000s) honors
    speed, while Gemini, Grok, Orpheus 3B, and Voxtral Mini ignore it.
    Together's SDK schema (together-ai 0.40.0 speech.ts) has no speed field for
    any model, Kokoro included. OpenAI documents speed 0.25-4.0 on /audio/speech.
    """
    host = provider_or_none(endpoint_url)
    return host == "openai" or ("kokoro" in model.casefold() and host != "together")


@dataclasses.dataclass(frozen=True)
class _EndpointClip:
    audio: bytes
    suffix: str
    rate: float = 1.0  # playback rate the local player must apply (1.0 when server applied speed)


def _mpeg_audio_frame(audio_bytes: bytes) -> bool:
    """True when the first four bytes are an MPEG audio frame header.

    Version bits 01, layer bits 00, bitrate nibble 0xF, and sample-rate bits
    11 are reserved. Bitrate 0 (free format) stays a legal header, so the
    bytes FF FF are not rejected here; callers check a PCM content type first.
    """
    if len(audio_bytes) < 4 or audio_bytes[0] != 0xFF or (audio_bytes[1] & 0xE0) != 0xE0:
        return False
    version = (audio_bytes[1] >> 3) & 0x03
    layer = (audio_bytes[1] >> 1) & 0x03
    bitrate = (audio_bytes[2] >> 4) & 0x0F
    sample_rate = (audio_bytes[2] >> 2) & 0x03
    return version != 0x01 and layer != 0x00 and bitrate != 0x0F and sample_rate != 0x03


def _sniff_audio_format(audio_bytes: bytes, content_type: str = "") -> str | None:
    """RIFF and ID3, then a PCM content type, then an MPEG frame, then other types.

    A signed 16-bit PCM sample of -1 is the bytes FF FF, the same prefix as an
    MPEG sync. The PCM content type is checked first so that clip is wrapped
    as WAV. None when nothing identifies a format.
    """
    if len(audio_bytes) >= 12 and audio_bytes.startswith(b"RIFF") and audio_bytes[8:12] == b"WAVE":
        return "wav"
    if audio_bytes.startswith(b"ID3"):
        return "mp3"
    ct = content_type.lower()
    if any(token in ct for token in ("audio/pcm", "audio/x-pcm", "audio/l16", "codec=pcm")):
        return "pcm"
    if _mpeg_audio_frame(audio_bytes):
        return "mp3"
    if any(token in ct for token in ("audio/wav", "audio/x-wav", "audio/wave")):
        return "wav"
    if "audio/mpeg" in ct or "audio/mp3" in ct:
        return "mp3"
    return None


def _pcm_rate_from_content_type(content_type: str) -> int:
    """Extract sample rate from Content-Type parameter, e.g. 'rate=24000'."""
    match = _PCM_RATE_RE.search(content_type)
    if match:
        val = int(match.group(1))
        if 8000 <= val <= 96000:
            return val
    return _DEFAULT_PCM_RATE


def _pcm_s16le_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap raw 16-bit mono signed little-endian PCM samples in a standard WAV header."""
    data_size = len(pcm)
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        1,  # mono
        sample_rate,
        sample_rate * 2,
        2,  # block align
        16,
        b"data",
        data_size,
    ) + pcm


def _alternate_tts_response_format(body: str, requested: str, status: int) -> str | None:
    """Suggest another response_format when server returned 400, 415, or 422."""
    if status not in (400, 415, 422):
        return None
    low = body.lower()
    for m in _TTS_FORMAT_WORDS_RE.finditer(low):
        fmt = m.group(1)
        if fmt != requested:
            return fmt
    return {"mp3": "wav", "wav": "mp3", "pcm": "mp3"}.get(requested)


def _speech_url(endpoint_url: str) -> str:
    """Normalize endpoint_url into an /audio/speech endpoint URL.

    Keeps query and userinfo on request URL, drops fragment, ensures path ends in /audio/speech.
    """
    parsed = urllib.parse.urlsplit(endpoint_url.strip())
    path = parsed.path.rstrip("/")
    if path.endswith("/audio/speech"):
        new_path = path
    elif path.endswith("/v1"):
        new_path = f"{path}/audio/speech"
    else:
        new_path = f"{path}/v1/audio/speech"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, ""))


def _explicit_openrouter(endpoint_url: str) -> bool:
    """True when is_openrouter config flag matches the scheme, host, port, and path."""
    try:
        from plugin.framework.config import get_config, get_current_endpoint

        flag = get_config("is_openrouter")
        curr = get_current_endpoint() or ""
    except ConfigError:
        return False
    if not flag or not curr:
        return False
    try:
        u1 = urllib.parse.urlsplit(curr.strip())
        u2 = urllib.parse.urlsplit(endpoint_url.strip())
    except ValueError:
        return False
    return (
        u1.scheme.lower() == u2.scheme.lower()
        and (u1.hostname or "").lower() == (u2.hostname or "").lower()
        and u1.port == u2.port
        and u1.path.rstrip("/") == u2.path.rstrip("/")
    )


def _speech_headers(endpoint_url: str, api_key: str) -> dict[str, str]:
    """Build headers for TTS POST, applying provider detection and auth config."""
    headers = {"Content-Type": "application/json"}
    from plugin.framework.client.auth import AuthError, build_auth_headers, resolve_auth_for_config

    try:
        resolved = resolve_auth_for_config({
            "endpoint": endpoint_url,
            "api_key": api_key,
            "is_openrouter": _explicit_openrouter(endpoint_url),
        })
        headers.update(build_auth_headers(resolved))
    except (AuthError, ConfigError):
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _tts_format_key(endpoint_url: str, model: str) -> str:
    """Cache key for response_format, scoped to the URL origin and the model.

    The origin is ``origin_and_path``'s origin, which keeps brackets on an
    IPv6 literal. Building ``scheme://hostname:port`` from ``hostname`` alone
    would store ``http://[::1]:8000`` as ``http://::1:8000`` and miss this key.
    """
    origin = origin_and_path(endpoint_url.strip())[0]
    return f"{origin}\n{model.strip()}"


def _speech_failure_message(code: int, body: str) -> str:
    """User-visible line for Test voice / sidebar status. Includes the HTTP body."""
    snippet = " ".join(body.split())
    if len(snippet) > 300:
        snippet = snippet[:300] + "…"
    if code and snippet:
        return _("Speech request failed ({0}): {1}").format(code, snippet)
    if snippet:
        return _("Speech request failed: {0}").format(snippet)
    if code:
        return _("Speech request failed ({0}).").format(code)
    return _("Speech request failed.")


def _post_audio_speech(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    cancel: SendCancellation | None = None,
) -> tuple[bytes | None, str, int, str]:
    """Execute the HTTP request, returning (audio_bytes, content_type, code, error_body)."""
    from plugin.framework.config import get_config
    from plugin.framework.client.requests import sync_request

    # Read budget only. Connect stays on the shared short timeout inside sync_request.
    # Missing or non-numeric request_timeout uses the 120s default.
    try:
        timeout = float(get_config("request_timeout"))
    except (TypeError, ValueError):
        timeout = 0.0
    read_timeout = timeout if timeout > 0 else 120.0

    data = json.dumps(payload).encode("utf-8")
    try:
        result = sync_request(
            url,
            data=data,
            headers=headers,
            parse_json=False,
            timeout=read_timeout,
            cancel=cancel,
            include_meta=True,
            max_bytes=_SPEECH_RESPONSE_MAX_BYTES,
        )
        return result.body, result.content_type, int(result.status or 200), ""
    except NetworkError as exc:
        code = exc.details.get("status") or 0
        logged_url = log_target(url)
        if exc.code == "STOPPED":
            # Stop is code="STOPPED"; the transport logs it at debug, and a warning here reads as a failed POST.
            log.debug("TTS POST %s aborted by Stop", logged_url)
        else:
            log.warning("TTS POST %s failed (%s): %s", logged_url, code, exc)
        return None, "", code, str(exc)


# First response_format to ask for: MP3 is smaller than WAV or PCM. Windows plays
# the mp3 with WinRT Windows.Media.Playback.MediaPlayer and still uses SoundPlayer
# when the bytes are WAV.
_DEFAULT_ENDPOINT_FORMAT = "mp3"


def _resolve_tts_voice(model: str, voice: str, endpoint_url: str | None = None) -> str:
    """Ensure voice name is compatible with the target model."""
    voice = clean_voice_name(voice)
    m_low = model.lower()
    is_kokoro = "kokoro" in m_low

    if not voice:
        if is_kokoro:
            return KOKORO_FALLBACK_VOICE
        fam = get_voice_family("endpoint", model, endpoint_url)
        if fam in ("openrouter", "together"):
            return ""
        return "alloy"

    if is_kokoro:
        family = "kokoro"
    elif endpoint_url is not None:
        family = get_voice_family("endpoint", model, endpoint_url)
    else:
        family = "openai"

    return canonical_voice_id(family, voice)


def download_endpoint_speech(
    text: str,
    endpoint_url: str,
    api_key: str,
    model: str,
    voice: str,
    speed: float = 1.0,
    on_status: Callable[[str], None] | None = None,
    *,
    cancel: SendCancellation | None = None,
) -> _EndpointClip | None:
    """Download one ``/audio/speech`` clip returning audio bytes and metadata.

    Remote TTS does not use the warm Kokoro worker. The server applies speed
    only where ``endpoint_honors_speed`` is true; otherwise the returned clip's
    ``rate`` is applied during local playback. Returns None on failure or cancel.
    """
    from plugin.framework.client.model_fetcher import (
        cached_tts_response_format,
        preferred_openrouter_tts_model_id,
        remember_tts_response_format,
    )

    if is_cancelled(cancel):
        return None

    try:
        origin_and_path(endpoint_url)
    except NetworkError as exc:
        # log_target() strips credentials and query from the URL before it is logged.
        log.warning("TTS endpoint %s: %s", log_target(endpoint_url), exc)
        notify_tts_status(_speech_failure_message(0, str(exc)), on_status)
        return None

    is_or = _explicit_openrouter(endpoint_url)
    from plugin.framework.client.provider_detection import is_openrouter_endpoint

    # Speed, voice, and the format key read model, so a blank value is Kokoro before those calls.
    model = (model or "").strip() or DEFAULT_ENDPOINT_TTS_MODEL
    if is_openrouter_endpoint(endpoint_url, explicit_is_openrouter=is_or):
        model = preferred_openrouter_tts_model_id(model)

    native = endpoint_honors_speed(endpoint_url, model)
    url = _speech_url(endpoint_url)
    logged_url = log_target(url)

    eff_voice = _resolve_tts_voice(model, voice, endpoint_url=endpoint_url)
    fmt_key = _tts_format_key(endpoint_url, model)
    response_format = cached_tts_response_format(fmt_key) or _DEFAULT_ENDPOINT_FORMAT

    headers = _speech_headers(endpoint_url, api_key)

    audio_bytes: bytes | None = None
    content_type = ""
    code = 0
    err_body = ""

    t0 = time.monotonic()
    # A server that rejects the first response_format is retried once with the
    # format its error body names (or the next default).
    for attempt in range(2):
        payload: dict[str, Any] = {
            "model": model,
            "input": text,
            "response_format": response_format,
        }
        if native:
            payload["speed"] = min(speed, _SPEECH_API_MAX_SPEED)
        if eff_voice:
            payload["voice"] = eff_voice
        log.info(
            "Requesting TTS from %s (model=%s, voice=%s, format=%s, speed=%s, text_len=%d)",
            logged_url, payload["model"], payload.get("voice", ""), response_format,
            payload.get("speed", "local"), len(text),
        )
        audio_bytes, content_type, code, err_body = _post_audio_speech(
            url, headers, payload, cancel=cancel,
        )
        if is_cancelled(cancel):
            return None
        if err_body and attempt == 0:
            alt = _alternate_tts_response_format(err_body, response_format, code)
            if alt:
                log.info(
                    "TTS response_format %s rejected for %s; retrying %s",
                    response_format, model, alt,
                )
                response_format = alt
                continue
        break

    if err_body or audio_bytes is None:
        notify_tts_status(_speech_failure_message(code, err_body), on_status)
        return None

    if not audio_bytes:
        log.warning("TTS endpoint %s returned empty audio body", logged_url)
        notify_tts_status(_("Speech endpoint returned no audio."), on_status)
        return None

    actual_format = _sniff_audio_format(audio_bytes, content_type)
    if actual_format:
        remember_tts_response_format(fmt_key, actual_format)
    actual_format = actual_format or response_format
    if actual_format == "pcm":
        audio_bytes = _pcm_s16le_to_wav(audio_bytes, _pcm_rate_from_content_type(content_type))
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    log.info(
        "TTS audio received from %s (model=%s, format=%s, bytes=%d, elapsed_ms=%d)",
        logged_url, model, actual_format, len(audio_bytes), elapsed_ms,
    )
    if is_cancelled(cancel):
        log.info("TTS playback cancelled after download")
        return None
    suffix = ".mp3" if actual_format == "mp3" else ".wav"
    rate = 1.0 if native else max(_LOCAL_RATE_MIN, min(_LOCAL_RATE_MAX, speed))
    return _EndpointClip(audio=audio_bytes, suffix=suffix, rate=rate)
