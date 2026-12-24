# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Host-side venv sandbox boundary: import blocklist, subprocess spawn env, interpreter resolution."""

from __future__ import annotations

import dataclasses
import functools
import os
import sys
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

from plugin.framework.deal_shim import (
    DEAL_MAX_ARGV,
    DEAL_MAX_CMD_ARGS,
    DEAL_MAX_PATH,
    deal,
    ascii_bounded, str_bounded,
)
from plugin.framework.uno_bootstrap import set_alias_authorizer
from plugin.framework.url_utils import path_from_file_url

# CrossHair patches this module attribute to shrink basename preconditions.
_DEAL_BASENAME_LEN = DEAL_MAX_PATH

# --- Import policy: blocklists and the public plugin modules (read through import_authorized) ---

# LibreHarper bundles this module for wrap_command_for_sandbox and does not
# bundle smolagents. The fallback keeps `import plugin.scripting.sandbox` working.
# tests/scripting/test_sandbox.py::test_dangerous_modules_fallback_matches_vendored loads this file
# without smolagents and checks the copy equals the vendored list, order included (the order is the
# prompt's order in import_policy).
try:
    from plugin.contrib.smolagents.local_python_executor import DANGEROUS_MODULES as _DANGEROUS
    DANGEROUS_MODULES: tuple[str, ...] = tuple(_DANGEROUS)
except ImportError:
    DANGEROUS_MODULES = (
        "subprocess",
        "_posixsubprocess",
        "ctypes",
        "_ctypes",
        "cffi",
        "pty",
        "multiprocessing",
        "_multiprocessing",
        "_interpreters",
        "_interpqueues",
        "_interpchannels",
        "_xxsubinterpreters",
        "_xxinterpchannels",
        "concurrent.interpreters",
        "concurrent.futures.interpreter",
        "builtins",
        "importlib",
        "_frozen_importlib",
        "_frozen_importlib_external",
        "_imp",
        "_testcapi",
        "_testinternalcapi",
        "_testlimitedcapi",
        "zipimport",
        "runpy",
        "timeit",
        "doctest",
        "code",
        "codeop",
        "bdb",
        "pdb",
        "trace",
        "profile",
        "cProfile",
        "pickle",
        "marshal",
        "shelve",
        "dill",
        "cloudpickle",
        "posix",
        "nt",
        "plugin",
        "writeragent.framework",
    )


# Policy overview: docs/enabling_numpy_in_libreoffice.md (Import blocklist).
# Stdlib and third-party packages need no entry; anything not on a blocklist below is
# allowed. pandas, numpy, PIL, matplotlib and raw `duckdb` (COPY ... TO) can read and
# write files (DataFrame.to_csv, plt.savefig); `GuardedDuckDBConnection` guards only
# `session_duckdb()` connections, not raw `import duckdb`. That is accepted: compute
# callers are presumed trusted, and the container plus a scrubbed environment is the
# boundary. If callers become untrusted, block those packages or their file-writing
# submodules.

# DANGEROUS_MODULES blocks `plugin`, so these are the only `plugin.*` modules a script
# can import. Each entry also opens its `writeragent.X` spelling, and every other
# `writeragent.X` alias is refused, so scripts cannot reach host modules such as
# `plugin.framework.config`. `import writeragent` maps to `plugin.scripting.writeragent_api`.
# Matching is exact, so a `.*` entry is silently ignored; list each submodule. Never add
# wildcard matching here: a blanket `writeragent.*` would open every plugin module,
# including `plugin.framework.config`. The two `writeragent.*` entries are aliases whose
# plugin module stays blocked.
PUBLIC_PLUGIN_IMPORTS: frozenset[str] = frozenset((
    "plugin.scripting.writeragent_api",
    "plugin.scripting.host_tool_call",
    "plugin.scripting.writeragent_namespace",
    "plugin.scripting.payload_codec",
    "plugin.scripting.analysis",
    "plugin.scripting.viz",
    "plugin.scripting.symbolic",
    "plugin.scripting.units",
    "plugin.scripting.text_analytics",  # trusted text analytics (spaCy) for Run Python Script + direct imports in user scripts
    "plugin.scripting.quant",
    "plugin.scripting.optimize",
    "plugin.scripting.forecast",
    "plugin.scripting.calc_functions",
    "plugin.scripting.vba",  # what functions translated from VBA import
    "plugin.framework.color",  # pure stdlib, no UNO, no host state, so safe to expose as wa.color
    "writeragent.vision",  # ``from writeragent.vision import run_vision`` (not plugin.vision.venv.vision)
    "writeragent.scripting.duckdb_sql",  # SQL templates; ``plugin.scripting.duckdb_sql`` itself stays refused
))


def _alias_real_module(name: str) -> str | None:
    """Plugin module a ``writeragent`` alias import loads, else ``None``."""
    if name == "writeragent":
        return "plugin.scripting.writeragent_api"
    if name.startswith("writeragent."):
        return "plugin" + name[len("writeragent"):]
    return None


def _matches_prefix(
    name: str,
    entries: Sequence[str] | frozenset[str] | set[str] | tuple[str, ...],
) -> bool:
    """Prefix matching for blocklist and extra overrides.

    An entry ending in '.*' is normalized to its root. '*' and 'writeragent.*'
    are ignored. An exact 'writeragent' entry is exact-only (never a prefix),
    so a list containing the public root cannot re-open writeragent.framework.
    """
    if not name:
        return False
    for entry in entries:
        if not entry or entry == "*" or entry == "writeragent.*":
            continue
        if entry.endswith(".*"):
            entry = entry[:-2]
            if not entry:
                continue
        if entry == "writeragent":
            if name == "writeragent":
                return True
            continue
        if name == entry or name.startswith(entry + "."):
            return True
    return False


def import_authorized(
    name: str,
    authorized_imports: Sequence[str] | None = None,
    blocked_imports: Sequence[str] | None = None,
) -> bool:
    """Whether *name* is allowed by the sandbox import policy.

    Default-allow with a short explicit blocklist. Order:
    1. explicit extras (authorized_imports or SANDBOX_EXTRA_MODULES) win;
    2. public plugin modules (PUBLIC_PLUGIN_IMPORTS) pass the plugin block and the alias gate;
    3. non-public writeragent.* alias is rejected;
    4. otherwise rejected if name matches active blocklist.
    """
    # crosshair: off
    if not name:
        return False
    extras = tuple(authorized_imports) if authorized_imports else tuple(active_extra_imports())
    real = _alias_real_module(name)
    for n in (name, real):
        if n and _matches_prefix(n, extras):
            return True
    for n in (name, real):
        if n and n in PUBLIC_PLUGIN_IMPORTS:
            return True
    if real is not None:
        return False
    blocked = tuple(blocked_imports) if blocked_imports is not None else tuple(active_blocked_imports())
    return not _matches_prefix(name, blocked)


# --- Python sandbox policy flags and os proxy allowlist ---

SANDBOX_BLOCKED_MODULES: ContextVar[frozenset[str] | None] = ContextVar(
    "sandbox_blocked_modules", default=None
)
SANDBOX_EXTRA_MODULES: ContextVar[frozenset[str] | None] = ContextVar(
    "sandbox_extra_modules", default=None
)

NETWORK_BLOCKED_MODULES: tuple[str, ...] = (
    "socket",
    "requests",
    "urllib",
    "urllib3",
    "http",
    "httpx",
    "ssl",
    "_socket",
    "_ssl",
    "httpcore",
    "h11",
    "h2",
    "aiohttp",
    "websockets",
    "websocket",
    "paramiko",
    "ftplib",
    "smtplib",
    "poplib",
    "imaplib",
    "nntplib",
    "telnetlib",
    "xmlrpc",
    "socketserver",
    "dns",
)

FILE_BLOCKED_MODULES: tuple[str, ...] = (
    "shutil",
    "tempfile",
    "sqlite3",
)

FILE_OS_READ_NAMES: tuple[str, ...] = (
    # Module
    "path",
    # Directory queries that do not list filesystem paths
    "getcwd",
    "getcwdb",
    # Path helpers and types
    "fspath",
    "fsencode",
    "fsdecode",
    "PathLike",
    "DirEntry",
    "stat_result",
    # Constants
    "name",
    "sep",
    "altsep",
    "extsep",
    "pathsep",
    "curdir",
    "pardir",
    "linesep",
    "devnull",
    "F_OK",
    "R_OK",
    "W_OK",
    "X_OK",
    "SEEK_SET",
    "SEEK_CUR",
    "SEEK_END",
    # Environment reads
    "environ",
    "getenv",
)

FILE_OS_FILE_READ_NAMES: tuple[str, ...] = (
    # Directories
    "listdir",
    "scandir",
    "walk",
    "fwalk",
    # Metadata
    "stat",
    "lstat",
    "access",
    # Links
    "readlink",
)

FILE_OS_WRITE_NAMES: tuple[str, ...] = (
    # Directories
    "mkdir",
    "makedirs",
    "rmdir",
    "removedirs",
    # Files
    "remove",
    "unlink",
    "rename",
    "renames",
    "replace",
    "truncate",
    # Metadata
    "chmod",
    "lchmod",
    "chown",
    "lchown",
    "utime",
    # Links
    "symlink",
    "link",
    # Environment writes
    "putenv",
    "unsetenv",
)

FILE_OS_NAMES: tuple[str, ...] = FILE_OS_READ_NAMES + FILE_OS_FILE_READ_NAMES + FILE_OS_WRITE_NAMES


def active_blocked_imports() -> frozenset[str]:
    """Active blocked imports from context if set, else default policy blocklist."""
    ctx_blocked = SANDBOX_BLOCKED_MODULES.get()
    if ctx_blocked is not None:
        return ctx_blocked
    return frozenset(policy_blocked_imports(build_sandbox_policy()))


def active_extra_imports() -> frozenset[str]:
    """Active extra modules from context if set, else empty frozenset."""
    return SANDBOX_EXTRA_MODULES.get() or frozenset[str]()


def alias_has_authorized_child(fullname: str) -> bool:
    """Parent package walk for AliasImporter: returns True if fullname has an authorized child."""
    if not fullname:
        return False
    prefix = fullname + "."
    if fullname == "writeragent" or fullname.startswith("writeragent."):
        other = "plugin" + fullname[len("writeragent"):]
    elif fullname == "plugin" or fullname.startswith("plugin."):
        other = "writeragent" + fullname[len("plugin"):]
    else:
        other = ""
    other_prefix = (other + ".") if other else ""
    for entry in (*PUBLIC_PLUGIN_IMPORTS, *active_extra_imports()):
        if entry.endswith(".*"):
            entry = entry[:-2]
        if entry.startswith(prefix) or (other_prefix and entry.startswith(other_prefix)):
            return True
    return False


@dataclasses.dataclass(frozen=True)
class SandboxPolicy:
    """What an executor is built from. A session whose policy changes gets a new executor."""

    network: bool = False
    files: bool = False
    os: bool = False
    extra: tuple[str, ...] = ()
    compiled: bool = True  # the engine: venv/compiled_executor.py, or the AST walker


def parse_extra_modules(text: str) -> tuple[str, ...]:
    if not text or not text.strip():
        return ()
    cleaned: list[str] = []
    for item in (part.strip() for part in text.split(",")):
        if not item:
            continue
        if len(item) > 62:
            raise ValueError(f"Module name too long (max 62 characters): {item!r}")
        parts = item.split(".")
        if not all(p.isidentifier() for p in parts):
            raise ValueError(f"Invalid module identifier: {item!r}")
        cleaned.append(item)
    return tuple(dict.fromkeys(cleaned))


def build_sandbox_policy(
    network: bool = False,
    files: bool = False,
    os_: bool = False,
    extra: Sequence[str] = (),
    compiled: bool = True,
) -> SandboxPolicy:
    return SandboxPolicy(
        network=bool(network),
        files=bool(files or os_),
        os=bool(os_),
        extra=tuple(extra),
        compiled=bool(compiled),
    )


PROCESS_MODULES: tuple[str, ...] = ("subprocess", "multiprocessing", "_multiprocessing", "pty")


def policy_allowlist(policy: SandboxPolicy) -> list[str]:
    result: list[str] = []
    if policy.network:
        result.extend(NETWORK_BLOCKED_MODULES)
    if policy.files:
        result.extend(FILE_BLOCKED_MODULES)
    if policy.os:
        # When Allow OS access is on, policy_allowlist includes multiprocessing and pty alongside subprocess; they stay blocked when policy.os is False.
        result.extend(PROCESS_MODULES)
    result.extend(policy.extra)
    return list(dict.fromkeys(result))


def policy_blocked_imports(policy: SandboxPolicy) -> list[str]:
    # Symbolic policy tuples crash CrossHair inside _matches_prefix.
    # crosshair: off
    blocked = set(DANGEROUS_MODULES)
    if not policy.network:
        blocked.update(NETWORK_BLOCKED_MODULES)
    if not policy.files:
        blocked.update(FILE_BLOCKED_MODULES)
    # Subtracting policy_allowlist(policy) still clears PROCESS_MODULES and policy.extra when enabled.
    allowed = tuple(policy_allowlist(policy))
    return sorted(b for b in blocked if not _matches_prefix(b, allowed))


def policy_relaxed_roots(policy: SandboxPolicy) -> frozenset[str]:
    roots: set[str] = set()
    if policy.network:
        roots.add("socket")
    if policy.files:
        roots.update({"shutil", "pathlib", "io"})
    if policy.os:
        # relaxed_roots includes process modules when policy.os is set so the callable gate allows Process/Pool/pty, not only subprocess.
        roots.update({"os", "posix", "nt", *PROCESS_MODULES})
    for name in policy.extra:
        root = name.split(".", 1)[0]
        roots.add(root)
        # os functions are posix/nt callables.
        if root == "os":
            roots.update({"posix", "nt"})
    return frozenset(roots)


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
    # In-function import: the compute bundle ships this module without plugin/framework/config.py.
    from plugin.framework.config import configured_venv_path

    return resolve_venv_python(configured_venv_path())


def install_alias_authorizer() -> None:
    """Register sandbox import checks for ``writeragent`` AliasImporter (explicit entry points only)."""
    set_alias_authorizer(import_authorized, alias_has_authorized_child)
