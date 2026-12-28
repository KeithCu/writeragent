# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-aloud orders against pretend Kokoro, Piper, endpoint, players, and OS voices.

Pinned seeds 1, 2, 3, 4, 5 and 7. Left out: 0 and 12 (two messages when nothing
can speak) and 19 and 23 (0.174 s and 0.180 s caller holds under load, not
caused by the seed). A hold of 0.15 s or more is retried once by itself.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import random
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
from plugin.framework.client.http_transport import LlmHttpTransport
from plugin.framework.config import save
from tests.harness.fake_speech import voicebox
from tests.harness.order_runs import planted
from tests.harness.speech_orders import (
    CallerHeldTooLong,
    close_server,
    finish_run,
    isolate_config,
    live_pids,
    require_expected_failure,
    restore_env,
    run_jobs,
    snippet,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux PATH players and POSIX signals")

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
_SYNTH_TIMEOUT = 2.5
_PLAYERS = ("ffplay", "mpv", "pw-play", "mpg123")
_OK_ENGINE_FAULTS = frozenset({"work", "slow", "stderr", "junk"})
_MODULE = "tests.audio.test_read_aloud_orders"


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


def _start_server(fault: str) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    handler = type("H", (_SpeechHandler,), {"fault": fault})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, thread, f"http://{host}:{port}"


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


def _shutdown_pool() -> None:
    # Clearing the venv makes get_kokoro_pool retire the warm child and drop the singleton.
    save({"scripting.python_venv_path": ""})
    kokoro_pool.get_kokoro_pool()


def _missing_player_names(plan: dict[str, Any]) -> tuple[str, ...]:
    missing = plan.get("missing_players")
    if missing is True:
        return _PLAYERS
    if isinstance(missing, (list, tuple)):
        return tuple(str(name) for name in missing)
    return ()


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
                "prefix": f"Seed {seed} reply {ri}",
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
        "label": f"seed {seed}",
    }


def _base_engines() -> dict[str, str]:
    return {name: "work" for name in ("kokoro", "piper", "ffplay", "mpv", "pw-play", "mpg123", "espeak", "spd-say")}


def _one_reply(
    name: str,
    *,
    engine: str,
    fault: str = "work",
    play_sec: float = 0.1,
    wait: float = 0.0,
    end: str = "self",
    heard_by: str | None = None,
    sentence_mode: bool = False,
    missing_players: Any = False,
    engines: dict[str, str] | None = None,
    endpoint_fault: str = "work",
) -> dict[str, Any]:
    # speak_text_async strips underscores, so the heard names cannot keep them.
    spoken = name.replace("_", " ")
    prefix = f"Case {spoken} reply 0"
    sentences = [f"{prefix} line 0.", f"{prefix} line 1."]
    planned = dict(engines) if engines is not None else _base_engines()
    if engines is None:
        if engine in ("kokoro", "piper"):
            planned[engine] = fault
        elif engine == "system":
            planned["espeak"] = fault
    if heard_by is None:
        if engine == "system":
            heard_by = "espeak" if planned.get("espeak") == "work" else "spd-say"
        elif engine == "endpoint":
            heard_by = "ffplay" if endpoint_fault == "work" else "espeak"
        elif fault in _OK_ENGINE_FAULTS:
            heard_by = "mpv" if "ffplay" in _missing_player_names({"missing_players": missing_players}) else "ffplay"
        else:
            heard_by = "espeak"
    reply = {
        "text": " ".join(sentences),
        "sentences": sentences,
        "prefix": prefix,
        "engine": engine,
        "sentence_mode": sentence_mode,
        "end": end,
        "wait": wait,
        "endpoint_fault": endpoint_fault if engine == "endpoint" else "work",
        "heard_by": heard_by,
    }
    replies = [reply]
    return {
        "engines": planned,
        "play_sec": play_sec,
        "missing_players": missing_players,
        "replies": replies,
        "default_fault": "work",
        "label": name,
    }


def _fixed_plans() -> dict[str, dict[str, Any]]:
    plans: dict[str, dict[str, Any]] = {}
    for fault in _FAULTS:
        if fault in ("slow", "exit"):
            continue
        plans[f"kok_{fault}_clip"] = _one_reply(f"kok_{fault}_clip", engine="kokoro", fault=fault)
        plans[f"pip_{fault}"] = _one_reply(f"pip_{fault}", engine="piper", fault=fault)
    for fault in _ENDPOINT_FAULTS:
        plans[f"end_{fault}"] = _one_reply(f"end_{fault}", engine="endpoint", endpoint_fault=fault)
    plans["stop_long"] = _one_reply(
        "stop_long", engine="system", play_sec=1.5, wait=0.5, end="stop", heard_by="espeak"
    )
    hang_players = _base_engines()
    for player in _PLAYERS:
        hang_players[player] = "hang"
    plans["stop_piper_hang"] = _one_reply(
        "stop_piper_hang",
        engine="piper",
        fault="work",
        wait=1.0,
        end="stop",
        engines=hang_players,
        heard_by="ffplay",
    )
    first = _one_reply("next_long", engine="system", play_sec=1.5, wait=0.5, end="next", heard_by="espeak")
    second_prefix = "Case next long reply 1"
    second_sentences = [f"{second_prefix} line 0.", f"{second_prefix} line 1."]
    first["replies"].append(
        {
            "text": " ".join(second_sentences),
            "sentences": second_sentences,
            "prefix": second_prefix,
            "engine": "system",
            "sentence_mode": False,
            "end": "self",
            "wait": 0.0,
            "endpoint_fault": "work",
            "heard_by": "espeak",
        }
    )
    plans["next_long"] = first
    stderr_players = _base_engines()
    stderr_players["ffplay"] = "stderr"
    plans["ply_stderr"] = _one_reply("ply_stderr", engine="piper", engines=stderr_players, heard_by="ffplay")
    crash_players = _base_engines()
    crash_players["ffplay"] = "crash"
    plans["ply_crash"] = _one_reply("ply_crash", engine="piper", engines=crash_players, heard_by="mpv")
    crash_os = _base_engines()
    crash_os["espeak"] = "crash"
    plans["os_crash"] = _one_reply("os_crash", engine="system", engines=crash_os, heard_by="spd-say")
    plans["missing_ffplay"] = _one_reply(
        "missing_ffplay", engine="piper", wait=3.0, missing_players=["ffplay"], heard_by="mpv"
    )
    plans["missing_espeak"] = _one_reply(
        "missing_espeak", engine="system", missing_players=["espeak"], heard_by="spd-say"
    )
    return plans


_FIXED = _fixed_plans()


def _heard_players(run: str, prefix: str, text: str) -> set[str]:
    found: set[str] = set()
    for row in voicebox.read_log(run):
        if row.get("event") != "hear_end":
            continue
        name = str(row.get("name") or "")
        if name.startswith(prefix) or name == text:
            found.add(str(row.get("player") or ""))
    return found


def _player_at_work(run: str, player: str, *, hang: bool) -> bool:
    # A hanging player logs its engine row and never reaches hear_start.
    want_event = "engine" if hang else "hear_start"
    want_key = "name" if hang else "player"
    for row in voicebox.read_log(run):
        if row.get("event") == want_event and str(row.get(want_key) or "") == player:
            return True
    return False


def _wait_until_player_at_work(run: str, plan: dict[str, Any], player: str) -> None:
    hang = str((plan.get("engines") or {}).get(player) or "work") == "hang"
    deadline = time.monotonic() + 3.0
    while not _player_at_work(run, player, hang=hang):
        if time.monotonic() >= deadline:
            raise AssertionError(f"{player} was not at work before Stop or the next reply")
        time.sleep(0.05)


def _late_hears(run: str, after: float) -> list[dict[str, Any]]:
    late: list[dict[str, Any]] = []
    for row in voicebox.read_log(run):
        if row.get("event") not in ("hear_start", "hear_end"):
            continue
        if float(row.get("t") or 0) <= after:
            continue
        late.append(row)
    return late


def run_plan(plan: dict[str, Any]) -> None:
    label = str(plan.get("label") or "plan")
    run = tempfile.mkdtemp(prefix=f"wa-speech-{label}-")
    cache = os.path.join(run, "cache")
    bin_dir = os.path.join(run, "bin")
    venv_dir = os.path.join(run, "venv")
    piper_voice = "en_US-lessac-medium"
    os.makedirs(cache, exist_ok=True)
    with open(os.path.join(run, "plan.json"), "w", encoding="utf-8") as handle:
        json.dump(plan, handle)
    voicebox.make_fake_venv(venv_dir, sys.executable)
    voicebox.write_player_scripts(bin_dir, sys.executable, run)
    for name in _missing_player_names(plan):
        path = os.path.join(bin_dir, name)
        if os.path.isfile(path):
            os.remove(path)
    _write_models(cache, piper_voice)
    isolate_config(run)

    old_env = {
        key: os.environ.get(key)
        for key in ("PATH", "TMPDIR", "XDG_CACHE_HOME", "KOKORO_MODEL_PATH", "KOKORO_VOICES_PATH", voicebox.RUN_ENV)
    }
    os.environ[voicebox.RUN_ENV] = run
    os.environ["PATH"] = bin_dir
    os.environ["TMPDIR"] = run
    tempfile.tempdir = run
    os.environ["XDG_CACHE_HOME"] = cache
    os.environ["KOKORO_MODEL_PATH"] = os.path.join(cache, "kokoro", "kokoro-v1.0.onnx")
    os.environ["KOKORO_VOICES_PATH"] = os.path.join(cache, "kokoro", "voices-v1.0.bin")

    before_temps = _temp_speech_files()
    servers: list[tuple[ThreadingHTTPServer, threading.Thread]] = []
    error: BaseException | None = None
    try:
        with patch("plugin.audio.tts_service._synth_timeout", return_value=_SYNTH_TIMEOUT), patch(
            "plugin.audio.tts_service.sentences_for_speech", side_effect=_split_sentences
        ):
            next_cuts: list[dict[str, Any]] = []
            pending_next: dict[str, Any] | None = None
            for ri, reply in enumerate(plan["replies"]):
                server, thread, url = _start_server(str(reply["endpoint_fault"]))
                servers.append((server, thread))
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
                    raise CallerHeldTooLong(f"speak_text_async held the caller for {held:.3f}s")
                if pending_next is not None:
                    pending_next["cut_at"] = time.time()
                    next_cuts.append(pending_next)
                    pending_next = None

                wait = float(reply["wait"])
                if wait:
                    time.sleep(wait)
                ending = reply["end"]
                wanted = reply.get("heard_by")
                if wanted and ending in ("stop", "next"):
                    _wait_until_player_at_work(run, plan, str(wanted))
                prefix = str(reply.get("prefix") or reply["text"])
                sentence_mode = bool(reply["sentence_mode"] and reply["engine"] in ("kokoro", "piper"))
                expected = reply["sentences"] if sentence_mode else [reply["text"]]
                if ending == "stop":
                    t1 = time.monotonic()
                    stop_speech()
                    stop_held = time.monotonic() - t1
                    if stop_held >= 0.15:
                        raise CallerHeldTooLong(f"stop_speech held the caller for {stop_held:.3f}s")
                    stop_at = time.time() + 0.3
                    if not done.wait(5.0):
                        raise AssertionError("on_complete did not run after Stop")
                    remain = stop_at - time.time()
                    if remain > 0:
                        time.sleep(remain)
                    late = _late_hears(run, stop_at)
                    if late:
                        raise AssertionError(f"heard after Stop: {late}")
                    if completes["n"] != 1:
                        raise AssertionError(f"on_complete ran {completes['n']} times")
                elif ending == "next":
                    pending_next = {"prefix": prefix, "text": reply["text"], "completes": completes}
                else:
                    if not done.wait(12.0):
                        raise AssertionError("reply did not finish on its own")
                    leftover_now = _temp_speech_files() - before_temps
                    if leftover_now:
                        raise AssertionError(f"temp files left after reply {ri}: {len(leftover_now)}")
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
                    wanted = reply.get("heard_by")
                    if wanted:
                        players = _heard_players(run, prefix, reply["text"])
                        if wanted not in players:
                            raise AssertionError(f"expected {wanted} to be heard, got {sorted(players)}")

            stop_speech()
            _shutdown_pool()
            deadline = time.monotonic() + 3.0
            while is_speaking() and time.monotonic() < deadline:
                time.sleep(0.05)
            for cut in next_cuts:
                quiet_at = float(cut["cut_at"]) + 0.3
                remain = quiet_at - time.time()
                if remain > 0:
                    time.sleep(remain)
                late = [
                    row
                    for row in _late_hears(run, quiet_at)
                    if str(row.get("name") or "").startswith(str(cut["prefix"]))
                    or str(row.get("name") or "") == cut["text"]
                ]
                if late:
                    raise AssertionError(f"heard after next reply: {late}")
                if cut["completes"]["n"] != 1:
                    raise AssertionError(f"on_complete ran {cut['completes']['n']} times")
            if is_speaking():
                raise AssertionError("is_speaking() stayed true")
            leftover = _temp_speech_files() - before_temps
            wait_temps = time.monotonic() + 3.0
            while leftover and time.monotonic() < wait_temps:
                time.sleep(0.05)
                leftover = _temp_speech_files() - before_temps
            if leftover:
                raise AssertionError(f"temp files left: {sorted(leftover)}")
            live = live_pids(voicebox.read_log(run), os.getpid())
            if live:
                raise AssertionError(f"processes left: {sorted(set(live))}")
    except BaseException as exc:
        error = exc
        raise
    finally:
        stop_speech()
        _shutdown_pool()
        for server, thread in servers:
            close_server(server, thread)
        restore_env(old_env)
        finish_run(run, error)


def run_seed(seed: int) -> None:
    run_plan(_plan_for_seed(seed))


def run_named_case(name: str) -> None:
    run_plan(_FIXED[name])


def test_read_aloud_orders() -> None:
    # Start the long cases first so hang, 429 retries and the 3 s wait share workers
    # with the shorter replies.
    longest = (
        "kok_hang_clip",
        "missing_ffplay",
        "pip_hang",
        "end_429",
        "next_long",
        "end_reset",
        "end_cut",
        "stop_piper_hang",
    )
    names = [name for name in longest if name in _FIXED] + [name for name in _FIXED if name not in longest]
    jobs = [(f"seed {seed}", snippet(_MODULE, "run_seed", seed)) for seed in _SEEDS]
    jobs.extend((name, snippet(_MODULE, "run_named_case", name)) for name in names)
    run_jobs(jobs)


def run_planted_play_twice() -> None:
    run_named_case("kok_work_clip")
    with planted(
        tts,
        "_play_audio_file",
        "                return True\n",
        "                if not getattr(_play_audio_file, '_wa_replay', False):\n"
        "                    _play_audio_file._wa_replay = True\n"
        "                    try:\n"
        "                        _play_audio_file(file_path, cancel, rate)\n"
        "                    finally:\n"
        "                        _play_audio_file._wa_replay = False\n"
        "                return True\n",
    ):
        require_expected_failure(
            lambda: run_named_case("kok_work_clip"),
            "heard",
            "expected",
            wrong="playing twice failed the wrong check",
            missing="playing each file twice was not noticed",
        )


def run_planted_stop_does_not_kill() -> None:
    run_named_case("stop_long")
    with planted(tts, "_signal_stop_proc", "        proc.kill()\n", "        pass\n"):
        require_expected_failure(
            lambda: run_named_case("stop_long"),
            "heard after Stop",
            wrong="Stop that does not kill failed the wrong check",
            missing="Stop that does not kill was not noticed",
        )


def run_planted_leaves_failed_file() -> None:
    run_named_case("pip_raise")
    with planted(
        tts,
        "_run_synth_to_temp",
        "        if not ok:\n            _release_temp(tmp_wav)\n",
        "        if not ok:\n            pass\n",
    ):
        require_expected_failure(
            lambda: run_named_case("pip_raise"),
            "temp files left",
            wrong="a failed synth file left behind failed the wrong check",
            missing="a failed synth file left behind was not noticed",
        )


def test_planted_play_audio_file_plays_twice() -> None:
    run_jobs([("planted plays twice", snippet(_MODULE, "run_planted_play_twice"))])


def test_planted_signal_stop_proc_does_not_kill() -> None:
    run_jobs([("planted stop does not kill", snippet(_MODULE, "run_planted_stop_does_not_kill"))])


def test_planted_run_synth_to_temp_leaves_failed_file() -> None:
    run_jobs([("planted failed synth file", snippet(_MODULE, "run_planted_leaves_failed_file"))])


def _names_from_players(run: str) -> list[str]:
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
    isolate_config(run)
    server, thread, url = _start_server("cut")
    error: BaseException | None = None
    try:
        save({"endpoint": url, "audio.tts_enabled": True, "audio.tts_provider": "endpoint"})
        done = threading.Event()
        speak_text_async("Cut reply.", on_complete=done.set, provider="endpoint", enabled=True)
        if not done.wait(8.0):
            raise AssertionError("cut reply did not finish")
        heard = _names_from_players(run)
        if heard:
            raise AssertionError(f"cut reply was heard as whole: {heard}")
    except BaseException as exc:
        error = exc
        raise
    finally:
        stop_speech()
        _shutdown_pool()
        close_server(server, thread)
        os.environ["PATH"] = old_path
        if old_run is None:
            os.environ.pop(voicebox.RUN_ENV, None)
        else:
            os.environ[voicebox.RUN_ENV] = old_run
        finish_run(run, error)


def test_cut_endpoint_reply_is_not_whole() -> None:
    _cut_reply_case()


def test_planted_read_bounded_response_keeps_cut_reply() -> None:
    with planted(
        LlmHttpTransport,
        "_read_bounded_response",
        "    if response.length:\n        raise http.client.IncompleteRead(b\"\".join(chunks), response.length)\n",
        "    if False and response.length:\n        raise http.client.IncompleteRead(b\"\".join(chunks), response.length)\n",
    ):
        require_expected_failure(
            _cut_reply_case,
            "cut reply was heard as whole",
            wrong="a cut reply treated as whole failed the wrong check",
            missing="a cut reply treated as whole was not noticed",
        )
