# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from typing import Any

import uno
from com.sun.star.awt import FontWeight
from com.sun.star.table import CellAddress
from com.sun.star.table.CellContentType import EMPTY, TEXT, VALUE
from com.sun.star.table.CellHoriJustify import CENTER
from com.sun.star.util import CellProtection
from com.sun.star.util.NumberFormat import LOGICAL

from plugin.calc.address_utils import parse_address
from plugin.calc.python.formula_edit import MAX_LITERAL_UNITS, PyFormula
from plugin.calc.python.workbook_state import WorkbookState
from plugin.calc.tabular_egress import insert_tabular_result_into_calc
from plugin.calc.vision_egress import insert_vision_html_into_calc
from plugin.framework.errors import CalcError
from plugin.framework.text_tokens import utf16_units
from plugin.framework.uno_context import enum_has_more
from plugin.scripting.python_runner import insert_result_into_calc
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    execute_calc_tool as _execute_calc_tool,
    note_windows_html_paste_leftover,
    with_native_doc,
)
from tests.harness.uno_profile_config import repo_venv_in_profile


@native_test
@with_native_doc("calc")
def test_undo_restores_previously_empty_cells(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["H1:I1"], "values": [["A", "B"]]})
    assert res.get("status") == "ok", f"write failed: {res}"
    assert sheet.getCellByPosition(7, 0).getString() == "A"

    doc.getUndoManager().undo()
    assert sheet.getCellByPosition(7, 0).getType() == EMPTY, "undo left H1 non-empty"
    assert sheet.getCellByPosition(8, 0).getType() == EMPTY, "undo left I1 non-empty"


@native_test
@with_native_doc("calc")
def test_refused_array_write_leaves_no_undo_step(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellByPosition(1, 1).setString("keep-me")
    undo_mgr = doc.getUndoManager()
    before = list(undo_mgr.getAllUndoActionTitles())
    was_modified = doc.isModified()

    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": "=SEQUENCE(3;2)"})
    assert res.get("status") == "error", f"occupied write should fail: {res}"
    assert res.get("code") == "SPILL_BLOCKED", res
    after = list(undo_mgr.getAllUndoActionTitles())
    assert after == before, f"refused array write left an undo step: before={before} after={after} res={res}"
    assert doc.isModified() == was_modified, "refused array write changed the modified flag"


@native_test
@with_native_doc("calc")
def test_clear_part_of_array_is_refused(ctx, doc):
    from plugin.calc.bridge import CalcBridge
    from plugin.calc.manipulator import CellManipulator
    from plugin.framework.errors import CalcError

    sheet = doc.getCurrentController().getActiveSheet()
    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A5"], "values": "=SEQUENCE(2;1)"})
    assert res.get("status") == "ok", f"array write failed: {res}"

    manipulator = CellManipulator(CalcBridge(doc))
    try:
        manipulator.clear_range("A6")
        raise AssertionError("clearing part of an array should fail")
    except CalcError as e:
        assert "is part of array" in str(e), str(e)

    manipulator.clear_range("A5:A6")
    assert sheet.getCellByPosition(0, 4).getFormula() == ""


@native_test
@with_native_doc("calc")
def test_manipulator_insert_structure_and_unmerge(ctx, doc):
    from plugin.calc.bridge import CalcBridge
    from plugin.calc.manipulator import CellManipulator

    bridge = CalcBridge(doc)
    manipulator = CellManipulator(bridge)
    sheet = bridge.get_active_sheet()
    sheet.getCellByPosition(0, 0).setString("shifted")
    manipulator.insert_structure("rows", 1, count=1)
    assert sheet.getCellByPosition(0, 0).getString() == ""
    assert sheet.getCellByPosition(0, 1).getString() == "shifted"
    merged_range = sheet.getCellRangeByPosition(0, 0, 1, 0)
    merged_range.merge(True)
    assert merged_range.getIsMerged() is True
    manipulator.merge_cells("A1:B1", center=False, unmerge=True)
    assert merged_range.getIsMerged() is False


@native_test
@with_native_doc("calc")
def test_range_sort_reorders_visible_rows(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    fixture = (
        ("Region", "Revenue"),
        ("North", 1.0),
        ("East", 9.0),
        ("South", 4.0),
        ("Mid", 4.0),
        ("West", 7.0),
    )
    sheet.getCellRangeByName("A1:B6").setDataArray(fixture)

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:B6"], "sort_column": 1, "ascending": False, "has_header": True},
    )
    assert res.get("status") == "ok", f"sort failed: {res}"
    assert "no rows moved" not in res.get("message", "")

    col_a = [row[0] for row in sheet.getCellRangeByName("A1:A6").getDataArray()]
    assert col_a == ["Region", "East", "West", "South", "Mid", "North"]

    col_b = [row[0] for row in sheet.getCellRangeByName("B1:B6").getDataArray()]
    assert col_b == ["Revenue", 9.0, 7.0, 4.0, 4.0, 1.0]

    undo_mgr = doc.getUndoManager()
    assert list(undo_mgr.getAllUndoActionTitles())[0] == "WriterAgent: Sort range"

    undo_mgr.undo()
    col_a_restored = [row[0] for row in sheet.getCellRangeByName("A1:A6").getDataArray()]
    assert col_a_restored == ["Region", "North", "East", "South", "Mid", "West"]

    undo_mgr.redo()
    col_a_redone = [row[0] for row in sheet.getCellRangeByName("A1:A6").getDataArray()]
    assert col_a_redone == ["Region", "East", "West", "South", "Mid", "North"]

    res_noop = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:B6"], "sort_column": 1, "ascending": False, "has_header": True},
    )
    assert res_noop.get("status") == "ok", f"second sort failed: {res_noop}"
    assert "no rows moved" in res_noop.get("message", "")
    col_a_after = [row[0] for row in sheet.getCellRangeByName("A1:A6").getDataArray()]
    assert col_a_after == ["Region", "East", "West", "South", "Mid", "North"]


@native_test
@with_native_doc("calc")
def test_set_style_v_align_and_merge_center_vertical_justify_uno(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    for addr, v_align, expected in (("A1", "top", 1), ("A2", "center", 2), ("A3", "bottom", 3)):
        res = _execute_calc_tool(doc, ctx, "set_style", {"range": [addr], "v_align": v_align})
        assert res.get("status") == "ok", f"set_style failed for {v_align}: {res}"
        row = int(addr[1:]) - 1
        assert sheet.getCellByPosition(0, row).getPropertyValue("VertJustify") == expected

    res_merge = _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["C1:D2"]})
    assert res_merge.get("status") == "ok", f"merge_cells failed: {res_merge}"
    c1 = sheet.getCellByPosition(2, 0)
    assert c1.getPropertyValue("VertJustify") == 2
    assert c1.getPropertyValue("HoriJustify") == CENTER


def _portion_looks(cell: Any) -> list[tuple[str, float, float, int, str]]:
    return [
        (
            portion.getString(),
            float(portion.getPropertyValue("CharWeight")),
            float(portion.getPropertyValue("CharHeight")),
            int(portion.getPropertyValue("CharColor")),
            str(portion.getPropertyValue("CharPosture")),
        )
        for portion in _portions(cell)
    ]


@native_test
@with_native_doc("calc")
def test_set_style_paints_color_and_size_on_hard_formatted_runs_uno(ctx, doc):
    """insert_html stamps colour and size on each run; set_style must rewrite those runs and undo in one step."""
    sheet = doc.getCurrentController().getActiveSheet()
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": "<b>rent</b> and <i>more</i>"})
    assert res.get("status") == "ok", res
    note_windows_html_paste_leftover()
    cell = sheet.getCellByPosition(0, 0)
    before = _portion_looks(cell)

    styled = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1"], "font_color": "#c00000", "font_size": 14})
    assert styled.get("status") == "ok", styled
    looks = _portion_looks(cell)
    assert looks, looks
    assert all(height == 14.0 and color == 0xC00000 for _text, _weight, height, color, _posture in looks), looks
    by_text = {text: (weight, posture) for text, weight, _height, _color, posture in looks}
    assert by_text["rent"][0] == FontWeight.BOLD, looks
    assert "ITALIC" in by_text["more"][1], looks
    assert cell.getPropertyValue("CharHeight") == 14.0
    assert cell.getPropertyValue("CharColor") == 0xC00000

    doc.getUndoManager().undo()
    assert _portion_looks(cell) == before
    assert cell.getString() == "rent and more"


@native_test
@with_native_doc("calc")
def test_set_style_paints_hard_formatted_cell_inside_plain_range_uno(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellByPosition(0, 0).setString("plain")
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "B1", "html": "<b>rent</b> and more"})
    assert res.get("status") == "ok", res
    note_windows_html_paste_leftover()
    sheet.getCellByPosition(2, 0).setValue(3)
    rich = sheet.getCellByPosition(1, 0)
    before_rich = _portion_looks(rich)

    styled = _execute_calc_tool(
        doc, ctx, "set_style", {"range": ["A1:C1"], "font_color": "#c00000", "font_size": 14}
    )
    assert styled.get("status") == "ok", styled
    plain = sheet.getCellByPosition(0, 0)
    assert plain.getPropertyValue("CharColor") == 0xC00000
    assert plain.getPropertyValue("CharHeight") == 14.0
    looks = _portion_looks(rich)
    assert all(height == 14.0 and color == 0xC00000 for _text, _weight, height, color, _posture in looks), looks
    assert any(text == "rent" and weight == FontWeight.BOLD for text, weight, _h, _c, _p in looks), looks
    assert sheet.getCellByPosition(2, 0).getPropertyValue("CharColor") == 0xC00000
    assert sheet.getCellByPosition(2, 0).getPropertyValue("CharHeight") == 14.0

    doc.getUndoManager().undo()
    assert plain.getPropertyValue("CharColor") != 0xC00000
    assert _portion_looks(rich) == before_rich
    assert sheet.getCellByPosition(2, 0).getValue() == 3


@native_test
@with_native_doc("calc")
def test_set_style_keeps_run_size_when_painting_uniform_color_uno(ctx, doc):
    """When a colour paint makes every run the same, PutData can move the shared size onto the cell; the later cell write must not drop 18 pt."""
    sheet = doc.getCurrentController().getActiveSheet()
    html = '<span style="font-size:18pt"><span style="color:#ff0000">rent</span> and more</span>'
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": html})
    assert res.get("status") == "ok", res
    note_windows_html_paste_leftover()
    cell = sheet.getCellByPosition(0, 0)
    before = _portion_looks(cell)

    styled = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1"], "font_color": "#0000ff"})
    assert styled.get("status") == "ok", styled
    looks = _portion_looks(cell)
    assert looks, looks
    assert all(height == 18.0 and color == 255 for _text, _weight, height, color, _posture in looks), looks

    doc.getUndoManager().undo()
    assert _portion_looks(cell) == before


@native_test
@with_native_doc("calc")
def test_set_style_keeps_named_cell_style_height_uno(ctx, doc):
    """A colour-only set_style on a named-style cell must leave CharHeight inherited so a later style size still applies."""
    sheet = doc.getCurrentController().getActiveSheet()
    styles = doc.getStyleFamilies().getByName("CellStyles")
    if not styles.hasByName("Mine"):
        styles.insertByName("Mine", doc.createInstance("com.sun.star.style.CellStyle"))
    styles.getByName("Mine").setPropertyValue("CharHeight", 12.0)
    cell = sheet.getCellByPosition(0, 0)
    cell.setString("rent and more")
    cell.setPropertyValue("CellStyle", "Mine")
    cursor = cell.createTextCursor()
    cursor.gotoStart(False)
    cursor.goRight(4, True)
    cursor.setPropertyValue("CharColor", 0xFF0000)

    styled = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1"], "font_color": "#0000ff"})
    assert styled.get("status") == "ok", styled
    looks = _portion_looks(cell)
    assert looks, looks
    assert all(color == 255 for _text, _weight, _height, color, _posture in looks), looks
    assert cell.getPropertyState("CharHeight").value == "DEFAULT_VALUE"


@native_test
@with_native_doc("calc")
def test_set_style_does_not_stamp_color_on_uncolored_runs_uno(ctx, doc):
    """A bold word with no colour of its own must keep CharColor inherited so a conditional format can still colour the text."""
    sheet = doc.getCurrentController().getActiveSheet()
    cell = sheet.getCellByPosition(0, 0)
    cell.setString("rent and more")
    cursor = cell.createTextCursor()
    cursor.gotoStart(False)
    cursor.goRight(4, True)
    cursor.setPropertyValue("CharWeight", FontWeight.BOLD)

    styled = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1"], "font_color": "#ff0000"})
    assert styled.get("status") == "ok", styled
    assert cell.getPropertyValue("CharColor") == 0xFF0000
    portions = _portions(cell)
    assert portions, portions
    assert all(portion.getPropertyValue("CharColor") == 0xFF0000 for portion in portions), [
        (portion.getString(), portion.getPropertyValue("CharColor")) for portion in portions
    ]
    assert all(portion.getPropertyState("CharColor").value == "DEFAULT_VALUE" for portion in portions), [
        (portion.getString(), portion.getPropertyState("CharColor").value) for portion in portions
    ]


@native_test
@with_native_doc("calc")
def test_refuse_occupied_cells_uno(ctx, doc):
    from plugin.calc.manipulator import refuse_occupied_cells
    from plugin.framework.errors import CalcError

    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellByPosition(0, 0).setValue(0)
    sheet.getCellByPosition(1, 0).setFormula('=""')
    sheet.getCellByPosition(2, 0).setString("text")

    annotations = sheet.getAnnotations()
    annotations.insertNew(sheet.getCellByPosition(3, 0).getCellAddress(), "note")
    sheet.getCellByPosition(4, 0).setPropertyValue("CellBackColor", 0xFFFF00)

    try:
        refuse_occupied_cells(sheet, 0, 0, 4, 0)
        raise AssertionError("occupied range should raise CalcError")
    except CalcError as e:
        msg = str(e)
        assert "3 cell(s)" in msg, msg
        assert "(first: A1)" in msg, msg

    refuse_occupied_cells(sheet, 3, 0, 4, 0)


@native_test
@with_native_doc("calc")
def test_py_inside_its_data_range_is_refused(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellByPosition(0, 0).setValue(1)
    sheet.getCellByPosition(0, 1).setValue(2)

    res = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1"], "values": '=PY("result = np.sum(data)"; A1:A2)'},
    )
    assert res.get("status") == "error", res
    assert res.get("code") == "PY_CIRCULAR", res
    assert res.get("suggested_call", {}).get("arguments", {}).get("range") == ["Sheet1.B1"], res
    assert sheet.getCellByPosition(0, 0).getValue() == 1.0


@native_test
@with_native_doc("calc")
def test_bang_ref_formula_evaluates_uno(ctx, doc):
    sheets = doc.getSheets()
    sheets.insertNewByName("Orders", 1)
    sheets.insertNewByName("My Sheet", 2)
    sheets.getByName("Orders").getCellByPosition(0, 0).setValue(5)
    sheets.getByName("My Sheet").getCellByPosition(0, 0).setValue(11)
    active = doc.getCurrentController().getActiveSheet()

    res = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["D1:D2"], "values": [["=Orders!A1*2"], ["='My Sheet'!A1"]]},
    )
    assert res.get("status") == "ok", res
    assert "error_cells" not in res, res
    c1 = active.getCellByPosition(3, 0)
    c2 = active.getCellByPosition(3, 1)
    assert c1.getError() == 0 and c1.getValue() == 10.0, (c1.getError(), c1.getValue())
    assert c1.getFormula() == "=$Orders.A1*2", c1.getFormula()
    assert c2.getError() == 0 and c2.getValue() == 11.0, (c2.getError(), c2.getValue())

    missing_res = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["D3"], "values": "=Missing!A1"},
    )
    assert missing_res.get("error_cells"), missing_res
    formula_warns = [w for w in missing_res.get("warnings", []) if w.get("code") == "FORMULA_ERROR"]
    assert formula_warns and "Formulas use Calc syntax:" in formula_warns[0]["message"], formula_warns


@native_test
@with_native_doc("calc")
def test_repeated_row_formula_warns_without_rewriting_uno(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    for row_idx, val in enumerate((1, 2, 3), start=1):
        sheet.getCellByPosition(1, row_idx).setValue(val)

    res = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["C2:C4"], "values": [["=B2*2"], ["=B2*2"], ["=B2*2"]]},
    )
    assert res.get("status") == "ok", res
    warns = [w for w in res.get("warnings", []) if w.get("code") == "REPEATED_FORMULA"]
    assert warns and warns[0].get("suggested_call", {}).get("arguments", {}).get("values") == "=B2*2", res
    assert [sheet.getCellByPosition(2, r).getValue() for r in (1, 2, 3)] == [2.0, 2.0, 2.0]


@native_test
@with_native_doc("calc")
def test_py_literal_newlines_are_repaired_on_write(ctx, doc):
    from plugin.calc.python.workbook_state import WorkbookState

    try:
        sheet = doc.getCurrentController().getActiveSheet()

        res_a = _execute_calc_tool(
            doc,
            ctx,
            "write_range",
            {"range": ["A1"], "values": '=PY("x = 2\\nresult = x * 21")'},
        )
        res_b = _execute_calc_tool(
            doc,
            ctx,
            "write_range",
            {"range": ["B1"], "values": '=PY("s = ""a\\nb""\\nresult = len(s)")'},
        )
        res_c = _execute_calc_tool(
            doc,
            ctx,
            "write_range",
            {"range": ["C1"], "values": '=PY("# total\\nresult = 6 * 7")'},
        )
        doc.calculateAll()

        for res in (res_a, res_b, res_c):
            assert res.get("status") == "ok", res
            assert "Err:" not in res.get("message", ""), res

        a1 = sheet.getCellByPosition(0, 0)
        assert a1.getError() == 0
        assert a1.getValue() == 42.0
        assert "\n" in a1.getFormula()

        b1 = sheet.getCellByPosition(1, 0)
        assert b1.getError() == 0
        assert b1.getValue() == 3.0

        c1 = sheet.getCellByPosition(2, 0)
        assert c1.getError() == 0
        assert c1.getValue() == 42.0
    finally:
        st = WorkbookState.known(doc)
        if st is not None:
            WorkbookState.forget_key(st.key)


@native_test
@with_native_doc("calc")
def test_anchor_expanded_write_counts_overwritten_cells(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellByPosition(0, 0).setString("old")
    sheet.getCellByPosition(1, 1).setValue(7)

    res = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1"], "values": [["x", "y"], ["z", 1]]},
    )
    assert res.get("status") == "ok", res
    assert "overwrote 2 non-empty cell(s)" in res.get("message", ""), res
    assert sheet.getCellByPosition(0, 0).getString() == "x"
    assert sheet.getCellByPosition(1, 1).getValue() == 1.0


def _format_key(doc, format_str: str) -> int:
    formats = doc.getNumberFormats()
    locale = doc.getPropertyValue("CharLocale")
    key = formats.queryKey(format_str, locale, False)
    if key == -1:
        key = formats.addNew(format_str, locale)
    return int(key)


def _cell_key(sheet, col: int, row: int) -> int:
    return int(sheet.getCellByPosition(col, row).getPropertyValue("NumberFormat"))


@native_test
@with_native_doc("calc")
def test_s29_restore_keeps_date_column_after_near_miss_text_uno(ctx, doc):
    """A near-miss text (08/05/2026) into a YYYY-MM-DD cell keeps the date key; an apostrophe literal keeps @."""
    sheet = doc.getCurrentController().getActiveSheet()
    date_key = _format_key(doc, "YYYY-MM-DD")
    text_key = _format_key(doc, "@")
    sheet.getCellRangeByPosition(0, 0, 3, 0).setPropertyValue("NumberFormat", date_key)

    # Control: a raw string commit of the same near-miss text rewrites the cell to @.
    sheet.getCellRangeByPosition(3, 0, 3, 0).setDataArray((("08/05/2026",),))
    assert _cell_key(sheet, 3, 0) == text_key, "raw setDataArray should force @ on a near-miss text"

    res = _execute_calc_tool(
        doc, ctx, "write_range", {"range": ["A1:C1"], "values": [["2026-08-08", "08/05/2026", "'2026-08-08"]]}
    )
    assert res.get("status") == "ok", res
    a1 = sheet.getCellByPosition(0, 0)
    assert a1.getType() == VALUE and a1.getString() == "2026-08-08", (a1.getType(), a1.getString())
    b1 = sheet.getCellByPosition(1, 0)
    assert b1.getString() == "08/05/2026"
    assert _cell_key(sheet, 1, 0) == date_key, f"S29 restore missing: B1 key {_cell_key(sheet, 1, 0)} != {date_key}"
    assert _cell_key(sheet, 2, 0) == text_key, "apostrophe literal must keep @ (S18)"
    # The restored key is the real cell format: a serial typed into B1 renders as an ISO date.
    b1.setValue(46242)
    assert b1.getString() == "2026-08-08", b1.getString()


@native_test
@with_native_doc("calc")
def test_s29_restore_groups_by_prior_key_uno(ctx, doc):
    """Checkerboard of two keys over A1:B4: every text cell gets its own prior key back."""
    sheet = doc.getCurrentController().getActiveSheet()
    date_key = _format_key(doc, "YYYY-MM-DD")
    num_key = _format_key(doc, "0.00")
    expected = {}
    for row in range(4):
        for col in range(2):
            key = date_key if (row + col) % 2 == 0 else num_key
            sheet.getCellByPosition(col, row).setPropertyValue("NumberFormat", key)
            expected[(col, row)] = key

    # Every value must miss the ISO gate (no 2026-08-08 or 12:30 shapes) so all eight commit as
    # text and go through the S29 restore rather than the temporal format pass.
    values = [["08/05/2026", "1,234"], ["50%", "$5"], ["$12", "08/06/2026"], ["2,345", "75%"]]
    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B4"], "values": values})
    assert res.get("status") == "ok", res
    after = {(col, row): _cell_key(sheet, col, row) for (col, row) in expected}
    assert after == expected, f"restored keys differ: {after} != {expected}"
    assert sheet.getCellByPosition(1, 0).getString() == "1,234"


@native_test
@with_native_doc("calc")
def test_s29_batched_restore_large_column_uno(ctx, doc):
    """3000 text cells into a date column keep their date key; the elapsed time is printed, not asserted."""
    import time

    sheet = doc.getCurrentController().getActiveSheet()
    date_key = _format_key(doc, "YYYY-MM-DD")
    sheet.getCellRangeByPosition(0, 0, 0, 2999).setPropertyValue("NumberFormat", date_key)
    values = [["08/05/2026" if i % 10 == 0 else f"note {i}"] for i in range(3000)]

    t0 = time.perf_counter()
    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:A3000"], "values": values})
    elapsed = time.perf_counter() - t0
    print(f"write_range 3000 text cells into a date column: {elapsed:.2f}s")
    assert res.get("status") == "ok", res
    # Only the near-miss rows (every tenth) are rewritten to @ by Calc, so they are the ones that
    # prove the restore reached the whole column; a note row is the no-op control.
    lost = [row for row in range(0, 3000, 10) if _cell_key(sheet, 0, row) != date_key]
    assert not lost, f"near-miss rows lost their date key: {lost[:5]} ({len(lost)} of 300)"
    assert _cell_key(sheet, 0, 2999) == date_key, "A3000 (note row) lost its date key"
    assert sheet.getCellByPosition(0, 2990).getString() == "08/05/2026"


@native_test
@with_native_doc("calc")
def test_range_sort_then_by_breaks_ties(ctx, doc):
    """Multi-key sort_range breaks ties, records one undo step, and leaves no leftover keys."""
    sheet = doc.getCurrentController().getActiveSheet()
    rows = [
        ["Product", "Revenue"],
        ["Widget", 1200],
        ["Gadget", 850],
        ["Tool", 2100],
        ["Device", 1200],
        ["Bolt", 1200],
    ]
    w_res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B6"], "values": rows})
    assert w_res.get("status") == "ok", w_res

    def col_a() -> list[str]:
        return [sheet.getCellByPosition(0, r).getString() for r in range(6)]

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {
            "range": ["A1:B6"],
            "sort_column": 1,
            "ascending": False,
            "then_by": [{"column": 0, "ascending": True}],
            "has_header": True,
        },
    )
    assert res.get("status") == "ok", res
    assert col_a() == ["Product", "Tool", "Bolt", "Device", "Widget", "Gadget"]

    undo_mgr = doc.getUndoManager()
    assert undo_mgr.getCurrentUndoActionTitle() == "WriterAgent: Sort range"
    undo_mgr.undo()
    assert col_a() == ["Product", "Widget", "Gadget", "Tool", "Device", "Bolt"]

    undo_mgr.redo()
    assert col_a() == ["Product", "Tool", "Bolt", "Device", "Widget", "Gadget"]

    res_again = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {
            "range": ["A1:B6"],
            "sort_column": 1,
            "ascending": False,
            "then_by": [{"column": 0, "ascending": True}],
            "has_header": True,
        },
    )
    assert res_again.get("status") == "ok", res_again
    assert "no rows moved" in res_again.get("message", "")

    res_one = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:B6"], "sort_column": 0, "ascending": True, "has_header": True},
    )
    assert res_one.get("status") == "ok", res_one
    assert col_a() == ["Product", "Bolt", "Device", "Gadget", "Tool", "Widget"]


@native_test
@with_native_doc("calc")
def test_range_sort_then_by_reports_tie_only_move(ctx, doc):
    """Reordering only tied rows must not report 'no rows moved'."""
    sheet = doc.getCurrentController().getActiveSheet()
    rows = [
        ["Product", "Revenue"],
        ["Tool", 2100],
        ["Widget", 1200],
        ["Device", 1200],
        ["Gadget", 850],
    ]
    w_res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B5"], "values": rows})
    assert w_res.get("status") == "ok", w_res

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {
            "range": ["A1:B5"],
            "sort_column": 1,
            "ascending": False,
            "then_by": [{"column": 0, "ascending": True}],
            "has_header": True,
        },
    )
    assert res.get("status") == "ok", res
    assert "no rows moved" not in res.get("message", "")
    col_a = [sheet.getCellByPosition(0, r).getString() for r in range(5)]
    assert col_a == ["Product", "Tool", "Device", "Widget", "Gadget"]


def _sort_warning_cells(res: dict[str, Any]) -> str:
    warnings = res.get("warnings") or []
    return " ".join(str(w.get("message", "")) for w in warnings)


@native_test
@with_native_doc("calc")
def test_sort_range_warns_when_total_row_is_included(ctx, doc):
    """A total row inside the sort range still sorts, and the warning names its new cell."""
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:B1").setDataArray((("Item", "Amount"),))
    sheet.getCellRangeByName("A2:B4").setDataArray((("South", 2.0), ("North", 1.0), ("East", 3.0)))
    sheet.getCellByPosition(0, 4).setString("Total")
    sheet.getCellByPosition(1, 4).setFormula("=SUM(B2:B4)")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:B5"], "sort_column": 0, "ascending": False, "has_header": True},
    )
    assert res.get("status") == "ok", res
    assert "no rows moved" not in res.get("message", "")
    names = [sheet.getCellByPosition(0, r).getString() for r in range(1, 5)]
    assert "Total" in names
    total_row = names.index("Total") + 1
    warn = _sort_warning_cells(res)
    assert f"B{total_row + 1}" in warn, res
    assert "without the total row" in warn


@native_test
@with_native_doc("calc")
def test_sort_range_without_total_row_gives_no_warning(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:B1").setDataArray((("Item", "Amount"),))
    sheet.getCellRangeByName("A2:B4").setDataArray((("South", 2.0), ("North", 1.0), ("East", 3.0)))
    sheet.getCellByPosition(0, 4).setString("Total")
    sheet.getCellByPosition(1, 4).setFormula("=SUM(B2:B4)")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:B4"], "sort_column": 0, "ascending": True, "has_header": True},
    )
    assert res.get("status") == "ok", res
    assert "no rows moved" not in res.get("message", "")
    assert not res.get("warnings"), res
    assert sheet.getCellByPosition(0, 4).getString() == "Total"
    assert "SUM" in sheet.getCellByPosition(1, 4).getFormula()


@native_test
@with_native_doc("calc")
def test_sort_range_own_row_formulas_give_no_warning(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:E1").setDataArray((("Item", "Skip", "Qty", "Price", "Line"),))
    sheet.getCellRangeByName("A2:A4").setDataArray((("South",), ("North",), ("East",)))
    sheet.getCellRangeByName("C2:D4").setDataArray(((2.0, 5.0), (1.0, 4.0), (3.0, 6.0)))
    sheet.getCellByPosition(4, 1).setFormula("=C2*D2")
    sheet.getCellByPosition(4, 2).setFormula("=C3*D3")
    sheet.getCellByPosition(4, 3).setFormula("=C4*D4")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:E4"], "sort_column": 0, "ascending": True, "has_header": True},
    )
    assert res.get("status") == "ok", res
    assert "no rows moved" not in res.get("message", "")
    assert not res.get("warnings"), res


@native_test
@with_native_doc("calc")
def test_sort_range_warns_on_running_balance(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:E1").setDataArray((("Item", "Skip", "Skip2", "Amount", "Balance"),))
    sheet.getCellRangeByName("A2:A4").setDataArray((("South",), ("North",), ("East",)))
    sheet.getCellRangeByName("D2:D4").setDataArray(((2.0,), (1.0,), (3.0,)))
    sheet.getCellByPosition(4, 1).setFormula("=D2")
    sheet.getCellByPosition(4, 2).setFormula("=E2+D3")
    sheet.getCellByPosition(4, 3).setFormula("=E3+D4")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:E4"], "sort_column": 0, "ascending": True, "has_header": True},
    )
    assert res.get("status") == "ok", res
    assert "no rows moved" not in res.get("message", "")
    warn = _sort_warning_cells(res)
    assert warn, res
    assert "without the total row" in warn
    assert "E2" in warn, res
    assert "E3" in warn, res
    assert "E4" not in warn, res


@native_test
@with_native_doc("calc")
def test_sort_range_share_of_total_gives_no_warning(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:C1").setDataArray((("Item", "Amt", "Share"),))
    sheet.getCellRangeByName("A2:B4").setDataArray((("South", 2.0), ("North", 1.0), ("East", 5.0)))
    sheet.getCellByPosition(2, 1).setFormula("=B2/SUM($B$2:$B$4)")
    sheet.getCellByPosition(2, 2).setFormula("=B3/SUM($B$2:$B$4)")
    sheet.getCellByPosition(2, 3).setFormula("=B4/SUM($B$2:$B$4)")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:C4"], "sort_column": 1, "ascending": False, "has_header": True},
    )
    assert res.get("status") == "ok", res
    assert "no rows moved" not in res.get("message", "")
    assert not res.get("warnings"), res


@native_test
@with_native_doc("calc")
def test_sort_range_total_row_staying_last_gives_no_warning(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:B1").setDataArray((("Item", "Amount"),))
    sheet.getCellRangeByName("A2:B4").setDataArray((("South", 2.0), ("North", 1.0), ("East", 5.0)))
    sheet.getCellByPosition(0, 4).setString("Total")
    sheet.getCellByPosition(1, 4).setFormula("=SUM(B2:B4)")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:B5"], "sort_column": 1, "ascending": True, "has_header": True},
    )
    assert res.get("status") == "ok", res
    assert "no rows moved" not in res.get("message", "")
    assert not res.get("warnings"), res
    assert sheet.getCellByPosition(0, 4).getString() == "Total"
    assert "SUM" in sheet.getCellByPosition(1, 4).getFormula()


@native_test
@with_native_doc("calc")
def test_sort_range_warns_when_formula_reads_column_outside_range(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:D1").setDataArray((("Item", "Amt", "Calc", "Rate"),))
    sheet.getCellRangeByName("A2:B4").setDataArray((("South", 2.0), ("North", 1.0), ("East", 5.0)))
    sheet.getCellRangeByName("D2:D4").setDataArray(((10.0,), (20.0,), (30.0,)))
    sheet.getCellByPosition(2, 1).setFormula("=B2*D2")
    sheet.getCellByPosition(2, 2).setFormula("=B3*D3")
    sheet.getCellByPosition(2, 3).setFormula("=B4*D4")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:C4"], "sort_column": 1, "ascending": False, "has_header": True},
    )
    assert res.get("status") == "ok", res
    warn = _sort_warning_cells(res)
    assert "C2" in warn, res
    assert "C3" in warn, res
    assert "C4" in warn, res


@native_test
@with_native_doc("calc")
def test_sort_range_warns_when_formula_reads_relative_cell_above(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellByPosition(0, 0).setString("Rate")
    sheet.getCellByPosition(1, 0).setValue(10.0)
    sheet.getCellRangeByName("A2:C2").setDataArray((("Item", "Amt", "Calc"),))
    sheet.getCellRangeByName("A3:B5").setDataArray((("South", 2.0), ("North", 1.0), ("East", 5.0)))
    sheet.getCellByPosition(2, 2).setFormula("=B3*B1")
    sheet.getCellByPosition(2, 3).setFormula("=B4*$B$1")
    sheet.getCellByPosition(2, 4).setFormula("=B5*$B$1")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A2:C5"], "sort_column": 1, "ascending": False, "has_header": True},
    )
    assert res.get("status") == "ok", res
    warn = _sort_warning_cells(res)
    assert "C4" in warn, res
    assert "C3" not in warn, res
    assert "C5" not in warn, res


@native_test
@with_native_doc("calc")
def test_sort_range_already_ordered_merge_says_no_rows_moved(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:C1").setDataArray((("Item", "Amt", "Note"),))
    sheet.getCellRangeByName("A2:B4").setDataArray((("A", 1.0), ("B", 2.0), ("C", 3.0)))
    sheet.getCellRangeByName("B6:C6").merge(True)

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:C6"], "sort_column": 0, "ascending": True, "has_header": True},
    )
    assert res.get("status") == "ok", res
    message = res.get("message", "")
    assert "no rows moved" in message, res
    assert "merged cells" in message, res
    names = [sheet.getCellByPosition(0, r).getString() for r in range(1, 4)]
    assert names == ["A", "B", "C"]


@native_test
@with_native_doc("calc")
def test_sort_range_merged_cells_names_the_merge(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:B1").setDataArray((("Item", "Amount"),))
    sheet.getCellRangeByName("A2:B4").setDataArray((("South", 2.0), ("North", 1.0), ("East", 3.0)))
    sheet.getCellRangeByName("A2:B2").merge(True)

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:B4"], "sort_column": 0, "ascending": True, "has_header": True},
    )
    assert res.get("status") == "ok", res
    message = res.get("message", "")
    assert "merged cells" in message, res
    assert "A2:B2" in message, res
    assert "unmerge=true" in message, res
    names = [sheet.getCellByPosition(0, r).getString() for r in range(1, 4)]
    assert names == ["South", "North", "East"]


@native_test
@with_native_doc("calc")
def test_sort_range_array_formula_names_the_array(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:B1").setDataArray((("Item", "Amount"),))
    sheet.getCellRangeByName("A2:B4").setDataArray((("South", 2.0), ("North", 1.0), ("East", 3.0)))
    sheet.getCellRangeByName("C2:C4").setArrayFormula("=SEQUENCE(3)")

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:C4"], "sort_column": 0, "ascending": True, "has_header": True},
    )
    assert res.get("status") == "ok", res
    message = res.get("message", "")
    assert "array formula" in message, res
    assert "C2:C4" in message, res
    names = [sheet.getCellByPosition(0, r).getString() for r in range(1, 4)]
    assert names == ["South", "North", "East"]

    sheet.getCellRangeByName("C2:C4").setArrayFormula("")
    for n in (2, 3, 4):
        sheet.getCellRangeByName(f"C{n}").setArrayFormula(f"=SUM(B{n})")
    res_1x1 = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:C4"], "sort_column": 0, "ascending": True, "has_header": True},
    )
    assert res_1x1.get("status") == "ok", res_1x1
    names = [sheet.getCellByPosition(0, r).getString() for r in range(1, 4)]
    assert names == ["East", "North", "South"]


@native_test
@with_native_doc("calc")
def test_sort_range_bad_key_refused_before_any_sort(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    res_w1 = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1:B3"], "values": [["Name", "Val"], ["Z", 2], ["A", 1]]},
    )
    assert res_w1.get("status") == "ok", res_w1
    res_w2 = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["D1:E3"], "values": [["K", "V"], ["b", 2], ["a", 1]]},
    )
    assert res_w2.get("status") == "ok", res_w2

    undo_mgr = doc.getUndoManager()
    undo_mgr.undo()
    undo_titles_before = undo_mgr.getAllUndoActionTitles()
    redo_titles_before = undo_mgr.getAllRedoActionTitles()

    res = _execute_calc_tool(
        doc,
        ctx,
        "sort_range",
        {"range": ["A1:B3", "D1:D3"], "sort_column": 1, "ascending": True, "has_header": True},
    )
    assert res.get("status") == "error", res
    assert res.get("code") == "INVALID_PARAM", res
    assert "D1:D3" in res.get("message", ""), res
    assert [sheet.getCellByPosition(0, r).getString() for r in range(3)] == ["Name", "Z", "A"]
    assert undo_mgr.getAllUndoActionTitles() == undo_titles_before
    assert undo_mgr.getAllRedoActionTitles() == redo_titles_before


@native_test
@with_native_doc("calc")
def test_sort_range_coerces_nested_then_by_strings_uno(ctx, doc):
    from plugin.calc.cells import SortRange
    from plugin.framework.tool import ToolContext, prepare_tool_call

    sheet = doc.getCurrentController().getActiveSheet()
    res_w = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1:B4"], "values": [["Name", "Group"], ["A", 1], ["C", 1], ["B", 1]]},
    )
    assert res_w.get("status") == "ok", res_w

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="calc", services=None, caller="test")
    tool = SortRange()
    prep = prepare_tool_call(
        tool,
        tctx,
        "sort_range",
        {
            "range": ["A1:B4"],
            "sort_column": 1,
            "ascending": True,
            "then_by": [{"column": "0", "ascending": "false"}],
            "has_header": True,
        },
    )
    assert prep.error is None, prep.error
    res = tool.execute(tctx, **prep.kwargs)
    assert res.get("status") == "ok", res
    assert [sheet.getCellByPosition(0, r).getString() for r in range(4)] == ["Name", "C", "B", "A"]


@native_test(nightly=True)
@repo_venv_in_profile()
@with_native_doc("calc")
def test_py_code_over_one_literal_is_split_on_write(ctx, doc):
    try:
        sheet = doc.getCurrentController().getActiveSheet()
        sheet.getCellByPosition(0, 0).setValue(7)
        code = "pad = '" + "x" * 1100 + "'\nresult = data * 6"
        assert utf16_units(code) > MAX_LITERAL_UNITS

        res = _execute_calc_tool(
            doc,
            ctx,
            "write_range",
            {"range": ["B1"], "values": f'=PY("{code}"; A1)'},
        )
        doc.calculateAll()

        assert res.get("status") == "ok", res
        assert "Err:" not in res.get("message", ""), res
        b1 = sheet.getCellByPosition(1, 0)
        assert b1.getError() == 0, (b1.getError(), b1.getFormula())
        assert b1.getValue() == 42.0, (b1.getValue(), b1.getString())
        parsed = PyFormula.parse(b1.getFormula())
        assert parsed is not None, b1.getFormula()
        assert parsed.code == code
    finally:
        st = WorkbookState.known(doc)
        if st is not None:
            WorkbookState.forget_key(st.key)


def _shown_rows(ctx: Any, doc: Any, a1: str) -> list[list[Any]]:
    """The values an agent sends back unchanged: the formula where read_range lists one, else the value it shows."""
    payload = _execute_calc_tool(doc, ctx, "read_range", {"range": [a1]})["result"][0]["result"][0]
    rows = [list(row) for row in payload["rows"]]
    col0, row0 = parse_address(payload["origin"])
    for address, formula in payload.get("formulas", {}).items():
        col, row = parse_address(address)
        rows[row - row0][col - col0] = formula
    return rows


def _portions(cell: Any) -> list[Any]:
    out = []
    paragraphs = cell.createEnumeration()
    while enum_has_more(paragraphs):
        portions = paragraphs.nextElement().createEnumeration()
        while enum_has_more(portions):
            out.append(portions.nextElement())
    return out


@native_test
@with_native_doc("calc")
def test_write_range_leaves_cells_with_the_same_content_alone_uno(ctx, doc):
    """Sending a block back with one cell changed keeps links, part-formatted words, comments, seconds and text numbers of the others."""
    sheet = doc.getSheets().getByIndex(0)
    rich = sheet.getCellRangeByName("A1")
    rich.setString("Total due today")
    cursor = rich.createTextCursor()
    cursor.gotoStart(False)
    cursor.goRight(5, True)
    cursor.setPropertyValue("CharWeight", FontWeight.BOLD)
    link = sheet.getCellRangeByName("B1")
    field = doc.createInstance("com.sun.star.text.TextField.URL")
    field.setPropertyValue("Representation", "Contents")
    field.setPropertyValue("URL", "#Sheet1.A9")
    link.insertTextContent(link.createTextCursor(), field, False)
    when = sheet.getCellRangeByName("A2")
    when.setValue(45688.71736)
    date_key = doc.getNumberFormats().getFormatIndex(36, uno.createUnoStruct("com.sun.star.lang.Locale", "en", "US", ""))
    when.setPropertyValue("NumberFormat", date_key)
    sheet.getCellRangeByName("B2").setString("004300123456789012345")
    sheet.getCellRangeByName("A3").setValue(1)
    sheet.getAnnotations().insertNew(CellAddress(0, 0, 2), "Ask Ana")
    rows = _shown_rows(ctx, doc, "A1:B3")
    rows[2][1] = "new"

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B3"], "values": rows})

    assert result["status"] == "ok", result
    assert sheet.getCellRangeByName("B3").getString() == "new"
    weights = [portion.getPropertyValue("CharWeight") for portion in _portions(rich)]
    assert weights == [FontWeight.BOLD, FontWeight.NORMAL], weights
    assert link.getTextFields().getCount() == 1, "the link is gone"
    assert when.getValue() == 45688.71736, when.getValue()
    assert sheet.getCellRangeByName("B2").getString() == "004300123456789012345"
    assert sheet.getAnnotations().getCount() == 1, "the comment is gone"


@native_test
@with_native_doc("calc")
def test_write_range_keeps_the_comment_of_a_changed_cell_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B1").setDataArray(((1.0, 2.0),))
    sheet.getAnnotations().insertNew(CellAddress(0, 0, 0), "Ask Ana")

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B1"], "values": [[5, "six"]]})

    assert result["status"] == "ok", result
    assert sheet.getCellRangeByName("A1:B1").getDataArray() == ((5.0, "six"),)
    assert sheet.getAnnotations().getCount() == 1, "the comment is gone"


@native_test
@with_native_doc("calc")
def test_text_that_looks_like_a_formula_or_date_reads_with_an_apostrophe_uno(ctx, doc):
    """Such text goes back as text; without the apostrophe it still becomes a formula or date."""
    sheet = doc.getSheets().getByIndex(0)
    for address, text in (("A1", "= EBIT*(1-tax rate)"), ("A2", "2025-01-31")):
        sheet.getCellRangeByName(address).setFormula("'" + text)
    rows = _shown_rows(ctx, doc, "A1:A2")
    assert rows == [["'= EBIT*(1-tax rate)"], ["'2025-01-31"]], rows

    assert _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:A2"], "values": rows})["status"] == "ok"
    assert [cell.getType() for cell in (sheet.getCellRangeByName("A1"), sheet.getCellRangeByName("A2"))] == [TEXT, TEXT]

    assert _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:A2"], "values": [["=1+1"], ["2025-01-31"]]})["status"] == "ok"
    assert sheet.getCellRangeByName("A1").getValue() == 2.0
    assert sheet.getCellRangeByName("A2").getType() == VALUE


@native_test
@with_native_doc("calc")
def test_write_range_commented_array_partial_refused_and_whole_replaced_uno(ctx, doc):
    """A commented cell inside an array refuses partial writes and still allows replacing the whole array."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getAnnotations().insertNew(CellAddress(0, 1, 1), "note on B2")
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=ROW(B1:B3)*2")

    partial = _execute_calc_tool(doc, ctx, "write_range", {"range": ["B2"], "values": [[99]]})
    assert partial["status"] == "error", partial
    assert "is part of array" in partial["message"], partial
    assert sheet.getCellRangeByName("B1:B3").getFormulaArray() == (
        ("{=ROW(B1:B3)*2}",),
        ("{=ROW(B1:B3)*2}",),
        ("{=ROW(B1:B3)*2}",),
    )
    assert sheet.getCellRangeByName("B1:B3").getDataArray() == ((2.0,), (4.0,), (6.0,))

    # Whole array with a comment on its first cell is replaced cleanly.
    sheet.getCellRangeByName("D1:D3").setDataArray(((1.0,), (2.0,), (3.0,)))
    sheet.getAnnotations().insertNew(CellAddress(0, 4, 0), "note on E1")
    sheet.getCellRangeByName("E1:E3").setArrayFormula("=D1:D3*2")

    whole = _execute_calc_tool(doc, ctx, "write_range", {"range": ["E1:E3"], "values": [[20], [40], [60]]})
    assert whole["status"] == "ok", whole
    assert sheet.getCellRangeByName("E1:E3").getDataArray() == ((20.0,), (40.0,), (60.0,))
    assert sheet.getAnnotations().getCount() == 2, "comment on replaced array cell was lost"


@native_test
@with_native_doc("calc")
def test_write_range_whole_and_cut_array_refuses_and_keeps_sheet_unchanged_uno(ctx, doc):
    """A block covering one whole array and cutting another refuses, names the cut array, and leaves both intact."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:A4").setDataArray(((1.0,), (2.0,), (3.0,), (4.0,)))
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=A1:A3*2")
    sheet.getCellRangeByName("D1:D4").setArrayFormula("=A1:A4*3")

    before_formulas = sheet.getCellRangeByName("A1:D4").getFormulaArray()
    before_data = sheet.getCellRangeByName("A1:D4").getDataArray()

    result = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1:D3"], "values": [[7, 2, "", 3], [2, 4, "", 6], [3, 6, "", 9]]},
    )
    assert result["status"] == "error", result
    assert "D1:D4" in result["message"], result
    assert "is part of array" in result["message"], result
    assert sheet.getCellRangeByName("A1:D4").getFormulaArray() == before_formulas
    assert sheet.getCellRangeByName("A1:D4").getDataArray() == before_data


@native_test
@with_native_doc("calc")
def test_write_range_replaces_whole_array_with_one_neighbour_changed_uno(ctx, doc):
    """Covering an entire array alongside unchanged neighbours does not split the array across rectangles."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:A3").setDataArray(((1.0,), (2.0,), (3.0,)))
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=A1:A3*2")

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B3"], "values": [[7, 2], [2, 4], [3, 6]]})
    assert result["status"] == "ok", result
    assert sheet.getCellRangeByName("A1:B3").getDataArray() == ((7.0, 2.0), (2.0, 4.0), (3.0, 6.0))


@native_test
@with_native_doc("calc")
def test_write_range_refuses_locked_commented_cell_on_protected_sheet_uno(ctx, doc):
    """A locked cell with a comment on a protected sheet is refused instead of bypassed via per-cell setValue."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:C1").setDataArray(((1.0, 2.0, 3.0),))
    sheet.getAnnotations().insertNew(CellAddress(0, 2, 0), "locked note")
    sheet.protect("")
    try:
        result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:C1"], "values": [[1, 2, 8]]})
        assert result["status"] == "error", result
        assert sheet.getCellRangeByName("A1:C1").getDataArray() == ((1.0, 2.0, 3.0),)
    finally:
        sheet.unprotect("")


@native_test
@with_native_doc("calc")
def test_write_range_resending_failing_formula_still_reports_error_and_kept_count_uno(ctx, doc):
    """Re-sending an unchanged failing formula still reports error_cells and notes how many cells were unchanged."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1").setValue(1)
    sheet.getCellRangeByName("B1").setFormula("=A1/0")

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B1"], "values": [[1, "=A1/0"]]})
    assert result["status"] == "ok", result
    assert "2 unchanged" in result["message"], result
    assert result.get("error_cells") == [{"address": "Sheet1.B1", "error": "#DIV/0!", "formula": "=A1/0"}], result


@native_test
@with_native_doc("calc")
def test_array_formula_survives_sending_the_block_back_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:A3").setDataArray(((1.0,), (2.0,), (3.0,)))
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=A1:A3*2")
    rows = _shown_rows(ctx, doc, "A1:B3")
    assert [row[1] for row in rows] == ["{=A1:A3*2}"] * 3, rows

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B3"], "values": rows})

    assert result["status"] == "ok", result
    assert sheet.getCellRangeByName("B1:B3").getArrayFormula() == "{=A1:A3*2}"


@native_test
@with_native_doc("calc")
def test_write_over_part_of_an_array_formula_is_refused_uno(ctx, doc):
    """B1:C2 holds a blank, so the write goes cell by cell or in one array: neither may empty B3."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:A3").setDataArray(((1.0,), (2.0,), (3.0,)))
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=A1:A3*2")
    for block, values in (("A1:B2", [[7, 8], [9, 10]]), ("B1:C2", [[8, "x"], [10, None]])):
        result = _execute_calc_tool(doc, ctx, "write_range", {"range": [block], "values": values})

        assert result["status"] == "error" and "B1:B3" in result["message"], (block, result)
        assert sheet.getCellRangeByName("A1:B3").getDataArray() == ((1.0, 2.0), (2.0, 4.0), (3.0, 6.0)), block


@native_test
@with_native_doc("calc")
def test_braced_array_formula_on_non_matching_cell_is_refused_uno(ctx, doc):
    """Writing {=...} to a cell that does not hold that array formula refuses with INVALID_PARAM."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:A3").setDataArray(((1.0,), (2.0,), (3.0,)))
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=A1:A3*2")

    for block, values in (
        ("C1", "{=A1:A3*2}"),
        ("C1", " {=A1:A3*3} "),
        ("C1", "{=A1:A3*3}\n"),
        ("C1:C3", "{=FILTER(A1:A3; A1:A3>1)}"),
        ("C1:C3", " {=FILTER(A1:A3; A1:A3>1)}"),
        ("B1:B3", [["{=A1:A3*2}"], ["{=A1:A3*2}"], ["{=A1:A3*3}"]]),
    ):
        result = _execute_calc_tool(doc, ctx, "write_range", {"range": [block], "values": values})
        assert result["status"] == "error" and result["code"] == "INVALID_PARAM", (block, result)
        assert "array=true" in result["message"], (block, result)

    assert sheet.getCellRangeByName("C1").getType() == EMPTY
    assert sheet.getCellRangeByName("B1:B3").getArrayFormula() == "{=A1:A3*2}"

    # Leading apostrophe stores literal braced text and survives read_range -> write_range.
    lit = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1"], "values": "'{=A1:A3*2}"})
    assert lit["status"] == "ok", lit
    assert "apostrophe_removed" not in lit, lit
    assert sheet.getCellRangeByName("D1").getType() == TEXT
    assert sheet.getCellRangeByName("D1").getString() == "{=A1:A3*2}"
    shown = _shown_rows(ctx, doc, "D1")
    assert shown == [["'{=A1:A3*2}"]], shown
    back = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1"], "values": shown})
    assert back["status"] == "ok", back
    assert sheet.getCellRangeByName("D1").getType() == TEXT


@native_test
@with_native_doc("calc")
def test_enclosing_write_editing_part_of_array_is_refused_uno(ctx, doc):
    """Keeping some cells of an array unchanged inside an enclosing range with a blank still refuses partial edits."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A2:A3").setDataArray(((2.0,), (3.0,)))
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=A1:A3*2")

    partial = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1:B3"], "values": [[1, 99], [2, "{=A1:A3*2}"], [3, "{=A1:A3*2}"]]},
    )
    assert partial["status"] == "error" and "B1:B3" in partial["message"], partial
    assert sheet.getCellRangeByName("A1").getType() == EMPTY
    assert sheet.getCellRangeByName("B1:B3").getArrayFormula() == "{=A1:A3*2}"
    assert sheet.getCellRangeByName("B1:B3").getDataArray() == ((0.0,), (4.0,), (6.0,))

    # Editing only A1 while keeping B1:B3 unchanged preserves the array formula and recalculates B1.
    neighbor = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1:B3"], "values": [[10, "{=A1:A3*2}"], [2, "{=A1:A3*2}"], [3, "{=A1:A3*2}"]]},
    )
    assert neighbor["status"] == "ok", neighbor
    assert sheet.getCellRangeByName("B1:B3").getArrayFormula() == "{=A1:A3*2}"
    assert sheet.getCellRangeByName("B1:B3").getDataArray() == ((20.0,), (4.0,), (6.0,))


@native_test
@with_native_doc("calc")
def test_array_refusal_on_a_later_range_changes_nothing_uno(ctx, doc):
    """An array refusal on the second range leaves the first range and Redo alone.

    2,500 blank cells take the setDataArray path, whose undo leaves previously empty cells filled.
    """
    sheet = doc.getSheets().getByIndex(0)
    undo_mgr = doc.getUndoManager()
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=ROW(B1:B3)*2")
    sheet.getCellRangeByName("G2500:G2502").setArrayFormula("=ROW(A1:A3)")
    sheet.getCellRangeByName("K1:K3").setDataArray(((1.0,), (2.0,), (3.0,)))
    sheet.getCellRangeByName("J1").setValue(5)
    undo_mgr.undo()
    redo = undo_mgr.getAllRedoActionTitles()
    assert redo
    braced = [[i + 1, "{=ROW(B1:B3)*2}" if i < 3 else ""] for i in range(2500)]
    plain = [[i + 1] for i in range(2500)]
    for ranges, values, text in (
        (["A1:B2500", "D1:E2500"], braced, "array=true"),
        (["A1:A2500", "G1:G2500"], plain, "G2500:G2502"),
        (["K1:K3", "G2500:G2501"], "", "G2500:G2502"),
    ):
        result = _execute_calc_tool(doc, ctx, "write_range", {"range": ranges, "values": values})
        assert result["status"] == "error" and result["code"] == "INVALID_PARAM", result
        assert text in result["message"], result
        assert all(row == ("",) for row in sheet.getCellRangeByName("A1:A2500").getDataArray()), ranges
        assert sheet.getCellRangeByName("K1:K3").getDataArray() == ((1.0,), (2.0,), (3.0,)), ranges
        assert undo_mgr.getAllRedoActionTitles() == redo, ranges


@native_test
@with_native_doc("calc", reuse=False)
def test_script_vision_and_tabular_egress_refuse_locked_cells_uno(ctx, doc):
    """Each egress path answers CELLS_PROTECTED; the grid starts on unlocked A1 and reaches locked B1."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1").setPropertyValue("CellProtection", CellProtection(False, False, False, False))
    shape = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    sheet.getDrawPage().add(shape)
    shape.setPropertyValue("Anchor", sheet.getCellRangeByName("C1"))
    doc.getCurrentController().select(sheet.getCellRangeByName("B1"))
    sheet.protect("")

    for name, insert in (
        ("script", lambda: insert_result_into_calc(doc, ctx, "x")),
        ("vision", lambda: insert_vision_html_into_calc(doc, ctx, "<p>x</p>", graphic=shape)),
        ("tabular", lambda: insert_tabular_result_into_calc(doc, [["x", "y"]], start_col=0, start_row=0)),
    ):
        code = None
        try:
            insert()
        except CalcError as exc:
            code = exc.code
        assert code == "CELLS_PROTECTED", f"{name}: {code}"
        assert all(cell == "" for row in sheet.getCellRangeByName("A1:C2").getDataArray() for cell in row), name


def _logical_key(doc, cell) -> int:
    """LOGICAL format of *cell*'s own format language, matching write_range."""
    formats = doc.getNumberFormats()
    locale = formats.getByKey(int(cell.getPropertyValue("NumberFormat"))).getPropertyValue("Locale")
    return int(formats.getStandardFormat(LOGICAL, locale))


@native_test
@with_native_doc("calc")
def test_write_range_number_over_boolean_shows_the_number_uno(ctx, doc):
    """A number or numeric formula written over TRUE must show the value, and Undo restores TRUE."""
    sheet = doc.getCurrentController().getActiveSheet()
    seed = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": "=1=1"})
    assert seed.get("status") == "ok", seed
    cell = sheet.getCellByPosition(0, 0)
    assert cell.getString() == "TRUE", cell.getString()

    for value, shown in ((184, "184"), ("=3*4", "12"), ('="a"&"b"', "ab"), ("=2>1", "TRUE")):
        again = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": "=1=1"})
        assert again.get("status") == "ok", again
        assert cell.getString() == "TRUE", cell.getString()
        res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": value})
        assert res.get("status") == "ok", res
        assert cell.getString() == shown, (value, cell.getString(), cell.getValue())
        doc.getUndoManager().undo()
        assert cell.getFormula() == "=1=1", cell.getFormula()
        assert cell.getString() == "TRUE", cell.getString()

    prior_locale = doc.getPropertyValue("CharLocale")
    doc.setPropertyValue(
        "CharLocale",
        uno.createUnoStruct("com.sun.star.lang.Locale", Language="de", Country="DE", Variant=""),
    )
    try:
        seed_de = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": "=1=1"})
        assert seed_de.get("status") == "ok", seed_de
        written = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": 3.5})
        assert written.get("status") == "ok", written
        neighbour = sheet.getCellByPosition(1, 0)
        neighbour.setValue(3.5)
        assert cell.getString() == neighbour.getString(), (cell.getString(), neighbour.getString())
    finally:
        doc.setPropertyValue("CharLocale", prior_locale)


@native_test
@with_native_doc("calc")
def test_write_range_boolean_block_undo_uno(ctx, doc):
    """One write of numbers, a formula, and booleans over mixed TRUE cells undoes as one step."""
    sheet = doc.getCurrentController().getActiveSheet()
    assert _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": "=1=1"})["status"] == "ok"
    assert _execute_calc_tool(doc, ctx, "write_range", {"range": ["C1"], "values": "=1=1"})["status"] == "ok"
    b2 = sheet.getCellByPosition(1, 1)
    b2.setValue(1)
    b2.setPropertyValue("NumberFormat", _logical_key(doc, b2))
    assert sheet.getCellByPosition(0, 0).getString() == "TRUE"
    assert b2.getString() == "TRUE"

    res = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1:C2"], "values": [[10, True, "=3*4"], [False, 20, "=2>1"]]},
    )
    assert res.get("status") == "ok", res
    shown = [sheet.getCellByPosition(col, row).getString() for row in range(2) for col in range(3)]
    assert shown == ["10", "TRUE", "12", "FALSE", "20", "TRUE"], shown

    doc.getUndoManager().undo()
    assert sheet.getCellByPosition(0, 0).getFormula() == "=1=1"
    assert sheet.getCellByPosition(0, 0).getString() == "TRUE"
    assert sheet.getCellByPosition(1, 0).getString() == ""
    assert sheet.getCellByPosition(2, 0).getFormula() == "=1=1"
    assert sheet.getCellByPosition(2, 0).getString() == "TRUE"
    assert sheet.getCellByPosition(0, 1).getString() == ""
    assert sheet.getCellByPosition(1, 1).getString() == "TRUE"
    assert sheet.getCellByPosition(2, 1).getString() == ""


@native_test
@with_native_doc("calc")
def test_write_range_true_uses_boolean_format_only_on_general_uno(ctx, doc):
    """true into an empty General cell shows TRUE; format 0 keeps showing 1; true over General 1 shows TRUE."""
    sheet = doc.getCurrentController().getActiveSheet()
    empty = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": True})
    assert empty.get("status") == "ok", empty
    assert sheet.getCellByPosition(0, 0).getString() == "TRUE"

    zero = sheet.getCellByPosition(1, 0)
    zero_key = _format_key(doc, "0")
    zero.setPropertyValue("NumberFormat", zero_key)
    kept = _execute_calc_tool(doc, ctx, "write_range", {"range": ["B1"], "values": True})
    assert kept.get("status") == "ok", kept
    assert zero.getString() == "1", zero.getString()
    assert _cell_key(sheet, 1, 0) == zero_key

    one = sheet.getCellByPosition(2, 0)
    one.setValue(1)
    over_one = _execute_calc_tool(doc, ctx, "write_range", {"range": ["C1"], "values": True})
    assert over_one.get("status") == "ok", over_one
    assert one.getString() == "TRUE", one.getString()
