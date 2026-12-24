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
from collections.abc import Callable, Generator, Mapping, Sequence
from contextvars import ContextVar

from ._modules import DANGEROUS_MODULES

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
    for name in policy.extra:
        root = name.split(".", 1)[0]
        roots.add(root)
        # os functions are posix/nt callables.
        if root == "os":
            roots.update({"posix", "nt"})
    return frozenset(roots)


def _policy_store() -> tuple[Callable[[], SandboxPolicy], Callable[[SandboxPolicy], contextlib.AbstractContextManager[None]]]:
    strict = SandboxPolicy()
    # A script can list the context variables and set them (``contextvars.copy_context``), so the variable holds only a
    # key. The policies are in this function, where no module attribute leads to them, and a key that ``applied`` did
    # not make means the strict policy. A value that cannot be hashed makes every gate raise TypeError, which gives no
    # access either.
    grants: dict[object, SandboxPolicy] = {}
    # A thread that a script starts begins with an empty context and has no key.
    active_grant: ContextVar[object] = ContextVar("active_grant", default=None)

    def active_policy() -> SandboxPolicy:
        """The policy of the script that is running, and the strict one outside a run."""
        return grants.get(active_grant.get(), strict)

    @contextlib.contextmanager
    def applied(policy: SandboxPolicy) -> Generator[None]:
        """Put *policy* in force for the gates called inside the block."""
        grant = object()
        grants[grant] = policy
        token = active_grant.set(grant)
        try:
            yield
        finally:
            active_grant.reset(token)
            del grants[grant]

    return active_policy, applied


active_policy, applied = _policy_store()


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
