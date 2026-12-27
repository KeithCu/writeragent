# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native tests for tests.harness.vcl_main."""

from __future__ import annotations

import threading

from plugin.doc.compound_undo import WriterCompoundUndo, _UndoAction, add_undo_action
from plugin.draw import bridge, comments, tables
from plugin.framework.queue_executor import main
from plugin.testing_runner import native_test
from tests.harness.vcl_main import run_on_vcl_main, run_unguarded_helpers_on_vcl_main
from tests.testing_utils import with_native_doc


@native_test
def test_nested_call_runs_and_error_reaches_the_test_uno(ctx):
    # Posting from inside the callback would wait for a main thread that waits for us.
    assert run_on_vcl_main(ctx, lambda: run_on_vcl_main(ctx, lambda: 42)) == 42
    try:
        run_on_vcl_main(ctx, lambda: 1 // 0)
    except ZeroDivisionError:
        return
    raise AssertionError("error was swallowed")


@native_test
def test_runner_sends_unguarded_helpers_through_main_once_uno(ctx):
    def current():
        return (
            tables._ensure_table_dims,
            tables.edit_table_band,
            comments._run_page_comment_mutation,
            bridge._replace_annotations,
            WriterCompoundUndo.close,
            WriterCompoundUndo.rollback_if_top,
            _UndoAction.undo,
            _UndoAction.redo,
        )

    helpers = current()
    assert all(hasattr(helper, "__wrapped__") for helper in helpers)
    run_unguarded_helpers_on_vcl_main(ctx)  # an office recycle does this again
    assert helpers == current()


@native_test
@with_native_doc("writer")
def test_callbacks_under_solarmutex_run_directly_uno(ctx, doc):
    # Both _UndoAction.undo and main.post(..., force_queue=True) swallow exceptions, so store results.
    undo_results: list[str] = []
    um = doc.getUndoManager()
    add_undo_action(um, "probe", on_undo=lambda: undo_results.append(run_on_vcl_main(ctx, lambda: "undo")))
    um.undo()
    assert undo_results == ["undo"]

    # Ensure the queue's AsyncCallback is registered before the first force_queue item.
    main.has_async_callback()
    queue_results: list[str] = []
    done = threading.Event()

    def _queued() -> None:
        try:
            queue_results.append(run_on_vcl_main(ctx, lambda: "queued"))
        finally:
            done.set()

    main.post(_queued, force_queue=True)
    assert done.wait(timeout=10.0)
    assert queue_results == ["queued"]
