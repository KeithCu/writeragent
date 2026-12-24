# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Host-side spawn boundary: Flatpak and Snap detection, flatpak-spawn wrapping, and interpreter resolution.

LibreHarper ships this module without plugin/contrib/compiled_python_executor, so it must not import
that package or sandbox_imports.
"""

from __future__ import annotations

import functools
import os
import sys

from plugin.framework.config import configured_venv_path
from plugin.framework.deal_shim import (
    DEAL_MAX_ARGV,
    DEAL_MAX_CMD_ARGS,
    DEAL_MAX_PATH,
    deal,
    ascii_bounded, str_bounded,
)
from plugin.framework.url_utils import path_from_file_url

# CrossHair patches this module attribute to shrink basename preconditions.
_DEAL_BASENAME_LEN = DEAL_MAX_PATH


@functools.cache
def detect_sandbox() -> str | None:
    """Return ``'flatpak'``, ``'snap'``, or ``None``.

    The result is cached because sandbox status cannot change at runtime.
    """
    # crosshair: off
    if os.path.exists("/.flatpak-info") or os.environ.get("FLATPAK_ID"):
        return "flatpak"
    if os.environ.get("SNAP_NAME"):
        return "snap"
    return None


# Hypothesis and venv-path tests pass Unicode argv/paths; ascii_bounded would reject them.
# Argv uses DEAL_MAX_ARGV (venv -c probes are longer than DEAL_MAX_PATH filesystem caps).
@deal.pre(
    lambda cmd, env=None, cwd=None, watch_bus=False: isinstance(cmd, list)
    and len(cmd) <= DEAL_MAX_CMD_ARGS
    and all(str_bounded(x, DEAL_MAX_ARGV) for x in cmd)
    and (
        env is None
        or (
            isinstance(env, dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
        )
    )
    and (cwd is None or isinstance(cwd, str))
)
@deal.post(lambda result: isinstance(result, list) and all(isinstance(x, str) for x in result))
@deal.ensure(
    lambda cmd, env=None, cwd=None, watch_bus=False, result=None: isinstance(result, list)
    and len(result) >= len(cmd)
    and (result[-len(cmd):] == cmd if cmd else True)
)
def wrap_command_for_sandbox(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    watch_bus: bool = False,
) -> list[str]:
    """Prepend ``flatpak-spawn --host`` when running inside a Flatpak sandbox.

    ``watch_bus=True`` inserts ``--watch-bus`` so ``Popen.kill()`` on
    ``flatpak-spawn`` also ends the host child; the default is false so a
    bus drop does not kill the venv worker.
    ``flatpak-spawn --host`` does not forward the Popen env or cwd.
    ``--env`` without ``--clear-env`` would still leave host-session secrets
    in the child. Callers that omit ``env`` (harper, vale, headless soffice)
    keep the host session. Snap confinement with ``classic``/``home`` plugs
    typically allows direct subprocess access, so Snap commands are returned
    unchanged.
    """
    sandbox = detect_sandbox()
    if sandbox != "flatpak":
        return cmd
    argv = ["flatpak-spawn", "--host"]
    if watch_bus:
        argv.append("--watch-bus")
    if env is not None:
        argv.append("--clear-env")
    if cwd:
        argv.append("--directory=" + cwd)
    if env is not None:
        argv.extend(f"--env={key}={value}" for key, value in env.items())
    argv.extend(cmd)
    return argv


# --- Interpreter resolution ---


def _normalize_venv_path_input(venv_dir: str) -> str:
    """Strip quotes, convert file URLs, then expand ``~`` and env vars."""
    # crosshair: off
    s = venv_dir.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        cleaned = s[1:-1].strip()
    else:
        cleaned = s
    from_url = path_from_file_url(cleaned)
    if from_url:
        cleaned = from_url
    return os.path.expanduser(os.path.expandvars(cleaned))


@deal.pre(lambda base: ascii_bounded(base, _DEAL_BASENAME_LEN))
def _is_acceptable_python_basename(base: str) -> bool:
    """True for python, python3, python3.X, python.bin, and those plus .exe.

    One optional ABI letter m, d, or t may follow a version digit
    (python3.12t, python3.8m). pythonw and -config scripts are not
    interpreters. Other python* names (pythonista, python-magic) are not
    either. String checks only: this function stays on CrossHair cover-all,
    and a regex here is a relib hang.
    """
    lower = base.lower()
    if lower == "python.bin":
        return True
    stem = lower[:-4] if lower.endswith(".exe") else lower
    if stem == "python":
        return True
    if not stem.startswith("python"):
        return False
    rest = stem[len("python") :]
    if len(rest) >= 2 and rest[-1] in "mdt" and rest[-2].isdigit():
        rest = rest[:-1]
    if len(rest) == 1 and rest.isdigit():
        return True
    dot = rest.find(".")
    if dot != 1:
        return False
    minor = rest[2:]
    return rest[0].isdigit() and bool(minor) and minor.isdigit()


def _is_usable_python_file(path: str) -> bool:
    # crosshair: off
    """True when *path* is a usable console Python interpreter file."""
    if not os.path.isfile(path):
        return False
    if not _is_acceptable_python_basename(os.path.basename(path)):
        return False
    # Windows ignores the Unix execute bit; require isfile only there.
    if os.name == "nt":
        return True
    return os.access(path, os.X_OK)


def _prefer_office_python_wrapper(exe: str) -> str:
    # crosshair: off
    """Prefer the sibling ``program/python`` wrapper over ``program/python.bin``.

    Bundled Unix LibreOffice installs ``program/python.bin`` compiled with a
    placeholder prefix (``external/python3/ExternalPackage_python3.mk``) alongside
    the ``program/python`` wrapper (``pyuno/zipcore/python.sh`` + ``nonmac.sh``),
    which exports ``PYTHONHOME`` and ``PYTHONPATH`` before ``exec``ing
    ``python.bin`` (it also sets ``UNO_PATH`` and ``URE_BOOTSTRAP`` when unset;
    the worker does not bootstrap UNO, so those are inert). Launching
    ``python.bin`` directly under a scrubbed environment fails during startup
    with ``ModuleNotFoundError: No module named 'encodings'``.
    """
    if os.path.basename(exe).lower() == "python.bin":
        wrapper = os.path.join(os.path.dirname(os.path.abspath(exe)), "python")
        if _is_usable_python_file(wrapper):
            return wrapper
    return exe


def _python_beside_soffice(soffice_path: str) -> str | None:
    # crosshair: off
    """Office-bundled interpreter next to soffice (not checkout ``.venv``).

    On Windows ``sys.executable`` is often ``soffice.exe``; on macOS it is empty or
    ``Contents/MacOS/soffice``. The sibling or ``Resources`` python is the office
    interpreter that Linux gets straight from ``sys.executable``. This never returns
    a checkout ``.venv``.
    """
    program = os.path.dirname(os.path.abspath(soffice_path))
    if not program:
        return None
    names = ("python.exe", "python.bin", "python", "python3")
    for name in names:
        candidate = os.path.join(program, name)
        if _is_usable_python_file(candidate):
            return candidate
    # Darwin: Contents/MacOS/soffice → Contents/Resources/python.
    resources = os.path.join(os.path.dirname(program), "Resources", "python")
    if _is_usable_python_file(resources):
        return resources
    return None


def _bundled_lo_python_candidates() -> list[str]:
    # crosshair: off
    """Install-layout fallbacks when ``sys.executable`` is empty (Darwin soffice)."""
    out: list[str] = []
    if os.name == "nt":
        for root_key, default in (
            ("PROGRAMFILES", r"C:\Program Files"),
            ("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
        ):
            root = os.environ.get(root_key, default)
            out.append(os.path.join(root, "LibreOffice", "program", "python.exe"))
        return out
    out.extend(
        (
            "/Applications/LibreOffice.app/Contents/Resources/python",
            "/usr/lib/libreoffice/program/python.bin",
            "/usr/lib/libreoffice/program/python",
        )
    )
    for cask_root in (
        "/opt/homebrew/Caskroom/libreoffice",
        "/usr/local/Caskroom/libreoffice",
    ):
        if not os.path.isdir(cask_root):
            continue
        try:
            versions = os.listdir(cask_root)
        except OSError:
            continue
        for version in versions:
            out.append(
                os.path.join(
                    cask_root,
                    version,
                    "LibreOffice.app",
                    "Contents",
                    "Resources",
                    "python",
                )
            )
    return out


def resolve_libreoffice_python() -> str | None:
    """Return a usable office Python: ``sys.executable``, else bundled neighbor.

    Under PyUNO this is normally the office-bundled Python. On bundled Unix builds
    ``sys.executable`` is ``program/python.bin``, so prefer the sibling
    ``program/python`` wrapper that configures ``PYTHONHOME`` and ``PYTHONPATH``.
    On Windows and macOS ``sys.executable`` is often soffice or empty, so look next
    to that binary and at the install layouts before giving up.
    Callers still surface an error so the user can set a venv.
    """
    # crosshair: off
    exe = (sys.executable or "").strip()
    found: str | None = None
    if exe and os.path.isfile(exe):
        if _is_usable_python_file(exe):
            found = exe
        else:
            found = _python_beside_soffice(exe)
    if not found:
        found = _first_executable_python(_bundled_lo_python_candidates())
    return _prefer_office_python_wrapper(found) if found else None


def _python_candidates_at_env_root(env_dir: str) -> list[str]:
    # crosshair: off
    """Return interpreter candidates at the env root (conda / pyenv-win layout)."""
    names = ("python.exe", "python", "python3") if os.name == "nt" else ("python", "python3")
    return [os.path.join(env_dir, name) for name in names]


def _python_candidates_in_bin_dir(bin_dir: str) -> list[str]:
    # crosshair: off
    """Return candidate interpreter paths under a venv ``bin/`` or ``Scripts/`` directory."""
    candidates = _python_candidates_at_env_root(bin_dir)
    # os.listdir raises OSError on a race or an unreadable directory. Same
    # guard as _bundled_lo_python_candidates.
    try:
        entries = sorted(os.listdir(bin_dir))
    except OSError:
        entries = []
    for entry in entries:
        if entry.startswith("python3."):
            candidates.append(os.path.join(bin_dir, entry))
    return candidates


def _first_executable_python(candidates: list[str]) -> str | None:
    # crosshair: off
    for candidate in candidates:
        if _is_usable_python_file(candidate):
            return candidate
    return None


def resolve_venv_python(venv_dir: str) -> str | None:
    """Return the python executable for *venv_dir*.

    Accepts a venv root (``…/myvenv``), ``bin/`` / ``Scripts/`` directory, or a direct
    path to ``python`` / ``python3`` / ``python.exe``. Also accepts conda/pyenv-win
    layouts with ``python.exe`` at the env root. Strips surrounding quotes and
    converts ``file://`` URLs from pasted paths.
    """
    # crosshair: off
    if not venv_dir or not venv_dir.strip():
        return None
    expanded = _normalize_venv_path_input(venv_dir)

    if os.path.isfile(expanded):
        if _is_usable_python_file(expanded):
            return expanded
        return None

    if not os.path.isdir(expanded):
        return None

    dir_name = os.path.basename(os.path.normpath(expanded))
    if dir_name in ("bin", "Scripts"):
        return _first_executable_python(_python_candidates_in_bin_dir(expanded))

    if os.name == "nt":
        bin_candidates = [os.path.join(expanded, "Scripts"), os.path.join(expanded, "bin")]
    else:
        bin_candidates = [os.path.join(expanded, "bin"), os.path.join(expanded, "Scripts")]
    candidates: list[str] = []
    for bin_dir in bin_candidates:
        candidates.extend(_python_candidates_in_bin_dir(bin_dir))
    # Prefer bin/Scripts; fall back to env-root python.exe (conda / pyenv-win).
    candidates.extend(_python_candidates_at_env_root(expanded))
    return _first_executable_python(candidates)


def configured_venv_python() -> str | None:
    """Python executable of the Settings → Python venv, or None when unset or missing."""
    return resolve_venv_python(configured_venv_path())
