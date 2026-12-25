# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from plugin.doc.compound_undo import (
    UndoContextLeakError,
    UndoStepOrRollback,
    WriterCompoundUndo,
    add_undo_action,
    commit_or_rollback,
    undo_titles,
)
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from com.sun.star.beans import PropertyValue
from com.sun.star.table.CellContentType import EMPTY


@native_test
@with_native_doc("calc")
def test_undo_step_or_rollback_restores_calc_cells_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    a1 = sheet.getCellByPosition(0, 0)
    b1 = sheet.getCellByPosition(1, 0)
    a1.setString("keep")

    before = undo_titles(doc)
    assert before is not None

    try:
        with UndoStepOrRollback(doc, "WriterAgent: Probe rollback"):
            a1.setString("")
            b1.setValue(5)
            raise RuntimeError("boom")
    except RuntimeError as exc:
        assert str(exc) == "boom"
    else:
        raise AssertionError("Expected RuntimeError to propagate")

    assert a1.getString() == "keep"
    assert b1.getType() == EMPTY
    assert undo_titles(doc) == before


@native_test
@with_native_doc("writer", reuse=False)
def test_nested_failure_after_write_defers_to_outer_uno(ctx, doc):
    text = doc.getText()
    outer = WriterCompoundUndo(doc, "Outer")
    assert outer.entered
    try:
        def insert_and_fail():
            text.insertString(text.getEnd(), "PARTIAL", False)
            raise RuntimeError("boom")

        outcome = commit_or_rollback(doc, "Inner", insert_and_fail)
        assert outcome.rolled_back is False
        assert outcome.rollback_failure is None
        assert "PARTIAL" in text.getString()
    finally:
        outer.close()

    outcome_outer = commit_or_rollback(
        doc, "EmptyOutermost", lambda: (_ for _ in ()).throw(RuntimeError("refused"))
    )
    assert outcome_outer.rolled_back is False
    assert outcome_outer.rollback_failure is None


@native_test
@with_native_doc("writer", reuse=False)
def test_edit_that_clears_the_undo_stack_is_a_rollback_failure_uno(ctx, doc):
    um = doc.getUndoManager()
    um.reset()
    text = doc.getText()
    text.insertString(text.getEnd(), "Prev", False)
    assert len(undo_titles(doc) or ()) == 1

    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")

    def write_clear_and_fail():
        text.insertString(text.getEnd(), "PARTIAL", False)
        standard.setPropertyValue("HeaderIsOn", True)
        raise RuntimeError("boom")

    outcome = commit_or_rollback(doc, "ClearStack", write_clear_and_fail)
    assert outcome.rolled_back is False
    assert outcome.rollback_failure is not None
    assert outcome.rollback_failure.code == "ROLLBACK_FAILED"
    assert "PARTIAL" in text.getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_undo_step_or_rollback_inside_open_group_does_not_raise_uno(ctx, doc):
    um = doc.getUndoManager()
    text = doc.getText()
    um.enterUndoContext("Outer")
    try:
        try:
            with UndoStepOrRollback(doc, "Inner"):
                text.insertString(text.getEnd(), "PARTIAL", False)
                raise RuntimeError("inner boom")
        except RuntimeError as exc:
            assert str(exc) == "inner boom"
        else:
            raise AssertionError("Expected RuntimeError to propagate")
    finally:
        um.leaveUndoContext()


@native_test
@with_native_doc("writer", reuse=False)
def test_undo_step_or_rollback_reports_unbalanced_leave_uno(ctx, doc):
    um = doc.getUndoManager()
    text = doc.getText()
    try:
        with UndoStepOrRollback(doc, "WriterAgent: Probe leak"):
            text.insertString(text.getEnd(), "LEAKED", False)
            um.leaveUndoContext()
    except UndoContextLeakError as exc:
        assert exc.code == "UNDO_CONTEXT_LEAK"
        assert "no active undo context" in str(exc)
    else:
        raise AssertionError("Expected UndoContextLeakError")
    assert "LEAKED" in text.getString()


@native_test
@with_native_doc("writer")
def test_rollback_clears_redo_uno(ctx, doc):
    text = doc.getText()
    text.setString("Initial")
    um = doc.getUndoManager()
    assert um is not None

    def write_and_fail():
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        text.insertString(cur, " Added", False)
        raise RuntimeError("boom")

    outcome = commit_or_rollback(doc, "WriterAgent: RollbackRedo", write_and_fail)
    assert outcome.rolled_back is True
    assert text.getString() == "Initial"
    assert um.isRedoPossible() is False


def _set_undo_steps(ctx, steps):
    pv = PropertyValue()
    pv.Name = "nodepath"
    pv.Value = "/org.openoffice.Office.Common/Undo"
    prov = ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.configuration.ConfigurationProvider", ctx
    )
    acc = prov.createInstanceWithArguments(
        "com.sun.star.configuration.ConfigurationUpdateAccess", (pv,)
    )
    old = acc.getPropertyValue("Steps")
    acc.setPropertyValue("Steps", steps)
    acc.commitChanges()
    return old


@native_test
def test_rollback_at_full_stack_of_same_title_uno(ctx):
    old_steps = _set_undo_steps(ctx, 3)
    hidden = PropertyValue()
    hidden.Name = "Hidden"
    hidden.Value = True
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    doc = None
    try:
        doc = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, (hidden,))
        text = doc.getText()
        um = doc.getUndoManager()
        title = "WriterAgent edit"
        for i in range(3):
            with WriterCompoundUndo(doc, title):
                text.insertString(text.getEnd(), f"ok{i} ", False)

        step = UndoStepOrRollback(doc, title, what="this edit")
        try:
            with step:
                text.insertString(text.getEnd(), "PARTIAL", False)
                raise RuntimeError("boom")
        except RuntimeError as exc:
            assert str(exc) == "boom"
        else:
            raise AssertionError("Expected RuntimeError to propagate")

        assert step.rolled_back is True
        assert text.getString() == "ok0 ok1 ok2 "
        assert um.isRedoPossible() is False
    finally:
        if doc is not None:
            TestingFactory.close_doc(doc)
        _set_undo_steps(ctx, old_steps)


@native_test
@with_native_doc("calc", reuse=False)
def test_add_undo_action_survives_abandoned_close_uno(ctx, doc):
    """Preparing and abandoning a close (OnPrepareUnload) leaves custom undo callbacks active."""
    calls = []
    um = doc.getUndoManager()
    add_undo_action(um, "T", lambda: calls.append("undo"), lambda: calls.append("redo"))

    doc.setModified(False)
    controller = doc.getCurrentController()
    assert controller.suspend(True) is True
    assert controller.suspend(False) is True

    um.undo()
    assert calls == ["undo"], calls
