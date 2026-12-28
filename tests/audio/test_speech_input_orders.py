# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Speech-input orders: Whisper faults, pretend recording, and model downloads."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import contextlib
import json
import os
import random
import sys
import tempfile
import threading
import time
import wave
from typing import Any
from unittest.mock import patch

import pytest

from plugin.audio.recorder_service import Recording, spawn_recording_process
from plugin.audio.stt_service import transcribe
from plugin.audio.tts_models import DownloadOutcome, _download_to
from plugin.framework.config import save
from plugin.framework.errors import ConfigError
from plugin.framework.send_cancellation import SendCancellation
from tests.harness.fake_speech import voicebox
from tests.harness.speech_orders import (
    close_server,
    finish_run,
    isolate_config,
    live_pids,
    restore_env,
    run_jobs,
    snippet,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux venv layout and POSIX process checks")

_ORDERS = 6
_WHISPER_FAULTS = (
    "work",
    "slow",
    "hang",
    "raise",
    "crash",
    "exit",
    "stderr",
    "junk",
    "nothing",
    "empty",
    "broken",
    "half",
)
_WHISPER_OK = frozenset({"work", "slow", "stderr", "junk"})
_RECORD_OK = frozenset({"work", "slow_open", "slow_stop"})
_RECORD_START_FAIL = frozenset({"noportaudio", "nodevice"})
_RECORD_FAULTS = ("work", "noportaudio", "nodevice", "slow_open", "unplugged", "crash", "slow_stop")
_DOWNLOAD_FAULTS = ("work", "cut", "stall", "drip", "fail_once", "html")
_DOWNLOAD_OK = frozenset({"work", "fail_once", "drip"})
_MODULE = "tests.audio.test_speech_input_orders"


class _DownloadHandler(BaseHTTPRequestHandler):
    fault = "work"
    hits = 0
    payload = b"OK-MODEL-BYTES-0123456789"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        cls = type(self)
        cls.hits += 1
        fault = cls.fault
        data = cls.payload
        if fault == "fail_once" and cls.hits == 1:
            self.send_error(500, "once")
            return
        if fault == "html":
            body = b"<html>nope</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if fault == "cut":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data) + 20))
            self.end_headers()
            self.wfile.write(data[:8])
            return
        if fault == "stall":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            time.sleep(8.0)
            self.wfile.write(data)
            return
        if fault == "drip":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            for byte in data:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.04)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _start_download_server(fault: str) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    handler = type("H", (_DownloadHandler,), {"fault": fault, "hits": 0})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, thread, f"http://{host}:{port}/model.bin"


def _write_wav(path: str) -> None:
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * 1600)


def _setup_run(label: str, plan: dict[str, Any]) -> tuple[str, str, str]:
    run = tempfile.mkdtemp(prefix=f"wa-speech-in-{label}-")
    venv_dir = os.path.join(run, "venv")
    with open(os.path.join(run, "plan.json"), "w", encoding="utf-8") as handle:
        json.dump(plan, handle)
    venv_python = voicebox.make_fake_venv(venv_dir, sys.executable)
    os.environ[voicebox.RUN_ENV] = run
    os.environ["TMPDIR"] = run
    tempfile.tempdir = run
    isolate_config(run)
    return run, venv_dir, venv_python


def _whisper_engine_logged(run: str) -> bool:
    return any(row.get("event") == "engine" and row.get("name") == "whisper" for row in voicebox.read_log(run))


def _whisper_case(venv_dir: str, fault: str, kill_mid: bool) -> None:
    fd, wav = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    _write_wav(wav)
    run = os.environ[voicebox.RUN_ENV]
    # Callers patch 1.5 s. A kill that does nothing would still hit that limit
    # and look like a successful kill, so kill_mid uses 10 s and the 6 s join.
    timeout_cm = (
        patch("plugin.audio.stt_service._TRANSCRIBE_TIMEOUT_SEC", 10.0)
        if kill_mid
        else contextlib.nullcontext()
    )
    try:
        with timeout_cm:
            if fault == "novenv":
                save({"scripting.python_venv_path": "", "audio.stt_provider": "local"})
                try:
                    transcribe(wav)
                except ConfigError as exc:
                    if not str(exc).strip():
                        raise AssertionError("ConfigError had an empty message") from exc
                    return
                raise AssertionError("missing venv did not raise ConfigError")
            save({"scripting.python_venv_path": venv_dir, "audio.stt_provider": "local", "audio.stt_local_model": "tiny"})
            spawned: list[Any] = []

            def on_spawn(managed: Any) -> None:
                spawned.append(managed)

            if kill_mid or fault == "hang":
                result: list[Any] = []
                error: list[BaseException] = []

                def _run() -> None:
                    try:
                        result.append(transcribe(wav, on_spawn=on_spawn))
                    except BaseException as exc:
                        error.append(exc)

                worker = threading.Thread(target=_run)
                worker.start()
                deadline = time.monotonic() + 2.0
                while not spawned and time.monotonic() < deadline:
                    time.sleep(0.02)
                if kill_mid:
                    logged_deadline = time.monotonic() + 2.0
                    while not _whisper_engine_logged(run) and time.monotonic() < logged_deadline:
                        time.sleep(0.02)
                    if not _whisper_engine_logged(run):
                        raise AssertionError("whisper never reached the pretend engine")
                    if spawned:
                        spawned[0].kill_tree()
                worker.join(timeout=6.0)
                if worker.is_alive():
                    raise AssertionError("whisper did not finish after kill/hang")
                if result:
                    if result[0] != voicebox.whisper_transcript():
                        raise AssertionError(f"transcript {result[0]!r}")
                elif fault in _WHISPER_OK and not kill_mid:
                    raise AssertionError(f"expected transcript, got {error}")
                else:
                    if error and not isinstance(error[0], ConfigError):
                        raise AssertionError(f"expected ConfigError, got {error[0]!r}")
                    if error and not str(error[0]).strip():
                        raise AssertionError("ConfigError had an empty message")
                    if not error and fault != "empty":
                        raise AssertionError(f"fault {fault} produced neither text nor ConfigError")
                if spawned and spawned[0].popen is not None and spawned[0].popen.poll() is None:
                    raise AssertionError("whisper process still running")
                return

            try:
                text = transcribe(wav, on_spawn=on_spawn)
            except ConfigError as exc:
                if fault in _WHISPER_OK or fault == "empty":
                    raise AssertionError(f"working whisper failed: {exc}") from exc
                if not str(exc).strip():
                    raise AssertionError("ConfigError had an empty message")
                return
            if fault == "empty":
                if text != "":
                    raise AssertionError(f"empty whisper returned {text!r}")
                return
            if fault not in _WHISPER_OK:
                raise AssertionError(f"fault {fault} returned {text!r}")
            if text != voicebox.whisper_transcript():
                raise AssertionError(f"transcript {text!r}")
    finally:
        try:
            os.remove(wav)
        except OSError:
            pass


def _record_case(venv_python: str, fault: str) -> None:
    fd, out = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    rec: Recording | None = None
    start_errors: list[str] = []
    monitor_errors: list[str] = []
    finish_errors: list[str] = []
    try:
        rec = spawn_recording_process(venv_python, out)
        try:
            rec.wait_ready(timeout_sec=3.0)
        except RuntimeError as exc:
            start_errors.append(str(exc))
            rec.terminate()
            if rec.popen.poll() is None:
                raise AssertionError("recorder still running after start error")
            if fault in _RECORD_OK or fault in ("unplugged", "crash"):
                raise AssertionError(f"good take failed to start: {exc}") from exc
            if fault not in _RECORD_START_FAIL:
                raise AssertionError(f"fault {fault} failed at start: {exc}") from exc
            if len(start_errors) != 1:
                raise AssertionError(f"expected one error, got {start_errors}")
            return
        rec.start_monitor(on_auto_stopped=lambda _path: None, on_error=monitor_errors.append)
        time.sleep(0.35)
        rec.signal_stop()
        try:
            path = rec.finish(timeout_sec=3.0)
        except RuntimeError as exc:
            finish_errors.append(str(exc))
            if rec.popen.poll() is None:
                raise AssertionError("recorder still running after finish error")
            if fault in _RECORD_OK:
                raise AssertionError(f"good take failed: {exc}") from exc
            if fault == "unplugged":
                if len(monitor_errors) != 1:
                    raise AssertionError(f"unplugged on_error calls: {monitor_errors!r}")
                if str(exc) != monitor_errors[0]:
                    raise AssertionError(f"finish {exc!s} != on_error {monitor_errors[0]!r}")
                return
            if fault == "crash":
                if len(monitor_errors) != 1:
                    raise AssertionError(f"crash on_error calls: {monitor_errors!r}")
                return
            raise AssertionError(f"fault {fault} failed at finish: {exc}") from exc
        if rec.popen.poll() is None:
            raise AssertionError("recorder still running after finish")
        if fault in _RECORD_OK:
            if monitor_errors:
                raise AssertionError(f"good take reported {monitor_errors!r}")
            with wave.open(path, "rb") as handle:
                if handle.getnchannels() != 1 or handle.getframerate() != 16000:
                    raise AssertionError("WAV header is not readable mono 16 kHz")
                handle.readframes(1)
            return
        raise AssertionError(f"fault {fault} produced a WAV and no error")
    finally:
        if rec is not None and rec.popen.poll() is None:
            rec.kill_tree()
            rec.popen.wait(timeout=2.0)
        try:
            os.remove(out)
        except OSError:
            pass


def _download_case(fault: str, callers: int, stop: bool) -> None:
    server, thread, url = _start_download_server(fault)
    dest_dir = tempfile.mkdtemp(prefix="wa-dl-")
    dest = os.path.join(dest_dir, "model.bin")
    outcomes: list[DownloadOutcome] = []
    errors: list[BaseException] = []
    cancel = SendCancellation()

    def _one() -> None:
        try:
            outcomes.append(_download_to(url, dest, timeout=2.0, cancel=cancel, min_bytes=1, deadline_seconds=4.0))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_one) for _ in range(callers)]
    try:
        for worker in threads:
            worker.start()
        if stop:
            time.sleep(0.1)
            t0 = time.monotonic()
            cancel.cancel()
            for worker in threads:
                worker.join(timeout=0.6)
            held = time.monotonic() - t0
            if any(worker.is_alive() for worker in threads):
                raise AssertionError("download Stop did not finish within 0.6s")
            if held > 0.6:
                raise AssertionError(f"Stop held {held:.3f}s")
        else:
            for worker in threads:
                worker.join(timeout=6.0)
            if any(worker.is_alive() for worker in threads):
                raise AssertionError("download callers did not finish")
        if errors:
            raise AssertionError(f"download raised {errors}")
        if len(outcomes) != callers:
            raise AssertionError(f"expected {callers} outcomes, got {outcomes}")
        whole = False
        if os.path.isfile(dest):
            with open(dest, "rb") as handle:
                whole = handle.read() == _DownloadHandler.payload
        if not stop:
            if fault in _DOWNLOAD_OK:
                if any(outcome is not DownloadOutcome.OK for outcome in outcomes) or not whole:
                    raise AssertionError(f"{fault} without Stop: {outcomes} whole={whole}")
            else:
                if any(outcome is not DownloadOutcome.FAILED for outcome in outcomes) or whole or os.path.isfile(dest):
                    raise AssertionError(f"{fault} without Stop: {outcomes} whole={whole}")
        else:
            for outcome in outcomes:
                if outcome is DownloadOutcome.CANCELLED:
                    continue
                if outcome is DownloadOutcome.OK and whole:
                    continue
                if outcome is DownloadOutcome.FAILED and not whole and fault in ("cut", "html"):
                    continue
                raise AssertionError(f"{fault} with Stop: {outcomes} whole={whole}")
        leftovers = [name for name in os.listdir(dest_dir) if name.endswith(".tmp") or name.startswith("writeragent_tts_")]
        if leftovers:
            raise AssertionError(f"temp files left: {leftovers}")
        if not whole and os.path.isfile(dest) and fault not in _DOWNLOAD_OK:
            raise AssertionError("partial dest file left behind")
    finally:
        cancel.cancel()
        close_server(server, thread)
        for name in os.listdir(dest_dir):
            try:
                os.remove(os.path.join(dest_dir, name))
            except OSError:
                pass
        os.rmdir(dest_dir)


def run_seed(seed: int) -> None:
    rng = random.Random(seed)
    whisper_fault = rng.choice(_WHISPER_FAULTS + ("novenv",))
    record_fault = rng.choice(_RECORD_FAULTS)
    download_fault = rng.choice(_DOWNLOAD_FAULTS)
    kill_mid = rng.random() < 0.3
    if kill_mid and whisper_fault != "novenv":
        whisper_fault = "hang"
    plan = {
        "engines": {"whisper": whisper_fault if whisper_fault != "novenv" else "work", "record": record_fault},
        "transcript": f"seed {seed} transcript",
        "default_fault": "work",
    }
    old_env = {key: os.environ.get(key) for key in ("TMPDIR", voicebox.RUN_ENV)}
    run, venv_dir, venv_python = _setup_run(str(seed), plan)
    error: BaseException | None = None
    try:
        with patch("plugin.audio.stt_service._TRANSCRIBE_TIMEOUT_SEC", 1.5):
            _whisper_case(venv_dir, whisper_fault, kill_mid=kill_mid)
            _record_case(venv_python, record_fault)
            stop_download = download_fault == "stall" or rng.random() < 0.3
            _download_case(download_fault, callers=rng.randint(1, 3), stop=stop_download)
        live = live_pids(voicebox.read_log(run), os.getpid())
        if live:
            raise AssertionError(f"processes left: {sorted(set(live))}")
    except BaseException as exc:
        error = exc
        raise
    finally:
        restore_env(old_env)
        finish_run(run, error)


def run_whisper_faults() -> None:
    plan = {"engines": {"whisper": "work"}, "transcript": "fixed text", "default_fault": "work"}
    old_env = {key: os.environ.get(key) for key in ("TMPDIR", voicebox.RUN_ENV)}
    run, venv_dir, _py = _setup_run("whisper", plan)
    error: BaseException | None = None
    try:
        with patch("plugin.audio.stt_service._TRANSCRIBE_TIMEOUT_SEC", 1.5):
            for fault in _WHISPER_FAULTS:
                plan["engines"]["whisper"] = fault
                with open(os.path.join(os.environ[voicebox.RUN_ENV], "plan.json"), "w", encoding="utf-8") as handle:
                    json.dump(plan, handle)
                _whisper_case(venv_dir, fault, kill_mid=False)
            _whisper_case(venv_dir, "novenv", kill_mid=False)
            plan["engines"]["whisper"] = "hang"
            with open(os.path.join(os.environ[voicebox.RUN_ENV], "plan.json"), "w", encoding="utf-8") as handle:
                json.dump(plan, handle)
            _whisper_case(venv_dir, "hang", kill_mid=True)
    except BaseException as exc:
        error = exc
        raise
    finally:
        restore_env(old_env)
        finish_run(run, error)


def run_record_fault(fault: str) -> None:
    plan = {"engines": {"whisper": "work", "record": fault}, "transcript": "fixed text", "default_fault": "work"}
    old_env = {key: os.environ.get(key) for key in ("TMPDIR", voicebox.RUN_ENV)}
    run, _venv, venv_python = _setup_run(fault, plan)
    error: BaseException | None = None
    try:
        _record_case(venv_python, fault)
    except BaseException as exc:
        error = exc
        raise
    finally:
        restore_env(old_env)
        finish_run(run, error)


def run_download_fault(fault: str, stop: bool) -> None:
    _download_case(fault, callers=2, stop=stop)


def test_speech_input_orders() -> None:
    run_jobs([(f"seed {seed}", snippet(_MODULE, "run_seed", seed)) for seed in range(_ORDERS)])


def test_whisper_each_fault() -> None:
    run_jobs([("whisper faults", snippet(_MODULE, "run_whisper_faults"))])


def test_speech_input_fixed_cases() -> None:
    jobs = [(f"record {fault}", snippet(_MODULE, "run_record_fault", fault)) for fault in _RECORD_FAULTS]
    for fault in _DOWNLOAD_FAULTS:
        jobs.append((f"download {fault}", snippet(_MODULE, "run_download_fault", fault, False)))
        jobs.append((f"download {fault} stop", snippet(_MODULE, "run_download_fault", fault, True)))
    run_jobs(jobs)
