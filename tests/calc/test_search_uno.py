# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from plugin.doc.compound_undo import undo_titles
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import execute_calc_tool as _execute_calc_tool, with_native_doc


@native_test
@with_native_doc("calc")
def test_calc_search_and_replace(ctx, doc):
    # Write some data
    _execute_calc_tool(doc, ctx, "write_range", {"range": "A20:B21", "values": [
        ["AppleUnique", "BananaUnique"],
        ["CherryUnique", "DateUnique"]
    ]})

    # 1. Search for "BananaUnique"
    res_search = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": "BananaUnique"})
    assert res_search.get("status") == "ok", f"search_cells failed: {res_search}"
    matches = res_search.get("matches", [])
    assert len(matches) == 1, f"Expected 1 match, found {len(matches)}"
    assert matches[0].get("cell") == "B20", f"Expected B20, got {matches[0].get('cell')}"

    # 2. Replace "BananaUnique" with "BlueberryUnique"
    res_replace = _execute_calc_tool(doc, ctx, "replace_cells", {"search": "BananaUnique", "replace": "BlueberryUnique"})
    assert res_replace.get("status") == "ok", f"replace_cells failed: {res_replace}"
    assert res_replace.get("replacements") == 1, f"Expected 1 replacement, got {res_replace.get('replacements')}"

    # 3. Verify replacement
    res_search_after = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": "BlueberryUnique"})

    matches_after = res_search_after.get("matches", [])
    assert len(matches_after) == 1, f"Expected 1 match for BlueberryUnique, found {len(matches_after)}"
    assert matches_after[0].get("cell") == "B20", f"Expected BlueberryUnique at B20, got {matches_after[0].get('cell')}"

@native_test
@with_native_doc("calc")
def test_calc_search_replace_hidden_sheets(ctx, doc):
    doc.getSheets().insertNewByName("_HiddenDB", 1)

    _execute_calc_tool(doc, ctx, "write_range", {"range": "_HiddenDB.A1:A1", "values": [["HiddenData"]]})

    res_search = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": "HiddenData", "all_sheets": True})
    assert res_search.get("status") == "ok"
    assert len(res_search.get("matches", [])) == 0, f"Expected 0 matches for HiddenData on hidden sheet, found {len(res_search.get('matches', []))}"

    res_replace = _execute_calc_tool(doc, ctx, "replace_cells", {"search": "HiddenData", "replace": "ExposedData", "all_sheets": True})
    assert res_replace.get("status") == "ok"
    assert res_replace.get("replacements") == 0, f"Expected 0 replacements on hidden sheet, got {res_replace.get('replacements')}"

@native_test
@with_native_doc("calc")
def test_calc_search_replace_invalid_regex(ctx, doc):
    res_search = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": "[invalid", "regex": True})
    assert res_search.get("status") == "error"
    assert res_search.get("code") == "INVALID_REGEX"

    res_replace = _execute_calc_tool(doc, ctx, "replace_cells", {"search": "[invalid", "replace": "valid", "regex": True})
    assert res_replace.get("status") == "error"
    assert res_replace.get("code") == "INVALID_REGEX"


@native_test
@with_native_doc("calc")
def test_calc_search_icu_only_regex_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellByPosition(0, 0).setString("Hello")
    res = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": r"\p{Lu}\w+", "regex": True, "case_sensitive": True})
    assert res.get("status") == "ok", res
    assert res.get("count") >= 1, res


@native_test
@with_native_doc("calc")
def test_calc_search_python_only_regex_is_invalid_regex_uno(ctx, doc):
    res = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": r"(?P<w>Hello)", "regex": True})
    assert res.get("status") == "error", res
    assert res.get("code") == "INVALID_REGEX", res


@native_test
@with_native_doc("calc", reuse=False)
def test_replace_cells_all_sheets_is_one_undo_step_uno(ctx, doc):
    """replace_cells with all_sheets=True groups replacements across sheets into one undo step."""
    sheets = doc.getSheets()
    sheets.insertNewByName("Second", 1)
    sheets.getByName("Sheet1").getCellByPosition(0, 0).setString("alpha")
    sheets.getByName("Second").getCellByPosition(0, 0).setString("alpha")

    um = doc.getUndoManager()
    um.clear()
    res = _execute_calc_tool(doc, ctx, "replace_cells", {"search": "alpha", "replace": "beta", "all_sheets": True})
    assert res.get("status") == "ok", res
    assert res.get("replacements") == 2, res
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    um.undo()
    assert sheets.getByName("Sheet1").getCellByPosition(0, 0).getString() == "alpha"
    assert sheets.getByName("Second").getCellByPosition(0, 0).getString() == "alpha"


def _budget_sheet_with_ten(sheet):
    """Text '10', numeric 10, and =SUM(B3:B10) in B11, with B3:B10 holding 1..8."""
    sheet.getCellByPosition(0, 0).setString("10")
    sheet.getCellByPosition(0, 1).setValue(10)
    for offset, row in enumerate(range(2, 10)):
        sheet.getCellByPosition(1, row).setValue(offset + 1)
    sheet.getCellByPosition(1, 10).setFormula("=SUM(B3:B10)")


@native_test
@with_native_doc("calc", reuse=False)
def test_replace_cells_leaves_formulas_unless_asked_uno(ctx, doc):
    """Default replace_cells changes text and numbers, names matching formulas, and undoes in one step."""
    sheet = doc.getSheets().getByIndex(0)
    _budget_sheet_with_ten(sheet)
    found = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": "10"})
    assert found.get("status") == "ok", found
    formula_hits = [m for m in found.get("matches", []) if m.get("cell") == "B11"]
    assert formula_hits, found
    formula_text = formula_hits[0].get("formula") or ""
    assert "SUM" in formula_text and "B3:B10" in formula_text, formula_hits[0]
    assert formula_hits[0].get("value") != formula_text, formula_hits[0]

    um = doc.getUndoManager()
    um.clear()
    res = _execute_calc_tool(doc, ctx, "replace_cells", {"search": "10", "replace": "11"})
    assert res.get("status") == "ok", res
    assert sheet.getCellByPosition(0, 0).getString() == "11"
    assert sheet.getCellByPosition(0, 1).getValue() == 11.0
    kept = sheet.getCellByPosition(1, 10).getFormula()
    assert "B3:B10" in kept and "B3:B11" not in kept, kept
    assert res.get("unchanged_formulas") == 1, res
    assert res.get("unchanged_formula_cells") == ["B11"], res
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    um.undo()
    assert sheet.getCellByPosition(0, 0).getString() == "10"
    assert sheet.getCellByPosition(0, 1).getValue() == 10.0
    restored = sheet.getCellByPosition(1, 10).getFormula()
    assert "B3:B10" in restored and "B3:B11" not in restored, restored


@native_test
@with_native_doc("calc", reuse=False)
def test_replace_cells_include_formulas_warns_when_a_formula_errors_uno(ctx, doc):
    """include_formulas rewrites formula text and names a cell that starts showing an error."""
    sheet = doc.getSheets().getByIndex(0)
    _budget_sheet_with_ten(sheet)
    assert sheet.getCellByPosition(1, 10).getError() == 0

    res = _execute_calc_tool(doc, ctx, "replace_cells", {"search": "10", "replace": "11", "include_formulas": True})
    assert res.get("status") == "ok", res
    assert sheet.getCellByPosition(0, 0).getString() == "11"
    assert sheet.getCellByPosition(0, 1).getValue() == 11.0
    changed = sheet.getCellByPosition(1, 10).getFormula()
    assert "B3:B11" in changed, changed
    assert sheet.getCellByPosition(1, 10).getError() != 0
    warnings = res.get("warnings") or []
    assert warnings, res
    assert any("Sheet1.B11" in w.get("message", "") for w in warnings), res
    assert "unchanged_formulas" not in res


@native_test
@with_native_doc("calc", reuse=False)
def test_replace_cells_include_formulas_warns_when_another_sheet_errors_uno(ctx, doc):
    """include_formulas replace on Data names a formula on Sheet1 that starts showing an error."""
    sheets = doc.getSheets()
    sheets.insertNewByName("Data", 1)
    sheets.getByName("Data").getCellByPosition(0, 1).setValue(10)
    sheets.getByName("Sheet1").getCellByPosition(0, 0).setFormula("=$Data.A2*2")
    assert sheets.getByName("Sheet1").getCellByPosition(0, 0).getError() == 0

    res = _execute_calc_tool(
        doc, ctx, "replace_cells",
        {"search": "10", "replace": "ten", "include_formulas": True, "sheet": "Data"},
    )
    assert res.get("status") == "ok", res
    assert sheets.getByName("Sheet1").getCellByPosition(0, 0).getError() != 0
    warnings = res.get("warnings") or []
    assert any("Sheet1.A1" in w.get("message", "") for w in warnings), res


@native_test
@with_native_doc("calc", reuse=False)
def test_search_and_replace_reach_filtered_rows_uno(ctx, doc):
    """search_cells and replace_cells include rows a filter hides; one Undo restores them."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B5").setDataArray((
        ("Name", "Keep"),
        ("Adams", "yes"),
        ("Adams", "no"),
        ("Adams", "no"),
        ("Baker", "no"),
    ))
    applied = _execute_calc_tool(doc, ctx, "sheet_apply_filter", {
        "range": ["A1:B5"],
        "has_header": True,
        "criteria": [{"field": 1, "operator": "EQUAL", "value": "yes"}],
    })
    assert applied.get("status") == "ok", applied
    rows = sheet.getRows()
    assert rows.getByIndex(1).IsVisible is True
    assert rows.getByIndex(2).IsVisible is False
    assert rows.getByIndex(3).IsVisible is False

    found = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": "Adams"})
    assert found.get("status") == "ok", found
    assert found.get("count") == 3, found

    um = doc.getUndoManager()
    um.clear()
    res = _execute_calc_tool(doc, ctx, "replace_cells", {"search": "Adams", "replace": "Zelda"})
    assert res.get("status") == "ok", res
    assert res.get("replacements") == 3, res
    assert sheet.getCellByPosition(0, 1).getString() == "Zelda"
    assert sheet.getCellByPosition(0, 2).getString() == "Zelda"
    assert sheet.getCellByPosition(0, 3).getString() == "Zelda"
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    um.undo()
    assert sheet.getCellByPosition(0, 1).getString() == "Adams"
    assert sheet.getCellByPosition(0, 2).getString() == "Adams"
    assert sheet.getCellByPosition(0, 3).getString() == "Adams"


@native_test
@with_native_doc("calc", reuse=False)
def test_search_cells_blank_regex_finds_filtered_row_uno(ctx, doc):
    """search_cells with ^$ finds a blank cell whose row a filter hides."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B4").setDataArray((
        ("Keep", "Qty"),
        ("yes", ""),
        ("no", ""),
        ("yes", 2),
    ))
    applied = _execute_calc_tool(doc, ctx, "sheet_apply_filter", {
        "range": ["A1:B4"],
        "has_header": True,
        "criteria": [{"field": 0, "operator": "EQUAL", "value": "yes"}],
    })
    assert applied.get("status") == "ok", applied
    rows = sheet.getRows()
    assert rows.getByIndex(2).IsVisible is False

    found = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": "^$", "regex": True})
    assert found.get("status") == "ok", found
    cells = {m.get("cell") for m in found.get("matches", [])}
    assert "B2" in cells, found
    assert "B3" in cells, found
