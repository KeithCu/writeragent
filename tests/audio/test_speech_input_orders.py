# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Speech-input orders: Whisper faults, pretend recording, and model downloads."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import random
import subprocess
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
from plugin.framework import config as config_mod
from plugin.framework import config_schema
from plugin.framework.config import save
from plugin.framework.errors import ConfigError
from plugin.framework.send_cancellation import SendCancellation
from scripts.generate_manifest import load_sorted_modules
from tests.harness.fake_speech import voicebox

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux venv layout and POSIX process checks")

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_ORDERS = 6
_WORKERS = 4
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
)
_WHISPER_OK = frozenset({"work", "slow", "stderr", "junk"})
_RECORD_FAULTS = ("work", "noportaudio", "nodevice", "slow_open", "unplugged", "crash", "slow_stop")
_DOWNLOAD_FAULTS = ("work", "cut", "stall", "drip", "fail_once", "html")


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
                time.sleep(0.15)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _start_download_server(fault: str) -> tuple[ThreadingHTTPServer, str, type]:
    handler = type("H", (_DownloadHandler,), {"fault": fault, "hits": 0})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}/model.bin", handler


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _write_wav(path: str) -> None:
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * 1600)


def _setup_run(seed: int, plan: dict[str, Any]) -> tuple[str, str, str]:
    run = tempfile.mkdtemp(prefix=f"wa-speech-in-{seed}-")
    venv_dir = os.path.join(run, "venv")
    with open(os.path.join(run, "plan.json"), "w", encoding="utf-8") as handle:
        json.dump(plan, handle)
    venv_python = voicebox.make_fake_venv(venv_dir, sys.executable)
    os.environ[voicebox.RUN_ENV] = run
    os.environ["TMPDIR"] = run
    tempfile.tempdir = run
    # Subprocess orders skip pytest's session fixture that fills MODULES when
    # plugin/_manifest.py has not been generated.
    if not config_schema.MODULES:
        config_schema.set_manifest_modules(load_sorted_modules())
    os.environ["WRITERAGENT_KEYSTORE"] = "0"
    config_mod.reset_config_for_tests()
    config_mod._resolved_config_path = os.path.join(run, "writeragent.json")
    return run, venv_dir, venv_python


def _whisper_case(venv_dir: str, fault: str, kill_mid: bool) -> None:
    fd, wav = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    _write_wav(wav)
    try:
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
            if kill_mid and spawned:
                spawned[0].kill_tree()
            worker.join(timeout=6.0)
            if worker.is_alive():
                raise AssertionError("whisper did not finish after kill/hang")
            if fault in _WHISPER_OK and not kill_mid:
                if not result:
                    raise AssertionError(f"expected transcript, got {error}")
            else:
                if result and fault not in _WHISPER_OK:
                    raise AssertionError(f"fault {fault} returned text {result}")
                if error and not isinstance(error[0], ConfigError):
                    raise AssertionError(f"expected ConfigError, got {error[0]!r}")
                if error and not str(error[0]).strip():
                    raise AssertionError("ConfigError had an empty message")
            if spawned and spawned[0].popen is not None and spawned[0].popen.poll() is None:
                raise AssertionError("whisper process still running")
            return

        try:
            text = transcribe(wav, on_spawn=on_spawn)
        except ConfigError as exc:
            if fault in _WHISPER_OK:
                raise AssertionError(f"working whisper failed: {exc}") from exc
            if not str(exc).strip():
                raise AssertionError("ConfigError had an empty message")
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
    errors: list[str] = []
    try:
        rec = spawn_recording_process(venv_python, out)
        try:
            rec.wait_ready(timeout_sec=3.0)
        except RuntimeError as exc:
            errors.append(str(exc))
            rec.terminate()
            if rec.popen.poll() is None:
                raise AssertionError("recorder still running after start error")
            if fault == "work":
                raise AssertionError(f"good take failed to start: {exc}") from exc
            if len(errors) != 1:
                raise AssertionError(f"expected one error, got {errors}")
            return
        rec.start_monitor(on_auto_stopped=lambda _path: None, on_error=errors.append)
        time.sleep(0.25)
        rec.signal_stop()
        try:
            path = rec.finish(timeout_sec=3.0)
        except RuntimeError as exc:
            errors.append(str(exc))
            if rec.popen.poll() is None:
                raise AssertionError("recorder still running after finish error")
            if fault == "work":
                raise AssertionError(f"good take failed: {exc}") from exc
            return
        if rec.popen.poll() is None:
            raise AssertionError("recorder still running after finish")
        if fault in ("work", "slow_open", "slow_stop"):
            with wave.open(path, "rb") as handle:
                if handle.getnchannels() != 1 or handle.getframerate() != 16000:
                    raise AssertionError("WAV header is not readable mono 16 kHz")
                handle.readframes(1)
            return
        if not errors:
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
    server, url, _handler = _start_download_server(fault)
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
        for thread in threads:
            thread.start()
        if stop:
            time.sleep(0.1)
            t0 = time.monotonic()
            cancel.cancel()
            for thread in threads:
                thread.join(timeout=0.6)
            held = time.monotonic() - t0
            if any(thread.is_alive() for thread in threads):
                raise AssertionError("download Stop did not finish within 0.6s")
            if held > 0.6:
                raise AssertionError(f"Stop held {held:.3f}s")
        else:
            for thread in threads:
                thread.join(timeout=6.0)
            if any(thread.is_alive() for thread in threads):
                raise AssertionError("download callers did not finish")
        if errors:
            raise AssertionError(f"download raised {errors}")
        whole = False
        if os.path.isfile(dest):
            with open(dest, "rb") as handle:
                whole = handle.read() == _DownloadHandler.payload
        if any(outcome is DownloadOutcome.OK for outcome in outcomes) and not whole:
            raise AssertionError("OK without the whole file")
        if whole and not any(outcome is DownloadOutcome.OK for outcome in outcomes) and not stop:
            if fault in ("work", "fail_once"):
                raise AssertionError(f"whole file without OK: {outcomes}")
        leftovers = [name for name in os.listdir(dest_dir) if name.endswith(".tmp") or name.startswith("writeragent_tts_")]
        if leftovers:
            raise AssertionError(f"temp files left: {leftovers}")
        if not whole and os.path.isfile(dest) and fault not in ("work", "fail_once"):
            raise AssertionError("partial dest file left behind")
    finally:
        cancel.cancel()
        server.shutdown()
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
    plan = {
        "engines": {"whisper": whisper_fault if whisper_fault != "novenv" else "work", "record": record_fault},
        "transcript": f"seed {seed} transcript",
        "default_fault": "work",
    }
    run, venv_dir, venv_python = _setup_run(seed, plan)
    with patch("plugin.audio.stt_service._TRANSCRIBE_TIMEOUT_SEC", 1.5), patch(
        "plugin.audio.recorder_service._RECORDING_READY_TIMEOUT_SEC", 3.0
    ), patch("plugin.audio.recorder_service._RECORDING_STOP_TIMEOUT_SEC", 3.0):
        _whisper_case(venv_dir, whisper_fault, kill_mid=rng.random() < 0.3)
        _record_case(venv_python, record_fault)
        _download_case(download_fault, callers=rng.randint(1, 3), stop=download_fault in ("stall", "drip") or rng.random() < 0.3)
    live = []
    for row in voicebox.read_log(run):
        pid = int(row.get("pid") or 0)
        if pid and pid != os.getpid() and _pid_alive(pid):
            live.append(pid)
    if live:
        raise AssertionError(f"processes left: {sorted(set(live))}")


def _run_orders_in_processes() -> None:
    pending = list(range(_ORDERS))
    running: list[tuple[int, subprocess.Popen[str]]] = []
    failures: list[str] = []

    def _spawn(seed: int) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.Popen(
            [sys.executable, "-c", f"from tests.audio.test_speech_input_orders import run_seed; run_seed({seed})"],
            cwd=_REPO,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    while pending or running:
        while pending and len(running) < _WORKERS:
            seed = pending.pop(0)
            running.append((seed, _spawn(seed)))
        still: list[tuple[int, subprocess.Popen[str]]] = []
        for seed, proc in running:
            rc = proc.poll()
            if rc is None:
                still.append((seed, proc))
                continue
            out, err = proc.communicate()
            if rc != 0:
                failures.append(f"seed {seed} exited {rc}\n{out}\n{err}")
        running = still
        if running:
            time.sleep(0.05)
    if failures:
        raise AssertionError("\n\n".join(failures))


def test_speech_input_orders() -> None:
    _run_orders_in_processes()


def test_whisper_each_fault() -> None:
    plan = {"engines": {"whisper": "work"}, "transcript": "fixed text", "default_fault": "work"}
    _run, venv_dir, _py = _setup_run(99, plan)
    with patch("plugin.audio.stt_service._TRANSCRIBE_TIMEOUT_SEC", 1.5):
        for fault in _WHISPER_FAULTS:
            plan["engines"]["whisper"] = fault
            with open(os.path.join(os.environ[voicebox.RUN_ENV], "plan.json"), "w", encoding="utf-8") as handle:
                json.dump(plan, handle)
            counts = os.path.join(os.environ[voicebox.RUN_ENV], "counts.json")
            if os.path.isfile(counts):
                os.remove(counts)
            _whisper_case(venv_dir, fault, kill_mid=False)
        _whisper_case(venv_dir, "novenv", kill_mid=False)
        plan["engines"]["whisper"] = "hang"
        with open(os.path.join(os.environ[voicebox.RUN_ENV], "plan.json"), "w", encoding="utf-8") as handle:
            json.dump(plan, handle)
        _whisper_case(venv_dir, "hang", kill_mid=True)
