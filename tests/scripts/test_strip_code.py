# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for strip_code.py release stubs and stripping routines."""

from __future__ import annotations

import ast
import inspect
import threading
from typing import Any

import pytest

import plugin.framework.thread_guard as live_tg
from scripts.strip_code import (
    THREAD_GUARD_RELEASE_STUB,
    is_name_call_expr,
    iter_matching_statements,
    remove_statements,
)
from tests.testing_utils import run_in_dummy_thread


def test_thread_guard_release_stub_public_surface() -> None:
    stub_ns: dict[str, object] = {}
    exec(THREAD_GUARD_RELEASE_STUB, stub_ns)

    assert stub_ns["__all__"] == live_tg.__all__

    for fn_name in ("is_guard_proxy", "unwrap_uno", "sync_host_dispatch", "background_if_dummy_thread"):
        stub_fn = stub_ns[fn_name]
        live_fn = getattr(live_tg, fn_name)
        stub_params = [(p.name, p.kind) for p in inspect.signature(stub_fn).parameters.values()]  # type: ignore[arg-type]
        live_params = [(p.name, p.kind) for p in inspect.signature(live_fn).parameters.values()]
        assert stub_params == live_params, f"Signature mismatch for {fn_name}: {stub_params} != {live_params}"


def test_thread_guard_release_stub_has_no_postmortem_comments() -> None:
    for marker in ("What was wrong", "How it happened", "Why this change fixes it"):
        assert marker not in THREAD_GUARD_RELEASE_STUB


def test_thread_guard_release_stub_context_managers_preserve_pyuno_exception() -> None:
    import pytest
    from tests.uno_fakes import PyUnoSimulatedException

    stub_ns: dict[str, object] = {}
    exec(THREAD_GUARD_RELEASE_STUB, stub_ns)

    sync_host_dispatch = stub_ns["sync_host_dispatch"]
    in_sync_host_dispatch = stub_ns["in_sync_host_dispatch"]
    background_if_dummy_thread = stub_ns["background_if_dummy_thread"]

    err_sync = PyUnoSimulatedException("stub sync boom")
    with pytest.raises(PyUnoSimulatedException) as caught_sync:
        with sync_host_dispatch():  # type: ignore[operator]
            assert in_sync_host_dispatch() is True  # type: ignore[operator]
            raise err_sync
    assert caught_sync.value is err_sync
    assert in_sync_host_dispatch() is False  # type: ignore[operator]

    err_bg = PyUnoSimulatedException("stub bg boom")
    with pytest.raises(PyUnoSimulatedException) as caught_bg:
        with background_if_dummy_thread("proofreading"):  # type: ignore[operator]
            raise err_bg
    assert caught_bg.value is err_bg


def test_thread_guard_release_stub_background_if_dummy_thread_tags_dummy_only() -> None:
    stub_ns: dict[str, Any] = {}
    exec(THREAD_GUARD_RELEASE_STUB, stub_ns)

    background_if_dummy_thread = stub_ns["background_if_dummy_thread"]
    get_background_task_name = stub_ns["get_background_task_name"]

    assert get_background_task_name() is None
    with background_if_dummy_thread("proofreading"):
        assert get_background_task_name() is None

    def target() -> None:
        assert isinstance(threading.current_thread(), threading._DummyThread)  # type: ignore[attr-defined]
        assert get_background_task_name() is None
        with background_if_dummy_thread("proofreading"):
            assert get_background_task_name() == "proofreading"
        assert get_background_task_name() is None

    run_in_dummy_thread(target)


def _grammar_obs(node: ast.Expr) -> bool:
    return is_name_call_expr(node, frozenset({"grammar_obs", "_grammar_obs"}))


def test_remove_empty_if_keeps_pass() -> None:
    src = "if True:\n    grammar_obs('only')\n"
    out, n = remove_statements(src, _grammar_obs, pass_comment="stripped obs call")
    assert n == 1
    assert "pass" in out
    assert "grammar_obs(" not in out
    ast.parse(out)


def test_remove_with_siblings_deletes_without_pass() -> None:
    """A lone ``pass`` is inserted only to keep an emptied suite valid."""
    src = "if True:\n    grammar_obs('a')\n    x = 1\n    grammar_obs('b')\n"
    found = iter_matching_statements(src, _grammar_obs)
    assert len(found) == 2
    out, n = remove_statements(src, _grammar_obs)
    assert n == len(found) == 2
    assert "grammar_obs" not in out
    assert "pass" not in out
    assert "x = 1" in out
    ast.parse(out)


def test_one_line_suite_splices_pass_after_colon() -> None:
    src = "if cond: debug()\n"
    out, n = remove_statements(src, lambda node: is_name_call_expr(node, frozenset({"debug"})))
    assert n == 1
    assert out == "if cond: pass\n"
    ast.parse(out)


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("print(1); keep()\n", 1, id="test_same_line_sibling_is_kept"),
        # Two cuts share a line. Offsets must be taken from the original line.
        #
        #     Rewriting the first ``print`` in place would shift columns so the second
        #     cut deletes ``keep()`` and leaves ``print(2)``.
        pytest.param("print(1); print(2); keep()\n", 2, id="test_same_line_two_removed_calls_keep_sibling"),
    ],
)
def test_same_line_sibling_is_kept(value, expected) -> None:
    src = value
    out, n = remove_statements(src, lambda node: is_name_call_expr(node, frozenset({"print"})))
    assert n == expected
    assert "print" not in out
    assert "keep()" in out
    ast.parse(out)


def test_same_line_non_ascii_prefix_cuts_exact_char_span() -> None:
    src = 'x = "é😀"; print(1); keep()\n'
    out, n = remove_statements(src, lambda node: is_name_call_expr(node, frozenset({"print"})))
    assert n == 1
    assert out == 'x = "é😀"; keep()\n'
    ast.parse(out)


def test_one_line_suite_non_ascii_prefix_splices_pass() -> None:
    src = 'if "é😀": debug()\n'
    out, n = remove_statements(src, lambda node: is_name_call_expr(node, frozenset({"debug"})))
    assert n == 1
    assert out == 'if "é😀": pass\n'
    ast.parse(out)


def test_multiline_call_fully_removed() -> None:
    src = (
        "def f():\n"
        "    before = 1\n"
        "    grammar_obs(\n"
        "        'multi',\n"
        "        a=1,\n"
        "    )\n"
        "    after = 2\n"
    )
    out, n = remove_statements(src, _grammar_obs)
    assert n == 1
    assert "grammar_obs" not in out
    assert "before = 1" in out
    assert "after = 2" in out
    ast.parse(out)


def test_iter_matches_remove_discovery() -> None:
    src = "def f():\n    grammar_obs('a')\n    return 1\n"
    found = iter_matching_statements(src, _grammar_obs)
    assert len(found) == 1
    out, n = remove_statements(src, _grammar_obs)
    assert n == len(found)
    assert "grammar_obs" not in out


def test_remove_assert_statements_and_pass() -> None:
    src = "def f(x):\n    assert x > 0\n"
    out, n = remove_statements(src, lambda s: isinstance(s, ast.Assert), pass_comment="stripped assert")
    assert n == 1
    assert "pass  # stripped assert" in out
    tree = ast.parse(out)
    assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree))


def test_is_name_call_expr_overflow_pre_fails_closed() -> None:
    import deal

    from plugin.framework.deal_shim import DEAL_MAX_CMD_ARGS, DEAL_MAX_TOKEN
    from tests.harness.strip_bundle import deal_pre_present

    if not deal_pre_present(is_name_call_expr):
        pytest.skip("@deal.pre stripped in release bundle")
    node = ast.Expr(value=ast.Call(func=ast.Name(id="xl", ctx=ast.Load()), args=[], keywords=[]))
    with pytest.raises(deal.PreContractError):
        is_name_call_expr(node, frozenset(f"n{i}" for i in range(DEAL_MAX_CMD_ARGS + 1)))
    with pytest.raises(deal.PreContractError):
        is_name_call_expr(node, frozenset({"x" * (DEAL_MAX_TOKEN + 1)}))
    assert is_name_call_expr(node, frozenset({"xl"})) is True


@pytest.mark.parametrize("sep", ["\x0c", "\u2028"])
def test_remove_statements_uses_ast_line_numbers_with_unicode_breaks(sep: str) -> None:
    src = f's = "a{sep}b"\nprint(1)\nkeep = 2\n'
    out, n = remove_statements(src, lambda node: is_name_call_expr(node, frozenset({"print"})))
    assert n == 1
    ast.parse(out)
    assert "print(1)" not in out
    assert "keep = 2" in out
    assert f's = "a{sep}b"' in out


def test_remove_only_statement_in_except_handler_keeps_pass() -> None:
    src = "try:\n    x = 1\nexcept ValueError:\n    print(1)\n"
    out, n = remove_statements(src, lambda node: is_name_call_expr(node, frozenset({"print"})))
    assert n == 1
    ast.parse(out)
    assert "pass" in out
    assert "print(1)" not in out
