# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pretend speech engines driven by ``plan.json`` in the run folder.

Kokoro, Piper, Whisper, the recorder, players, and OS voices all call into
this module. Each call is appended to ``calls.log``. The sound a synth writes
is a text file whose lines are the sentence names a player later logs.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from typing import Any

SOUND_MARK = "WA-SOUND"
RUN_ENV = "WA_FAKE_SPEECH_DIR"
_HANG_SEC = 30.0
_SLOW_SEC = 0.5
_STDERR_BYTES = 300 * 1024
last_kokoro_fault = "work"


def run_dir() -> str:
    path = os.environ.get(RUN_ENV, "").strip()
    if not path:
        raise RuntimeError(f"{RUN_ENV} is not set")
    return path


def load_plan() -> dict[str, Any]:
    with open(os.path.join(run_dir(), "plan.json"), encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise RuntimeError("plan.json must be an object")
    return data


def log_call(event: str, **fields: Any) -> None:
    row = {"t": time.time(), "pid": os.getpid(), "event": event, **fields}
    path = os.path.join(run_dir(), "calls.log")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def engine_fault(name: str) -> str:
    plan = load_plan()
    engines = plan.get("engines") or {}
    raw = engines.get(name, plan.get("default_fault", "work"))
    if isinstance(raw, list):
        counts_path = os.path.join(run_dir(), "counts.json")
        counts: dict[str, int] = {}
        if os.path.isfile(counts_path):
            with open(counts_path, encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                counts = {str(k): int(v) for k, v in loaded.items()}
        idx = counts.get(name, 0)
        counts[name] = idx + 1
        with open(counts_path, "w", encoding="utf-8") as handle:
            json.dump(counts, handle)
        if not raw:
            return "work"
        return str(raw[min(idx, len(raw) - 1)])
    return str(raw or "work")


def apply_fault(name: str) -> str:
    """Run the planned fault for *name*. Returns the fault when the caller should continue."""
    fault = engine_fault(name)
    log_call("engine", name=name, fault=fault)
    if fault == "slow":
        time.sleep(_SLOW_SEC)
        return "work"
    if fault == "hang":
        time.sleep(_HANG_SEC)
        return "work"
    if fault == "raise":
        raise RuntimeError(f"{name} failed")
    if fault == "crash":
        os.kill(os.getpid(), signal.SIGSEGV)
        time.sleep(_HANG_SEC)
    if fault == "exit":
        raise SystemExit(1)
    if fault == "stderr":
        sys.stderr.write("e" * _STDERR_BYTES)
        sys.stderr.flush()
        return "work"
    if fault == "junk":
        sys.stdout.write("NOT-JSON junk from " + name + "\n")
        sys.stdout.flush()
        return "work"
    return fault


def write_sound(path: str, names: list[str], fault: str) -> None:
    """Write the pretend sound for *names*, honouring output faults."""
    if fault == "nothing":
        if os.path.isfile(path):
            os.remove(path)
        return
    if fault == "empty":
        with open(path, "wb"):
            pass
        return
    if fault == "broken":
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("this is not a sound\n")
        return
    body = SOUND_MARK + "\n" + "\n".join(names) + ("\n" if names else "")
    if fault == "half":
        body = SOUND_MARK[:4]
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)


def read_sound(path: str) -> list[str] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith(SOUND_MARK + "\n") and text != SOUND_MARK:
        return None
    lines = text.splitlines()
    return [line for line in lines[1:] if line]


def play_file(player: str, path: str) -> int:
    """Play one pretend sound. Exit 1 when *path* is not a sound this harness wrote."""
    fault = apply_fault(player)
    if fault not in ("work", "stop_midway"):
        log_call("play_fail", player=player, fault=fault)
        return 1
    names = read_sound(path)
    if names is None:
        log_call("play_reject", player=player, path=path)
        return 1
    play_sec = float(load_plan().get("play_sec", 0.2))
    slice_sec = play_sec / max(1, len(names))
    for name in names:
        log_call("hear_start", name=name, player=player)
        if fault == "stop_midway":
            time.sleep(slice_sec / 2)
            log_call("hear_cut", name=name, player=player)
            return 1
        if fault == "hang":
            time.sleep(_HANG_SEC)
        else:
            time.sleep(slice_sec)
        log_call("hear_end", name=name, player=player)
    return 0


def speak_text(engine: str, text: str) -> int:
    fault = apply_fault(engine)
    if fault not in ("work", "slow", "stderr", "junk"):
        if fault in ("nothing", "empty", "broken", "half"):
            return 1
        return 1
    play_sec = float(load_plan().get("play_sec", 0.2))
    log_call("hear_start", name=text, player=engine)
    time.sleep(play_sec)
    log_call("hear_end", name=text, player=engine)
    return 0


def synth_to_path(engine: str, text: str, path: str) -> None:
    fault = apply_fault(engine)
    write_sound(path, [text] if text else [], fault)


def whisper_transcript() -> str:
    return str(load_plan().get("transcript", "hello from whisper"))


def record_fault() -> str:
    return str((load_plan().get("engines") or {}).get("record", "work"))


_PLAYER_SCRIPT = """\
#!{python}
import os, sys
sys.path.insert(0, {mod!r})
os.environ[{env!r}] = {run!r}
import voicebox
name = os.path.basename(sys.argv[0])
if name == "spd-say" and "-S" in sys.argv:
    voicebox.log_call("spd_stop")
    raise SystemExit(0)
if name in ("espeak", "espeak-ng"):
    text = sys.stdin.read()
    raise SystemExit(voicebox.speak_text(name, text))
if name == "spd-say":
    text = sys.argv[-1] if sys.argv[1:] else ""
    raise SystemExit(voicebox.speak_text(name, text))
path = sys.argv[-1]
raise SystemExit(voicebox.play_file(name, path))
"""


def write_player_scripts(bin_dir: str, python: str, run: str) -> None:
    os.makedirs(bin_dir, exist_ok=True)
    body = _PLAYER_SCRIPT.format(
        python=python,
        mod=os.path.dirname(os.path.abspath(__file__)),
        env=RUN_ENV,
        run=run,
    )
    for name in ("ffplay", "mpv", "pw-play", "mpg123", "espeak", "spd-say"):
        path = os.path.join(bin_dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, 0o755)


def make_fake_venv(venv_dir: str, python: str) -> str:
    """Create a pip-less venv whose site-packages can import the pretend modules."""
    import subprocess

    subprocess.check_call([python, "-m", "venv", "--without-pip", venv_dir])
    if os.name == "nt":
        site = os.path.join(venv_dir, "Lib", "site-packages")
        exe = os.path.join(venv_dir, "Scripts", "python.exe")
    else:
        ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site = os.path.join(venv_dir, "lib", ver, "site-packages")
        exe = os.path.join(venv_dir, "bin", "python")
    os.makedirs(site, exist_ok=True)
    with open(os.path.join(site, "fake_speech.pth"), "w", encoding="utf-8") as handle:
        handle.write(os.path.dirname(os.path.abspath(__file__)) + "\n")
    return exe


def read_log(run: str) -> list[dict[str, Any]]:
    path = os.path.join(run, "calls.log")
    if not os.path.isfile(path):
        return []
    rows: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def heard_names(run: str) -> list[str]:
    names: list[str] = []
    open_name: str | None = None
    for row in read_log(run):
        if row.get("event") == "hear_start":
            open_name = str(row.get("name") or "")
        elif row.get("event") == "hear_end" and open_name is not None:
            names.append(open_name)
            open_name = None
        elif row.get("event") == "hear_cut":
            open_name = None
    return names
