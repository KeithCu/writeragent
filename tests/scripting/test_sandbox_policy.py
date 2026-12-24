# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.scripting.sandbox_policy (blocklists, SandboxPolicy and the lists derived from it)."""

from __future__ import annotations

from pathlib import Path

from plugin.scripting.sandbox_policy import (
    FILE_BLOCKED_MODULES,
    NETWORK_BLOCKED_MODULES,
    build_sandbox_policy,
    policy_allowlist,
    policy_blocked_imports,
    policy_relaxed_roots,
)
from scripts.plugin_import_graph import plugin_imports_any_scope

_REPO = Path(__file__).resolve().parents[2]


def test_sandbox_policy_imports_no_writeragent_host_module() -> None:
    """The policy moves with the executor, so the vendored blocklist is its only plugin dependency."""
    lpe = "plugin.contrib.smolagents.local_python_executor"
    path = _REPO / "plugin" / "scripting" / "sandbox_policy.py"
    assert plugin_imports_any_scope(path, _REPO) == {lpe, lpe + ".DANGEROUS_MODULES"}


def test_sandbox_policy_network() -> None:
    p = build_sandbox_policy(network=True)
    allowed = policy_allowlist(p)
    for mod in NETWORK_BLOCKED_MODULES:
        assert mod in allowed
    assert policy_relaxed_roots(p) == frozenset({"socket"})


def test_sandbox_policy_files() -> None:
    p = build_sandbox_policy(files=True)
    assert policy_relaxed_roots(p) == frozenset({"shutil", "pathlib", "io"})


def test_sandbox_policy_os() -> None:
    p = build_sandbox_policy(os_=True)
    assert p.files is True
    assert policy_relaxed_roots(p) == frozenset({
        "shutil",
        "pathlib",
        "io",
        "os",
        "posix",
        "nt",
        "subprocess",
        "multiprocessing",
        "_multiprocessing",
        "pty",
    })


def test_sandbox_policy_extra_modules() -> None:
    p = build_sandbox_policy(extra=("requests",))
    assert policy_relaxed_roots(p) == frozenset({"requests"})


def test_sandbox_policy_digest() -> None:
    p1 = build_sandbox_policy(network=True, files=True, extra=("requests",))
    p2 = build_sandbox_policy(network=True, files=True, extra=("requests",))
    assert p1 == p2

    d0 = build_sandbox_policy()
    d_net = build_sandbox_policy(network=True)
    d_files = build_sandbox_policy(files=True)
    d_os = build_sandbox_policy(os_=True)
    d_extra = build_sandbox_policy(extra=("foo",))
    assert len({d0, d_net, d_files, d_os, d_extra}) == 5


def test_policy_blocked_imports_drops_flag_and_extra_entries() -> None:
    default_policy = build_sandbox_policy()
    assert policy_allowlist(default_policy) == []
    assert policy_relaxed_roots(default_policy) == frozenset()
    default_blocked = set(policy_blocked_imports(default_policy))
    assert "subprocess" in default_blocked
    assert "socket" in default_blocked
    assert "shutil" in default_blocked
    assert "os" not in default_blocked

    net_blocked = set(policy_blocked_imports(build_sandbox_policy(network=True)))
    for mod in NETWORK_BLOCKED_MODULES:
        assert mod not in net_blocked

    files_blocked = set(policy_blocked_imports(build_sandbox_policy(files=True)))
    for mod in FILE_BLOCKED_MODULES:
        assert mod not in files_blocked
    assert "os" not in files_blocked

    os_blocked = set(policy_blocked_imports(build_sandbox_policy(os_=True)))
    assert "subprocess" not in os_blocked

    extra_blocked = set(policy_blocked_imports(build_sandbox_policy(extra=("requests",))))
    assert "requests" not in extra_blocked
