# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native tests for tests.harness.vcl_main."""

from __future__ import annotations

from plugin.doc.compound_undo import WriterCompoundUndo, _UndoAction
from plugin.draw import comments, tables
from plugin.testing_runner import native_test
from tests.harness.vcl_main import run_on_vcl_main, run_unguarded_helpers_on_vcl_main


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
            WriterCompoundUndo.close,
            WriterCompoundUndo.rollback_if_top,
            _UndoAction.undo,
            _UndoAction.redo,
        )

    helpers = current()
    assert all(hasattr(helper, "__wrapped__") for helper in helpers)
    run_unguarded_helpers_on_vcl_main()  # an office recycle does this again
    assert helpers == current()
