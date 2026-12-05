#!/usr/bin/env python3
# WriterAgent — seed, register, or verify LibreOffice extensions
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Seed, register, or verify LibreOffice extensions.

    python scripts/lo_profile.py seed --oxt build/WriterAgent.oxt --profile DIR
    python scripts/lo_profile.py seed-tree --tree DIR --profile DIR
    python scripts/lo_profile.py register --oxt build/WriterAgent.oxt --profile DIR [--remove ID] [--log PATH]
    python scripts/lo_profile.py verify --id EXTENSION_ID

seed checks a lot because when an office is already running on the profile, unopkg
starts a helper soffice *without* ``-env:UserInstallation`` and installs into the
default (HOME / %APPDATA%) profile instead, still exiting 0. So seed refuses a busy
or used profile, runs unopkg with a scratch HOME as a backstop (Windows ignores
HOME), and then checks the profile itself rather than trusting the exit code.

register is what ``make register-built-oxt`` and its LibrePy/Harper twins run: it
installs into the user's normal profile, so it kills every office first.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from scripts.lo_kill import kill, office_pids  # noqa: E402
from scripts.lo_paths import find, profile_url  # noqa: E402

# unopkg imports the extension's Python components in-process; keep the caller's venv out.
_SCRUB = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__")
_CONFIGMGR_INI = "user/uno_packages/cache/registry/com.sun.star.comp.deployment.configuration.PackageRegistryBackend/configmgr.ini"
# Omit tests/: build_oxt only warns when absent, producing a dev OXT without test files.
_BUILD_INPUTS = ("plugin", "extension", "locales", "scripts")


def _scrubbed_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB}
    # A venv bin dir on PATH also makes unopkg die with std::bad_alloc.
    path = env.get("PATH", "").split(os.pathsep)
    env["PATH"] = os.pathsep.join(p for p in path if not (p and (Path(p).parent / "pyvenv.cfg").is_file()))
    return env


def _env(home: Path) -> dict[str, str]:
    env = _scrubbed_env()
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    return env


def _capture(cmd: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
    # Capture everything: piping unopkg into e.g. head kills it with SIGPIPE and leaves a stale .lock.
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300, check=False)
    return proc.returncode, proc.stdout + proc.stderr


def _run(cmd: list[str], env: dict[str, str] | None = None) -> str:
    code, out = _capture(cmd, env=env)
    if code != 0:
        raise RuntimeError("%s failed (exit %d):\n%s" % (" ".join(cmd), code, out))
    return out


def verify(profile: Path, oxt_name: str, listing: str) -> None:
    """Raise unless *profile* itself holds a registered *oxt_name* with CalcAddIns.xcu and no stale .lock."""
    if not list((profile / "user" / "uno_packages" / "cache" / "uno_packages").glob("*.tmp_/" + oxt_name)):
        raise RuntimeError("%s is not installed in %s (unopkg wrote to another profile?)" % (oxt_name, profile))
    if oxt_name not in listing or "is registered: yes" not in listing or "is registered: no" in listing:
        raise RuntimeError("unopkg list does not show %s fully registered:\n%s" % (oxt_name, listing))
    ini = profile / _CONFIGMGR_INI
    if not ini.is_file() or "CalcAddIns.xcu" not in ini.read_text(encoding="utf-8"):
        raise RuntimeError("CalcAddIns.xcu is not in %s" % ini)
    if (profile / ".lock").exists():
        raise RuntimeError("stale %s left behind by unopkg" % (profile / ".lock"))


def seed(oxt: Path, profile: Path) -> None:
    url = profile_url(profile)
    busy = office_pids(url)
    if busy:
        raise RuntimeError("LibreOffice PID(s) %s are using %s; unopkg would install into the default profile instead" % (busy, url))
    if profile.exists() and any(profile.iterdir()):
        raise RuntimeError("%s is not empty; seed needs a fresh profile dir" % profile)
    unopkg = find("unopkg")
    if unopkg is None:
        raise RuntimeError("LibreOffice unopkg not found")
    with tempfile.TemporaryDirectory(prefix="lo-profile-home-") as home:
        env = _env(Path(home))
        _run([str(unopkg), "add", "-f", "-env:UserInstallation=" + url, str(oxt.resolve())], env)
        verify(profile, oxt.name, _run([str(unopkg), "list", "-env:UserInstallation=" + url], env))


def seed_tree(tree: Path, profile: Path) -> None:
    """Build an OXT from *tree* on disk and seed *profile* with it.

    Includes uncommitted and untracked files under ``_BUILD_INPUTS`` and
    writes nothing into *tree*.
    """
    vendor = tree / "vendor"
    if not vendor.is_dir():
        raise RuntimeError("%s is missing; run make vendor" % vendor)
    # Use check_output directly: _run merges stderr into the returned file list.
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(tree), "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *_BUILD_INPUTS],
            text=True,
            timeout=60,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        raise RuntimeError("git ls-files failed for %s: %s" % (tree, exc)) from exc
    # Build in a private copy: build_oxt deletes and rewrites build/bundle and plugin/lib,
    # so building in place would race across concurrent probes.
    with tempfile.TemporaryDirectory(prefix="wa-oxt-") as tmp:
        src = Path(tmp) / "src"
        for rel in raw.split("\0"):
            if not rel:
                continue
            item = tree / rel
            if item.is_file():
                dest = src / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, dest)
        shutil.copytree(vendor, src / "vendor")
        env = _scrubbed_env()
        for name in ("generate_manifest.py", "compile_translations.py", "build_oxt.py"):
            _run([sys.executable, str(src / "scripts" / name)], env)
        seed(src / "build" / "WriterAgent.oxt", profile)


def register(oxt: Path, profile: Path, remove_ids: list[str], logs: list[Path]) -> None:
    """Reinstall *oxt* into the normal profile at *profile* (the Makefile's LO_CONF).

    Removing an id that is not installed is fine; a failed add raises.
    *logs* are deleted only after the add worked.
    """
    unopkg = find("unopkg")
    if unopkg is None:
        raise RuntimeError("LibreOffice unopkg not found")
    kill(office_pids(None))
    for lock in (profile / ".lock", profile / "user" / ".lock"):
        lock.unlink(missing_ok=True)
    env = _scrubbed_env()
    for remove_id in remove_ids:
        _capture([str(unopkg), "remove", remove_id], env)
    (profile / "user" / "extensions" / "tmp" / "extensions.pmap").unlink(missing_ok=True)
    tmp_dir = profile / "user" / "extensions" / "tmp" / "extensions"
    if tmp_dir.is_dir():
        for item in tmp_dir.glob("*.tmp_"):
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
    # No -env:UserInstallation: CI's plain ``unopkg list`` reads the default profile.
    _run([str(unopkg), "add", str(oxt.resolve())], env)
    for log_path in logs:
        log_path.unlink(missing_ok=True)


def verify_registered(ext_id: str) -> None:
    """Raise unless plain ``unopkg list`` (default profile) shows *ext_id*."""
    unopkg = find("unopkg")
    if unopkg is None:
        raise RuntimeError("LibreOffice unopkg not found")
    listing = _run([str(unopkg), "list"], _scrubbed_env())
    if ext_id not in listing:
        raise RuntimeError("%s is not registered in LibreOffice" % ext_id)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Seed, register, or verify LibreOffice extensions.")
    sub = parser.add_subparsers(dest="command", required=True)

    seed_cmd = sub.add_parser("seed", help="unopkg add into a fresh profile and verify it")
    seed_cmd.add_argument("--oxt", required=True, type=Path)
    seed_cmd.add_argument("--profile", required=True, type=Path)

    seed_tree_cmd = sub.add_parser("seed-tree", help="build OXT from a worktree copy and seed a fresh profile")
    seed_tree_cmd.add_argument("--tree", required=True, type=Path)
    seed_tree_cmd.add_argument("--profile", required=True, type=Path)

    reg_cmd = sub.add_parser("register", help="register extension in LibreOffice profile")
    reg_cmd.add_argument("--oxt", required=True, type=Path)
    reg_cmd.add_argument("--profile", required=True, type=Path)
    reg_cmd.add_argument("--remove", action="append", default=[], dest="remove")
    reg_cmd.add_argument("--log", action="append", default=[], type=Path, dest="log")

    ver_cmd = sub.add_parser("verify", help="verify extension is registered in default profile")
    ver_cmd.add_argument("--id", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "seed":
            seed(args.oxt, args.profile)
            print("Seeded %s into %s" % (args.oxt.name, profile_url(args.profile)))
        elif args.command == "seed-tree":
            seed_tree(args.tree, args.profile)
            print("Seeded %s into %s" % (args.tree, profile_url(args.profile)))
        elif args.command == "register":
            register(args.oxt, args.profile, args.remove, args.log)
        elif args.command == "verify":
            verify_registered(args.id)
    except (RuntimeError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
