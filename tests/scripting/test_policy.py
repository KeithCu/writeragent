# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.contrib.compiled_python_executor.policy (blocklists, SandboxPolicy and the lists derived from it)."""

from __future__ import annotations

from pathlib import Path

import pytest

from plugin.contrib.compiled_python_executor import CodeError, Executor
from plugin.contrib.compiled_python_executor._modules import UNGUARDABLE_MODULES
from plugin.contrib.compiled_python_executor.policy import (
    FILE_BLOCKED_MODULES,
    NETWORK_BLOCKED_MODULES,
    Allow,
    Block,
    Policy,
    SandboxPolicy,
    active_policy,
    applied,
    build_sandbox_policy,
    default_import_authorized,
    policy_allowlist,
    policy_blocked_imports,
    policy_relaxed_roots,
)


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


def test_default_import_authorized_extras_win_then_the_blocklist_decides() -> None:
    """The rule a host gets when it installs none of its own."""
    assert default_import_authorized("") is False
    assert default_import_authorized("math") is True
    assert default_import_authorized("subprocess") is False
    # Extras override the blocklist and cover submodules.
    assert default_import_authorized("subprocess", ["subprocess"]) is True
    assert default_import_authorized("subprocess.sub", ["subprocess"]) is True
    # An explicit blocklist replaces the active one, even when it is empty.
    assert default_import_authorized("subprocess", None, ()) is True
    assert default_import_authorized("math", None, ("math",)) is False
    # Without one, the active policy decides.
    with applied(SandboxPolicy(network=True)):
        assert default_import_authorized("socket") is True
    assert default_import_authorized("socket") is False


def test_allow_follows_upstream_rules() -> None:
    """Allow matches smolagents' wildcard and parent-coverage semantics."""
    cases = [
        (Allow(), "math", True),
        (Allow(), "collections.abc", True),
        (Allow(), "json", False),
        (Allow("numpy"), "numpy", True),
        (Allow("numpy"), "numpy.random", False),
        (Allow("numpy.random"), "numpy", True),
        (Allow("numpy.random"), "numpy.random", True),
        (Allow("numpy.*"), "numpy", True),
        (Allow("numpy.*"), "numpy.random.mtrand", True),
        (Allow("a.*.c"), "a", True),
        (Allow("a.*.c"), "a.b.c", True),
        (Allow("a.*.c"), "x.b.c", False),
        (Allow("*.path"), "subprocess", False),
        (Allow("*.path"), "os.path", True),
        (Allow("*"), "subprocess", True),
    ]
    for rule, name, expected in cases:
        assert rule.allows(name) is expected, (rule, name)


def test_switch_opens_its_modules_and_calls() -> None:
    """A Policy capability switch allows its modules and C-extension callables (like _socket)."""
    result = Executor(policy=Policy(network=True)).run("import socket\ncallable(socket.gethostname)")
    assert result.value is True


def test_files_switch_opens_builtin_open(tmp_path: Path) -> None:
    """Policy(files=True) gives scripts open and still lets a caller override it in functions."""
    sample = tmp_path / "sample.txt"
    sample.write_text("hello", encoding="utf-8")
    result = Executor(policy=Policy(files=True)).run(f"open({str(sample)!r}, encoding='utf-8').read()")
    assert result.value == "hello"

    override = Executor(policy=Policy(files=True), functions={"open": lambda *_args, **_kw: "custom"}).run("open('x')")
    assert override.value == "custom"


def test_nested_applied_blocks_restore_the_outer_policy() -> None:
    """Equal policies are still separate grants: the end of the inner block must not drop the outer one."""
    outer, inner = SandboxPolicy(files=True), SandboxPolicy(files=True)
    with applied(outer):
        with applied(inner):
            assert active_policy() is inner
        assert active_policy() is outer
    assert active_policy() == SandboxPolicy()


@pytest.mark.parametrize("name", UNGUARDABLE_MODULES)
def test_no_import_rule_opens_native_code(name: str) -> None:
    """No public Policy import rule or switch opens native-code or subinterpreter modules."""
    for rule in (Allow("*"), Allow(name), Block(extra=[name])):
        policy = Policy(imports=rule, files=True, network=True, process=True)
        assert policy.allows(name) is False, (rule, name)
        assert name not in policy.relaxed_roots, (rule, name)
    with pytest.raises(CodeError, match="not allowed"):
        Executor(policy=Policy(imports=Allow("*"), files=True, network=True, process=True)).run("import ctypes")


@pytest.mark.parametrize(
    "rule",
    [
        Allow("*"),
        Allow("os", "tempfile", "shutil", "sqlite3", "_sqlite3"),
        Block(extra=["os", "tempfile", "shutil", "sqlite3", "_sqlite3"]),
    ],
    ids=["allow-star", "allow-named", "block-extra"],
)
def test_import_rule_does_not_open_files(rule: Allow | Block) -> None:
    """An import rule alone does not open file-module functions or the real os module."""
    closed = Executor(policy=Policy(imports=rule))
    for snippet, expected_error in (
        ("import tempfile\ntempfile.gettempdir()", "Forbidden"),
        ("import shutil\nshutil.which('python')", "Forbidden"),
        ("import sqlite3\nsqlite3.connect(':memory:')", "Forbidden"),
        ("import os\nos.listdir('.')", "Forbidden access to function: listdir"),
        ("import os\nos.system('true')", "has no attribute 'system'"),
    ):
        with pytest.raises(CodeError, match=expected_error):
            closed.run(snippet)

    opened = Executor(policy=Policy(imports=rule, files=True))
    assert isinstance(opened.run("import tempfile\ntempfile.gettempdir()").value, str)
    assert opened.run("import shutil\ncallable(shutil.which)").value is True
    assert opened.run("import sqlite3\ncon = sqlite3.connect(':memory:')\ncon.close()\nTrue").value is True
    assert isinstance(opened.run("import os\nos.listdir('.')").value, list)
    with pytest.raises(CodeError, match="has no attribute 'system'"):
        opened.run("import os\nos.system('true')")

    with_proc = Executor(policy=Policy(imports=Allow("os"), process=True))
    assert isinstance(with_proc.run("import os\nos.getpid()").value, int)


def test_allow_os_path() -> None:
    """Allow('os') allows os.path helpers via posixpath/ntpath while keeping 'import os.path' refused."""
    only_os = Executor(policy=Policy(imports=Allow("os")))
    assert only_os.run("import os\nos.path.basename(os.path.join('a', 'b'))").value == "b"
    with pytest.raises(CodeError, match="not allowed"):
        only_os.run("import os.path")

    for rule in (Allow("os.path"), Allow("os.*")):
        ex = Executor(policy=Policy(imports=rule))
        assert ex.run("import os.path\nos.path.basename(os.path.join('a', 'b'))").value == "b"
