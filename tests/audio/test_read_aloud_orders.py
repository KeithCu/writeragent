# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-aloud orders against pretend Kokoro, Piper, endpoint, players, and OS voices."""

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
from typing import Any
from unittest.mock import patch

import pytest

from plugin.audio import kokoro_pool
from plugin.audio import tts_service as tts
from plugin.audio.tts_service import is_speaking, speak_text_async, stop_speech
from plugin.framework import config as config_mod
from plugin.framework import config_schema
from plugin.framework.client.http_transport import LlmHttpTransport
from plugin.framework.config import save
from scripts.generate_manifest import load_sorted_modules
from tests.harness.fake_speech import voicebox
from tests.harness.order_runs import planted

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux PATH players and POSIX signals")

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_FAKE = os.path.join(_REPO, "tests", "harness", "fake_speech")
_FAULTS = (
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
_PLAY_FAULTS = ("work", "slow", "exit", "junk", "stop_midway")
_OS_FAULTS = ("work", "slow", "exit", "raise")
_ENDPOINT_FAULTS = ("work", "401", "429", "500", "reset", "cut", "empty", "json", "html")
_ENGINES = ("kokoro", "piper", "endpoint", "system")
_SEEDS = (1, 2, 3, 4, 5, 7)
_WORKERS = 4
_SYNTH_TIMEOUT = 2.5


def _split_sentences(text: str, ctx: Any = None) -> list[str]:
    parts: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in ".!?":
            piece = buf.strip()
            if piece:
                parts.append(piece)
            buf = ""
    tail = buf.strip()
    if tail:
        parts.append(tail)
    return parts or ([text.strip()] if text.strip() else [])


class _SpeechHandler(BaseHTTPRequestHandler):
    fault = "work"
    payload = b""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            body = {}
        text = str(body.get("input") or "")
        fault = type(self).fault
        sound = (voicebox.SOUND_MARK + "\n" + text + "\n").encode("utf-8")
        if fault == "401":
            self.send_error(401, "no")
            return
        if fault == "429":
            self.send_error(429, "slow")
            return
        if fault == "500":
            self.send_error(500, "boom")
            return
        if fault == "reset":
            self.connection.close()
            return
        if fault == "empty":
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if fault == "json":
            data = b'{"error":"nope"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if fault == "html":
            data = b"<html>nope</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if fault == "cut":
            # Advertise more bytes than are sent so a whole-body reader must reject the clip.
            # The bytes themselves are a valid pretend sound, so a reader that treats a short
            # body as complete would play the sentence.
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(sound) + 40))
            self.end_headers()
            self.wfile.write(sound)
            return
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(sound)))
        self.end_headers()
        self.wfile.write(sound)


def _start_server(fault: str) -> tuple[ThreadingHTTPServer, str]:
    handler = type("H", (_SpeechHandler,), {"fault": fault})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}"


def _write_models(cache: str, piper_voice: str) -> None:
    kokoro = os.path.join(cache, "kokoro")
    piper = os.path.join(cache, "piper")
    os.makedirs(kokoro, exist_ok=True)
    os.makedirs(piper, exist_ok=True)
    with open(os.path.join(kokoro, "kokoro-v1.0.onnx"), "wb") as handle:
        handle.write(b"onnx")
    with open(os.path.join(kokoro, "voices-v1.0.bin"), "wb") as handle:
        handle.write(b"voices")
    with open(os.path.join(piper, f"{piper_voice}.onnx"), "wb") as handle:
        handle.write(b"x" * 100_000)
    with open(os.path.join(piper, f"{piper_voice}.onnx.json"), "w", encoding="utf-8") as handle:
        handle.write('{"audio": {"sample_rate": 22050}}')


def _temp_speech_files() -> set[str]:
    root = tempfile.gettempdir()
    found: set[str] = set()
    try:
        names = os.listdir(root)
    except OSError:
        return found
    for name in names:
        if name.startswith("writeragent_speech_") or name.startswith("writeragent_tts_"):
            found.add(os.path.join(root, name))
    return found


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _shutdown_pool() -> None:
    # Clearing the venv makes get_kokoro_pool retire the warm child and drop the singleton.
    save({"scripting.python_venv_path": ""})
    kokoro_pool.get_kokoro_pool()


def _plan_for_seed(seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    missing_players = rng.random() < 0.15
    always_fail = rng.choice([None, "kokoro", "piper", "ffplay", "espeak"])
    engines: dict[str, Any] = {}
    for name in ("kokoro", "piper", "ffplay", "mpv", "pw-play", "mpg123", "espeak", "spd-say"):
        if always_fail == name:
            engines[name] = "exit"
        elif name in ("kokoro", "piper"):
            engines[name] = rng.choices(_FAULTS, weights=(10, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1), k=1)[0]
        elif name in ("espeak", "spd-say"):
            engines[name] = rng.choice(_OS_FAULTS)
        else:
            engines[name] = rng.choice(_PLAY_FAULTS)
    replies = []
    n_replies = rng.randint(2, 4)
    for ri in range(n_replies):
        n_sent = rng.randint(1, 4)
        sentences = [f"Seed {seed} reply {ri} line {i}." for i in range(n_sent)]
        replies.append(
            {
                "text": " ".join(sentences),
                "sentences": sentences,
                "engine": rng.choice(_ENGINES),
                "sentence_mode": rng.choice([True, False]),
                "end": rng.choice(["self", "stop", "next"]),
                "wait": rng.choice([0.0, 0.2, 0.5, 1.0]),
                "endpoint_fault": rng.choice(_ENDPOINT_FAULTS),
            }
        )
    if replies:
        replies[-1]["end"] = rng.choice(["self", "stop"])
    return {
        "engines": engines,
        "play_sec": 0.25,
        "missing_players": missing_players,
        "replies": replies,
        "default_fault": "work",
    }


def _isolate_config(run: str) -> None:
    # Subprocess orders skip pytest's session fixture that fills MODULES when
    # plugin/_manifest.py has not been generated.
    if not config_schema.MODULES:
        config_schema.set_manifest_modules(load_sorted_modules())
    os.environ["WRITERAGENT_KEYSTORE"] = "0"
    config_mod.reset_config_for_tests()
    config_mod._resolved_config_path = os.path.join(run, "writeragent.json")


def run_seed(seed: int) -> None:
    plan = _plan_for_seed(seed)
    run = tempfile.mkdtemp(prefix=f"wa-speech-{seed}-")
    cache = os.path.join(run, "cache")
    bin_dir = os.path.join(run, "bin")
    venv_dir = os.path.join(run, "venv")
    piper_voice = "en_US-lessac-medium"
    os.makedirs(cache, exist_ok=True)
    with open(os.path.join(run, "plan.json"), "w", encoding="utf-8") as handle:
        json.dump(plan, handle)
    voicebox.make_fake_venv(venv_dir, sys.executable)
    voicebox.write_player_scripts(bin_dir, sys.executable, run)
    if plan["missing_players"]:
        for name in ("ffplay", "mpv", "pw-play", "mpg123"):
            path = os.path.join(bin_dir, name)
            if os.path.isfile(path):
                os.remove(path)
    _write_models(cache, piper_voice)
    _isolate_config(run)

    old_env = {key: os.environ.get(key) for key in ("PATH", "TMPDIR", "XDG_CACHE_HOME", "KOKORO_MODEL_PATH", "KOKORO_VOICES_PATH", voicebox.RUN_ENV)}
    os.environ[voicebox.RUN_ENV] = run
    os.environ["PATH"] = bin_dir
    os.environ["TMPDIR"] = run
    tempfile.tempdir = run
    os.environ["XDG_CACHE_HOME"] = cache
    os.environ["KOKORO_MODEL_PATH"] = os.path.join(cache, "kokoro", "kokoro-v1.0.onnx")
    os.environ["KOKORO_VOICES_PATH"] = os.path.join(cache, "kokoro", "voices-v1.0.bin")

    before_temps = _temp_speech_files()
    servers: list[ThreadingHTTPServer] = []
    try:
        with patch("plugin.audio.tts_service._synth_timeout", return_value=_SYNTH_TIMEOUT), patch(
            "plugin.audio.tts_service.sentences_for_speech", side_effect=_split_sentences
        ):
            for ri, reply in enumerate(plan["replies"]):
                server, url = _start_server(str(reply["endpoint_fault"]))
                servers.append(server)
                save(
                    {
                        "scripting.python_venv_path": venv_dir,
                        "audio.tts_enabled": True,
                        "audio.tts_provider": reply["engine"],
                        "audio.tts_sentence_mode": bool(reply["sentence_mode"] and reply["engine"] in ("kokoro", "piper")),
                        "audio.tts_voice_kokoro": "af_sky",
                        "audio.tts_voice_piper": piper_voice,
                        "endpoint": url,
                    }
                )
                pool = kokoro_pool.get_kokoro_pool()
                if pool is not None:
                    pool.job_timeout_sec = _SYNTH_TIMEOUT

                statuses: list[str] = []
                done = threading.Event()
                completes = {"n": 0}

                def on_status(text: str, bucket: list[str] = statuses) -> None:
                    bucket.append(text)

                def on_complete(flag: dict[str, int] = completes, ev: threading.Event = done) -> None:
                    flag["n"] += 1
                    ev.set()

                t0 = time.monotonic()
                speak_text_async(
                    reply["text"],
                    on_complete=on_complete,
                    on_status=on_status,
                    ctx=object(),
                    provider=reply["engine"],
                    enabled=True,
                )
                held = time.monotonic() - t0
                if held >= 0.15:
                    raise AssertionError(f"speak_text_async held the caller for {held:.3f}s")

                wait = float(reply["wait"])
                if wait:
                    time.sleep(wait)
                ending = reply["end"]
                prefix = f"Seed {seed} reply {ri}"
                sentence_mode = bool(reply["sentence_mode"] and reply["engine"] in ("kokoro", "piper"))
                expected = reply["sentences"] if sentence_mode else [reply["text"]]
                if ending == "stop":
                    t1 = time.monotonic()
                    stop_speech()
                    stop_held = time.monotonic() - t1
                    if stop_held >= 0.15:
                        raise AssertionError(f"stop_speech held the caller for {stop_held:.3f}s")
                    if not done.wait(5.0):
                        raise AssertionError("on_complete did not run after Stop")
                    stop_at = time.time()
                    time.sleep(0.3)
                    late = [
                        row
                        for row in voicebox.read_log(run)
                        if row.get("event") == "hear_end" and float(row.get("t") or 0) > stop_at
                    ]
                    if late:
                        raise AssertionError(f"heard after Stop: {late}")
                    if completes["n"] != 1:
                        raise AssertionError(f"on_complete ran {completes['n']} times")
                elif ending == "next":
                    # The following speak_text_async stops this reply.
                    pass
                else:
                    if not done.wait(12.0):
                        raise AssertionError("reply did not finish on its own")
                    if completes["n"] != 1:
                        raise AssertionError(f"on_complete ran {completes['n']} times")
                    mine = [name for name in voicebox.heard_names(run) if name.startswith(prefix) or name == reply["text"]]
                    if mine:
                        if mine != expected:
                            raise AssertionError(f"heard {mine!r}, expected {expected!r}")
                    else:
                        if len(statuses) != 1:
                            raise AssertionError(f"expected one message when silent, got {statuses!r}")
                    if reply["engine"] in ("kokoro", "piper"):
                        fallback = [s for s in statuses if "using OS speech" in s]
                        heard_os = any(name.startswith(prefix) or name == reply["text"] for name in voicebox.heard_names(run)) and any(
                            row.get("player") in ("espeak", "spd-say") and row.get("event") == "hear_end" and prefix in str(row.get("name") or "")
                            for row in voicebox.read_log(run)
                        )
                        if heard_os and len(fallback) != 1:
                            raise AssertionError(f"system fallback messages: {fallback!r} statuses={statuses!r}")

            stop_speech()
            _shutdown_pool()
            deadline = time.monotonic() + 3.0
            while is_speaking() and time.monotonic() < deadline:
                time.sleep(0.05)
            if is_speaking():
                raise AssertionError("is_speaking() stayed true")
            leftover = _temp_speech_files() - before_temps
            wait_temps = time.monotonic() + 3.0
            while leftover and time.monotonic() < wait_temps:
                time.sleep(0.05)
                leftover = _temp_speech_files() - before_temps
            if leftover:
                raise AssertionError(f"temp files left: {sorted(leftover)}")
            live = []
            for row in voicebox.read_log(run):
                pid = int(row.get("pid") or 0)
                if pid and pid != os.getpid() and _pid_alive(pid):
                    live.append(pid)
            if live:
                raise AssertionError(f"processes left: {sorted(set(live))}")
    finally:
        stop_speech()
        _shutdown_pool()
        for server in servers:
            server.shutdown()
        tempfile.tempdir = None
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _run_orders_in_processes(seeds: tuple[int, ...] | range) -> None:
    pending = list(seeds)
    running: list[tuple[int, subprocess.Popen[str]]] = []
    failures: list[str] = []

    def _spawn(seed: int) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.Popen(
            [sys.executable, "-c", f"from tests.audio.test_read_aloud_orders import run_seed; run_seed({seed})"],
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


def test_read_aloud_orders() -> None:
    _run_orders_in_processes(_SEEDS)


def test_planted_play_audio_file_plays_twice() -> None:
    with planted(
        tts,
        "_play_audio_file",
        "                return True\n",
        "                _play_audio_file(file_path, cancel, rate)\n                return True\n",
    ):
        caught = False
        for seed in range(12):
            try:
                run_seed(seed)
            except AssertionError:
                caught = True
                break
        if not caught:
            raise AssertionError("playing each file twice was not noticed")


def test_planted_signal_stop_proc_does_not_kill() -> None:
    with planted(tts, "_signal_stop_proc", "        proc.kill()\n", "        pass\n"):
        caught = False
        for seed in range(12):
            try:
                run_seed(seed)
            except AssertionError:
                caught = True
                break
        if not caught:
            raise AssertionError("Stop that does not kill was not noticed")


def test_planted_run_synth_to_temp_leaves_failed_file() -> None:
    with planted(
        tts,
        "_run_synth_to_temp",
        "        if not ok:\n            _release_temp(tmp_wav)\n",
        "        if not ok:\n            pass\n",
    ):
        caught = False
        for seed in range(16):
            try:
                run_seed(seed)
            except AssertionError:
                caught = True
                break
        if not caught:
            raise AssertionError("a failed synth file left behind was not noticed")


def _player_heard(run: str) -> list[str]:
    names: list[str] = []
    open_name: str | None = None
    players = {"ffplay", "mpv", "pw-play", "mpg123"}
    for row in voicebox.read_log(run):
        if row.get("player") not in players:
            continue
        if row.get("event") == "hear_start":
            open_name = str(row.get("name") or "")
        elif row.get("event") == "hear_end" and open_name is not None:
            names.append(open_name)
            open_name = None
        elif row.get("event") == "hear_cut":
            open_name = None
    return names


def _cut_reply_case() -> None:
    """A speech body shorter than Content-Length must not be played as a clip."""
    run = tempfile.mkdtemp(prefix="wa-speech-cut-")
    bin_dir = os.path.join(run, "bin")
    old_path = os.environ.get("PATH", "")
    old_run = os.environ.get(voicebox.RUN_ENV)
    os.environ[voicebox.RUN_ENV] = run
    with open(os.path.join(run, "plan.json"), "w", encoding="utf-8") as handle:
        json.dump({"engines": {}, "play_sec": 0.05, "default_fault": "work"}, handle)
    voicebox.write_player_scripts(bin_dir, sys.executable, run)
    os.environ["PATH"] = bin_dir
    _isolate_config(run)
    server, url = _start_server("cut")
    try:
        save({"endpoint": url, "audio.tts_enabled": True, "audio.tts_provider": "endpoint"})
        done = threading.Event()
        speak_text_async("Cut reply.", on_complete=done.set, provider="endpoint", enabled=True)
        if not done.wait(8.0):
            raise AssertionError("cut reply did not finish")
        heard = _player_heard(run)
        if heard:
            raise AssertionError(f"cut reply was heard as whole: {heard}")
    finally:
        stop_speech()
        _shutdown_pool()
        server.shutdown()
        os.environ["PATH"] = old_path
        if old_run is None:
            os.environ.pop(voicebox.RUN_ENV, None)
        else:
            os.environ[voicebox.RUN_ENV] = old_run


def test_cut_endpoint_reply_is_not_whole() -> None:
    _cut_reply_case()


def test_planted_read_bounded_response_keeps_cut_reply() -> None:
    with planted(
        LlmHttpTransport,
        "_read_bounded_response",
        "    if response.length:\n        raise http.client.IncompleteRead(b\"\".join(chunks), response.length)\n",
        "    if False and response.length:\n        raise http.client.IncompleteRead(b\"\".join(chunks), response.length)\n",
    ):
        try:
            _cut_reply_case()
        except AssertionError:
            return
        raise AssertionError("a cut reply treated as whole was not noticed")
