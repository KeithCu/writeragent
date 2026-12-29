# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""On-demand download and path resolution helpers for TTS models."""

from __future__ import annotations

import contextlib
import enum
import logging
import os
import queue
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any, Callable

from plugin.audio.tts_status import clear_tts_status, notify_tts_status
from plugin.audio.tts_voices import clean_voice_name
from plugin.framework.send_cancellation import is_cancelled
from plugin.framework.worker_pool import run_in_background

if TYPE_CHECKING:
    from plugin.audio.tts_service import Utterance
    from plugin.framework.send_cancellation import SendCancellation

from plugin.audio.model_cache_paths import (
    KOKORO_MODEL_FILENAME,
    KOKORO_VOICES_FILENAME,
    env_override,
    kokoro_should_download,
    resolve_kokoro_model_paths,
    resolve_piper_voice_paths,
)
from plugin.audio.voice_catalog import (
    PIPER_FALLBACK_VOICE,
    PIPER_VOICE_MODELS,
    voice_short_name,
)
from plugin.framework.i18n import _

log = logging.getLogger(__name__)

_KOKORO_RELEASE_BASE = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1"
)
_PIPER_RELEASE_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main"

KOKORO_ONNX_MIN_BYTES = 200_000_000
KOKORO_ONNX_MAX_BYTES = 500 * 1024 * 1024
KOKORO_VOICES_MIN_BYTES = 10_000_000
KOKORO_VOICES_MAX_BYTES = 80 * 1024 * 1024
PIPER_ONNX_MIN_BYTES = 100_000
PIPER_ONNX_MAX_BYTES = 200 * 1024 * 1024
PIPER_JSON_MIN_BYTES = 32
PIPER_JSON_MAX_BYTES = 2 * 1024 * 1024

KOKORO_ONNX_DEADLINE = 20 * 60.0
KOKORO_VOICES_DEADLINE = 10 * 60.0
PIPER_ONNX_DEADLINE = 10 * 60.0
PIPER_JSON_DEADLINE = 2 * 60.0


class DownloadOutcome(enum.Enum):
    OK = "OK"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class _DownloadSlot:
    def __init__(self) -> None:
        self.done_event: threading.Event = threading.Event()
        self.outcome: DownloadOutcome | None = None


_download_slots: dict[str, _DownloadSlot] = {}
_download_slots_lock = threading.Lock()
_CHUNK_SIZE = 256 * 1024


def _read_response(
    url: str,
    timeout: float,
    wanted: queue.Queue[bool],
    items: queue.Queue[object],
) -> None:
    """Open *url* and read it on this thread, one chunk per ``True`` the caller puts in *wanted*.

    *items* receives the response headers, then one chunk per request (``b""`` at the
    end), or the exception that stopped the fetch. Only this thread touches the
    response, so a caller that gives up on a stalled read never closes a socket this
    thread is reading (closing a BufferedReader waits for the reader's lock). The
    caller puts ``False`` when it is done; this thread then exits once its current
    read returns, and ``timeout`` bounds each read.
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "WriterAgent/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            items.put(resp.headers)
            while wanted.get():
                chunk = resp.read(_CHUNK_SIZE)
                items.put(chunk)
                if not chunk:
                    return
    except Exception as exc:
        items.put(exc)


def _next_item(
    items: queue.Queue[object],
    cancel: SendCancellation | None,
    deadline: float,
) -> Any:
    """Return the reader's next item, re-raising its exception unless Stop arrived (Stop wins); return a DownloadOutcome when Stop or the deadline comes first."""
    while True:
        if is_cancelled(cancel):
            return DownloadOutcome.CANCELLED
        if time.monotonic() > deadline:
            return DownloadOutcome.FAILED
        try:
            item = items.get(timeout=0.2)
        except queue.Empty:
            continue
        if isinstance(item, BaseException):
            if is_cancelled(cancel):
                return DownloadOutcome.CANCELLED
            raise item
        return item


def _unlink_temp(path: str | None) -> None:
    if path is not None:
        with contextlib.suppress(OSError):
            os.remove(path)


def _file_meets_min(path: str, min_bytes: int) -> bool:
    try:
        return os.path.getsize(path) >= min_bytes
    except OSError:
        return False


def _sleep_cancellable(duration: float, cancel: SendCancellation | None) -> bool:
    end = time.monotonic() + duration
    while time.monotonic() < end:
        if is_cancelled(cancel):
            return False
        time.sleep(min(0.2, max(0.0, end - time.monotonic())))
    return not is_cancelled(cancel)


def _check_disk_space(dest: str, min_bytes: int) -> bool:
    if min_bytes <= 1:
        return True
    try:
        check_dir = os.path.dirname(dest)
        while check_dir and not os.path.exists(check_dir):
            parent = os.path.dirname(check_dir)
            if parent == check_dir:
                break
            check_dir = parent
        if not check_dir or not os.path.exists(check_dir):
            check_dir = "."
        usage = shutil.disk_usage(check_dir)
        return usage.free >= min_bytes
    except OSError:
        return True


def _download_to(
    url: str,
    dest: str,
    timeout: float = 30.0,
    cancel: SendCancellation | None = None,
    min_bytes: int = 1,
    max_bytes: int | None = None,
    deadline_seconds: float = 600.0,
    on_status: Callable[[str], None] | None = None,
    *,
    text_ok: bool = False,
) -> DownloadOutcome:
    """Download a file from url to dest using chunked reads with cancellation and single-flight lock.

    With ``text_ok=True``, ``text/*`` and ``application/json`` responses are accepted; HTML is always rejected.
    """
    if is_cancelled(cancel):
        return DownloadOutcome.CANCELLED

    deadline = time.monotonic() + deadline_seconds
    canon_dest = os.path.abspath(dest)

    while True:
        if is_cancelled(cancel):
            return DownloadOutcome.CANCELLED
        if time.monotonic() > deadline:
            return DownloadOutcome.FAILED

        with _download_slots_lock:
            slot = _download_slots.get(canon_dest)
            if slot is None:
                slot = _DownloadSlot()
                _download_slots[canon_dest] = slot
                is_owner = True
            else:
                is_owner = False

        if is_owner:
            break

        # Waiter loop: check waiter's own is_cancelled() every 0.2s
        while True:
            if is_cancelled(cancel):
                return DownloadOutcome.CANCELLED
            if time.monotonic() > deadline:
                return DownloadOutcome.FAILED
            if slot.done_event.wait(0.2):
                if slot.outcome is not None:
                    return slot.outcome
                # Owner cancelled without outcome: retry outer loop to become owner or wait on new owner
                break

    # Current thread owns the download slot
    outcome = DownloadOutcome.FAILED
    try:
        outcome = _download_to_inner(
            url,
            dest,
            timeout=timeout,
            cancel=cancel,
            min_bytes=min_bytes,
            max_bytes=max_bytes,
            deadline=deadline,
            on_status=on_status,
            text_ok=text_ok,
        )
        return outcome
    finally:
        with _download_slots_lock:
            _download_slots.pop(canon_dest, None)
            if outcome is not DownloadOutcome.CANCELLED:
                slot.outcome = outcome
            slot.done_event.set()


def _download_to_inner(
    url: str,
    dest: str,
    timeout: float,
    cancel: SendCancellation | None,
    min_bytes: int,
    max_bytes: int | None,
    deadline: float,
    on_status: Callable[[str], None] | None,
    *,
    text_ok: bool = False,
) -> DownloadOutcome:
    if not _check_disk_space(dest, min_bytes):
        log.warning("Not enough disk space for %s (need %d bytes)", dest, min_bytes)
        return DownloadOutcome.FAILED

    dest_dir = os.path.dirname(dest)
    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)

    for attempt in range(3):
        if is_cancelled(cancel):
            return DownloadOutcome.CANCELLED
        if time.monotonic() > deadline:
            return DownloadOutcome.FAILED

        if attempt > 0:
            delay = 0.5 if attempt == 1 else 1.5
            if not _sleep_cancellable(delay, cancel):
                return DownloadOutcome.CANCELLED

        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix="writeragent_tts_",
                suffix=".tmp",
                dir=dest_dir or None,
            )
            os.close(fd)

            wanted: queue.Queue[bool] = queue.Queue()
            items: queue.Queue[object] = queue.Queue()
            run_in_background(
                _read_response,
                url,
                timeout,
                wanted,
                items,
                name="tts-download",
                dedicated=True,
            )
            try:
                headers = _next_item(items, cancel, deadline)
                if isinstance(headers, DownloadOutcome):
                    _unlink_temp(tmp_path)
                    return headers
                ct: str | None = headers.get("Content-Type")
                cl: str | None = headers.get("Content-Length")

                if ct:
                    ct_base = ct.split(";", 1)[0].strip().lower()
                    if "html" in ct_base or (
                        not text_ok
                        and (ct_base.startswith("text/") or ct_base == "application/json")
                    ):
                        log.warning("Rejected unexpected content-type %s for %s", ct, url)
                        _unlink_temp(tmp_path)
                        return DownloadOutcome.FAILED

                expected_len: int | None = None
                if cl:
                    try:
                        expected_len = int(cl.strip())
                    except ValueError:
                        pass

                if max_bytes is not None and expected_len is not None and expected_len > max_bytes:
                    log.warning(
                        "Download Content-Length %d exceeds max_bytes %d for %s",
                        expected_len,
                        max_bytes,
                        url,
                    )
                    _unlink_temp(tmp_path)
                    return DownloadOutcome.FAILED

                downloaded = 0
                last_progress = 0.0

                abort: DownloadOutcome | None = None
                with open(tmp_path, "wb") as f_out:
                    while True:
                        wanted.put(True)
                        chunk = _next_item(items, cancel, deadline)
                        if isinstance(chunk, DownloadOutcome):
                            abort = chunk
                            break

                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if max_bytes is not None and downloaded > max_bytes:
                            log.warning(
                                "Download exceeded max_bytes %d for %s",
                                max_bytes,
                                url,
                            )
                            abort = DownloadOutcome.FAILED
                            break
                        f_out.write(chunk)

                        now = time.monotonic()
                        if expected_len and expected_len > 0 and (now - last_progress >= 0.25):
                            percent = int(downloaded * 100 / expected_len)
                            if not is_cancelled(cancel):
                                notify_tts_status(
                                    _("Downloading… {0}%").format(percent),
                                    on_status,
                                    progress=True,
                                )
                            last_progress = now

                    if abort is None:
                        f_out.flush()
                        os.fsync(f_out.fileno())

                if abort is not None:
                    _unlink_temp(tmp_path)
                    return abort

                if expected_len is not None and downloaded != expected_len:
                    log.warning("Download size mismatch for %s: got %d, expected %d", url, downloaded, expected_len)
                    _unlink_temp(tmp_path)
                    return DownloadOutcome.FAILED

                if downloaded < min_bytes:
                    log.warning(
                        "Download size below minimum for %s: got %d (min=%d)",
                        url,
                        downloaded,
                        min_bytes,
                    )
                    _unlink_temp(tmp_path)
                    return DownloadOutcome.FAILED

                if dest_dir:
                    try:
                        dir_fd = os.open(dest_dir, os.O_RDONLY)
                        try:
                            os.fsync(dir_fd)
                        finally:
                            os.close(dir_fd)
                    except OSError:
                        pass

                try:
                    os.replace(tmp_path, dest)
                except PermissionError:
                    _unlink_temp(tmp_path)
                    if _file_meets_min(dest, min_bytes):
                        return DownloadOutcome.OK
                    raise

                return DownloadOutcome.OK
            finally:
                wanted.put(False)

        except urllib.error.HTTPError as exc:
            _unlink_temp(tmp_path)
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                log.info("HTTP %s downloading %s; retrying", exc.code, url)
                continue
            log.warning("Download failed for %s -> %s: %s", url, dest, exc)
            return DownloadOutcome.FAILED
        except (urllib.error.URLError, TimeoutError) as exc:
            _unlink_temp(tmp_path)
            if attempt < 2:
                log.info("Network error downloading %s (%s); retrying", url, exc)
                continue
            log.warning("Download failed for %s -> %s: %s", url, dest, exc)
            return DownloadOutcome.FAILED
        except Exception as exc:
            _unlink_temp(tmp_path)
            log.warning("Download failed for %s -> %s: %s", url, dest, exc)
            return DownloadOutcome.FAILED

    return DownloadOutcome.FAILED


def _report_os_speech_fallback(
    text: str,
    on_status: Callable[[str], None] | None,
    utt: Utterance | None,
) -> None:
    """Hold a download fallback line until OS speech is running when this reply has an utterance."""
    if utt is not None:
        utt.note_os_fallback(text)
        return
    notify_tts_status(text, on_status)


def resolve_kokoro_model_files(
    on_status: Callable[[str], None] | None = None,
    utt: Utterance | None = None,
) -> tuple[str, str]:
    """Resolve paths to Kokoro ONNX model and voices file, downloading if missing."""
    cancel = utt.scope if utt is not None else None
    model_path, voices_path = resolve_kokoro_model_paths()
    model_s = os.fspath(model_path)
    voices_s = os.fspath(voices_path)

    env_m = env_override("KOKORO_MODEL_PATH")
    env_v = env_override("KOKORO_VOICES_PATH")
    is_env_m = env_m is not None and os.fspath(env_m) == model_s
    is_env_v = env_v is not None and os.fspath(env_v) == voices_s

    model_exists = os.path.exists(model_s)
    voices_exists = os.path.exists(voices_s)
    model_size = os.path.getsize(model_s) if model_exists else 0
    voices_size = os.path.getsize(voices_s) if voices_exists else 0
    if is_env_m and model_exists and model_size < KOKORO_ONNX_MIN_BYTES:
        log.warning("KOKORO_MODEL_PATH %s is smaller than minimum size", model_s)
    if is_env_v and voices_exists and voices_size < KOKORO_VOICES_MIN_BYTES:
        log.warning("KOKORO_VOICES_PATH %s is smaller than minimum size", voices_s)

    model_ok = (is_env_m and model_exists) or (model_exists and model_size >= KOKORO_ONNX_MIN_BYTES)
    voices_ok = (is_env_v and voices_exists) or (voices_exists and voices_size >= KOKORO_VOICES_MIN_BYTES)

    if model_ok and voices_ok:
        return model_s, voices_s

    if (utt is not None and utt.download_failed("kokoro")) or (is_cancelled(cancel)):
        return model_s, voices_s

    needs_voices = (not voices_ok and not is_env_v) or kokoro_should_download(voices_path, "KOKORO_VOICES_PATH", env_v)
    needs_model = (not model_ok and not is_env_m) or kokoro_should_download(model_path, "KOKORO_MODEL_PATH", env_m)

    if not needs_voices and not needs_model:
        return model_s, voices_s

    needed_disk = (KOKORO_VOICES_MIN_BYTES if needs_voices else 0) + (KOKORO_ONNX_MIN_BYTES if needs_model else 0)
    target_dest = voices_s if needs_voices else model_s
    if not _check_disk_space(target_dest, needed_disk):
        if utt is not None:
            utt.note_download_failed("kokoro")
        notify_tts_status(_("Not enough disk space to download the voice model."), on_status)
        return model_s, voices_s

    notify_tts_status(_("Downloading Kokoro voice model…"), on_status, progress=True)
    failed = False

    if needs_voices:
        log.info("Downloading Kokoro voices to %s...", voices_s)
        outcome = _download_to(
            f"{_KOKORO_RELEASE_BASE}/{KOKORO_VOICES_FILENAME}",
            voices_s,
            cancel=cancel,
            min_bytes=KOKORO_VOICES_MIN_BYTES,
            max_bytes=KOKORO_VOICES_MAX_BYTES,
            deadline_seconds=KOKORO_VOICES_DEADLINE,
            on_status=on_status,
        )
        if outcome is DownloadOutcome.CANCELLED:
            clear_tts_status(on_status)
            return model_s, voices_s
        if outcome is not DownloadOutcome.OK:
            failed = True

    if needs_model and not failed:
        log.info("Downloading Kokoro ONNX model to %s...", model_s)
        outcome = _download_to(
            f"{_KOKORO_RELEASE_BASE}/{KOKORO_MODEL_FILENAME}",
            model_s,
            cancel=cancel,
            min_bytes=KOKORO_ONNX_MIN_BYTES,
            max_bytes=KOKORO_ONNX_MAX_BYTES,
            deadline_seconds=KOKORO_ONNX_DEADLINE,
            on_status=on_status,
        )
        if outcome is DownloadOutcome.CANCELLED:
            clear_tts_status(on_status)
            return model_s, voices_s
        if outcome is not DownloadOutcome.OK:
            failed = True

    if failed:
        if utt is not None:
            utt.note_download_failed("kokoro")
        _report_os_speech_fallback(_("Couldn't download Kokoro; using OS speech"), on_status, utt)
    else:
        clear_tts_status(on_status)

    return model_s, voices_s


def _download_piper_pair(
    voice_id: str,
    onnx: str,
    json_path: str,
    cancel: SendCancellation | None = None,
    on_status: Callable[[str], None] | None = None,
) -> DownloadOutcome:
    """Download Piper ``.onnx`` and ``.onnx.json`` straight to their real paths.

    Writing to the real paths lets ``_download_to``'s per-path single-flight slot
    dedup concurrent fetches of one voice. Either file already present at its
    minimum size is reused so only the missing file is downloaded, and
    ``resolve_piper_model_file`` checks free disk space only for the missing files.
    """
    model_info = PIPER_VOICE_MODELS.get(voice_id)
    if not model_info:
        return DownloadOutcome.FAILED
    rel_onnx, rel_json = model_info[0], model_info[1]

    if not _file_meets_min(onnx, PIPER_ONNX_MIN_BYTES):
        outcome1 = _download_to(
            f"{_PIPER_RELEASE_BASE}/{rel_onnx}",
            onnx,
            cancel=cancel,
            min_bytes=PIPER_ONNX_MIN_BYTES,
            max_bytes=PIPER_ONNX_MAX_BYTES,
            deadline_seconds=PIPER_ONNX_DEADLINE,
            on_status=on_status,
        )
        if outcome1 is not DownloadOutcome.OK:
            return outcome1

    if is_cancelled(cancel):
        return DownloadOutcome.CANCELLED

    if not _file_meets_min(json_path, PIPER_JSON_MIN_BYTES):
        outcome2 = _download_to(
            f"{_PIPER_RELEASE_BASE}/{rel_json}",
            json_path,
            cancel=cancel,
            min_bytes=PIPER_JSON_MIN_BYTES,
            max_bytes=PIPER_JSON_MAX_BYTES,
            deadline_seconds=PIPER_JSON_DEADLINE,
            on_status=on_status,
            # Hugging Face serves .onnx.json as text/plain; charset=utf-8.
            text_ok=True,
        )
        if outcome2 is not DownloadOutcome.OK:
            return outcome2

    return DownloadOutcome.OK


def _piper_pair_ready(onnx: str, json_path: str) -> bool:
    return _piper_missing_bytes(onnx, json_path) == 0


def _piper_missing_bytes(onnx: str, json_path: str) -> int:
    """Free disk space the missing halves of a Piper pair need (both minimums when neither is cached)."""
    need = 0 if _file_meets_min(onnx, PIPER_ONNX_MIN_BYTES) else PIPER_ONNX_MIN_BYTES
    if not _file_meets_min(json_path, PIPER_JSON_MIN_BYTES):
        need += PIPER_JSON_MIN_BYTES
    return need


def _download_piper_voice(
    voice_id: str,
    voice_s: str,
    json_s: str,
    *,
    on_status: Callable[[str], None] | None,
    utt: Utterance | None,
) -> tuple[str | None, bool]:
    """Attempt to download *voice_id*, returning ``(path, aborted)``.

    Returns ``(voice_s, False)`` on success, ``(None, True)`` when cancelled or
    disk space is insufficient (caller must stop), or ``(None, False)`` when
    the download failed (caller may try a fallback).
    """
    cancel = utt.scope if utt is not None else None
    if is_cancelled(cancel):
        return None, True
    if not _check_disk_space(voice_s, _piper_missing_bytes(voice_s, json_s)):
        if utt is not None:
            utt.note_download_failed(voice_id)
        notify_tts_status(_("Not enough disk space to download the voice model."), on_status)
        return None, True

    notify_tts_status(_("Downloading Piper voice {0}…").format(voice_short_name(voice_id)), on_status, progress=True)
    log.info("Downloading Piper voice '%s' to %s...", voice_id, voice_s)
    outcome = _download_piper_pair(voice_id, voice_s, json_s, cancel=cancel, on_status=on_status)
    if outcome is DownloadOutcome.OK:
        clear_tts_status(on_status)
        return voice_s, False
    if outcome is DownloadOutcome.CANCELLED:
        clear_tts_status(on_status)
        return None, True

    if utt is not None:
        utt.note_download_failed(voice_id)
    log.warning("Could not auto-download Piper voice '%s'", voice_id)
    return None, False


def resolve_piper_model_file(
    voice: str,
    on_status: Callable[[str], None] | None = None,
    utt: Utterance | None = None,
) -> str | None:
    """Resolve path to Piper ONNX model file, downloading on demand if missing."""
    cancel = utt.scope if utt is not None else None

    clean_v = clean_voice_name(voice)
    if not clean_v:
        clean_v = PIPER_FALLBACK_VOICE

    if os.path.isabs(clean_v) and os.path.exists(clean_v):
        return clean_v

    voice_file, json_file = resolve_piper_voice_paths(clean_v)
    voice_s = os.fspath(voice_file)
    json_s = os.fspath(json_file)

    if _piper_pair_ready(voice_s, json_s):
        return voice_s

    if is_cancelled(cancel):
        return None

    download_failed = False
    short = voice_short_name(clean_v)

    if clean_v in PIPER_VOICE_MODELS and not (utt is not None and utt.download_failed(clean_v)):
        resolved, aborted = _download_piper_voice(
            clean_v,
            voice_s,
            json_s,
            on_status=on_status,
            utt=utt,
        )
        if resolved is not None or aborted:
            return resolved
        download_failed = True

    default_voice_file, default_json = resolve_piper_voice_paths(PIPER_FALLBACK_VOICE)
    default_voice_s = os.fspath(default_voice_file)
    default_json_s = os.fspath(default_json)
    other_voice = clean_v != PIPER_FALLBACK_VOICE

    resolved_fallback: str | None = None
    if _piper_pair_ready(default_voice_s, default_json_s):
        resolved_fallback = default_voice_s
    elif not (utt is not None and utt.download_failed(PIPER_FALLBACK_VOICE)):
        resolved_fallback, aborted = _download_piper_voice(
            PIPER_FALLBACK_VOICE,
            default_voice_s,
            default_json_s,
            on_status=on_status,
            utt=utt,
        )
        if aborted:
            return None

    if resolved_fallback is not None:
        if download_failed and other_voice:
            if utt is not None:
                utt.note_download_replaced()
            notify_tts_status(_("Couldn't download {0}; using Lessac").format(short), on_status)
        return resolved_fallback

    failed_name = short if download_failed else voice_short_name(PIPER_FALLBACK_VOICE)
    _report_os_speech_fallback(_("Couldn't download {0}; using OS speech").format(failed_name), on_status, utt)
    return None
