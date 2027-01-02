# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for Calc view helpers in plugin.calc.calc_utils."""

import uno

from plugin.calc.calc_utils import refuse_while_user_types, restore_copied_named_ranges
from plugin.framework.errors import CalcError
from plugin.framework.uno_context import create_property_value, execute_dispatch
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc


def _end_formula_entry(ctx, doc):
    """Return to the formula cell and commit so the entry is closed.

    While the user is pointing, ``select`` and ``.uno:GoToCell`` insert a
    reference instead of ending the entry (``ScInputHandler``, formula mode).
    ``.uno:AcceptFormula`` commits only after the edit view is active again
    (``SID_ACCEPT_FORMULA``, ``sc/sdi/scalc.sdi``).
    """
    controller = doc.getCurrentController()
    execute_dispatch(ctx, controller, ".uno:GoToCell", (create_property_value("ToPoint", "B3"),))
    execute_dispatch(ctx, controller, ".uno:AcceptFormula")


@native_test
@with_native_doc("calc", hidden=False, reuse=False)
def test_refuse_while_user_types_frozen_formula_pointing_uno(ctx, doc):
    """A formula entry stays open when the user points into a frozen pane."""
    controller = doc.getCurrentController()
    sheet = controller.getActiveSheet()
    controller.freezeAtPosition(0, 1)
    sheet.getCellRangeByName("B3").setFormula("=1+")
    execute_dispatch(ctx, controller, ".uno:GoToCell", (create_property_value("ToPoint", "B3"),))
    try:
        execute_dispatch(ctx, controller, ".uno:SetInputMode")
        execute_dispatch(ctx, controller, ".uno:GoUp")
        execute_dispatch(ctx, controller, ".uno:GoUp")
        try:
            refuse_while_user_types(ctx, doc)
            raise AssertionError("refuse_while_user_types should raise while a formula entry is open")
        except CalcError as raised:
            assert raised.code == "USER_IS_TYPING"
    finally:
        _end_formula_entry(ctx, doc)

    refuse_while_user_types(ctx, doc)
    try:
        execute_dispatch(ctx, controller, ".uno:PrintPreview")
        refuse_while_user_types(ctx, doc)
    finally:
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:ClosePreview")


@native_test
@with_native_doc("calc")
def test_restore_copied_named_ranges_reports_repaired_later_sheet_ref_uno(ctx, doc):
    sheets = doc.getSheets()
    first = sheets.getByIndex(0)
    first.setName("First")
    sheets.insertNewByName("Second", 1)
    sheets.insertNewByName("Third", 2)
    first.getCellRangeByName("A1").setValue(1.0)
    sheets.getByName("Second").getCellRangeByName("A1").setValue(42.0)

    first.NamedRanges.addNewByName(
        "LOCAL_REF",
        "Second.$A$1",
        uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=0, Column=0, Row=0),
        0,
    )
    first.getCellRangeByName("B1").setFormula("=LOCAL_REF")

    sheets.copyByName("First", "Copy", sheets.getCount())
    copy = sheets.getByName("Copy")
    assert restore_copied_named_ranges(doc, first, copy, 0, 3) == []
    doc.calculateAll()
    b1 = copy.getCellRangeByName("B1")
    assert (b1.getValue(), b1.getError()) == (42.0, 0)
