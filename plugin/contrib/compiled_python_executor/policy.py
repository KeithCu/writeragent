# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Script sandbox policy: prefix matching, module blocklists, os proxy name lists, SandboxPolicy and the lists derived from it.

``Host`` is the part the embedding application decides: its import rule, the second name a module
may be known by, the exceptions that pass through the engine unchanged, and hints for undefined names.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import os.path
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextvars import ContextVar
from typing import ClassVar, Protocol, TypeVar, cast

from ._modules import BASE_BUILTIN_MODULES, DANGEROUS_MODULES, UNGUARDABLE_MODULES

_OWN_NAME = __name__.split(".")[-2]


def is_own_module(name: str) -> bool:
    """Whether *name* is this package or a module in it, under any parent package.

    A script that held the package could change its rules or run a second, unguarded copy of it.
    """
    return _OWN_NAME in name.split(".")

# Policy overview: docs/enabling_numpy_in_libreoffice.md (Import blocklist).
# Stdlib and third-party packages need no entry; anything not on a blocklist below is
# allowed. pandas, numpy, PIL, matplotlib and raw `duckdb` (COPY ... TO) can read and
# write files (DataFrame.to_csv, plt.savefig); `GuardedDuckDBConnection` guards only
# `session_duckdb()` connections, not raw `import duckdb`. That is accepted: compute
# callers are presumed trusted, and the container plus a scrubbed environment is the
# boundary. If callers become untrusted, block those packages or their file-writing
# submodules.


def matches_prefix(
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


# Maps every AST stmt/expr node type that is absent from _gates.BASE_SYNTAX and from
# executor.EXTRA_SYNTAX to (compact_label, full_label). _validate.py names refused syntax by the compact
# label, and import_policy.py puts both in the LLM prompts. It is in this module because import_policy.py runs in
# LibreOffice's own Python, where _gates.py cannot load on 3.9. Tested against AST subclasses in test_import_policy.
BLOCKED_SYNTAX_LABELS: dict[str, tuple[str, str]] = {
    "Yield": ("yield", "yield"),
    "YieldFrom": ("yield from", "yield from"),
    "AsyncFunctionDef": ("async/await", "async / await (async def, async for, async with, await)"),
    "AsyncFor": ("async/await", "async / await (async def, async for, async with, await)"),
    "AsyncWith": ("async/await", "async / await (async def, async for, async with, await)"),
    "Await": ("async/await", "async / await (async def, async for, async with, await)"),
    "Match": ("match", "match"),
    "NamedExpr": (":=", "walrus (:=)"),
    "TryStar": ("except*", "except* (TryStar)"),
    "TypeAlias": ("type aliases", "type aliases (TypeAlias)"),
}

# --- Python sandbox policy flags and os proxy allowlist ---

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
    "_sqlite3",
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


@dataclasses.dataclass(frozen=True)
class SandboxPolicy:
    """What an executor is built from. A session whose policy changes gets a new executor."""

    network: bool = False
    files: bool = False
    os: bool = False
    extra: tuple[str, ...] = ()

    # Computed once per policy: the gates read these for every value they check.
    @functools.cached_property
    def blocked(self) -> frozenset[str]:
        """Modules a script may not import."""
        return frozenset(policy_blocked_imports(self))

    @functools.cached_property
    def extras(self) -> frozenset[str]:
        """Modules a script may import although a blocklist names them."""
        return frozenset(policy_allowlist(self))

    @functools.cached_property
    def relaxed_roots(self) -> frozenset[str]:
        """Top-level modules whose functions a script may call."""
        return policy_relaxed_roots(self)


def build_sandbox_policy(
    network: bool = False,
    files: bool = False,
    os_: bool = False,
    extra: Sequence[str] = (),
) -> SandboxPolicy:
    return SandboxPolicy(
        network=bool(network),
        files=bool(files or os_),
        os=bool(os_),
        extra=tuple(extra),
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
    # Symbolic policy tuples crash CrossHair inside matches_prefix.
    # crosshair: off
    blocked = set(DANGEROUS_MODULES)
    if not policy.network:
        blocked.update(NETWORK_BLOCKED_MODULES)
    if not policy.files:
        blocked.update(FILE_BLOCKED_MODULES)
    # Subtracting policy_allowlist(policy) still clears PROCESS_MODULES and policy.extra when enabled.
    allowed = tuple(policy_allowlist(policy))
    return sorted(b for b in blocked if not matches_prefix(b, allowed))


def policy_relaxed_roots(policy: SandboxPolicy) -> frozenset[str]:
    roots: set[str] = set()
    if policy.network:
        roots.add("socket")
    if policy.files:
        roots.update({"shutil", "pathlib", "io"})
    if policy.os:
        # relaxed_roots includes process modules when policy.os is set so the callable gate allows Process/Pool/pty, not only subprocess.
        roots.update({"os", "posix", "nt", *PROCESS_MODULES})
    return frozenset(roots | _named_roots(policy.extra))


# The top-level modules whose functions a script may call only when its policy opens them.
# A script's own classes carry __module__ == "__main__", so __main__ is excluded here alongside builtins.
GATED_ROOTS: frozenset[str] = frozenset(m for m in DANGEROUS_MODULES if m not in ("builtins", "__main__") and "." not in m) | {
    "os", "socket", "_socket", "shutil", "tempfile", "sqlite3", "_sqlite3",
}


def _named_roots(names: Iterable[str]) -> set[str]:
    roots = {name.split(".", 1)[0] for name in names}
    # os functions are posix/nt callables.
    return roots | {"posix", "nt"} if "os" in roots else roots


class ImportRule(Protocol):
    """Decides which modules a script may import. Hashable, and the answer for a name never changes: verdicts are cached.

    A rule may also have ``roots``, the top-level modules it names; the calls that need them are open to the script.
    """

    def allows(self, name: str) -> bool: ...


def _covers(entry: str, name: str) -> bool:
    """smolagents' rule: an entry covers itself and its parents. A ``*`` stands for one part, and at the end for any depth.

    An entry that begins with ``*`` covers no parents, because they would be all top-level modules.
    """
    entry_parts, parts = entry.split("."), name.split(".")
    if not all(wanted in ("*", part) for wanted, part in zip(entry_parts, parts)):
        return False
    if len(parts) > len(entry_parts):
        return entry_parts[-1] == "*"
    return len(parts) == len(entry_parts) or entry_parts[0] != "*"


@dataclasses.dataclass(frozen=True, init=False)
class Allow:
    """Only the named modules and ``BASE_BUILTIN_MODULES``."""

    names: frozenset[str]

    def __init__(self, *names: str) -> None:
        object.__setattr__(self, "names", frozenset(names))

    def allows(self, name: str) -> bool:
        if any(_covers(entry, name) for entry in (*BASE_BUILTIN_MODULES, *self.names)):
            return True
        # Modules are checked by their real name (``posixpath`` / ``ntpath`` for ``os.path``).
        return name == os.path.__name__ and self.allows("os")

    @functools.cached_property
    def roots(self) -> frozenset[str]:
        if "*" in self.names:
            return GATED_ROOTS
        # Only a top-level entry ("os") or whole-package wildcard ("os.*") opens that module's call gate.
        whole = [
            root
            for name in self.names
            if (root := name[:-2] if name.endswith(".*") else name) and "." not in root
        ]
        return frozenset(_named_roots(whole))


@dataclasses.dataclass(frozen=True, init=False)
class Block:
    """Every module but the default blocklist and the named ones. *extra* wins over both."""

    blocked: frozenset[str]
    extra: frozenset[str]

    def __init__(self, *names: str, extra: Iterable[str] = ()) -> None:
        object.__setattr__(self, "blocked", SandboxPolicy().blocked.union(names))
        object.__setattr__(self, "extra", frozenset(extra))

    def allows(self, name: str) -> bool:
        return matches_prefix(name, self.extra) or not matches_prefix(name, self.blocked)

    @functools.cached_property
    def roots(self) -> frozenset[str]:
        return frozenset(_named_roots(self.extra))


@dataclasses.dataclass(frozen=True)
class Policy:
    """What a public ``Executor`` lets a script do.

    A switch that is on also opens the modules and calls it is about: ``files=True`` opens the file
    gate, gives scripts ``open``, and allows ``shutil``, ``tempfile`` and ``sqlite3`` (``pathlib``,
    ``io`` and ``glob`` still need an ``Allow`` entry); ``network=True`` allows networking modules
    and sockets; ``process=True`` allows ``subprocess``, ``multiprocessing`` and ``pty``, and gives
    scripts the real ``os`` module when the import rule allows ``os``.

    An import rule never opens ``UNGUARDABLE_MODULES`` (native code and subinterpreters), and never
    opens the functions of ``os`` or the file-blocked modules: ``os`` falls back to the filtered
    proxy unless ``process=True``, and ``files=True`` is required for file-module functions.
    """

    imports: ImportRule = Allow()
    files: bool = False
    network: bool = False
    process: bool = False
    # Names listed here would open the dangerous functions of ``sys`` and ``builtins``, which no import rule does.
    extras: ClassVar[frozenset[str]] = frozenset()

    @functools.cached_property
    def _switches(self) -> SandboxPolicy:
        return SandboxPolicy(network=self.network, files=self.files, os=self.process)

    @property
    def blocked(self) -> frozenset[str]:
        # Present so readers of active_policy().blocked work for both SandboxPolicy and Policy; the rule decides imports.
        return self._switches.blocked

    def allows(self, name: str) -> bool:
        if matches_prefix(name, UNGUARDABLE_MODULES):
            return False
        return self.imports.allows(name) or matches_prefix(name, self._switches.extras)

    @functools.cached_property
    def relaxed_roots(self) -> frozenset[str]:
        rule_roots: frozenset[str] = getattr(self.imports, "roots", frozenset())
        # An import rule lets a script import these; only ``files`` and ``process`` open their functions.
        rule_roots -= {"os", "posix", "nt", *FILE_BLOCKED_MODULES}
        roots = self._switches.relaxed_roots | _named_roots(self._switches.extras) | rule_roots
        # The functions of socket and multiprocessing that are written in C name a module with an underscore.
        return (roots | {f"_{root}" for root in roots}).difference(UNGUARDABLE_MODULES)


_T = TypeVar("_T")


def context_store(
    name: str, closed: _T, outside: _T | None = None
) -> tuple[Callable[[], _T], Callable[[_T], contextlib.AbstractContextManager[None]]]:
    """Closure-backed per-context store whose ContextVar holds only an opaque key.

    The variable holds only a key, because scripts can list and set context variables
    (``contextvars.copy_context``). The stored values live in this closure where no module
    attribute leads to them. An unknown or ended key means *closed*; an unhashable key
    raises ``TypeError``. No key (a script's thread, an empty ``Context``) means *closed*,
    unless *outside* is given. Then it means the newest value in force, or *outside* when
    there is none. Passing *outside* assumes at most one run is active at a time in this
    process.
    """
    values: dict[object, _T] = {}
    holder: ContextVar[object] = ContextVar(name, default=None)

    def current() -> _T:
        key = holder.get()
        if key is None and outside is not None:
            return (outside, *values.values())[-1]
        return values.get(key, closed)

    @contextlib.contextmanager
    def applied(value: _T) -> Generator[None]:
        key = object()
        values[key] = value
        token = holder.set(key)
        try:
            yield
        finally:
            holder.reset(token)
            del values[key]

    return current, applied


# active_policy() is the policy of the script that is running and the strict one outside a run;
# applied(policy) puts policy in force for the gates called inside the block.
active_policy: Callable[[], SandboxPolicy | Policy]
applied: Callable[[SandboxPolicy | Policy], contextlib.AbstractContextManager[None]]
active_policy, applied = context_store("active_grant", cast("SandboxPolicy | Policy", SandboxPolicy()))


def default_import_authorized(
    name: str,
    authorized_imports: Sequence[str] | None = None,
    blocked_imports: Sequence[str] | None = None,
) -> bool:
    """Whether a script may import *name*: extras win, then the blocklist decides."""
    if not name:
        return False
    extras = tuple(authorized_imports) if authorized_imports else tuple(active_policy().extras)
    if matches_prefix(name, extras):
        return True
    blocked = tuple(blocked_imports) if blocked_imports is not None else tuple(active_policy().blocked)
    return not matches_prefix(name, blocked)


def _no_alias(name: str) -> str | None:
    return None


def _no_passthrough(exc: BaseException) -> bool:
    return False


@dataclasses.dataclass(frozen=True)
class Host:
    """What the embedding application decides. One per process, installed before the first script runs.

    *import_authorized* answers whether a script may import a name, given the executor's extras and
    a blocklist (None means the active one). *module_alias* gives the second name a module object may
    be held under, or None. *passthrough* names the exceptions the engine re-raises as they are
    instead of reporting them as a script failure. *name_hints* maps a name to the sentence that is added
    to the error when a script uses that name undefined.

    ``_validate`` caches its verdict per source and does not recompute it for a new host, which is why
    the host is installed before the first script.
    """

    import_authorized: Callable[[str, Sequence[str] | None, Sequence[str] | None], bool] = default_import_authorized
    module_alias: Callable[[str], str | None] = _no_alias
    passthrough: Callable[[BaseException], bool] = _no_passthrough
    name_hints: Mapping[str, str] = dataclasses.field(default_factory=dict)


_host = Host()


def install_host(host: Host) -> None:
    global _host
    _host = host


def active_host() -> Host:
    return _host
