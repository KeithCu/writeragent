# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests: Calc shape anchor reads on live document."""

from __future__ import annotations

import time

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import PropertyValue

from plugin.calc.python.image_egress import _cell_address_key, _shape_anchor_matches_cell
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from tests.draw.draw_tool_helpers import settled_shapes


@native_test
@with_native_doc("calc")
def test_calc_page_anchored_shape_anchor_read_uno(ctx, doc):
    """Calc page-anchored shape anchor is CellRangeAddressable (REPORT37 E1)."""
    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    shape = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    draw_page.add(shape)
    # The calc doc is pooled: a leftover shape grows sheet 0's used area and
    # breaks later used-range tests (calc.test_duckdb_tools_uno).
    try:
        anchor = shape.getPropertyValue("Anchor")
        assert anchor is not None
        # A page-anchored shape's Anchor in Calc is the sheet itself, which has getRangeAddress().
        key = _cell_address_key(anchor)
        assert key is not None
        assert key[0] == 0  # Sheet index 0
        # The sheet range starts at 0,0, but a page-anchored shape is not on A1.
        assert _shape_anchor_matches_cell(shape, sheet.getCellByPosition(0, 0)) is False
    finally:
        draw_page.remove(shape)


def _png_bytes(width: int, height: int) -> bytes:
    """A valid solid-red RGB PNG of the given pixel size."""
    import struct
    import zlib

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + b"\xff\x00\x00" * width for _row in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


@native_test
@with_native_doc("calc")
def test_reanchored_plot_slots_chain_reuse_and_sweep_uno(ctx, doc):
    """Live Calc re-anchors slots beyond the formula cell; the owner tag still finds them."""
    from plugin.calc.python.image_egress import (
        _anchored_plot_slots,
        _insert_image_result_on_sheet_impl,
        _read_plot_tag,
    )

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    cell = sheet.getCellByPosition(0, 0)
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    # With no formula code, the selected cell is the plot owner.
    controller.select(cell)
    payloads = [
        {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20 + i, 10)} for i in range(3)
    ]

    def run(count: int) -> list:
        for i in range(count):
            _insert_image_result_on_sheet_impl(payloads[i], doc=doc, image_index=i, image_count=count)
        return [shape for shape, _idx in sorted(_anchored_plot_slots(sheet, cell), key=lambda s: s[1])]

    try:
        slots = run(3)
        assert len(slots) == 3
        # Calc moved slot 1's anchor off A1 to the cell under its new position.
        assert not _shape_anchor_matches_cell(slots[1], cell)
        assert _read_plot_tag(slots[1]).owner == (0, 0)
        for prev, nxt in zip(slots, slots[1:]):
            assert nxt.getPosition().X == prev.getPosition().X + prev.getSize().Width

        assert len(run(3)) == 3
        assert draw_page.getCount() == 3

        assert len(run(2)) == 2
        assert draw_page.getCount() == 2
    finally:
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))


@native_test
@with_native_doc("calc")
def test_plot_follows_formula_after_row_and_column_insert_uno(ctx, doc):
    """Inserting rows/columns above or left of the formula reuses the existing plot slots."""
    from plugin.calc.python.image_egress import _insert_image_result_on_sheet_impl, _read_plot_tag

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    payloads = [
        {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20 + i, 10)} for i in range(2)
    ]

    inserted_row = False
    inserted_col = False
    try:
        b3 = sheet.getCellByPosition(1, 2)
        controller.select(b3)
        for i in range(2):
            _insert_image_result_on_sheet_impl(payloads[i], doc=doc, image_index=i, image_count=2)
        assert draw_page.getCount() == 2
        orig_shapes = [draw_page.getByIndex(0), draw_page.getByIndex(1)]
        orig_positions = [(s.getPosition().X, s.getPosition().Y) for s in orig_shapes]

        sheet.getRows().insertByIndex(0, 1)
        inserted_row = True
        sheet.getColumns().insertByIndex(0, 1)
        inserted_col = True
        moved_positions = [(s.getPosition().X, s.getPosition().Y) for s in orig_shapes]

        c4 = sheet.getCellByPosition(2, 3)
        controller.select(c4)
        for i in range(2):
            _insert_image_result_on_sheet_impl(payloads[i], doc=doc, image_index=i, image_count=2)

        assert draw_page.getCount() == 2
        assert draw_page.getByIndex(0) == orig_shapes[0]
        assert draw_page.getByIndex(1) == orig_shapes[1]
        assert [(draw_page.getByIndex(i).getPosition().X, draw_page.getByIndex(i).getPosition().Y) for i in range(2)] == moved_positions
        assert moved_positions != orig_positions
        assert all(_read_plot_tag(draw_page.getByIndex(i)).owner == (2, 3) for i in range(2))
    finally:
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))
        if inserted_col:
            sheet.getColumns().removeByIndex(0, 1)
        if inserted_row:
            sheet.getRows().removeByIndex(0, 1)


@native_test
@with_native_doc("calc")
def test_dragged_plot_is_refreshed_in_place_uno(ctx, doc):
    """A plot dragged to another cell is refreshed in place at its new position."""
    import hashlib
    from plugin.calc.python.image_egress import _insert_image_result_on_sheet_impl, _read_plot_tag

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    b3 = sheet.getCellByPosition(1, 2)
    controller.select(b3)

    p1 = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20, 10)}
    p2 = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(30, 15)}

    try:
        _insert_image_result_on_sheet_impl(p1, doc=doc, image_index=0, image_count=1)
        assert draw_page.getCount() == 1
        shape = draw_page.getByIndex(0)
        shape.setPosition(Point(30000, 20000))
        dragged_pos = (shape.getPosition().X, shape.getPosition().Y)

        controller.select(b3)
        _insert_image_result_on_sheet_impl(p2, doc=doc, image_index=0, image_count=1)
        assert draw_page.getCount() == 1
        assert draw_page.getByIndex(0) == shape
        assert (shape.getPosition().X, shape.getPosition().Y) == dragged_pos
        tag = _read_plot_tag(shape)
        assert tag.sha == hashlib.sha256(p2["data"]).hexdigest()
        anchor = shape.getPropertyValue("Anchor").getCellAddress()
        assert tag.anchor == (anchor.Column, anchor.Row)
    finally:
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))


@native_test
@with_native_doc("calc")
def test_pasted_plot_copy_survives_recalc_uno(ctx, doc):
    """A copy-pasted plot gets a non-slot name from Calc and survives recalc."""
    from plugin.calc.python.image_egress import (
        _insert_image_result_on_sheet_impl,
        _plot_slot_index,
        _read_plot_tag,
    )

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    b3 = sheet.getCellByPosition(1, 2)
    controller.select(b3)

    p1 = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20, 10)}
    p2 = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(24, 12)}

    try:
        _insert_image_result_on_sheet_impl(p1, doc=doc, image_index=0, image_count=1)
        assert draw_page.getCount() == 1
        orig = draw_page.getByIndex(0)
        orig_sha = _read_plot_tag(orig).sha

        controller.select(orig)
        transferable = controller.getTransferable()
        h20 = sheet.getCellByPosition(7, 19)
        controller.select(h20)
        controller.insertTransferable(transferable)
        assert draw_page.getCount() == 2

        controller.select(b3)
        _insert_image_result_on_sheet_impl(p2, doc=doc, image_index=0, image_count=1)
        assert draw_page.getCount() == 2

        shapes = [draw_page.getByIndex(i) for i in range(2)]
        copies = [s for s in shapes if _plot_slot_index(s.getPropertyValue("Name")) is None]
        assert len(copies) == 1
        assert _read_plot_tag(copies[0]).sha == orig_sha
    finally:
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))


@native_test
@with_native_doc("calc")
def test_py_plot_joins_formula_undo_step_uno(ctx, doc):
    """=PY() plot placement adds no undo entry and is removed when its formula is undone."""
    from plugin.calc.python.image_egress import _insert_image_result_on_sheet_impl
    from plugin.framework.queue_executor import pump_main_thread_work_queue

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    um = doc.getUndoManager()
    assert um is not None
    um.clear()

    dispatcher = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.DispatchHelper", ctx)
    frame = controller.getFrame()
    code = "result = 4107"
    formula = f'=PY("{code}")'

    def enter_string(cell, text: str) -> None:
        controller.select(cell)
        prop = PropertyValue()
        prop.Name = "StringName"
        prop.Value = text
        dispatcher.executeDispatch(frame, ".uno:EnterString", "", 0, (prop,))

    payloads = [
        {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20 + i, 10)} for i in range(3)
    ]

    def place(count: int) -> None:
        for i in range(count):
            _insert_image_result_on_sheet_impl(payloads[i], code=code, doc=doc, image_index=i, image_count=count)

    b3 = sheet.getCellByPosition(1, 2)
    d1 = sheet.getCellByPosition(3, 0)
    try:
        enter_string(b3, formula)
        entered_formula = b3.getFormula()
        assert entered_formula != ""
        undo_titles = list(um.getAllUndoActionTitles())
        assert len(undo_titles) == 1

        # Step 1: Place 2 slots. Undo titles unchanged, names are WriterAgentPlot, WriterAgentPlot_2.
        place(2)
        assert list(um.getAllUndoActionTitles()) == undo_titles
        assert draw_page.getCount() == 2
        assert [draw_page.getByIndex(i).getPropertyValue("Name").split(" ")[0] for i in range(2)] == [
            "WriterAgentPlot",
            "WriterAgentPlot_2",
        ]

        # Step 2: Undo removes formula and plots.
        um.undo()
        pump_main_thread_work_queue(max_items=20)
        assert draw_page.getCount() == 0
        assert b3.getFormula() == ""

        # Step 3: Redo and place 2 slots again -> both plots are back.
        um.redo()
        assert b3.getFormula() == entered_formula
        place(2)
        assert draw_page.getCount() == 2
        assert list(um.getAllUndoActionTitles()) == undo_titles

        # Step 4: Type "a" then "b" in D1, undo once so redo is pending. Place 3 slots, then 1.
        enter_string(d1, "a")
        enter_string(d1, "b")
        um.undo()
        undo_before = list(um.getAllUndoActionTitles())
        redo_before = list(um.getAllRedoActionTitles())
        assert len(redo_before) > 0
        place(3)
        assert draw_page.getCount() == 3
        place(1)
        assert draw_page.getCount() == 1
        assert list(um.getAllUndoActionTitles()) == undo_before
        assert list(um.getAllRedoActionTitles()) == redo_before

        # Step 5: Undo the unrelated entry "a": WriterAgentPlot remains.
        um.undo()
        pump_main_thread_work_queue(max_items=20)
        assert draw_page.getCount() == 1
        assert draw_page.getByIndex(0).getPropertyValue("Name").startswith("WriterAgentPlot ")

        # Step 6: Undo the formula: no shapes.
        um.undo()
        pump_main_thread_work_queue(max_items=20)
        assert draw_page.getCount() == 0
    finally:
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))
        b3.setFormula("")
        d1.setFormula("")
        um.clear()


@native_test
@with_native_doc("calc")
def test_undone_formula_on_deleted_sheet_preserves_neighbour_plot_uno(ctx, doc):
    """Undoing both a =PY formula and its sheet keeps Sheet1's plot; single undo still cleans up."""
    from plugin.calc.python.image_egress import _insert_image_result_on_sheet_impl
    from plugin.framework.queue_executor import pump_main_thread_work_queue

    sheets = doc.getSheets()
    sheet1 = sheets.getByIndex(0)
    dp1 = sheet1.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet1)
    um = doc.getUndoManager()
    assert um is not None
    um.clear()

    code = "result = 4108"
    formula = f'=PY("{code}")'
    payload = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20, 10)}

    try:
        initial_sheets = sheets.getCount()
        # Place a plot on Sheet1.A1 (tool-style, no formula).
        a1 = sheet1.getCellByPosition(0, 0)
        controller.select(a1)
        _insert_image_result_on_sheet_impl(payload, doc=doc, image_index=0, image_count=1)
        assert dp1.getCount() == 1
        um.clear()

        # AutoCalc (and .uno:EnterString, which passes bInteraction=true) would
        # interpret =PY("result = 4108") inside soffice; that non-image result
        # posts clear_image_results_on_sheet and removes the Sheet2 plot this
        # test checks. UNO setFormula passes bInteraction=false and skips
        # evaluation while AutoCalc is off (ScDocFunc::SetFormulaCell in
        # sc/source/ui/docshell/docfunc.cxx), while still recording the cell's
        # undo step.
        doc.enableAutomaticCalculation(False)

        # Insert Sheet2 and place a =PY() plot on Sheet2.A1.
        sheets.insertNewByName("Sheet2", 1)
        assert sheets.getCount() == initial_sheets + 1
        sheet2 = sheets.getByIndex(1)
        dp2 = sheet2.getDrawPage()
        controller.setActiveSheet(sheet2)
        sheet2.getCellByPosition(0, 0).setFormula(formula)
        _insert_image_result_on_sheet_impl(payload, code=code, doc=doc, image_index=0, image_count=1)
        assert dp2.getCount() == 1

        # Ordinary single undo still passes the DrawPage identity check and removes Sheet2's plot.
        um.undo()
        pump_main_thread_work_queue(max_items=20)
        assert dp2.getCount() == 0

        # Redo and re-place on Sheet2, then undo the formula and delete Sheet2 before pumping:
        # Sheet2's proxy shifts to Sheet1, and the DrawPage identity guard preserves Sheet1's plot.
        um.redo()
        _insert_image_result_on_sheet_impl(payload, code=code, doc=doc, image_index=0, image_count=1)
        assert dp2.getCount() == 1

        um.undo()
        sheets.removeByName("Sheet2")
        pump_main_thread_work_queue(max_items=20)
        assert sheets.getCount() == initial_sheets
        assert dp1.getCount() == 1
    finally:
        while sheets.getCount() > 1:
            sheets.removeByName(sheets.getByIndex(sheets.getCount() - 1).Name)
        while dp1.getCount():
            dp1.remove(dp1.getByIndex(0))
        doc.enableAutomaticCalculation(True)
        um.clear()


@native_test
@with_native_doc("calc", reuse=False)
def test_tool_plot_insert_is_one_undo_step_uno(ctx, doc):
    """Tool plots without a formula record one 'WriterAgent: Insert plot' undo step per plot."""
    from plugin.calc.python.image_egress import _insert_image_result_on_sheet_impl
    from plugin.doc.compound_undo import _UNDO_ACTION_REGISTRIES
    from plugin.framework.i18n import _
    from plugin.framework.uno_context import get_runtime_uid

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    um = doc.getUndoManager()
    assert um is not None
    um.clear()

    c4 = sheet.getCellByPosition(2, 3)
    controller.select(c4)
    p0 = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20, 10)}
    p1 = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(24, 12)}

    def shape_facts(shape) -> tuple:
        pos = shape.getPosition()
        size = shape.getSize()
        return (
            shape.getPropertyValue("Name"),
            _cell_address_key(shape.getPropertyValue("Anchor")),
            (pos.X, pos.Y),
            (size.Width, size.Height),
            shape.getPropertyValue("Graphic").SizePixel.Width,
        )

    _insert_image_result_on_sheet_impl(p0, doc=doc, image_index=0, image_count=2)
    _insert_image_result_on_sheet_impl(p1, doc=doc, image_index=1, image_count=2)

    assert list(um.getAllUndoActionTitles()) == [_("WriterAgent: Insert plot")] * 2
    assert draw_page.getCount() == 2
    reg = _UNDO_ACTION_REGISTRIES.get(get_runtime_uid(doc))
    assert reg is not None and len(reg._actions) == 2
    orig = [shape_facts(draw_page.getByIndex(i)) for i in range(2)]

    um.undo()
    assert draw_page.getCount() == 1
    assert draw_page.getByIndex(0).getPropertyValue("Name").startswith("WriterAgentPlot ")

    um.undo()
    assert draw_page.getCount() == 0

    um.redo()
    um.redo()
    assert draw_page.getCount() == 2
    assert [shape_facts(draw_page.getByIndex(i)) for i in range(2)] == orig

    # Shrinking to 1 slot sweeps WriterAgentPlot_2; undoing restores both slots unchanged.
    _insert_image_result_on_sheet_impl(p0, doc=doc, image_index=0, image_count=1)
    assert draw_page.getCount() == 1
    um.undo()
    assert draw_page.getCount() == 2
    assert [shape_facts(draw_page.getByIndex(i)) for i in range(2)] == orig

    # Dragging a tool plot and refreshing it updates its Name anchor without adding an undo entry.
    draw_page.getByIndex(0).setPropertyValue("Anchor", sheet.getCellByPosition(4, 4))
    titles_before = list(um.getAllUndoActionTitles())
    _insert_image_result_on_sheet_impl(p0, doc=doc, image_index=0, image_count=2)
    assert list(um.getAllUndoActionTitles()) == titles_before
    assert draw_page.getCount() == 2
    assert draw_page.getByIndex(0).getPropertyValue("Name").endswith("@4,4")
    # Leave the plot undo entries on the stack; over URP, close safety comes from the harness
    # pre-close release, while the in-process listener path is pinned by
    # test_add_undo_action_releases_callbacks_on_prepare_unload_and_close.


@native_test
@with_native_doc("calc")
def test_image_note_joins_formula_undo_step_uno(ctx, doc):
    """WriterAgent image notes add no undo entry, preserve redo, and go away with the formula's undo."""
    from plugin.calc.python.image_egress import _clear_image_cell_annotation, _set_image_cell_annotation
    from plugin.framework.queue_executor import pump_main_thread_work_queue

    sheet = doc.getSheets().getByIndex(0)
    annotations = sheet.getAnnotations()
    um = doc.getUndoManager()
    assert um is not None
    um.clear()

    code = "result = 4109"
    formula = f'=PY("{code}")'

    b3 = sheet.getCellByPosition(1, 2)
    d1 = sheet.getCellByPosition(3, 0)
    try:
        # AutoCalc (and .uno:EnterString, which passes bInteraction=true) would
        # interpret =PY("result = 4109") inside soffice; that non-image result
        # posts clear_image_results_on_sheet and removes the note this test
        # checks. UNO setFormula passes bInteraction=false and skips evaluation
        # while AutoCalc is off (ScDocFunc::SetFormulaCell in
        # sc/source/ui/docshell/docfunc.cxx), while still recording the cell's
        # undo step.
        doc.enableAutomaticCalculation(False)
        b3.setFormula(formula)
        undo_titles = list(um.getAllUndoActionTitles())
        assert len(undo_titles) == 1

        _set_image_cell_annotation(doc, code, "boom")
        assert b3.getAnnotation().getString() == "WriterAgent image: boom"
        assert list(um.getAllUndoActionTitles()) == undo_titles

        um.undo()
        pump_main_thread_work_queue(max_items=20)
        assert b3.getFormula() == ""
        assert b3.getAnnotation().getString() == ""

        um.redo()
        d1.setString("a")
        d1.setString("b")
        um.undo()
        undo_before = list(um.getAllUndoActionTitles())
        redo_before = list(um.getAllRedoActionTitles())
        assert len(redo_before) > 0

        _set_image_cell_annotation(doc, code, "again")
        assert b3.getAnnotation().getString() == "WriterAgent image: again"
        _clear_image_cell_annotation(doc, code)
        assert b3.getAnnotation().getString() == ""
        assert list(um.getAllUndoActionTitles()) == undo_before
        assert list(um.getAllRedoActionTitles()) == redo_before
    finally:
        while annotations.getCount():
            annotations.removeByIndex(0)
        b3.setFormula("")
        d1.setFormula("")
        doc.enableAutomaticCalculation(True)
        um.clear()


@native_test
@with_native_doc("calc")
def test_new_plot_stands_beside_its_cell_uno(ctx, doc):
    """A new slot 0 stands just inside the cell's far edge in both LTR and RTL, anchored to the formula cell."""
    from plugin.calc.calc_utils import get_cell_geometry
    from plugin.calc.python.image_egress import _PLOT_EDGE_INSET, _anchored_plot_slots, _insert_image_result_on_sheet_impl

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    orig_layout = int(sheet.getPropertyValue("TableLayout"))
    payload = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20, 10)}

    try:
        for rtl in (False, True):
            while draw_page.getCount():
                draw_page.remove(draw_page.getByIndex(0))
            sheet.setPropertyValue("TableLayout", 1 if rtl else 0)
            b3 = sheet.getCellByPosition(1, 2)
            controller.select(b3)
            _insert_image_result_on_sheet_impl(payload, doc=doc, image_index=0, image_count=1)
            slots = _anchored_plot_slots(sheet, b3)
            assert len(slots) == 1
            shape = slots[0][0]
            cell_pos, cell_size = get_cell_geometry(sheet, b3)
            shape_pos = shape.getPosition()
            shape_size = shape.getSize()
            if rtl:
                near_edge = int(shape_pos.X) + int(shape_size.Width)
                far_edge = int(cell_pos.X)
                assert far_edge <= near_edge <= far_edge + _PLOT_EDGE_INSET
            else:
                near_edge = int(shape_pos.X)
                far_edge = int(cell_pos.X) + int(cell_size.Width)
                assert far_edge - _PLOT_EDGE_INSET <= near_edge <= far_edge
            assert _cell_address_key(shape.getPropertyValue("Anchor")) == _cell_address_key(b3)
    finally:
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))
        sheet.setPropertyValue("TableLayout", orig_layout)
        doc.getUndoManager().clear()


@native_test
@with_native_doc("calc")
def test_beside_plot_follows_cut_paste_and_xlsx_uno(ctx, doc):
    """A beside-cell plot follows Cut/Paste of its formula and survives LTR XLSX reload."""
    import os
    import tempfile
    from plugin.calc.python.image_egress import _anchored_plot_slots, _insert_image_result_on_sheet_impl

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    dispatcher = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.DispatchHelper", ctx)
    frame = controller.getFrame()
    um = doc.getUndoManager()

    code = "result = 'cut_paste_xlsx_probe'"
    formula = f'=PY("{code}")'
    payload = {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20, 10)}
    b3 = sheet.getCellByPosition(1, 2)
    f9 = sheet.getCellByPosition(5, 8)

    try:
        b3.setFormula(formula)
        _insert_image_result_on_sheet_impl(payload, code=code, doc=doc, image_index=0, image_count=1)
        assert draw_page.getCount() == 1

        controller.select(b3)
        dispatcher.executeDispatch(frame, ".uno:Cut", "", 0, ())
        controller.select(f9)
        dispatcher.executeDispatch(frame, ".uno:Paste", "", 0, ())

        _insert_image_result_on_sheet_impl(payload, code=code, doc=doc, image_index=0, image_count=1)
        assert draw_page.getCount() == 1
        assert len(_anchored_plot_slots(sheet, f9)) == 1

        with tempfile.TemporaryDirectory(prefix="wa-plot-xlsx-") as tmpdir:
            xlsx_path = os.path.join(tmpdir, "plot_beside.xlsx")
            xlsx_url = uno.systemPathToFileUrl(xlsx_path)
            save_prop = PropertyValue()
            save_prop.Name = "FilterName"
            save_prop.Value = "Calc MS Excel 2007 XML"
            doc.storeToURL(xlsx_url, (save_prop,))

            desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            hidden_prop = PropertyValue()
            hidden_prop.Name = "Hidden"
            hidden_prop.Value = True
            reloaded = desktop.loadComponentFromURL(xlsx_url, "_blank", 0, (hidden_prop,))
            reloaded_sheet = None
            reloaded_f9 = None
            try:
                reloaded_sheet = reloaded.getSheets().getByIndex(0)
                reloaded_f9 = reloaded_sheet.getCellByPosition(5, 8)
                assert len(_anchored_plot_slots(reloaded_sheet, reloaded_f9)) == 1
            finally:
                reloaded_f9 = None
                reloaded_sheet = None
                TestingFactory.close_doc(reloaded)
                reloaded = None
    finally:
        for cell in (b3, f9):
            cell.setFormula("")
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))
        um.clear()


@native_test
@with_native_doc("calc")
def test_clear_image_results_on_sheet_removes_slots_without_undo_uno(ctx, doc):
    """Clearing a cell's plots removes both slots and leaves the undo stack and a user shape."""
    from plugin.calc.python.formula_locator_cache import FormulaOrigin
    from plugin.calc.python.image_egress import _insert_image_result_on_sheet_impl, clear_image_results_on_sheet
    from plugin.doc.compound_undo import UndoLock

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    um = doc.getUndoManager()
    code = "result = [f1, f2]"
    payloads = [
        {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20, 10)},
        {"__wa_payload__": "image", "format": "png", "data": _png_bytes(24, 12)},
    ]
    b3 = sheet.getCellByPosition(1, 2)
    try:
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))
        b3.setFormula(f'=PY("{code}")')
        for idx, payload in enumerate(payloads):
            _insert_image_result_on_sheet_impl(payload, code=code, doc=doc, image_index=idx, image_count=2)
        user = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
        user.setSize(Size(3000, 2000))
        with UndoLock(doc):
            draw_page.add(user)
            user.setPropertyValue("Name", "UserPicture")
            user.setPropertyValue("Anchor", b3)
        titles = list(um.getAllUndoActionTitles())
        clear_image_results_on_sheet(doc, origin=FormulaOrigin(sheet, b3, sheet.getName(), 2, 1))
        names = [draw_page.getByIndex(i).getPropertyValue("Name") for i in range(draw_page.getCount())]
        assert names == ["UserPicture"]
        assert list(um.getAllUndoActionTitles()) == titles
    finally:
        b3.setFormula("")
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))
        um.clear()


@native_test
@with_native_doc("calc")
def test_plot_slots_survive_xlsx_reload_uno(ctx, doc):
    """Three plot slots (LTR and RTL) reuse existing shapes across XLSX reloads without duplicating."""
    import os
    import tempfile
    from plugin.calc.python.image_egress import _insert_image_result_on_sheet_impl

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    um = doc.getUndoManager()
    code = "result = [f1, f2, f3]"
    payloads = [
        {"__wa_payload__": "image", "format": "png", "data": _png_bytes(20 + i, 10 + i)}
        for i in range(3)
    ]
    b3 = sheet.getCellByPosition(1, 2)
    desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    hidden_prop = PropertyValue()
    hidden_prop.Name = "Hidden"
    hidden_prop.Value = True
    save_prop = PropertyValue()
    save_prop.Name = "FilterName"
    save_prop.Value = "Calc MS Excel 2007 XML"

    def _insert_three(target_doc):
        for idx, p in enumerate(payloads):
            _insert_image_result_on_sheet_impl(p, code=code, doc=target_doc, image_index=idx, image_count=3)

    try:
        for rtl in (False, True):
            while draw_page.getCount():
                draw_page.remove(draw_page.getByIndex(0))
            sheet.setPropertyValue("TableLayout", 1 if rtl else 0)
            b3.setFormula(f'=PY("{code}")')
            _insert_three(doc)
            assert draw_page.getCount() == 3

            with tempfile.TemporaryDirectory(prefix="wa-plot-xlsx-slots-") as tmpdir:
                xlsx_1 = uno.systemPathToFileUrl(os.path.join(tmpdir, "slots1.xlsx"))
                doc.storeToURL(xlsx_1, (save_prop,))
                reloaded_1 = desktop.loadComponentFromURL(xlsx_1, "_blank", 0, (hidden_prop,))
                try:
                    _insert_three(reloaded_1)
                    assert reloaded_1.getSheets().getByIndex(0).getDrawPage().getCount() == 3
                    if not rtl:
                        xlsx_2 = uno.systemPathToFileUrl(os.path.join(tmpdir, "slots2.xlsx"))
                        reloaded_1.storeToURL(xlsx_2, (save_prop,))
                        reloaded_2 = desktop.loadComponentFromURL(xlsx_2, "_blank", 0, (hidden_prop,))
                        try:
                            _insert_three(reloaded_2)
                            assert reloaded_2.getSheets().getByIndex(0).getDrawPage().getCount() == 3
                        finally:
                            TestingFactory.close_doc(reloaded_2)
                            reloaded_2 = None
                finally:
                    TestingFactory.close_doc(reloaded_1)
                    reloaded_1 = None
    finally:
        sheet.setPropertyValue("TableLayout", 0)
        b3.setFormula("")
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))
        um.clear()


@native_test
@with_native_doc("calc")
def test_rtl_side_by_side_plots_survive_xlsx_reload_uno(ctx, doc):
    """Side-by-side =PY() cells on an RTL sheet keep their own plots after XLSX reload and recalc."""
    import os
    import tempfile
    from plugin.calc.python.image_egress import _insert_image_result_on_sheet_impl, _read_plot_tag

    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    um = doc.getUndoManager()
    b3 = sheet.getCellByPosition(1, 2)
    c3 = sheet.getCellByPosition(2, 2)
    # A cached number is reset clean on xlsx import (sc/source/filter/oox/formulabuffer.cxx
    # applyCellFormulaValues, XML_n), so reload does not run the formula and delete the plots.
    # An error result stays dirty, recalcs, and that non-image result removes formula plots.
    code_b = "result = 1"
    code_c = "result = 2"
    payloads_b = [{"__wa_payload__": "image", "format": "png", "data": _png_bytes(20 + i, 10 + i)} for i in range(2)]
    payloads_c = [{"__wa_payload__": "image", "format": "png", "data": _png_bytes(30 + i, 12 + i)} for i in range(2)]

    desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    hidden_prop = PropertyValue()
    hidden_prop.Name = "Hidden"
    hidden_prop.Value = True
    save_prop = PropertyValue()
    save_prop.Name = "FilterName"
    save_prop.Value = "Calc MS Excel 2007 XML"

    def _insert_both(target_doc):
        for idx, p in enumerate(payloads_b):
            _insert_image_result_on_sheet_impl(p, code=code_b, doc=target_doc, image_index=idx, image_count=2)
        for idx, p in enumerate(payloads_c):
            _insert_image_result_on_sheet_impl(p, code=code_c, doc=target_doc, image_index=idx, image_count=2)

    try:
        sheet.setPropertyValue("TableLayout", 1)
        b3.setFormula(f'=PY("{code_b}")')
        c3.setFormula(f'=PY("{code_c}")')
        _insert_both(doc)
        assert draw_page.getCount() == 4

        with tempfile.TemporaryDirectory(prefix="wa-plot-rtl-xlsx-") as tmpdir:
            xlsx_path = uno.systemPathToFileUrl(os.path.join(tmpdir, "rtl.xlsx"))
            doc.storeToURL(xlsx_path, (save_prop,))
            reloaded = desktop.loadComponentFromURL(xlsx_path, "_blank", 0, (hidden_prop,))
            reloaded_page = None
            before_shapes = None
            after_shapes = None
            try:
                reloaded_page = reloaded.getSheets().getByIndex(0).getDrawPage()
                assert reloaded_page.getCount() == 4
                # Bind each shape once (docs/framework/uno-test-lifecycle.md): a late release
                # of a dropped proxy can detach the next one.
                before_shapes = [reloaded_page.getByIndex(i) for i in range(4)]
                before_xs = [s.getPosition().X for s in before_shapes]
                before_tags = [_read_plot_tag(s) for s in before_shapes]
                # The `;formula` mark is part of the shape name, which is what XLSX keeps.
                assert all(tag is not None and tag.by_formula for tag in before_tags)
                before_owners = [tag.owner for tag in before_tags]
                assert before_owners.count((1, 2)) == 2
                assert before_owners.count((2, 2)) == 2
                _insert_both(reloaded)
                assert reloaded_page.getCount() == 4
                after_shapes = [reloaded_page.getByIndex(i) for i in range(4)]
                after_xs = [s.getPosition().X for s in after_shapes]
                after_owners = [_read_plot_tag(s).owner for s in after_shapes]
                assert after_xs == before_xs
                assert after_owners == before_owners
            finally:
                after_shapes = None
                before_shapes = None
                reloaded_page = None
                TestingFactory.close_doc(reloaded)
                reloaded = None
    finally:
        sheet.setPropertyValue("TableLayout", 0)
        b3.setFormula("")
        c3.setFormula("")
        while draw_page.getCount():
            draw_page.remove(draw_page.getByIndex(0))
        um.clear()


def _writeragent_plots(page):
    """WriterAgentPlot shapes after in-flight URP releases have finished.

    ``settled_shapes`` waits out ``SvxShape::~SvxShape`` on the bridge release
    thread before the page is walked (docs/framework/uno-test-lifecycle.md).
    """
    return [
        shape
        for shape in settled_shapes(page)
        if str(shape.getPropertyValue("Name")).startswith("WriterAgentPlot")
    ]


@native_test
@with_native_doc("calc")
def test_py_undecodable_plot_is_error_text_uno(ctx, doc):
    """Bytes LibreOffice cannot decode become the =PY() error text, not an empty plot.

    A following SVG still returns "Image inserted". Refreshing that plot with
    undecodable bytes keeps the picture and returns the error text.
    """
    from unittest.mock import patch

    from plugin.calc.python.function import execute_python_addin
    from plugin.calc.python.workbook_state import WorkbookState

    sheet = doc.getSheets().getByIndex(0)
    page = sheet.getDrawPage()
    cell = sheet.getCellByPosition(0, 0)
    code = "plot_loadfail"
    bad = {"status": "ok", "result": {"__wa_payload__": "image", "format": "png", "data": b"this is not an image"}}
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="40"></svg>'
    good = {"status": "ok", "result": {"__wa_payload__": "image", "format": "svg", "data": svg}}

    def run(res):
        with patch("plugin.calc.python.function.run_code_in_user_venv", return_value=res):
            return execute_python_addin(ctx, code, doc=doc)

    kept = None
    try:
        for shape in _writeragent_plots(page):
            page.remove(shape)
        # AutoCalc would interpret this formula inside soffice, unmocked. That
        # run is not an image result, so it clears the plot this test keeps
        # (clear_image_results_on_sheet). UNO setFormula does not interpret
        # when AutoCalc is off (ScDocFunc::SetFormulaCell bInteraction=false,
        # sc/source/ui/docshell/docfunc.cxx). The pooled-doc reset turns it back on.
        doc.enableAutomaticCalculation(False)
        cell.setFormula(f'=PY("{code}")')

        failed = run(bad)
        assert isinstance(failed, str) and failed.startswith("Error:")
        assert "could not load image" in failed
        assert _writeragent_plots(page) == []

        assert run(good) == "Image inserted"
        kept = _writeragent_plots(page)
        assert len(kept) == 1
        assert kept[0].getPropertyValue("Graphic") is not None
        # Drop the proxy before the refresh walks the page, or its release can
        # detach the shape the slot scan is about to fetch.
        kept = None
        time.sleep(0.05)  # settled_shapes waits out this URP release (tests/draw/draw_tool_helpers.py)

        refreshed = run(bad)
        assert isinstance(refreshed, str) and refreshed.startswith("Error:")
        assert "could not load image" in refreshed
        kept = _writeragent_plots(page)
        assert len(kept) == 1
        assert kept[0].getPropertyValue("Graphic") is not None
    finally:
        kept = None
        for shape in _writeragent_plots(page):
            page.remove(shape)
        cell.setFormula("")
        st = WorkbookState.known(doc)
        if st is not None:
            WorkbookState.forget_key(st.key)


@native_test
@with_native_doc("calc")
def test_py_empty_plot_removed_on_failed_refresh_uno(ctx, doc):
    """A WriterAgentPlot with no graphic is removed when the refresh cannot load.

    The shape is anchored to A1 and has no GraphicURL. The cell text is the error.
    """
    from unittest.mock import patch

    from plugin.calc.python.function import execute_python_addin
    from plugin.calc.python.workbook_state import WorkbookState
    from plugin.doc.compound_undo import UndoLock

    sheet = doc.getSheets().getByIndex(0)
    page = sheet.getDrawPage()
    cell = sheet.getCellByPosition(0, 0)
    code = "plot_empty_refresh"
    bad = {"status": "ok", "result": {"__wa_payload__": "image", "format": "png", "data": b"this is not an image"}}
    empty = None
    try:
        for shape in _writeragent_plots(page):
            page.remove(shape)
        cell.setFormula(f'=PY("{code}")')
        empty = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
        empty.setSize(Size(3000, 2000))
        with UndoLock(doc):
            page.add(empty)
            empty.setPropertyValue("Name", "WriterAgentPlot")
            empty.setPropertyValue("Anchor", cell)
        assert empty.getPropertyValue("Graphic") is None
        # Drop the proxy before the refresh walks the page, or its release can
        # detach the shape the slot scan is about to fetch.
        empty = None
        time.sleep(0.05)  # settled_shapes waits out this URP release (tests/draw/draw_tool_helpers.py)

        with patch("plugin.calc.python.function.run_code_in_user_venv", return_value=bad):
            cell_text = execute_python_addin(ctx, code, doc=doc)
        assert isinstance(cell_text, str) and cell_text.startswith("Error:")
        assert "could not load image" in cell_text
        assert _writeragent_plots(page) == []
    finally:
        empty = None
        for shape in _writeragent_plots(page):
            page.remove(shape)
        cell.setFormula("")
        st = WorkbookState.known(doc)
        if st is not None:
            WorkbookState.forget_key(st.key)
