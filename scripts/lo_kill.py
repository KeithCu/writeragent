#!/usr/bin/env python3
# WriterAgent — kill the LibreOffice processes that use one profile
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Kill LibreOffice processes started on one profile, or every one with ``--all``.

    python scripts/lo_kill.py --profile DIR   # only soffice/oosplash with -env:UserInstallation=<DIR url>
    python scripts/lo_kill.py --all           # every LibreOffice process
    python scripts/lo_kill.py --running       # exit 0 if any LibreOffice process is running, 1 otherwise

``--profile`` matches the exact ``-env:UserInstallation=`` argument, so an office the
user has open on their own profile is never touched. Standard library only: ``ps`` on
Linux/macOS, PowerShell ``Win32_Process`` on Windows.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from scripts.lo_paths import profile_url  # noqa: E402

_NAMES = frozenset({"soffice", "soffice.bin", "soffice.exe", "oosplash"})
# ps joins argv with spaces, so its text cannot tell "/opt/My LO/program/soffice" from a
# program and its argument. _parse_ps accepts a spaced path only if that file exists.
_PS_OFFICE_RE = re.compile(rf"/(?:{'|'.join(map(re.escape, _NAMES))})(?!\S)")

_PS_ARGS = ["ps", "-axww", "-o", "pid=", "-o", "args="]
_PS_PPID_ARGS = ["ps", "-axww", "-o", "ppid=", "-o", "pid=", "-o", "args="]
# Single quotes only: double quotes do not survive the Windows command line into powershell -Command.
_CIM_SCRIPT = "Get-CimInstance Win32_Process | ForEach-Object { '{0}{3}{1}{3}{2}' -f $_.ProcessId, $_.Name, $_.CommandLine, [char]9 }"


def _parse_ps(text: str) -> list[tuple[int, str, list[str]]]:
    """``ps -o pid= -o args=`` lines -> (pid, name, args). Name is argv[0]'s basename."""
    procs: list[tuple[int, str, list[str]]] = []
    for line in text.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid, cmd = int(parts[0]), parts[1]
        exe = cmd.split()[0]
        if os.path.basename(exe) not in _NAMES:
            exe = next((cmd[: m.end()] for m in _PS_OFFICE_RE.finditer(cmd) if os.path.isfile(cmd[: m.end()])), exe)
        procs.append((pid, os.path.basename(exe), [exe, *cmd[len(exe) :].split()]))
    return procs


def _parse_cim(text: str) -> list[tuple[int, str, list[str]]]:
    """``pid<TAB>Name<TAB>CommandLine`` lines -> (pid, name, args with quotes stripped)."""
    procs: list[tuple[int, str, list[str]]] = []
    for line in text.splitlines():
        fields = line.split("\t", 2)
        if len(fields) == 3 and fields[0].isdigit():
            procs.append((int(fields[0]), fields[1], [arg.strip('"') for arg in fields[2].split()]))
    return procs


def _processes() -> list[tuple[int, str, list[str]]]:
    if sys.platform == "win32":
        # PowerShell writes redirected output in the console code page, while text=True decodes
        # with the ANSI code page; replace undecodable bytes in non-ASCII command lines.
        out = subprocess.run(["powershell", "-NoProfile", "-Command", _CIM_SCRIPT], capture_output=True, text=True, errors="replace", check=True).stdout
        return _parse_cim(out)
    return _parse_ps(subprocess.run(_PS_ARGS, capture_output=True, text=True, check=True).stdout)


def office_pids(url: str | None) -> list[int]:
    """PIDs of LibreOffice processes started with ``-env:UserInstallation=<url>``; all of them if *url* is None."""
    wanted = None if url is None else "-env:UserInstallation=" + url
    return [pid for pid, name, args in _processes() if pid != os.getpid() and name in _NAMES and (wanted is None or wanted in args)]


def office_pids_under(parent_dir: Path | str) -> list[int]:
    """PIDs of LibreOffice processes whose ``-env:UserInstallation=`` lives inside *parent_dir*."""
    norm = str.lower if sys.platform == "win32" else (lambda text: text)
    prefix = norm("-env:UserInstallation=" + profile_url(parent_dir).rstrip("/") + "/")
    return [
        pid
        for pid, name, args in _processes()
        if pid != os.getpid() and name in _NAMES and any(norm(arg).startswith(prefix) for arg in args)
    ]


def _office_children(pids: list[int]) -> list[int]:
    parent_set = set(pids)
    out = subprocess.run(_PS_PPID_ARGS, capture_output=True, text=True, check=True).stdout
    children: list[int] = []
    for line in out.splitlines():
        ppid, _sep, rest = line.strip().partition(" ")
        if ppid.isdigit() and int(ppid) in parent_set:
            children += [pid for pid, name, _args in _parse_ps(rest) if name in _NAMES]
    return children


def _signal(pids: Iterable[int], sig: signal.Signals) -> None:
    """Signal every pid; a PermissionError (another user's office) is raised only after the last one."""
    denied: PermissionError | None = None
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            denied = exc
    if denied is not None:
        raise denied


def kill(pids: list[int]) -> None:
    if not pids:
        return
    if sys.platform == "win32":
        for pid in pids:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
        return
    # On POSIX, SIGSTOP the targets before scanning direct children so oosplash cannot fork a
    # replacement soffice.bin between the scan and the kill (desktop/unx/source/start.c:828-873,
    # EXITHELPER_NORMAL_RESTART / EXITHELPER_CRASH_WITH_RESTART). oosplash spawns soffice.bin
    # directly (sal/osl/unx/process.cxx:169), so one scan catches it, including between fork()
    # and exec(). Non-office children are left alone because LibreOffice can be the parent of
    # the user's editor or of the process running this script.
    targets = set(pids)
    try:
        _signal(pids, signal.SIGSTOP)
        targets.update(_office_children(pids))
    finally:
        _signal(targets, signal.SIGKILL)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Kill LibreOffice processes started on one profile, or all of them.")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--profile", help="profile dir passed to soffice as -env:UserInstallation")
    which.add_argument("--all", action="store_true", help="every LibreOffice process, whatever its profile")
    which.add_argument("--running", action="store_true", help="exit 0 if any LibreOffice process is running, 1 otherwise")
    args = parser.parse_args(argv)
    if args.running:
        return 0 if office_pids(None) else 1
    pids = office_pids(None if args.all else profile_url(args.profile))
    try:
        kill(pids)
    except PermissionError:
        # make targets must go on when another user has an office open.
        if not args.all:
            raise
        print("[OK] Another user's LibreOffice process is still running.")
        return 0
    print("[OK] Killed %d LibreOffice process(es)%s" % (len(pids), (": " + " ".join(map(str, pids))) if pids else "."))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
