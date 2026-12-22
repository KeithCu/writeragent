# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for TTS model downloading and cache resolution."""

import email.message
import http.client
import io
import os
import queue
import socket
import threading
import time
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from plugin.audio.model_cache_paths import (
    KOKORO_MODEL_FILENAME,
    KOKORO_VOICES_FILENAME,
)
from plugin.audio.tts_models import (
    _KOKORO_RELEASE_BASE,
    PIPER_ONNX_MIN_BYTES,
    _download_piper_pair,
    _download_to,
    _next_item,
    _piper_pair_ready,
    DownloadOutcome,
    resolve_kokoro_model_files,
    resolve_piper_model_file,
)
from plugin.audio.tts_status import clear_tts_status, notify_tts_status
from plugin.audio.tts_service import Utterance
from plugin.framework.send_cancellation import SendCancellation, is_cancelled


@pytest.fixture(autouse=True)
def _no_retry_backoff(monkeypatch):
    """Skip retry backoff sleeps while preserving cancellation checks."""
    monkeypatch.setattr(
        "plugin.audio.tts_models._sleep_cancellable",
        lambda unused_duration, cancel: not is_cancelled(cancel),
    )


def _isolate_home_cache(tmp_path, monkeypatch):
    """Point ``Path.home() / '.cache'`` at a tmp dir and ignore ``XDG_CACHE_HOME``."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    return home / ".cache"


def _kokoro_cache(tmp_path, monkeypatch):
    return _isolate_home_cache(tmp_path, monkeypatch) / "kokoro"


def _piper_cache(tmp_path, monkeypatch):
    return _isolate_home_cache(tmp_path, monkeypatch) / "piper"


class _FakeResponse(io.BytesIO):
    """Minimal stand-in for an ``http.client.HTTPResponse`` returned by ``urlopen``."""

    def __init__(self, data: bytes = b"", headers: dict[str, str] | None = None) -> None:
        super().__init__(data)
        self.headers = http.client.HTTPMessage()
        for key, value in (headers or {}).items():
            self.headers[key] = value


def test_download_to_cancellable_and_cleans_tmp(tmp_path):
    """Bug 1: _download_to aborts when cancelled and cleans up .tmp file."""
    dest = tmp_path / "model.bin"

    call_count = 0
    cancel = SendCancellation()

    class SlowStream(_FakeResponse):
        def read(self, n=-1):
            nonlocal call_count
            call_count += 1
            if call_count >= 1:
                cancel.cancel()
            if call_count > 2:
                return b""
            return b"chunk"

    with patch("urllib.request.urlopen", return_value=SlowStream(b"data")):
        outcome = _download_to("https://example.com/model", str(dest), timeout=10.0, cancel=cancel)
        assert outcome is DownloadOutcome.CANCELLED
        assert not dest.exists()
        assert list(tmp_path.glob("*.tmp")) == []
        assert list(tmp_path.glob("writeragent_tts_*")) == []

    def fail_open(*args, **kwargs):
        raise urllib.error.URLError("network down")

    with patch("urllib.request.urlopen", side_effect=fail_open):
        outcome = _download_to("https://example.com/model", str(dest), timeout=10.0)
        assert outcome is DownloadOutcome.FAILED
        assert not dest.exists()
        assert list(tmp_path.glob("*.tmp")) == []
        assert list(tmp_path.glob("writeragent_tts_*")) == []

    with patch("urllib.request.urlopen", return_value=_FakeResponse(b"full-model-data")):
        outcome = _download_to("https://example.com/model", str(dest), timeout=10.0)
        assert outcome is DownloadOutcome.OK
        assert dest.exists()
        assert dest.read_bytes() == b"full-model-data"
        assert list(tmp_path.glob("*.tmp")) == []
        assert list(tmp_path.glob("writeragent_tts_*")) == []


def test_overlapping_downloads_waiter_shares_result(tmp_path):
    dest = tmp_path / "model.bin"
    owner_in_read = threading.Event()
    waiter_polled = threading.Event()
    allow_owner_finish = threading.Event()
    urlopen_calls = 0

    class BlockingStream(_FakeResponse):
        def read(self, n=-1):
            owner_in_read.set()
            assert allow_owner_finish.wait(timeout=5.0)
            return super().read(n)

    def fake_urlopen(req, timeout=30.0):
        nonlocal urlopen_calls
        urlopen_calls += 1
        return BlockingStream(b"model-content")

    class PollingCancellation(SendCancellation):
        def is_cancelled(self) -> bool:
            waiter_polled.set()
            return super().is_cancelled()

    waiter_cancel = PollingCancellation()

    outcome_owner = None
    outcome_waiter = None

    def run_owner():
        nonlocal outcome_owner
        outcome_owner = _download_to("https://example.com/model", str(dest))

    def run_waiter():
        nonlocal outcome_waiter
        outcome_waiter = _download_to("https://example.com/model", str(dest), cancel=waiter_cancel)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        t_owner = threading.Thread(target=run_owner)
        t_owner.start()
        assert owner_in_read.wait(timeout=5.0)

        t_waiter = threading.Thread(target=run_waiter)
        t_waiter.start()

        assert waiter_polled.wait(timeout=5.0)
        allow_owner_finish.set()

        t_owner.join(timeout=5.0)
        t_waiter.join(timeout=5.0)

    assert not t_owner.is_alive()
    assert not t_waiter.is_alive()
    assert outcome_owner is DownloadOutcome.OK
    assert outcome_waiter is DownloadOutcome.OK
    assert urlopen_calls == 1
    assert dest.read_bytes() == b"model-content"


def test_overlapping_downloads_cancel_waiter_only(tmp_path):
    dest = tmp_path / "model.bin"
    owner_in_read = threading.Event()
    waiter_cancel = SendCancellation()
    allow_owner_finish = threading.Event()
    urlopen_calls = 0

    class BlockingStream(_FakeResponse):
        def read(self, n=-1):
            owner_in_read.set()
            assert allow_owner_finish.wait(timeout=5.0)
            return super().read(n)

    def fake_urlopen(req, timeout=30.0):
        nonlocal urlopen_calls
        urlopen_calls += 1
        return BlockingStream(b"owner-content")

    outcome_owner = None
    outcome_waiter = None

    def run_owner():
        nonlocal outcome_owner
        outcome_owner = _download_to("https://example.com/model", str(dest))

    def run_waiter():
        nonlocal outcome_waiter
        outcome_waiter = _download_to("https://example.com/model", str(dest), cancel=waiter_cancel)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        t_owner = threading.Thread(target=run_owner)
        t_owner.start()
        assert owner_in_read.wait(timeout=5.0)

        t_waiter = threading.Thread(target=run_waiter)
        t_waiter.start()

        waiter_cancel.cancel()
        t_waiter.join(timeout=5.0)
        assert not t_waiter.is_alive()
        assert outcome_waiter is DownloadOutcome.CANCELLED

        allow_owner_finish.set()
        t_owner.join(timeout=5.0)
        assert not t_owner.is_alive()
        assert outcome_owner is DownloadOutcome.OK

    assert urlopen_calls == 1
    assert dest.read_bytes() == b"owner-content"


def test_overlapping_downloads_cancel_owner_waiter_becomes_owner(tmp_path):
    dest = tmp_path / "model.bin"
    owner_in_read = threading.Event()
    cancel_owner = SendCancellation()
    urlopen_calls = 0

    class StreamOwner:
        headers = http.client.HTTPMessage()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, n=-1):
            owner_in_read.set()
            while not cancel_owner.is_cancelled():
                time.sleep(0.05)
            raise OSError("owner cancelled")

    def fake_urlopen(req, timeout=30.0):
        nonlocal urlopen_calls
        urlopen_calls += 1
        if urlopen_calls == 1:
            return StreamOwner()
        return _FakeResponse(b"waiter-content")

    outcome_owner = None
    outcome_waiter = None

    def run_owner():
        nonlocal outcome_owner
        outcome_owner = _download_to(
            "https://example.com/model", str(dest), cancel=cancel_owner
        )

    def run_waiter():
        nonlocal outcome_waiter
        outcome_waiter = _download_to("https://example.com/model", str(dest))

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        t_owner = threading.Thread(target=run_owner)
        t_owner.start()
        assert owner_in_read.wait(timeout=5.0)

        t_waiter = threading.Thread(target=run_waiter)
        t_waiter.start()

        cancel_owner.cancel()
        t_owner.join(timeout=5.0)
        assert not t_owner.is_alive()
        assert outcome_owner is DownloadOutcome.CANCELLED

        t_waiter.join(timeout=5.0)
        assert not t_waiter.is_alive()
        assert outcome_waiter is DownloadOutcome.OK

    assert urlopen_calls == 2
    assert dest.read_bytes() == b"waiter-content"
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob("writeragent_tts_*")) == []


def test_different_destinations_download_concurrently(tmp_path):
    dest1 = tmp_path / "model1.bin"
    dest2 = tmp_path / "model2.bin"
    urlopen_calls = 0

    def fake_urlopen(req, timeout=30.0):
        nonlocal urlopen_calls
        urlopen_calls += 1
        return _FakeResponse(b"data")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        res1 = _download_to("https://example.com/1", str(dest1))
        res2 = _download_to("https://example.com/2", str(dest2))

    assert res1 is DownloadOutcome.OK
    assert res2 is DownloadOutcome.OK
    assert urlopen_calls == 2


def test_notify_tts_status_progress_prefers_progress_method():
    calls: list[str] = []

    class Sink:
        def progress(self, text: str) -> None:
            calls.append(f"progress:{text}")

        def __call__(self, text: str) -> None:
            calls.append(f"call:{text}")

        def clear(self) -> None:
            calls.append("clear")

    sink = Sink()
    notify_tts_status("Downloading…", sink, progress=True)
    assert calls == ["progress:Downloading…"]

    notify_tts_status("Speech request failed.", sink)
    assert calls == ["progress:Downloading…", "call:Speech request failed."]

    plain_calls: list[str] = []
    notify_tts_status("Downloading…", plain_calls.append, progress=True)
    assert plain_calls == ["Downloading…"]

    clear_tts_status(plain_calls.append)
    assert plain_calls == ["Downloading…"]

    clear_tts_status(sink)
    assert calls == ["progress:Downloading…", "call:Speech request failed.", "clear"]


def test_resolve_piper_model_file_ondemand_download(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_JSON_MIN_BYTES", 1)
    cache_dir = _piper_cache(tmp_path, monkeypatch)
    with patch("urllib.request.urlopen", side_effect=lambda req, timeout=None: _FakeResponse(b"fake-piper-model-bytes")):
        resolved = resolve_piper_model_file("de_DE-thorsten-medium")
        assert resolved == str(cache_dir / "de_DE-thorsten-medium.onnx")
        assert os.path.exists(resolved)
        assert os.path.exists(str(cache_dir / "de_DE-thorsten-medium.onnx.json"))


def test_resolve_piper_model_file_reports_download_status(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_JSON_MIN_BYTES", 1)
    messages: list[str] = []
    cache_dir = _piper_cache(tmp_path, monkeypatch)
    with patch("urllib.request.urlopen", side_effect=lambda req, timeout=None: _FakeResponse(b"fake-piper-model-bytes")):
        resolved = resolve_piper_model_file("de_DE-thorsten-medium", on_status=messages.append)

    assert resolved == str(cache_dir / "de_DE-thorsten-medium.onnx")
    assert os.path.exists(resolved)
    assert messages == ["Downloading Piper voice Thorsten…"]


def test_resolve_piper_model_file_reports_lessac_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_JSON_MIN_BYTES", 1)
    messages: list[str] = []
    cache_dir = _piper_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    (cache_dir / "en_US-lessac-medium.onnx").write_bytes(b"lessac")
    (cache_dir / "en_US-lessac-medium.onnx.json").write_bytes(b"{}")

    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
        resolved = resolve_piper_model_file("de_DE-thorsten-medium", on_status=messages.append)

    assert resolved == str(cache_dir / "en_US-lessac-medium.onnx")
    assert messages == [
        "Downloading Piper voice Thorsten…",
        "Couldn't download Thorsten; using Lessac",
    ]


def test_resolve_piper_model_file_reports_os_speech_fallback_and_returns_none(tmp_path, monkeypatch):
    """Bug 4: After failed download, returns None so caller falls back immediately."""
    messages: list[str] = []
    _piper_cache(tmp_path, monkeypatch)

    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
        resolved = resolve_piper_model_file("de_DE-thorsten-medium", on_status=messages.append)

    assert resolved is None
    assert len(messages) >= 2


def test_resolve_kokoro_model_files_reports_download_failure(tmp_path, monkeypatch):
    messages: list[str] = []
    _kokoro_cache(tmp_path, monkeypatch)

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}), \
         patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
        model_path, voices_path = resolve_kokoro_model_files(on_status=messages.append)

    assert model_path.endswith("kokoro-v1.0.onnx")
    assert voices_path.endswith("voices-v1.0.bin")
    assert messages == [
        "Downloading Kokoro voice model…",
        "Couldn't download Kokoro; using OS speech",
    ]


def test_resolve_kokoro_model_files_downloads_multilingual_release(tmp_path, monkeypatch):
    cache_dir = _kokoro_cache(tmp_path, monkeypatch)
    downloaded: list[tuple[str, str]] = []

    def _fake_download_to(url: str, dest: str, **kwargs) -> DownloadOutcome:
        downloaded.append((url, dest))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as handle:
            handle.write(b"asset")
        return DownloadOutcome.OK

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("plugin.audio.tts_models._download_to", side_effect=_fake_download_to):
        model_path, voices_path = resolve_kokoro_model_files()

    urls = [url for url, _dest in downloaded]
    assert urls == [
        f"{_KOKORO_RELEASE_BASE}/{KOKORO_VOICES_FILENAME}",
        f"{_KOKORO_RELEASE_BASE}/{KOKORO_MODEL_FILENAME}",
    ]
    assert model_path == str(cache_dir / "kokoro-v1.0.onnx")
    assert voices_path == str(cache_dir / "voices-v1.0.bin")


def test_resolve_kokoro_model_files_supersedes_english_only_cache(tmp_path, monkeypatch):
    cache_dir = _kokoro_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    (cache_dir / "kokoro-v0_19.onnx").write_bytes(b"old-model")
    (cache_dir / "voices.bin").write_bytes(b"old-voices")
    downloaded: list[str] = []

    def _fake_download_to(url: str, dest: str, **kwargs) -> DownloadOutcome:
        downloaded.append(url)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as handle:
            handle.write(b"new")
        return DownloadOutcome.OK

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("plugin.audio.tts_models._download_to", side_effect=_fake_download_to):
        model_path, voices_path = resolve_kokoro_model_files()

    assert model_path == str(cache_dir / "kokoro-v1.0.onnx")
    assert voices_path == str(cache_dir / "voices-v1.0.bin")
    assert downloaded == [
        f"{_KOKORO_RELEASE_BASE}/{KOKORO_VOICES_FILENAME}",
        f"{_KOKORO_RELEASE_BASE}/{KOKORO_MODEL_FILENAME}",
    ]
    assert (cache_dir / "kokoro-v0_19.onnx").read_bytes() == b"old-model"
    assert (cache_dir / "voices.bin").read_bytes() == b"old-voices"


def test_resolve_kokoro_model_files_reuses_v1_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_VOICES_MIN_BYTES", 1)
    cache_dir = _kokoro_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    (cache_dir / "kokoro-v0_19.onnx").write_bytes(b"old-model")
    (cache_dir / "voices.bin").write_bytes(b"old-voices")
    (cache_dir / "kokoro-v1.0.onnx").write_bytes(b"model")
    (cache_dir / "voices-v1.0.bin").write_bytes(b"voices")

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("plugin.audio.tts_models._download_to") as download_mock:
        model_path, voices_path = resolve_kokoro_model_files()

    download_mock.assert_not_called()
    assert model_path == str(cache_dir / "kokoro-v1.0.onnx")
    assert voices_path == str(cache_dir / "voices-v1.0.bin")


def test_resolve_kokoro_model_files_honors_env_overrides(tmp_path):
    model = tmp_path / "custom-model.onnx"
    voices = tmp_path / "custom-voices.bin"
    model.write_bytes(b"m")
    voices.write_bytes(b"v")

    with patch.dict(
        "os.environ",
        {"KOKORO_MODEL_PATH": str(model), "KOKORO_VOICES_PATH": str(voices)},
    ), patch("plugin.audio.tts_models._download_to") as download_mock:
        model_path, voices_path = resolve_kokoro_model_files()

    download_mock.assert_not_called()
    assert model_path == str(model)
    assert voices_path == str(voices)


def test_resolve_kokoro_model_files_reuses_pipecat_without_download(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_VOICES_MIN_BYTES", 1)
    root = _isolate_home_cache(tmp_path, monkeypatch)
    pipecat = root / "pipecat" / "kokoro-onnx"
    pipecat.mkdir(parents=True)
    (pipecat / "kokoro-v1.0.onnx").write_bytes(b"model")
    (pipecat / "voices-v1.0.bin").write_bytes(b"voices")

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("plugin.audio.tts_models._download_to") as download_mock:
        model_path, voices_path = resolve_kokoro_model_files()

    download_mock.assert_not_called()
    assert model_path == str(pipecat / "kokoro-v1.0.onnx")
    assert voices_path == str(pipecat / "voices-v1.0.bin")
    assert not (root / "kokoro").exists()


def test_resolve_kokoro_model_files_downloads_missing_sibling_beside_probe_hit(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_VOICES_MIN_BYTES", 1)
    root = _isolate_home_cache(tmp_path, monkeypatch)
    pipecat = root / "pipecat" / "kokoro-onnx"
    pipecat.mkdir(parents=True)
    (pipecat / "kokoro-v1.0.onnx").write_bytes(b"model")
    downloaded: list[str] = []

    def _fake_download_to(url: str, dest: str, **kwargs) -> DownloadOutcome:
        downloaded.append(dest)
        with open(dest, "wb") as handle:
            handle.write(b"voices")
        return DownloadOutcome.OK

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("plugin.audio.tts_models._download_to", side_effect=_fake_download_to):
        model_path, voices_path = resolve_kokoro_model_files()

    assert model_path == str(pipecat / "kokoro-v1.0.onnx")
    assert voices_path == str(pipecat / "voices-v1.0.bin")
    assert downloaded == [str(pipecat / "voices-v1.0.bin")]
    assert not (root / "kokoro").exists()


def test_resolve_piper_model_file_reuses_pipecat_without_download(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_JSON_MIN_BYTES", 1)
    voice_dir = _isolate_home_cache(tmp_path, monkeypatch) / "pipecat" / "piper"
    voice_dir.mkdir(parents=True)
    onnx = voice_dir / "de_DE-thorsten-medium.onnx"
    onnx.write_bytes(b"onnx")
    (voice_dir / "de_DE-thorsten-medium.onnx.json").write_bytes(b"{}")

    with patch("urllib.request.urlopen") as urlopen:
        resolved = resolve_piper_model_file("de_DE-thorsten-medium")

    urlopen.assert_not_called()
    assert resolved == str(onnx)


def test_resolve_kokoro_model_files_cancelled_during_voices(tmp_path, monkeypatch):
    messages: list[str] = []
    _kokoro_cache(tmp_path, monkeypatch)
    utt = Utterance(SendCancellation())

    with patch("plugin.audio.tts_models._download_to", return_value=DownloadOutcome.CANCELLED):
        resolve_kokoro_model_files(on_status=messages.append, utt=utt)

    assert not utt.download_failed("kokoro")
    assert not any("using OS speech" in m for m in messages)


def test_resolve_kokoro_model_files_cancelled_during_model(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_VOICES_MIN_BYTES", 1)
    messages: list[str] = []
    cache_dir = _kokoro_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    (cache_dir / KOKORO_VOICES_FILENAME).write_bytes(b"x")
    utt = Utterance(SendCancellation())

    with patch("plugin.audio.tts_models._download_to", return_value=DownloadOutcome.CANCELLED):
        resolve_kokoro_model_files(on_status=messages.append, utt=utt)

    assert not utt.download_failed("kokoro")
    assert not any("using OS speech" in m for m in messages)


def test_resolve_piper_model_file_cancelled_during_download(tmp_path, monkeypatch):
    messages: list[str] = []
    _piper_cache(tmp_path, monkeypatch)
    utt = Utterance(SendCancellation())

    with patch("plugin.audio.tts_models._download_to", return_value=DownloadOutcome.CANCELLED):
        res = resolve_piper_model_file("de_DE-thorsten-medium", on_status=messages.append, utt=utt)

    assert res is None
    assert not utt.download_failed("de_DE-thorsten-medium")
    assert not any("using OS speech" in m for m in messages)
    assert not any("using Lessac" in m for m in messages)


def test_resolve_piper_model_file_cancelled_before_download(tmp_path, monkeypatch):
    messages: list[str] = []
    _piper_cache(tmp_path, monkeypatch)
    cancel = SendCancellation()
    cancel.cancel()
    utt = Utterance(cancel)

    res = resolve_piper_model_file("de_DE-thorsten-medium", on_status=messages.append, utt=utt)
    assert res is None
    assert not any("Downloading Piper" in m for m in messages)
    assert not utt.download_failed("de_DE-thorsten-medium")


def test_piper_cancelled_attempt_does_not_delete_other_files(tmp_path, monkeypatch):
    cache_dir = _piper_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    onnx_path = cache_dir / "de_DE-thorsten-medium.onnx"
    json_path = cache_dir / "de_DE-thorsten-medium.onnx.json"
    onnx_path.write_bytes(b"B_BYTES_ONNX")
    json_path.write_bytes(b"B_BYTES_JSON")
    cancel = SendCancellation()
    cancel.cancel()

    outcome = _download_piper_pair("de_DE-thorsten-medium", str(onnx_path), str(json_path), cancel=cancel)
    assert outcome is DownloadOutcome.CANCELLED
    assert onnx_path.read_bytes() == b"B_BYTES_ONNX"
    assert json_path.read_bytes() == b"B_BYTES_JSON"


def test_piper_json_failure_keeps_onnx_and_retry_skips_onnx(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_ONNX_MIN_BYTES", 8)
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_JSON_MIN_BYTES", 4)
    cache_dir = _piper_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    onnx_path = cache_dir / "de_DE-thorsten-medium.onnx"
    json_path = cache_dir / "de_DE-thorsten-medium.onnx.json"

    downloaded_dests: list[tuple[str, bool]] = []
    fail_json = True

    def fake_download(url, dest, **kwargs):
        downloaded_dests.append((dest, bool(kwargs.get("text_ok", False))))
        if dest == str(onnx_path):
            with open(dest, "wb") as f:
                f.write(b"NEW_ONNX_DATA")
            return DownloadOutcome.OK
        if fail_json:
            return DownloadOutcome.FAILED
        with open(dest, "wb") as f:
            f.write(b'{"ok":1}')
        return DownloadOutcome.OK

    with patch("plugin.audio.tts_models._download_to", side_effect=fake_download):
        outcome1 = _download_piper_pair("de_DE-thorsten-medium", str(onnx_path), str(json_path))

    assert outcome1 is DownloadOutcome.FAILED
    assert onnx_path.read_bytes() == b"NEW_ONNX_DATA"
    assert not json_path.exists()
    assert not _piper_pair_ready(str(onnx_path), str(json_path))
    assert downloaded_dests == [(str(onnx_path), False), (str(json_path), True)]
    assert list(cache_dir.glob("*.tmp")) == []

    downloaded_dests.clear()
    fail_json = False
    with patch("plugin.audio.tts_models._download_to", side_effect=fake_download):
        outcome2 = _download_piper_pair("de_DE-thorsten-medium", str(onnx_path), str(json_path))

    assert outcome2 is DownloadOutcome.OK
    assert downloaded_dests == [(str(json_path), True)]
    assert _piper_pair_ready(str(onnx_path), str(json_path))


def test_piper_unknown_voice_id_returns_failed(tmp_path):
    res = _download_piper_pair("nonexistent-voice-xyz", str(tmp_path / "x.onnx"), str(tmp_path / "x.json"))
    assert res is DownloadOutcome.FAILED


def test_download_to_short_body_fails(tmp_path):
    dest = tmp_path / "file.bin"
    resp = _FakeResponse(b"short", {"Content-Length": "100"})
    with patch("urllib.request.urlopen", return_value=resp):
        outcome = _download_to("https://example.com/f", str(dest))
    assert outcome is DownloadOutcome.FAILED
    assert not dest.exists()


def test_download_to_html_fails(tmp_path):
    dest = tmp_path / "file.bin"
    resp = _FakeResponse(b"<html>error</html>", {"Content-Type": "text/html; charset=utf-8"})
    with patch("urllib.request.urlopen", return_value=resp):
        outcome = _download_to("https://example.com/f", str(dest))
    assert outcome is DownloadOutcome.FAILED
    assert not dest.exists()


def test_zero_byte_canonical_kokoro_triggers_download(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_VOICES_MIN_BYTES", 1)
    cache_dir = _kokoro_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    (cache_dir / KOKORO_MODEL_FILENAME).write_bytes(b"")
    (cache_dir / KOKORO_VOICES_FILENAME).write_bytes(b"v")

    download_called = False

    def fake_download(url, dest, **kwargs):
        nonlocal download_called
        download_called = True
        with open(dest, "wb") as f:
            f.write(b"m")
        return DownloadOutcome.OK

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("plugin.audio.tts_models._download_to", side_effect=fake_download):
        resolve_kokoro_model_files()

    assert download_called


def test_kokoro_env_override_1_byte_returned_as_is(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_VOICES_MIN_BYTES", 1)
    cache_dir = _kokoro_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    (cache_dir / KOKORO_VOICES_FILENAME).write_bytes(b"v")
    custom_model = tmp_path / "custom.onnx"
    custom_model.write_bytes(b"x")

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": str(custom_model), "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("urllib.request.urlopen") as mock_url:
        m_path, v_path = resolve_kokoro_model_files()

    mock_url.assert_not_called()
    assert m_path == str(custom_model)


def test_kokoro_missing_override_never_downloads(tmp_path, monkeypatch):
    cache_dir = _kokoro_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    (cache_dir / KOKORO_VOICES_FILENAME).write_bytes(b"v")
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_VOICES_MIN_BYTES", 1)
    missing_model = tmp_path / "missing-custom.onnx"

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": str(missing_model), "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("plugin.audio.tts_models._download_to") as download_mock:
        m_path, _v_path = resolve_kokoro_model_files()

    download_mock.assert_not_called()
    assert m_path == str(missing_model)


def test_kokoro_tilde_small_override_never_overwritten(tmp_path, monkeypatch):
    cache_dir = _kokoro_cache(tmp_path, monkeypatch)
    cache_dir.mkdir(parents=True)
    (cache_dir / KOKORO_VOICES_FILENAME).write_bytes(b"v")
    monkeypatch.setattr("plugin.audio.tts_models.KOKORO_VOICES_MIN_BYTES", 1)
    custom_model = tmp_path / "home" / "models" / "custom.onnx"
    custom_model.parent.mkdir(parents=True)
    custom_model.write_bytes(b"small")

    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "~/models/custom.onnx", "KOKORO_VOICES_PATH": ""}, clear=False), \
         patch("plugin.audio.tts_models._download_to") as download_mock:
        m_path, _v_path = resolve_kokoro_model_files()

    download_mock.assert_not_called()
    assert m_path == str(custom_model)
    assert custom_model.read_bytes() == b"small"


def test_piper_floor_rejects_10_byte_body(tmp_path):
    dest = tmp_path / "voice.onnx"
    resp = _FakeResponse(b"0123456789")
    with patch("urllib.request.urlopen", return_value=resp):
        outcome = _download_to("https://example.com/v", str(dest), min_bytes=100_000)
    assert outcome is DownloadOutcome.FAILED
    assert not dest.exists()


def test_download_to_socket_timeout_retries_and_succeeds(tmp_path):
    dest = tmp_path / "file.bin"
    timeouts = 0
    urlopen_calls = 0

    class RetryingStream:
        headers = http.client.HTTPMessage()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, chunk_size):
            nonlocal timeouts
            if timeouts < 2:
                timeouts += 1
                raise socket.timeout("timed out")
            if timeouts == 2:
                timeouts += 1
                return b"full-model-data"
            return b""

    def fake_urlopen(req, timeout=30.0):
        nonlocal urlopen_calls
        urlopen_calls += 1
        return RetryingStream()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        outcome = _download_to("https://example.com/f", str(dest))
    assert outcome is DownloadOutcome.OK
    assert urlopen_calls == 3
    assert timeouts == 3
    assert dest.read_bytes() == b"full-model-data"


def test_download_to_503_then_200_succeeds(tmp_path):
    dest = tmp_path / "file.bin"
    calls = 0

    def fake_urlopen(req, timeout=30.0):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(req.full_url if hasattr(req, "full_url") else str(req), 503, "Service Unavailable", email.message.Message(), None)
        return _FakeResponse(b"data-after-retry")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        outcome = _download_to("https://example.com/f", str(dest))
    assert outcome is DownloadOutcome.OK
    assert calls == 2
    assert dest.read_bytes() == b"data-after-retry"


def test_content_type_failure_is_one_attempt(tmp_path):
    dest = tmp_path / "file.bin"
    calls = 0

    def fake_urlopen(req, timeout=30.0):
        nonlocal calls
        calls += 1
        return _FakeResponse(b"html error", {"Content-Type": "text/html"})

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        outcome = _download_to("https://example.com/f", str(dest))
    assert outcome is DownloadOutcome.FAILED
    assert calls == 1


def test_cancelled_during_backoff_returns_cancelled(tmp_path):
    dest = tmp_path / "file.bin"
    calls = 0
    cancel = SendCancellation()

    def fake_urlopen(req, timeout=30.0):
        nonlocal calls
        calls += 1
        cancel.cancel()
        raise urllib.error.HTTPError(req.full_url if hasattr(req, "full_url") else str(req), 503, "Unavailable", email.message.Message(), None)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        outcome = _download_to("https://example.com/f", str(dest), cancel=cancel)
    assert outcome is DownloadOutcome.CANCELLED
    assert calls == 1


def test_disk_space_below_floor_emits_status_and_remembers_failure(tmp_path, monkeypatch):
    import plugin.audio.tts_service as tts

    _kokoro_cache(tmp_path, monkeypatch)
    messages: list[str] = []

    mock_usage = MagicMock(free=100)

    utt = tts._begin_utterance()
    try:
        with patch("shutil.disk_usage", return_value=mock_usage), \
             patch("urllib.request.urlopen") as mock_url:
            resolve_kokoro_model_files(on_status=messages.append, utt=utt)

        mock_url.assert_not_called()
        assert utt.download_failed("kokoro")
        assert any("Not enough disk space" in m for m in messages)
    finally:
        tts.stop_speech()


def test_piper_disk_space_budgets_only_missing_half(tmp_path, monkeypatch):
    cache = _piper_cache(tmp_path, monkeypatch)
    cache.mkdir(parents=True)
    onnx_path = cache / "de_DE-thorsten-medium.onnx"
    json_path = cache / "de_DE-thorsten-medium.onnx.json"
    onnx_path.write_bytes(b"x" * PIPER_ONNX_MIN_BYTES)

    dests: list[str] = []

    def fake_download(url, dest, *args, **kwargs):
        dests.append(dest)
        with open(dest, "wb") as fh:
            fh.write(b'{"a":1}' * 10)
        return DownloadOutcome.OK

    messages: list[str] = []
    with patch("shutil.disk_usage", return_value=MagicMock(free=50_000)), \
         patch("plugin.audio.tts_models._download_to", side_effect=fake_download):
        resolved = resolve_piper_model_file("de_DE-thorsten-medium", on_status=messages.append)

    assert resolved == str(onnx_path)
    assert dests == [str(json_path)]
    assert not any("Not enough disk space" in m for m in messages)

    onnx_path.unlink()
    json_path.unlink()
    dests.clear()
    messages.clear()

    with patch("shutil.disk_usage", return_value=MagicMock(free=50_000)), \
         patch("plugin.audio.tts_models._download_to", side_effect=fake_download):
        resolved_empty = resolve_piper_model_file("de_DE-thorsten-medium", on_status=messages.append)

    assert resolved_empty is None
    assert dests == []
    assert any("Not enough disk space" in m for m in messages)


def _recording_sink():
    events: list[tuple[str, str]] = []

    class _Sink:
        def progress(self, text: str) -> None:
            events.append(("progress", text))

        def clear(self) -> None:
            events.append(("clear", ""))

        def __call__(self, text: str) -> None:
            events.append(("call", text))

    return _Sink(), events


def test_kokoro_terminal_failures_reach_call_not_progress(tmp_path, monkeypatch):
    _kokoro_cache(tmp_path, monkeypatch)

    sink, events = _recording_sink()
    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}), \
         patch("shutil.disk_usage", return_value=MagicMock(free=100)):
        resolve_kokoro_model_files(on_status=sink)
    assert events == [("call", "Not enough disk space to download the voice model.")]

    sink2, events2 = _recording_sink()
    with patch.dict("os.environ", {"KOKORO_MODEL_PATH": "", "KOKORO_VOICES_PATH": ""}), \
         patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
        resolve_kokoro_model_files(on_status=sink2)
    assert events2 == [
        ("progress", "Downloading Kokoro voice model…"),
        ("call", "Couldn't download Kokoro; using OS speech"),
    ]


def test_piper_terminal_failures_reach_call_not_progress(tmp_path, monkeypatch):
    cache_dir = _piper_cache(tmp_path, monkeypatch)

    sink, events = _recording_sink()
    with patch("shutil.disk_usage", return_value=MagicMock(free=100)):
        assert resolve_piper_model_file("de_DE-thorsten-medium", on_status=sink) is None
    assert events == [("call", "Not enough disk space to download the voice model.")]

    # Lessac already cached: fallback notice goes to __call__ without trailing clear.
    cache_dir.mkdir(parents=True)
    (cache_dir / "en_US-lessac-medium.onnx").write_bytes(b"lessac")
    (cache_dir / "en_US-lessac-medium.onnx.json").write_bytes(b"{}")
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_ONNX_MIN_BYTES", 1)
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_JSON_MIN_BYTES", 1)
    sink2, events2 = _recording_sink()
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
        resolved = resolve_piper_model_file("de_DE-thorsten-medium", on_status=sink2)
    assert resolved == str(cache_dir / "en_US-lessac-medium.onnx")
    assert events2 == [
        ("progress", "Downloading Piper voice Thorsten…"),
        ("call", "Couldn't download Thorsten; using Lessac"),
    ]

    # Lessac not cached and both fail: progress Thorsten, progress Lessac, call OS speech.
    (cache_dir / "en_US-lessac-medium.onnx").unlink()
    (cache_dir / "en_US-lessac-medium.onnx.json").unlink()
    sink3, events3 = _recording_sink()
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
        assert resolve_piper_model_file("de_DE-thorsten-medium", on_status=sink3) is None
    assert events3 == [
        ("progress", "Downloading Piper voice Thorsten…"),
        ("progress", "Downloading Piper voice Lessac…"),
        ("call", "Couldn't download Thorsten; using OS speech"),
    ]

    # Lessac not cached and fallback hits low disk space: notice goes to __call__.
    sink4, events4 = _recording_sink()
    disk_calls = iter([MagicMock(free=10**12), MagicMock(free=0)])
    with patch("shutil.disk_usage", side_effect=lambda _p: next(disk_calls)), \
         patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
        assert resolve_piper_model_file("de_DE-thorsten-medium", on_status=sink4) is None
    assert events4 == [
        ("progress", "Downloading Piper voice Thorsten…"),
        ("call", "Not enough disk space to download the voice model."),
    ]

    # Lessac not cached and fallback download succeeds: progress, progress, clear, call "using Lessac".
    sink5, events5 = _recording_sink()

    def _lessac_only(url, dest, *args, **kwargs):
        if "lessac" in url:
            with open(dest, "wb") as fh:
                fh.write(b"ok")
            return DownloadOutcome.OK
        return DownloadOutcome.FAILED

    with patch("plugin.audio.tts_models._download_to", side_effect=_lessac_only):
        resolved5 = resolve_piper_model_file("de_DE-thorsten-medium", on_status=sink5)
    assert resolved5 == str(cache_dir / "en_US-lessac-medium.onnx")
    assert events5 == [
        ("progress", "Downloading Piper voice Thorsten…"),
        ("progress", "Downloading Piper voice Lessac…"),
        ("clear", ""),
        ("call", "Couldn't download Thorsten; using Lessac"),
    ]


def test_percent_callbacks_throttled(tmp_path):
    dest = tmp_path / "file.bin"
    status_lines: list[str] = []

    chunks = [b"A" * 1000 for _ in range(10)]
    total = 10000

    class Stream:
        def __init__(self):
            self.idx = 0
            self.headers = {"Content-Length": str(total)}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, n=-1):
            if self.idx < len(chunks):
                c = chunks[self.idx]
                self.idx += 1
                return c
            return b""

    with patch("urllib.request.urlopen", return_value=Stream()):
        outcome = _download_to("https://example.com/f", str(dest), on_status=status_lines.append)

    assert outcome is DownloadOutcome.OK
    assert len(status_lines) <= 2
    assert any("%" in s for s in status_lines)


def test_download_to_text_ok_controls_text_and_json_content_types(tmp_path):
    json_dest = tmp_path / "voice.onnx.json"
    model_dest = tmp_path / "voice.onnx"

    def make_resp(body: bytes, content_type: str) -> _FakeResponse:
        return _FakeResponse(body, {"Content-Type": content_type})

    with patch(
        "urllib.request.urlopen",
        return_value=make_resp(b'{"audio": {"sample_rate": 22050}}', "text/plain; charset=utf-8"),
    ):
        assert _download_to("https://example.com/v.json", str(json_dest), text_ok=True) is DownloadOutcome.OK
    assert json_dest.read_bytes() == b'{"audio": {"sample_rate": 22050}}'

    json_dest.unlink()
    with patch(
        "urllib.request.urlopen",
        return_value=make_resp(b'{"audio": {"sample_rate": 22050}}', "application/json; charset=utf-8"),
    ):
        assert _download_to("https://example.com/v.json", str(json_dest), text_ok=True) is DownloadOutcome.OK

    json_dest.unlink()
    with patch(
        "urllib.request.urlopen",
        return_value=make_resp(b"<html>error</html>", "text/html; charset=utf-8"),
    ):
        assert _download_to("https://example.com/v.json", str(json_dest), text_ok=True) is DownloadOutcome.FAILED
    assert not json_dest.exists()

    with patch(
        "urllib.request.urlopen",
        return_value=make_resp(b"not-a-model", "text/plain; charset=utf-8"),
    ):
        assert _download_to("https://example.com/v.onnx", str(model_dest)) is DownloadOutcome.FAILED
    assert not model_dest.exists()

    with patch(
        "urllib.request.urlopen",
        return_value=make_resp(b'{"error": "rate limited"}', "application/json"),
    ):
        assert _download_to("https://example.com/v.json", str(json_dest)) is DownloadOutcome.FAILED
    assert not json_dest.exists()


def test_download_piper_pair_accepts_text_plain_json(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_ONNX_MIN_BYTES", 8)
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_JSON_MIN_BYTES", 8)
    onnx_path = tmp_path / "en_US-lessac-medium.onnx"
    json_path = tmp_path / "en_US-lessac-medium.onnx.json"

    def fake_urlopen(req, timeout=30.0):
        url = req.full_url
        if url.endswith(".onnx.json"):
            return _FakeResponse(b'{"sample_rate": 22050}', {"Content-Type": "text/plain; charset=utf-8"})
        return _FakeResponse(b"ONNX_BINARY_BYTES", {"Content-Type": "application/octet-stream"})

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        outcome = _download_piper_pair("en_US-lessac-medium", str(onnx_path), str(json_path))

    assert outcome is DownloadOutcome.OK
    assert onnx_path.read_bytes() == b"ONNX_BINARY_BYTES"
    assert json_path.read_bytes() == b'{"sample_rate": 22050}'


def test_concurrent_download_piper_pair_dedups_and_leaves_both_files(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_ONNX_MIN_BYTES", 8)
    monkeypatch.setattr("plugin.audio.tts_models.PIPER_JSON_MIN_BYTES", 8)
    onnx_path = tmp_path / "de_DE-thorsten-medium.onnx"
    json_path = tmp_path / "de_DE-thorsten-medium.onnx.json"

    requested_urls: list[str] = []
    urls_lock = threading.Lock()
    onnx_in_read = threading.Event()
    waiter_started = threading.Event()
    allow_onnx_finish = threading.Event()

    class BlockingOnnxStream(_FakeResponse):
        def __init__(self, data: bytes) -> None:
            super().__init__(data, {"Content-Type": "application/octet-stream"})

        def read(self, n=-1):
            onnx_in_read.set()
            assert allow_onnx_finish.wait(timeout=5.0)
            return super().read(n)

    def fake_urlopen(req, timeout=30.0):
        url = req.full_url
        with urls_lock:
            requested_urls.append(url)
            onnx_count = sum(1 for u in requested_urls if u.endswith(".onnx"))
        if url.endswith(".onnx.json"):
            return _FakeResponse(b'{"sample_rate": 22050}', {"Content-Type": "text/plain; charset=utf-8"})
        if onnx_count > 1:
            allow_onnx_finish.set()
            return _FakeResponse(b"ONNX_MODEL_BYTES", {"Content-Type": "application/octet-stream"})
        return BlockingOnnxStream(b"ONNX_MODEL_BYTES")

    outcomes: list[DownloadOutcome | None] = [None, None]

    def run_owner() -> None:
        outcomes[0] = _download_piper_pair("de_DE-thorsten-medium", str(onnx_path), str(json_path))

    def run_waiter() -> None:
        waiter_started.set()
        outcomes[1] = _download_piper_pair("de_DE-thorsten-medium", str(onnx_path), str(json_path))

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        t_owner = threading.Thread(target=run_owner)
        t_owner.start()
        assert onnx_in_read.wait(timeout=5.0)

        t_waiter = threading.Thread(target=run_waiter)
        t_waiter.start()
        assert waiter_started.wait(timeout=5.0)

        # Give thread 2 a moment to enter the slot waiter loop (unblocks immediately on duplicate fetch).
        allow_onnx_finish.wait(timeout=0.05)
        allow_onnx_finish.set()

        t_owner.join(timeout=5.0)
        t_waiter.join(timeout=5.0)

    assert not t_owner.is_alive()
    assert not t_waiter.is_alive()
    assert outcomes == [DownloadOutcome.OK, DownloadOutcome.OK]
    assert sum(1 for u in requested_urls if u.endswith(".onnx")) == 1
    assert sum(1 for u in requested_urls if u.endswith(".onnx.json")) == 1
    assert onnx_path.read_bytes() == b"ONNX_MODEL_BYTES"
    assert json_path.read_bytes() == b'{"sample_rate": 22050}'
    assert list(tmp_path.glob("*.tmp")) == []


def test_download_to_rejects_oversize_content_length_before_reading(tmp_path):
    dest = tmp_path / "big.bin"
    urlopen_calls = 0
    read_calls = 0

    class OversizeHeaderStream:
        headers = {"Content-Length": "1000"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, n=-1):
            nonlocal read_calls
            read_calls += 1
            return b"x" * 1000 if read_calls == 1 else b""

    def fake_urlopen(req, timeout=30.0):
        nonlocal urlopen_calls
        urlopen_calls += 1
        return OversizeHeaderStream()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        outcome = _download_to("https://example.com/big.bin", str(dest), max_bytes=100)

    assert outcome is DownloadOutcome.FAILED
    assert urlopen_calls == 1
    assert read_calls == 0
    assert not dest.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob("writeragent_tts_*")) == []


def test_download_to_aborts_oversize_stream_without_content_length_early(tmp_path):
    dest = tmp_path / "stream.bin"
    urlopen_calls = 0
    read_calls = 0

    class ChunkedOversizeStream:
        headers: dict[str, str] = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, n=-1):
            nonlocal read_calls
            if read_calls >= 10:
                return b""
            read_calls += 1
            return b"A" * 40

    def fake_urlopen(req, timeout=30.0):
        nonlocal urlopen_calls
        urlopen_calls += 1
        return ChunkedOversizeStream()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        outcome = _download_to("https://example.com/stream.bin", str(dest), max_bytes=100)

    assert outcome is DownloadOutcome.FAILED
    assert urlopen_calls == 1
    assert read_calls == 3
    assert not dest.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob("writeragent_tts_*")) == []


_STALL_BODY = bytes(range(256)) * 2048  # 512 KiB (two 256 KiB chunks)


def _start_stalling_server(resume):
    """Serve _STALL_BODY in two 256 KiB halves with *resume()* between them.

    Returns ``(url, server_thread, closed_event)``.
    """
    srv = socket.create_server(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    closed = threading.Event()

    def _serve():
        try:
            conn, _addr = srv.accept()
            with conn:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    data = conn.recv(4096)
                    if not data:
                        break
                    buf += data
                header = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: application/octet-stream\r\n"
                    f"Content-Length: {len(_STALL_BODY)}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                try:
                    conn.sendall(header + _STALL_BODY[: 256 * 1024])
                    resume()
                    conn.sendall(_STALL_BODY[256 * 1024 :])
                    while True:
                        chunk = conn.recv(4096)
                        if not chunk:
                            closed.set()
                            break
                except (ConnectionResetError, BrokenPipeError):
                    closed.set()
        finally:
            srv.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}/model.bin", thread, closed


def test_download_to_survives_read_stall_longer_than_one_second(tmp_path):
    dest = tmp_path / "model.bin"
    stall_done = threading.Event()
    url, srv_thread, _closed = _start_stalling_server(lambda: stall_done.wait(1.5))

    outcome = _download_to(url, str(dest), timeout=10.0)
    srv_thread.join(timeout=5.0)

    assert outcome is DownloadOutcome.OK
    assert dest.read_bytes() == _STALL_BODY
    assert list(tmp_path.glob("writeragent_tts_*")) == []


def test_next_item_stop_during_wait_beats_reader_timeout():
    class _StopWhileWaiting(SendCancellation):
        # Stop lands after _next_item's first poll, while it waits on the queue.
        def __init__(self):
            super().__init__()
            self._first = True

        def is_cancelled(self):
            if self._first:
                self._first = False
                return False
            return True

    items: queue.Queue[object] = queue.Queue()
    items.put(socket.timeout("timed out"))
    assert _next_item(items, _StopWhileWaiting(), time.monotonic() + 60) is DownloadOutcome.CANCELLED


def test_download_to_cancel_during_read_stall(tmp_path):
    dest = tmp_path / "model.bin"
    cancel = SendCancellation()
    stall = threading.Event()
    release = threading.Event()

    def _stall_then_stop():
        stall.wait(1.5)  # Outlast a 1 s per-read poll so only a separate reader still sees Stop.
        cancel.cancel()
        release.wait(10.0)

    url, srv_thread, closed = _start_stalling_server(_stall_then_stop)
    try:
        outcome = _download_to(url, str(dest), timeout=30.0, cancel=cancel)
        released_before_return = release.is_set()
    finally:
        release.set()
        srv_thread.join(timeout=5.0)
        for t in threading.enumerate():
            if t.name == "tts-download":
                t.join(timeout=5.0)

    assert outcome is DownloadOutcome.CANCELLED
    assert not released_before_return
    assert closed.is_set()
    assert not dest.exists()
    assert list(tmp_path.glob("writeragent_tts_*")) == []
