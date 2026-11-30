# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for strip_code.py release stubs and stripping routines."""

from __future__ import annotations

import _thread
import inspect
import threading
from typing import Any

import plugin.framework.thread_guard as live_tg
from scripts.strip_code import THREAD_GUARD_RELEASE_STUB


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

    done = threading.Event()
    exc: list[BaseException] = []

    def target() -> None:
        try:
            assert isinstance(threading.current_thread(), threading._DummyThread)  # type: ignore[attr-defined]
            assert get_background_task_name() is None
            with background_if_dummy_thread("proofreading"):
                assert get_background_task_name() == "proofreading"
            assert get_background_task_name() is None
        except BaseException as err:
            exc.append(err)
        finally:
            done.set()

    _thread.start_new_thread(target, ())
    assert done.wait(timeout=5.0), "Dummy thread timed out"
    if exc:
        raise exc[0]
