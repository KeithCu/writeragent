# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from pathlib import Path
import tempfile
import zipfile

from plugin.calc.bridge import CalcBridge
from plugin.calc.calc_utils import refuse_while_user_types
from plugin.calc.cells import _mutate_ranges
from plugin.calc.manipulator import CellManipulator
from plugin.framework.errors import CalcError, ToolExecutionError
from plugin.framework.uno_context import create_property_value, execute_dispatch, get_desktop
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, execute_calc_tool as _execute_calc_tool, with_native_doc
from com.sun.star.awt import FontWeight
from com.sun.star.table import CellAddress
from com.sun.star.table.CellContentType import TEXT


def _range_payload(res):
    return res["result"][0]["result"][0]


@native_test
@with_native_doc("calc")
def test_set_cell_style_bold_and_background(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    _execute_calc_tool(doc, ctx, "set_style", {"range": "A1", "bold": True, "bg_color": "yellow"})
    cell = active_sheet.getCellByPosition(0, 0)
    assert cell.getPropertyValue("CharWeight") == FontWeight.BOLD, "Bold not set"
    assert cell.getPropertyValue("CellBackColor") == 0xFFFF00, "Background color not set"


@native_test
@with_native_doc("calc")
def test_merge_cells(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["C1:D1", "E1:F1"]})
    rng1 = active_sheet.getCellRangeByPosition(2, 0, 3, 0)
    rng2 = active_sheet.getCellRangeByPosition(4, 0, 5, 0)
    assert rng1.getIsMerged(), "C1:D1 not merged"
    assert rng2.getIsMerged(), "E1:F1 not merged"


@native_test
@with_native_doc("calc")
def test_clear_range(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    active_sheet.getCellByPosition(6, 0).setString("ClearMe")
    active_sheet.getCellByPosition(7, 0).setString("ClearMe")
    _execute_calc_tool(doc, ctx, "write_range", {"range": ["G1", "H1"], "values": ""})
    assert active_sheet.getCellByPosition(6, 0).getString() == "", "G1 not cleared"
    assert active_sheet.getCellByPosition(7, 0).getString() == "", "H1 not cleared"


@native_test
@with_native_doc("calc")
def test_read_cell_range(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()

    # Populate a 3x3 grid (A1:C3)
    # Row 1: Strings
    active_sheet.getCellByPosition(0, 0).setString("Col1")
    active_sheet.getCellByPosition(1, 0).setString("Col2")
    active_sheet.getCellByPosition(2, 0).setString("Col3")

    # Row 2: Numbers
    active_sheet.getCellByPosition(0, 1).setValue(1.0)
    active_sheet.getCellByPosition(1, 1).setValue(2.5)
    active_sheet.getCellByPosition(2, 1).setValue(3.14)

    # Row 3: Mixed (String, Empty, Formula)
    active_sheet.getCellByPosition(0, 2).setString("End")
    # Leave B3 empty
    active_sheet.getCellByPosition(2, 2).setFormula("=A2+B2")

    res = _execute_calc_tool(doc, ctx, "read_range", {"range": ["A1:C3"]})
    assert res.get("status") == "ok", f"read_range failed: {res}"

    result_data = res.get("result", [])
    assert len(result_data) == 1, "Expected list of 1 result for 1 range"

    payload = result_data[0]["result"][0]
    assert payload["origin"] == "A1"
    assert payload["range"] == "A1:C3"
    assert len(payload["rows"]) == 3
    assert len(payload["rows"][0]) == 3

    assert payload["rows"][0] == ["Col1", "Col2", "Col3"]
    assert payload["rows"][1] == [1.0, 2.5, 3.14]
    assert payload["rows"][2][0] == "End"
    assert payload["rows"][2][1] is None
    assert abs(payload["rows"][2][2] - 3.5) < 1e-9
    assert payload["formulas"] == {"C3": "=A2+B2"}


def _set_number_format(doc, cell, format_str: str) -> None:
    formats = doc.getNumberFormats()
    locale = doc.getPropertyValue("CharLocale")
    format_id = formats.queryKey(format_str, locale, False)
    if format_id == -1:
        format_id = formats.addNew(format_str, locale)
    cell.setPropertyValue("NumberFormat", format_id)


@native_test
@with_native_doc("calc")
def test_read_cell_range_date_time_enrichment(ctx, doc):
    """Public read_range puts ISO in value; internal raw path keeps serials."""
    active_sheet = doc.getCurrentController().getActiveSheet()

    date_cell = active_sheet.getCellByPosition(0, 20)  # A21
    date_cell.setValue(46240.0)
    _set_number_format(doc, date_cell, "YYYY-MM-DD")

    time_cell = active_sheet.getCellByPosition(1, 20)  # B21
    time_cell.setValue(0.5)
    _set_number_format(doc, time_cell, "HH:MM:SS")

    datetime_cell = active_sheet.getCellByPosition(2, 20)  # C21
    datetime_cell.setValue(46240.5)
    _set_number_format(doc, datetime_cell, "YYYY-MM-DD HH:MM:SS")

    formula_cell = active_sheet.getCellByPosition(3, 20)  # D21
    formula_cell.setFormula("=A21")
    _set_number_format(doc, formula_cell, "YYYY-MM-DD")

    plain_cell = active_sheet.getCellByPosition(4, 20)  # E21
    plain_cell.setValue(42.0)

    res = _execute_calc_tool(doc, ctx, "read_range", {"range": ["A21:E21"]})
    assert res.get("status") == "ok", f"read_range failed: {res}"
    payload = _range_payload(res)
    row = payload["rows"][0]

    assert row[0] == "2026-08-06"
    assert payload["types"]["A21"] == "date"

    assert row[1] == "12:00:00"
    assert payload["types"]["B21"] == "time"

    assert row[2] == "2026-08-06T12:00:00"
    assert payload["types"]["C21"] == "datetime"

    assert payload["formulas"]["D21"] == "=A21"
    assert row[3] == "2026-08-06"
    assert payload["types"]["D21"] == "date"

    assert row[4] == 42.0
    assert "E21" not in payload.get("types", {})

    cells_res = _execute_calc_tool(
        doc, ctx, "read_range", {"range": ["A21:E21"], "format": "cells"}
    )
    cells_row = _range_payload(cells_res)[0]
    assert cells_row[0]["format_category"] == "date"
    assert cells_row[0]["format_code"] == "YYYY-MM-DD"

    # Internal default path must stay raw for =PY / analysis consumers.
    from plugin.calc.bridge import CalcBridge
    from plugin.calc.inspector import CellInspector

    raw = CellInspector(CalcBridge(doc)).read_range("A21")
    assert raw[0][0]["value"] == 46240.0
    assert raw[0][0]["type"] == "value"
    assert "format_category" not in raw[0][0]


@native_test
@with_native_doc("calc")
def test_read_cell_sheet_qualified_address_format(ctx, doc):
    """Single-cell read with sheet-qualified address returns clean bare coordinate."""
    from plugin.calc.bridge import CalcBridge
    from plugin.calc.inspector import CellInspector

    sheet_name = doc.getSheets().getByIndex(0).getName()
    inspector = CellInspector(CalcBridge(doc))
    info = inspector.read_cell(f"'{sheet_name}'.A1")
    assert info["address"] == "A1", f"Expected address 'A1', got '{info['address']}'"


@native_test
@with_native_doc("calc")
def test_read_range_format_info_categories_on_40x40(ctx, doc):
    """Opt-in enrichment returns date format categories and omits them on plain numbers.

    Uses a 40x40 block (not 100x100) so the default native suite does not copy tens of
    10k-cell PyUNO arrays. That path has triggered intermittent soffice glibc double-frees.
    """
    import gc

    from plugin.calc.bridge import CalcBridge
    from plugin.calc.inspector import CellInspector

    def _a1_col(index: int) -> str:
        letters = ""
        n = index + 1
        while n:
            n, rem = divmod(n - 1, 26)
            letters = chr(65 + rem) + letters
        return letters

    rows = 40
    cols = 40
    date_cols = 4  # 10% of columns
    cell_count = rows * cols
    plain_start_col = 26  # AA
    mixed_start_col = 156  # FA
    date_start_row = 110

    plain_addr = f"{_a1_col(plain_start_col)}1:{_a1_col(plain_start_col + cols - 1)}{rows}"
    date_addr = (
        f"{_a1_col(plain_start_col)}{date_start_row + 1}:"
        f"{_a1_col(plain_start_col + cols - 1)}{date_start_row + rows}"
    )
    mixed_addr = f"{_a1_col(mixed_start_col)}1:{_a1_col(mixed_start_col + cols - 1)}{rows}"

    active_sheet = doc.getCurrentController().getActiveSheet()
    inspector = CellInspector(CalcBridge(doc))

    try:
        plain = active_sheet.getCellRangeByPosition(
            plain_start_col, 0, plain_start_col + cols - 1, rows - 1
        )
        plain.setDataArray(
            tuple(tuple(float(r * cols + c) for c in range(cols)) for r in range(rows))
        )

        plain_sample = inspector.read_range(plain_addr, include_format_info=True)
        assert len(plain_sample) == rows and len(plain_sample[0]) == cols

        date_rng = active_sheet.getCellRangeByPosition(
            plain_start_col,
            date_start_row,
            plain_start_col + cols - 1,
            date_start_row + rows - 1,
        )
        date_rng.setDataArray(
            tuple(tuple(46200.0 + r for _c in range(cols)) for r in range(rows))
        )
        _set_number_format(doc, date_rng, "YYYY-MM-DD")
        sample = inspector.read_range(date_addr, include_format_info=True)
        assert sample[0][0].get("format_category") == "date", sample[0][0]

        mixed = active_sheet.getCellRangeByPosition(
            mixed_start_col, 0, mixed_start_col + cols - 1, rows - 1
        )
        mixed_rows = []
        for r in range(rows):
            row = []
            for c in range(cols):
                row.append(46200.0 + r if c < date_cols else float(r * cols + c))
            mixed_rows.append(tuple(row))
        mixed.setDataArray(tuple(mixed_rows))
        date_col_rng = active_sheet.getCellRangeByPosition(
            mixed_start_col, 0, mixed_start_col + date_cols - 1, rows - 1
        )
        _set_number_format(doc, date_col_rng, "YYYY-MM-DD")

        mixed_sample = inspector.read_range(mixed_addr, include_format_info=True)
        date_hits = sum(1 for row in mixed_sample for cell in row if cell.get("format_category") == "date")
        plain_hits = sum(1 for row in mixed_sample for cell in row if "format_category" not in cell)
        expected_dates = date_cols * rows
        expected_plain = cell_count - expected_dates
        assert date_hits == expected_dates, f"expected 10% date cells ({expected_dates}), got {date_hits}"
        assert plain_hits == expected_plain, f"expected 90% plain cells ({expected_plain}), got {plain_hits}"
        assert isinstance(mixed_sample[0][0].get("value"), str) and mixed_sample[0][0].get("type") == "date"
        assert isinstance(mixed_sample[0][date_cols].get("value"), float)
        assert "format_category" not in mixed_sample[0][date_cols]
    finally:
        # Drop large PyUNO sequences before @with_native_doc closes the sheet.
        # Holding getDataArray tuples across close has coincided with soffice double-frees.
        plain_sample = None
        sample = None
        mixed_sample = None
        mixed_rows = None
        plain = None
        date_rng = None
        mixed = None
        date_col_rng = None
        inspector = None
        gc.collect()



@native_test
@with_native_doc("calc")
def test_read_after_write_stability(ctx, doc):
    # 1. Write data
    res_write = _execute_calc_tool(doc, ctx, "write_range", {"range": "Z1:Z2", "values": [["Apple"], ["Banana"]]})
    assert res_write.get("status") == "ok", f"write_range failed: {res_write}"

    # 2. Read back
    res_read = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": "Z1:Z2"})
    assert res_read.get("status") == "ok", f"read_range failed: {res_read}"
    grid = _range_payload(res_read)
    assert grid[0][0]["value"] == "Apple", f"Expected Apple, got {grid[0][0]['value']}"
    assert grid[1][0]["value"] == "Banana", f"Expected Banana, got {grid[1][0]['value']}"

    # 3. Merge and read back
    res_merge = _execute_calc_tool(doc, ctx, "merge_cells", {"range": "Z1:Z2"})
    assert res_merge.get("status") == "ok", f"merge_cells failed: {res_merge}"
    res_read_merged = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": "Z1:Z2"})
    assert res_read_merged.get("status") == "ok", f"read_range after merge failed: {res_read_merged}"
    grid_merged = _range_payload(res_read_merged)
    # In LibreOffice, the top-left cell of a merged range keeps the value
    assert grid_merged[0][0]["value"] == "Apple", f"Expected Apple in merged range, got {grid_merged[0][0]['value']}"

    # 4. Clear range and search
    res_clear = _execute_calc_tool(doc, ctx, "write_range", {"range": "Z1:Z2", "values": ""})
    assert res_clear.get("status") == "ok", f"write_range clear failed: {res_clear}"
    res_search = _execute_calc_tool(doc, ctx, "search_cells", {"pattern": "Apple"})
    assert res_search.get("status") == "ok", f"search_cells failed: {res_search}"
    # Filter matches to only check Z column to avoid false positives from other tests
    z_matches = [m for m in res_search.get("matches", []) if m.get("cell", "").startswith("Z")]
    assert len(z_matches) == 0, f"Expected 0 matches for Apple in Z column, found {len(z_matches)}"


@native_test
@with_native_doc("calc")
def test_elapsed_time_over_24h_reads_as_duration(ctx, doc):
    """§3.2: 1.25 under [HH]:MM:SS becomes PT30H, not 06:00:00."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(0, 30)  # A31
    cell.setValue(1.25)
    _set_number_format(doc, cell, "[HH]:MM:SS")

    res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A31"]})
    assert res.get("status") == "ok", res
    info = _range_payload(res)[0][0]
    assert info["value"] == "PT30H", f"expected duration wire, got {info}"
    assert info["type"] == "duration"
    assert info["format_category"] == "duration"


@native_test
@with_native_doc("calc")
def test_write_and_read_date_time_cells(ctx, doc):
    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A26:B26"], "values": '["2026-08-08", "08:00"]'},
    )
    assert res.get("status") == "ok", res
    msg = res.get("message", "")
    assert "1 date" in msg and "1 time" in msg, msg

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A26:B26"]})
    assert read_res.get("status") == "ok", read_res
    row = _range_payload(read_res)[0]

    assert row[0]["value"] == "2026-08-08"
    assert row[0]["type"] == "date"
    assert row[0]["format_category"] == "date"

    assert row[1]["value"] == "08:00:00"
    assert row[1]["type"] == "time"
    assert row[1]["format_category"] == "time"


@native_test
@with_native_doc("calc")
def test_write_and_read_unpadded_iso_date(ctx, doc):
    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A27:B27"], "values": '["2026-8-8", "\'2026-8-8"]'},
    )
    assert res.get("status") == "ok", res

    active_sheet = doc.getCurrentController().getActiveSheet()
    date_cell = active_sheet.getCellByPosition(0, 26)  # A27
    text_cell = active_sheet.getCellByPosition(1, 26)  # B27
    assert date_cell.getValue() == 46242.0
    assert text_cell.getString() == "2026-8-8"

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A27:B27"]})
    assert read_res.get("status") == "ok", read_res
    row = _range_payload(read_res)[0]
    assert row[0]["value"] == "2026-08-08"
    assert row[0]["type"] == "date"
    assert row[1]["value"] == "'2026-8-8"
    assert row[1]["type"] == "text"


@native_test
@with_native_doc("calc")
def test_write_iso_mixed_with_formula_same_as_constants(ctx, doc):
    """Phase 2: constants use setDataArray even when a formula is in the range."""
    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A32:C32"], "values": '["2026-08-08", "08:00", "=A32+1"]'},
    )
    assert res.get("status") == "ok", res
    msg = res.get("message", "")
    assert "1 date" in msg and "1 time" in msg and "1 formula" in msg, msg

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A32:C32"]})
    row = _range_payload(read_res)[0]
    assert row[0]["value"] == "2026-08-08" and row[0]["type"] == "date"
    assert row[1]["value"] == "08:00:00" and row[1]["type"] == "time"
    assert row[2]["formula"] == "=A32+1"
    # S24: no format apply on formula cells — value may stay a raw serial under General.
    assert row[2]["value"] in ("2026-08-09", 46243.0) or (
        isinstance(row[2]["value"], float) and abs(row[2]["value"] - 46243.0) < 1e-6
    )


@native_test
@with_native_doc("calc")
def test_write_preserves_compatible_date_format(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(0, 33)  # A34
    cell.setValue(0)
    _set_number_format(doc, cell, "MM/DD/YYYY")
    prior_key = int(cell.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A34"], "values": "2026-08-08"},
    )
    assert res.get("status") == "ok", res
    assert int(cell.getPropertyValue("NumberFormat")) == prior_key

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A34"]})
    info = _range_payload(read_res)[0][0]
    assert info["type"] == "date"
    assert info["value"] == "2026-08-08"


@native_test
@with_native_doc("calc")
def test_write_time_preserves_elapsed_format(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(1, 33)  # B34
    _set_number_format(doc, cell, "[HH]:MM:SS")
    prior_key = int(cell.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["B34"], "values": "08:00"},
    )
    assert res.get("status") == "ok", res
    assert int(cell.getPropertyValue("NumberFormat")) == prior_key


@native_test
@with_native_doc("calc")
def test_write_iso_into_text_format_applies_temporal(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(2, 33)  # C34
    _set_number_format(doc, cell, "@")

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["C34"], "values": "2026-08-08"},
    )
    assert res.get("status") == "ok", res
    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["C34"]})
    info = _range_payload(read_res)[0][0]
    assert info["value"] == "2026-08-08"
    assert info["type"] == "date"


@native_test
@with_native_doc("calc")
def test_write_iso_date_time_with_guarded_doc(ctx, doc):
    """Chat passes guard_uno(doc); NumberFormatter attach must unwrap or ISO writes fail."""
    from plugin.framework.thread_guard import guard_uno

    active_sheet = doc.getCurrentController().getActiveSheet()
    for col in (0, 1):
        active_sheet.getCellByPosition(col, 35).setPropertyValue("NumberFormat", 0)  # A36:B36

    guarded = guard_uno(doc)
    res = _execute_calc_tool(
        guarded, ctx,
        "write_range",
        {"range": ["A36:B36"], "values": '["2026-08-08", "08:00"]'},
    )
    assert res.get("status") == "ok", res

    read_res = _execute_calc_tool(guarded, ctx, "read_range", {"format": "cells", "range": ["A36:B36"]})
    row = _range_payload(read_res)[0]
    assert row[0]["value"] == "2026-08-08" and row[0]["type"] == "date", row[0]
    assert row[1]["value"] == "08:00:00" and row[1]["type"] == "time", row[1]


@native_test
@with_native_doc("calc")
def test_write_apostrophe_forces_text_keeps_at(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(3, 33)  # D34
    _set_number_format(doc, cell, "YYYY-MM-DD")

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["D34"], "values": "'2026-08-08"},
    )
    assert res.get("status") == "ok", res
    assert cell.getString() == "2026-08-08"
    # Text format @
    formats = doc.getNumberFormats()
    props = formats.getByKey(int(cell.getPropertyValue("NumberFormat")))
    assert props.getPropertyValue("FormatString") == "@"


@native_test
@with_native_doc("calc", reuse=False)
def test_write_apostrophe_007_undo_restores_number_format_uno(ctx, doc):
    """Writing '007 into an empty cell records '@' inside the write's undo step so Undo restores General."""
    sheet = doc.getCurrentController().getActiveSheet()
    formats = doc.getNumberFormats()
    um = doc.getUndoManager()
    um.clear()

    cell = sheet.getCellRangeByName("H1")
    prior_key = int(cell.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["H1"], "values": "'007"})
    assert res.get("status") == "ok", res
    assert cell.getString() == "007"
    assert formats.getByKey(int(cell.getPropertyValue("NumberFormat"))).getPropertyValue("FormatString") == "@"

    um.undo()
    assert not um.isUndoPossible(), "write_range of '007 should be a single undo step"
    assert cell.getString() == ""
    assert int(cell.getPropertyValue("NumberFormat")) == prior_key
    assert formats.getByKey(int(cell.getPropertyValue("NumberFormat"))).getPropertyValue("FormatString") != "@"

    # Also verify a formatted cell (YYYY-MM-DD) gets its prior format back after Undo.
    date_cell = sheet.getCellRangeByName("H2")
    _set_number_format(doc, date_cell, "YYYY-MM-DD")
    date_key = int(date_cell.getPropertyValue("NumberFormat"))
    um.clear()

    res2 = _execute_calc_tool(doc, ctx, "write_range", {"range": ["H2"], "values": "'007"})
    assert res2.get("status") == "ok", res2
    assert formats.getByKey(int(date_cell.getPropertyValue("NumberFormat"))).getPropertyValue("FormatString") == "@"

    um.undo()
    assert not um.isUndoPossible()
    assert date_cell.getString() == ""
    assert int(date_cell.getPropertyValue("NumberFormat")) == date_key

    # '=abc is not numeric-detected, so the '=' rule ensures '@' is recorded and undone.
    eq_cell = sheet.getCellRangeByName("H3")
    eq_prior = int(eq_cell.getPropertyValue("NumberFormat"))
    um.clear()
    res3 = _execute_calc_tool(doc, ctx, "write_range", {"range": ["H3"], "values": "'=abc"})
    assert res3.get("status") == "ok", res3
    assert eq_cell.getString() == "=abc"
    assert formats.getByKey(int(eq_cell.getPropertyValue("NumberFormat"))).getPropertyValue("FormatString") == "@"
    um.undo()
    assert not um.isUndoPossible()
    assert eq_cell.getString() == ""
    assert int(eq_cell.getPropertyValue("NumberFormat")) == eq_prior


@native_test
@with_native_doc("calc", reuse=False)
def test_write_numeric_text_undo_redo_restores_number_format_uno(ctx, doc):
    """Writing '1,234' / '50%' records '@' before setDataArray so Undo restores old value and format in one step."""
    sheet = doc.getCurrentController().getActiveSheet()
    um = doc.getUndoManager()

    # Date-formatted cells holding 41275.
    d1 = sheet.getCellRangeByName("A1")
    d2 = sheet.getCellRangeByName("B1")
    _set_number_format(doc, d1, "YYYY-MM-DD")
    _set_number_format(doc, d2, "YYYY-MM-DD")
    d1.setValue(41275.0)
    d2.setValue(41275.0)
    date_key1 = int(d1.getPropertyValue("NumberFormat"))
    date_key2 = int(d2.getPropertyValue("NumberFormat"))

    # General cells holding 41275.
    g1 = sheet.getCellRangeByName("A2")
    g2 = sheet.getCellRangeByName("B2")
    g1.setValue(41275.0)
    g2.setValue(41275.0)
    gen_key1 = int(g1.getPropertyValue("NumberFormat"))
    gen_key2 = int(g2.getPropertyValue("NumberFormat"))

    # Empty General cells.
    e1 = sheet.getCellRangeByName("A3")
    e2 = sheet.getCellRangeByName("B3")
    empty_key1 = int(e1.getPropertyValue("NumberFormat"))
    empty_key2 = int(e2.getPropertyValue("NumberFormat"))

    for rng, c1, c2, old_val, key1, key2 in (
        ("A1:B1", d1, d2, 41275.0, date_key1, date_key2),
        ("A2:B2", g1, g2, 41275.0, gen_key1, gen_key2),
        ("A3:B3", e1, e2, None, empty_key1, empty_key2),
    ):
        um.clear()
        res = _execute_calc_tool(doc, ctx, "write_range", {"range": [rng], "values": [["1,234", "50%"]]})
        assert res.get("status") == "ok", res
        assert c1.getString() == "1,234"
        assert c2.getString() == "50%"
        after_key1 = int(c1.getPropertyValue("NumberFormat"))
        after_key2 = int(c2.getPropertyValue("NumberFormat"))
        assert after_key1 == key1
        assert after_key2 == key2

        um.undo()
        assert not um.isUndoPossible(), f"write_range of {rng} should be a single undo step"
        if old_val is None:
            assert c1.getString() == "" and c2.getString() == ""
            assert c1.getType().value == "EMPTY" and c2.getType().value == "EMPTY"
        else:
            assert c1.getType().value == "VALUE" and c2.getType().value == "VALUE"
            assert c1.getValue() == old_val and c2.getValue() == old_val
        assert int(c1.getPropertyValue("NumberFormat")) == key1
        assert int(c2.getPropertyValue("NumberFormat")) == key2

        um.redo()
        assert c1.getString() == "1,234"
        assert c2.getString() == "50%"
        assert int(c1.getPropertyValue("NumberFormat")) == after_key1
        assert int(c2.getPropertyValue("NumberFormat")) == after_key2

    # Plain words still do not touch the format and undo/redo cleanly in one step.
    p_date = sheet.getCellRangeByName("A4")
    p_gen = sheet.getCellRangeByName("B4")
    _set_number_format(doc, p_date, "YYYY-MM-DD")
    p_date.setValue(41275.0)
    p_gen.setValue(41275.0)
    p_date_key = int(p_date.getPropertyValue("NumberFormat"))
    p_gen_key = int(p_gen.getPropertyValue("NumberFormat"))

    um.clear()
    res_plain = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A4:B4"], "values": [["Total", "note 1"]]})
    assert res_plain.get("status") == "ok", res_plain
    assert p_date.getString() == "Total"
    assert p_gen.getString() == "note 1"
    assert int(p_date.getPropertyValue("NumberFormat")) == p_date_key
    assert int(p_gen.getPropertyValue("NumberFormat")) == p_gen_key

    um.undo()
    assert not um.isUndoPossible(), "write_range of plain words should be a single undo step"
    assert p_date.getValue() == 41275.0 and p_gen.getValue() == 41275.0
    assert int(p_date.getPropertyValue("NumberFormat")) == p_date_key
    assert int(p_gen.getPropertyValue("NumberFormat")) == p_gen_key

    um.redo()
    assert p_date.getString() == "Total"
    assert p_gen.getString() == "note 1"
    assert int(p_date.getPropertyValue("NumberFormat")) == p_date_key
    assert int(p_gen.getPropertyValue("NumberFormat")) == p_gen_key


@native_test
@with_native_doc("calc", reuse=False)
def test_write_apostrophe_plain_label_keeps_cell_format_uno(ctx, doc):
    """Plain apostrophe labels such as 'Total or 'n/a keep the cell's number format instead of switching to '@'."""
    sheet = doc.getCurrentController().getActiveSheet()
    formats = doc.getNumberFormats()

    num_cell = sheet.getCellRangeByName("A2")
    _set_number_format(doc, num_cell, "0.00")
    num_key = int(num_cell.getPropertyValue("NumberFormat"))

    date_cell = sheet.getCellRangeByName("A3")
    _set_number_format(doc, date_cell, "YYYY-MM-DD")
    date_key = int(date_cell.getPropertyValue("NumberFormat"))

    assert _execute_calc_tool(doc, ctx, "write_range", {"range": ["A2"], "values": "'Total"}).get("status") == "ok"
    assert _execute_calc_tool(doc, ctx, "write_range", {"range": ["A3"], "values": "'n/a"}).get("status") == "ok"

    assert num_cell.getString() == "Total"
    assert int(num_cell.getPropertyValue("NumberFormat")) == num_key
    assert formats.getByKey(int(num_cell.getPropertyValue("NumberFormat"))).getPropertyValue("FormatString") != "@"

    assert date_cell.getString() == "n/a"
    assert int(date_cell.getPropertyValue("NumberFormat")) == date_key
    assert formats.getByKey(int(date_cell.getPropertyValue("NumberFormat"))).getPropertyValue("FormatString") != "@"

    # Typing a number later via FormulaLocal still stores a VALUE, not TEXT.
    num_cell.setPropertyValue("FormulaLocal", "5")
    assert num_cell.getType().value == "VALUE"
    date_cell.setPropertyValue("FormulaLocal", "5")
    assert date_cell.getType().value == "VALUE"


@native_test
@with_native_doc("calc")
def test_write_ordinary_text_restores_prior_format(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(4, 33)  # E34
    _set_number_format(doc, cell, "YYYY-MM-DD")
    prior_key = int(cell.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["E34"], "values": "08/05/2026"},
    )
    assert res.get("status") == "ok", res
    assert cell.getString() == "08/05/2026"
    assert int(cell.getPropertyValue("NumberFormat")) == prior_key


@native_test
@with_native_doc("calc")
def test_write_idempotent_second_iso_keeps_format(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(5, 33)  # F34
    cell.setPropertyValue("NumberFormat", 0)

    _execute_calc_tool(doc, ctx, "write_range", {"range": ["F34"], "values": "2026-08-08"})
    key_after_first = int(cell.getPropertyValue("NumberFormat"))
    assert key_after_first != 0

    _execute_calc_tool(doc, ctx, "write_range", {"range": ["F34"], "values": "2026-08-08"})
    assert int(cell.getPropertyValue("NumberFormat")) == key_after_first


@native_test
@with_native_doc("calc")
def test_write_midnight_datetime_preserves_date_format(ctx, doc):
    """S15: midnight datetime into a date cell keeps the destination format."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(0, 34)  # A35
    cell.setValue(0)
    _set_number_format(doc, cell, "MM/DD/YYYY")
    prior_key = int(cell.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A35"], "values": "2026-08-08T00:00:00"},
    )
    assert res.get("status") == "ok", res
    assert "1 datetime" in res.get("message", ""), res.get("message")
    assert int(cell.getPropertyValue("NumberFormat")) == prior_key

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A35"]})
    info = _range_payload(read_res)[0][0]
    assert info["type"] == "date"
    assert info["value"] == "2026-08-08"


@native_test
@with_native_doc("calc")
def test_write_non_midnight_datetime_applies_into_date_format(ctx, doc):
    """S15: non-midnight datetime into a date cell applies a datetime format."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(1, 34)  # B35
    cell.setValue(0)
    _set_number_format(doc, cell, "MM/DD/YYYY")
    prior_key = int(cell.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["B35"], "values": "2026-08-08T08:00:00"},
    )
    assert res.get("status") == "ok", res
    assert "1 datetime" in res.get("message", ""), res.get("message")
    assert int(cell.getPropertyValue("NumberFormat")) != prior_key

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["B35"]})
    info = _range_payload(read_res)[0][0]
    assert info["type"] == "datetime"
    assert info["value"] == "2026-08-08T08:00:00"


@native_test
@with_native_doc("calc")
def test_write_empty_cell_does_not_bridge_disagreeing_format_runs(ctx, doc):
    """S25: apply | empty | preserve must not bridge formats across the empty cell."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    left = active_sheet.getCellByPosition(0, 35)  # A36
    mid = active_sheet.getCellByPosition(1, 35)  # B36
    right = active_sheet.getCellByPosition(2, 35)  # C36
    left.setPropertyValue("NumberFormat", 0)
    mid.setPropertyValue("NumberFormat", 0)
    right.setValue(0)
    _set_number_format(doc, right, "MM/DD/YYYY")
    right_prior = int(right.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A36:C36"], "values": '["2026-08-08", "", "2026-08-09"]'},
    )
    assert res.get("status") == "ok", res
    assert "2 dates" in res.get("message", ""), res.get("message")

    left_key = int(left.getPropertyValue("NumberFormat"))
    mid_key = int(mid.getPropertyValue("NumberFormat"))
    right_key = int(right.getPropertyValue("NumberFormat"))
    assert left_key != 0, "left General cell should receive an applied date format"
    assert right_key == right_prior, "right compatible date format must be preserved"
    # Empty stays General: disagreeing neighbors (apply vs preserve) do not bridge.
    assert mid_key == 0, f"empty cell format bridged unexpectedly: {mid_key}"


@native_test
@with_native_doc("calc")
def test_write_kept_blank_bridges_matching_date_format_runs(ctx, doc):
    """S25: apply | kept blank | apply still bridges the date format across the already-blank cell."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    left = active_sheet.getCellByPosition(0, 35)  # A36
    mid = active_sheet.getCellByPosition(1, 35)  # B36
    right = active_sheet.getCellByPosition(2, 35)  # C36
    for cell in (left, mid, right):
        cell.setPropertyValue("NumberFormat", 0)

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A36:C36"], "values": [["2026-01-01", None, "2026-01-03"]]},
    )
    assert res.get("status") == "ok", res
    left_key = int(left.getPropertyValue("NumberFormat"))
    mid_key = int(mid.getPropertyValue("NumberFormat"))
    right_key = int(right.getPropertyValue("NumberFormat"))
    assert left_key != 0 and left_key == right_key
    assert mid_key == left_key, f"kept blank cell did not bridge S25 date format: {mid_key} != {left_key}"


@native_test
@with_native_doc("calc")
def test_write_invalid_calendar_day_falls_back_to_text_with_s29_restore(ctx, doc):
    """Gate accepts 2026-02-30 shape; Calc NotNumericException → text + S29 restore."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(0, 36)  # A37
    _set_number_format(doc, cell, "YYYY-MM-DD")
    prior_key = int(cell.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A37"], "values": "2026-02-30"},
    )
    assert res.get("status") == "ok", res
    msg = res.get("message", "")
    assert "1 text" in msg, msg
    assert "1 date" not in msg and "dates" not in msg, msg
    assert cell.getString() == "2026-02-30"
    assert int(cell.getPropertyValue("NumberFormat")) == prior_key


@native_test
@with_native_doc("calc")
def test_write_read_iso_round_trip_with_non_default_null_date(ctx, doc):
    """Wire ISO is stable when document NullDate is not the Calc default."""
    import uno

    settings = doc.getNumberFormatSettings()
    old_null = settings.getPropertyValue("NullDate")
    try:
        nd = uno.createUnoStruct("com.sun.star.util.Date")
        nd.Year, nd.Month, nd.Day = 1904, 1, 1
        settings.setPropertyValue("NullDate", nd)

        res = _execute_calc_tool(
            doc, ctx,
            "write_range",
            {"range": ["A38"], "values": "2026-08-08"},
        )
        assert res.get("status") == "ok", res
        assert "1 date" in res.get("message", ""), res.get("message")

        active_sheet = doc.getCurrentController().getActiveSheet()
        serial = active_sheet.getCellByPosition(0, 37).getValue()  # A38
        # Under NullDate 1904-01-01, 2026-08-08 is 44780 (46242 − 1462).
        assert abs(serial - 44780.0) < 1e-6, f"expected 1904-epoch serial, got {serial}"

        read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A38"]})
        info = _range_payload(read_res)[0][0]
        assert info["value"] == "2026-08-08"
        assert info["type"] == "date"
        assert info["format_category"] == "date"
    finally:
        settings.setPropertyValue("NullDate", old_null)


@native_test
@with_native_doc("calc")
def test_write_iso_date_column_formats_all_cells(ctx, doc):
    """Vertical merge correctness: homogeneous ISO column still enriches every cell."""
    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A40:A42"], "values": '["2026-08-08", "2026-08-09", "2026-08-10"]'},
    )
    assert res.get("status") == "ok", res
    assert "3 dates" in res.get("message", ""), res.get("message")

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A40:A42"]})
    assert read_res.get("status") == "ok", read_res
    col = [row[0] for row in _range_payload(read_res)]
    assert [c["value"] for c in col] == ["2026-08-08", "2026-08-09", "2026-08-10"]
    assert all(c["type"] == "date" and c["format_category"] == "date" for c in col)


@native_test
@with_native_doc("calc")
def test_write_and_read_duration_pt30h(ctx, doc):
    """PT30H into General → duration serial + elapsed format; read back PT30H."""
    from plugin.calc.datetime_wire import is_elapsed_format_string

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A43"], "values": "PT30H"},
    )
    assert res.get("status") == "ok", res
    assert "1 duration" in res.get("message", ""), res.get("message")

    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(0, 42)  # A43
    assert abs(cell.getValue() - 1.25) < 1e-9
    formats = doc.getNumberFormats()
    props = formats.getByKey(int(cell.getPropertyValue("NumberFormat")))
    assert is_elapsed_format_string(props.getPropertyValue("FormatString"))

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["A43"]})
    info = _range_payload(read_res)[0][0]
    assert info["value"] == "PT30H"
    assert info["type"] == "duration"
    assert info["format_category"] == "duration"


@native_test
@with_native_doc("calc")
def test_write_duration_preserves_elapsed_format(ctx, doc):
    """Duration into an elapsed column keeps the destination format (S16)."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(1, 42)  # B43
    _set_number_format(doc, cell, "[HH]:MM:SS")
    prior_key = int(cell.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["B43"], "values": "PT8H"},
    )
    assert res.get("status") == "ok", res
    assert "1 duration" in res.get("message", ""), res.get("message")
    assert int(cell.getPropertyValue("NumberFormat")) == prior_key
    assert abs(cell.getValue() - (8.0 / 24.0)) < 1e-9


@native_test
@with_native_doc("calc")
def test_write_and_read_duration_pt1h30m(ctx, doc):
    """Multi-component PT1H30M round-trips as duration wire, not clock time."""
    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["C43"], "values": "PT1H30M"},
    )
    assert res.get("status") == "ok", res
    assert "1 duration" in res.get("message", ""), res.get("message")

    active_sheet = doc.getCurrentController().getActiveSheet()
    cell = active_sheet.getCellByPosition(2, 42)  # C43
    assert abs(cell.getValue() - (1.5 / 24.0)) < 1e-9

    read_res = _execute_calc_tool(doc, ctx, "read_range", {"format": "cells", "range": ["C43"]})
    info = _range_payload(read_res)[0][0]
    assert info["value"] == "PT1H30M"
    assert info["type"] == "duration"
    assert info["format_category"] == "duration"


@native_test
@with_native_doc("calc")
def test_write_inherits_column_date_format(ctx, doc):
    """P1: Write ISO date into empty row below formatted column inherits format."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell_a50 = active_sheet.getCellByPosition(0, 49)  # A50
    _set_number_format(doc, cell_a50, "MM/DD/YYYY")
    cell_a50.setValue(46242.0)
    expected_key = int(cell_a50.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["A51"], "values": "2026-08-08"},
    )
    assert res.get("status") == "ok", res
    cell_a51 = active_sheet.getCellByPosition(0, 50)  # A51
    assert int(cell_a51.getPropertyValue("NumberFormat")) == expected_key


@native_test
@with_native_doc("calc")
def test_write_inherits_column_format_with_empty_gap(ctx, doc):
    """P1: Upward template scan skips empty rows to find nearest compatible format."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell_b50 = active_sheet.getCellByPosition(1, 49)  # B50
    _set_number_format(doc, cell_b50, "MM/DD/YYYY")
    cell_b50.setValue(46242.0)
    expected_key = int(cell_b50.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["B52"], "values": "2026-08-08"},
    )
    assert res.get("status") == "ok", res
    cell_b52 = active_sheet.getCellByPosition(1, 51)  # B52
    assert int(cell_b52.getPropertyValue("NumberFormat")) == expected_key


@native_test
@with_native_doc("calc")
def test_write_time_does_not_inherit_incompatible_date_format(ctx, doc):
    """P1: Incompatible template (date column for time write) is not inherited."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    cell_c50 = active_sheet.getCellByPosition(2, 49)  # C50
    _set_number_format(doc, cell_c50, "MM/DD/YYYY")
    cell_c50.setValue(46242.0)
    date_key = int(cell_c50.getPropertyValue("NumberFormat"))

    res = _execute_calc_tool(
        doc, ctx,
        "write_range",
        {"range": ["C51"], "values": "08:00"},
    )
    assert res.get("status") == "ok", res
    cell_c51 = active_sheet.getCellByPosition(2, 50)  # C51
    assert int(cell_c51.getPropertyValue("NumberFormat")) != date_key


@native_test
@with_native_doc("calc")
def test_insert_structure_and_unmerge(ctx, doc):
    active = doc.getCurrentController().getActiveSheet()
    active.getCellByPosition(0, 0).setString("hdr")
    res_merge = _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["A1:B1"]})
    assert res_merge.get("status") == "ok", res_merge
    assert active.getCellRangeByName("A1:B1").getIsMerged() is True
    res_unmerge = _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["A1:B1"], "unmerge": True})
    assert res_unmerge.get("status") == "ok", res_unmerge
    assert active.getCellRangeByName("A1:B1").getIsMerged() is False
    active.getCellByPosition(2, 1).setString("marker")
    res_row = _execute_calc_tool(doc, ctx, "insert_structure", {"structure_type": "rows", "start": 2, "count": 1})
    assert res_row.get("status") == "ok", res_row
    assert active.getCellByPosition(2, 2).getString() == "marker"
    res_col = _execute_calc_tool(doc, ctx, "insert_structure", {"structure_type": "columns", "start": "C", "count": 1})
    assert res_col.get("status") == "ok", res_col
    assert active.getCellByPosition(3, 2).getString() == "marker"
    assert active.getCellByPosition(2, 2).getString() == ""


@native_test
@with_native_doc("calc")
def test_structure_on_named_sheet(ctx, doc):
    sheets = doc.getSheets()
    sheets.insertNewByName("Sheet2", sheets.getCount())
    sheet1 = sheets.getByIndex(0)
    sheet1.getCellByPosition(0, 0).setString("active")
    sheet2 = sheets.getByName("Sheet2")
    sheet2.getCellByPosition(0, 4).setString("row5")
    sheet2.getCellByPosition(0, 5).setString("row6")
    res = _execute_calc_tool(doc, ctx, "delete_structure", {"structure_type": "rows", "start": 5, "sheet": "Sheet2"})
    assert res.get("status") == "ok", res
    assert res["sheet"] == "Sheet2"
    assert sheet2.getCellByPosition(0, 4).getString() == "row6"

    res_ins = _execute_calc_tool(doc, ctx, "insert_structure", {"structure_type": "columns", "start": "A", "sheet": "Sheet2"})
    assert res_ins.get("status") == "ok", res_ins
    assert res_ins["sheet"] == "Sheet2"
    assert sheet2.getCellByPosition(1, 4).getString() == "row6"
    assert sheet1.getCellByPosition(0, 0).getString() == "active"


@native_test
@with_native_doc("calc")
def test_set_style_on_single_cell_named_range(ctx, doc):
    named_ranges = doc.NamedRanges
    if named_ranges.hasByName("StyleCell"):
        named_ranges.removeByName("StyleCell")
    named_ranges.addNewByName("StyleCell", "$Sheet1.$C$3", CellAddress(Sheet=0, Column=2, Row=2), 0)
    try:
        res = _execute_calc_tool(doc, ctx, "set_style", {"range": ["StyleCell"], "bold": True})
        assert res.get("status") == "ok", f"set_style failed: {res}"
        c3 = doc.getSheets().getByIndex(0).getCellByPosition(2, 2)
        assert c3.getPropertyValue("CharWeight") == FontWeight.BOLD
    finally:
        if named_ranges.hasByName("StyleCell"):
            named_ranges.removeByName("StyleCell")


@native_test
@with_native_doc("calc")
def test_write_named_range_mismatch_leaves_nothing_to_redo(ctx, doc):
    named_ranges = doc.NamedRanges
    if named_ranges.hasByName("Totals"):
        named_ranges.removeByName("Totals")
    named_ranges.addNewByName("Totals", "$Sheet1.$B$1:$B$3", CellAddress(Sheet=0, Column=1, Row=0), 0)
    try:
        res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:A2", "Totals"], "values": ["x", "y"]})
        assert res.get("status") == "error", f"expected error, got: {res}"
        sheet = doc.getSheets().getByIndex(0)
        assert sheet.getCellByPosition(0, 0).getString() == ""
        assert sheet.getCellByPosition(0, 1).getString() == ""
        assert not doc.getUndoManager().isRedoPossible()
    finally:
        if named_ranges.hasByName("Totals"):
            named_ranges.removeByName("Totals")


@native_test
@with_native_doc("calc")
def test_write_comma_prose_into_two_single_cells(ctx, doc):
    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["F1", "H1"], "values": "Hello, world"})
    assert res.get("status") == "ok", f"write_range failed: {res}"
    sheet = doc.getSheets().getByIndex(0)
    assert sheet.getCellByPosition(5, 0).getString() == "Hello, world"
    assert sheet.getCellByPosition(7, 0).getString() == "Hello, world"


@native_test
@with_native_doc("calc")
def test_write_reports_error_cells_numeric_text_and_apostrophe(ctx, doc):
    res = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {"range": ["A1:F1"], "values": [["=PY header", "=1/C1", "=5", "1,5", "'tis", "'=PY hdr"]]},
    )
    assert res.get("status") == "ok", f"write_range failed: {res}"
    assert [e["address"] for e in res["error_cells"]] == ["Sheet1.A1"]
    assert res["text_that_looks_numeric"] == [{"address": "Sheet1.D1", "value": "1,5"}]
    assert res["apostrophe_removed"] == [{"address": "Sheet1.E1", "value": "tis"}]

    sheet = doc.getSheets().getByIndex(0)
    assert sheet.getCellByPosition(0, 0).getString() == "Err:509"
    assert sheet.getCellByPosition(1, 0).getString() == "0.2"
    d1 = sheet.getCellByPosition(3, 0)
    assert d1.getString() == "1,5"
    assert d1.getType() == TEXT
    f1 = sheet.getCellByPosition(5, 0)
    assert f1.getString() == "=PY hdr"
    assert f1.getType() == TEXT


@native_test
@with_native_doc("calc")
def test_multi_range_write_reports_error_cells(ctx, doc):
    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["H1", "I1"], "values": "=SUMM(1)"})
    assert res.get("status") == "ok", f"write_range failed: {res}"
    assert [e["address"] for e in res["error_cells"]] == ["Sheet1.H1", "Sheet1.I1"]

    sheet = doc.getSheets().getByIndex(0)
    assert sheet.getCellByPosition(7, 0).getString() == "#NAME?"
    assert sheet.getCellByPosition(8, 0).getString() == "#NAME?"


@native_test
@with_native_doc("calc")
def test_set_style_border_modes(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)

    def _widths(col: int, row: int) -> dict[str, int]:
        cell = sheet.getCellByPosition(col, row)
        return {
            side: int(cell.getPropertyValue(f"{side}Border2").OuterLineWidth)
            for side in ("Top", "Bottom", "Left", "Right")
        }

    # Default with only border_color boxes every cell.
    res_all = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1:C3"], "border_color": "black"})
    assert res_all.get("status") == "ok", res_all
    assert all(w > 0 for w in _widths(1, 1).values())

    # outline: outer frame only, interior B2 has none, A1 has top & left but not bottom.
    res_out = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1:C3"], "border_mode": "outline", "border_color": "blue"})
    assert res_out.get("status") == "ok", res_out
    assert all(w == 0 for w in _widths(1, 1).values())
    w_a1 = _widths(0, 0)
    assert w_a1["Top"] > 0 and w_a1["Left"] > 0 and w_a1["Bottom"] == 0 and w_a1["Right"] == 0

    # inner: A1 has bottom & right but not top or left.
    res_in = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1:C3"], "border_mode": "inner"})
    assert res_in.get("status") == "ok", res_in
    w_a1_in = _widths(0, 0)
    assert w_a1_in["Bottom"] > 0 and w_a1_in["Right"] > 0 and w_a1_in["Top"] == 0 and w_a1_in["Left"] == 0

    # none: clears all borders.
    res_none = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1:C3"], "border_mode": "none"})
    assert res_none.get("status") == "ok", res_none
    for col in range(3):
        for row in range(3):
            assert all(w == 0 for w in _widths(col, row).values())


@native_test
@with_native_doc("calc")
def test_set_style_border_removal_and_replacement_undo_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)

    def _widths(col: int, row: int) -> tuple[int, int, int, int]:
        cell = sheet.getCellByPosition(col, row)
        return tuple(
            int(cell.getPropertyValue(f"{side}Border2").OuterLineWidth)
            for side in ("Top", "Bottom", "Left", "Right")
        )

    def _box_snapshot() -> dict[tuple[int, int], tuple[int, int, int, int]]:
        return {(c, r): _widths(c, r) for r in (1, 2) for c in (1, 2)}

    res_all = _execute_calc_tool(doc, ctx, "set_style", {"range": ["B2:C3"], "border_mode": "all", "border_color": "black"})
    assert res_all.get("status") == "ok", res_all
    all_borders = _box_snapshot()
    assert all(all(w > 0 for w in sides) for sides in all_borders.values()), all_borders

    for mode in ("none", "outline", "inner"):
        res = _execute_calc_tool(doc, ctx, "set_style", {"range": ["B2:C3"], "border_mode": mode})
        assert res.get("status") == "ok", (mode, res)
        assert _box_snapshot() != all_borders, mode

        doc.getUndoManager().undo()
        assert _box_snapshot() == all_borders, f"undo after border_mode={mode!r} lost borders: {_box_snapshot()}"


@native_test
@with_native_doc("calc")
def test_set_style_number_format_presets_and_locale(ctx, doc):
    import uno

    sheet = doc.getSheets().getByIndex(0)
    a1 = sheet.getCellByPosition(0, 0)
    a1.setValue(1234.5)

    res_cur = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1"], "number_format": "currency"})
    assert res_cur.get("status") == "ok", res_cur
    assert a1.getString() == "$1,234.50"

    res_pct = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1"], "number_format": "percent"})
    assert res_pct.get("status") == "ok", res_pct
    assert a1.getString() == "123450.00%"

    doc.setPropertyValue("CharLocale", uno.createUnoStruct("com.sun.star.lang.Locale", Language="de", Country="DE", Variant=""))
    res_de = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1"], "number_format": "#,##0.00"})
    assert res_de.get("status") == "ok", res_de
    assert a1.getString() == "1.234,50"

    res_bad = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1"], "number_format": "bogus[[["})
    assert res_bad.get("status") == "error", res_bad
    assert res_bad.get("code") == "INVALID_PARAM"
    assert a1.getString() == "1.234,50"


@native_test
@with_native_doc("calc")
def test_set_style_column_width_and_autofit(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    cols = sheet.getColumns()
    rows = sheet.getRows()
    before_width = int(cols.getByIndex(0).getPropertyValue("Width"))

    sheet.getCellByPosition(0, 9).setString("This is a much wider string for autofit measurement")
    res_fit = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A10"], "autofit": "columns"})
    assert res_fit.get("status") == "ok", res_fit
    assert int(cols.getByIndex(0).getPropertyValue("Width")) > before_width

    res_width = _execute_calc_tool(doc, ctx, "set_style", {"range": ["B1:C1"], "column_width_mm": 30})
    assert res_width.get("status") == "ok", res_width
    assert int(cols.getByIndex(1).getPropertyValue("Width")) == 3000
    assert int(cols.getByIndex(2).getPropertyValue("Width")) == 3000

    res_height = _execute_calc_tool(doc, ctx, "set_style", {"range": ["B1:C1"], "row_height_mm": 10})
    assert res_height.get("status") == "ok", res_height
    assert int(rows.getByIndex(0).getPropertyValue("Height")) == 1000


@native_test
@with_native_doc("calc")
def test_delete_structure_refuses_when_formulas_would_break(ctx, doc):
    sheets = doc.getSheets()
    sheet1 = sheets.getByIndex(0)
    sheets.insertNewByName("Other", sheets.getCount())
    other = sheets.getByName("Other")

    for r in range(10):
        sheet1.getCellByPosition(0, r).setValue(r + 1)
    sheet1.getCellByPosition(2, 0).setFormula("=A5")
    other.getCellByPosition(0, 0).setFormula("=$Sheet1.A5")

    res_refused = _execute_calc_tool(doc, ctx, "delete_structure", {"structure_type": "rows", "start": 5})
    assert res_refused.get("status") == "error", res_refused
    assert res_refused.get("code") == "REFS_WOULD_BREAK"
    assert res_refused["details"]["refs_broken"] == 2
    assert sheet1.getCellByPosition(0, 4).getValue() == 5.0
    assert sheet1.getCellByPosition(2, 0).getFormula() == "=A5"
    assert tuple(doc.getUndoManager().getAllRedoActionTitles() or ()) == ()

    res_ok = _execute_calc_tool(
        doc, ctx, "delete_structure", {"structure_type": "rows", "start": 5, "confirm": True}
    )
    assert res_ok.get("status") == "ok", res_ok
    assert res_ok["refs_broken"] == 2
    assert "#REF!" in sheet1.getCellByPosition(2, 0).getFormula()
    assert sheet1.getCellByPosition(0, 4).getValue() == 6.0

    doc.getUndoManager().undo()
    assert sheet1.getCellByPosition(2, 0).getFormula() == "=A5"


@native_test
@with_native_doc("calc")
def test_delete_structure_refuses_when_named_range_would_break(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    for r in range(10):
        sheet.getCellByPosition(0, r).setValue(r + 1)

    origin = CellAddress(Sheet=0, Column=0, Row=0)
    doc.NamedRanges.addNewByName("NR_GONE", "$Sheet1.$A$5", origin, 0)
    doc.NamedRanges.addNewByName("NR_OLD", "#REF!", origin, 0)
    doc.NamedRanges.addNewByName("NR_PART", "$Sheet1.$A$4:$A$6", origin, 0)
    sheet.NamedRanges.addNewByName("LOC_GONE", "$Sheet1.$A$5", origin, 0)
    sheet.getCellByPosition(1, 0).setFormula("=NR_GONE")

    res_refused = _execute_calc_tool(doc, ctx, "delete_structure", {"structure_type": "rows", "start": 5})
    assert res_refused.get("status") == "error", res_refused
    assert res_refused.get("code") == "REFS_WOULD_BREAK"
    details = res_refused["details"]
    assert details["refs_broken"] == 2
    assert details["broken_cells"] == []
    assert details["broken_names"] == [
        {"name": "LOC_GONE", "scope": "Sheet1"},
        {"name": "NR_GONE", "scope": "global"},
    ]
    b1 = sheet.getCellByPosition(1, 0)
    assert b1.getError() == 0
    assert b1.getValue() == 5.0
    assert sheet.getCellByPosition(0, 4).getValue() == 5.0
    assert doc.NamedRanges.getByName("NR_GONE").getContent() == "$Sheet1.$A$5"
    assert tuple(doc.getUndoManager().getAllRedoActionTitles() or ()) == ()

    res_ok = _execute_calc_tool(
        doc, ctx, "delete_structure", {"structure_type": "rows", "start": 5, "confirm": True}
    )
    assert res_ok.get("status") == "ok", res_ok
    assert res_ok["refs_broken"] == 2
    assert res_ok["broken_names"] == [
        {"name": "LOC_GONE", "scope": "Sheet1"},
        {"name": "NR_GONE", "scope": "global"},
    ]
    assert b1.getError() == 524

    doc.getUndoManager().undo()
    assert b1.getError() == 0
    assert b1.getValue() == 5.0
    assert doc.NamedRanges.getByName("NR_GONE").getContent() == "$Sheet1.$A$5"


@native_test
@with_native_doc("calc")
def test_delete_structure_without_broken_refs_needs_no_confirm(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    for r in range(10):
        sheet.getCellByPosition(0, r).setValue(r + 1)
    sheet.getCellByPosition(2, 0).setFormula("=SUM(A4:A6)")
    sheet.getCellByPosition(3, 8).setFormula("=#REF!")

    res = _execute_calc_tool(doc, ctx, "delete_structure", {"structure_type": "rows", "start": 5})
    assert res.get("status") == "ok", res
    assert "refs_broken" not in res
    assert sheet.getCellByPosition(2, 0).getFormula() == "=SUM(A4:A5)"


@native_test
@with_native_doc("calc")
def test_merge_cells_reports_hidden_content_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellByPosition(0, 0).setString("TL")
    sheet.getCellByPosition(1, 0).setString("x")

    res = _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["A1:C1"]})
    assert res.get("status") == "ok", res
    assert res["hidden_count"] == 1
    assert res["hidden_cells"] == ["Sheet1.B1"]
    assert sheet.getCellByPosition(1, 0).getString() == "x"
    assert sheet.getCellRangeByName("A1:C1").getIsMerged() is True


@native_test
@with_native_doc("calc")
def test_merge_cells_refuses_overlap_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    res1 = _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["A1:C1"]})
    assert res1.get("status") == "ok", res1

    res2 = _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["B1:D1"]})
    assert res2.get("status") == "error", res2
    assert res2.get("code") == "INVALID_PARAM"

    cur = sheet.createCursorByRange(sheet.getCellRangeByPosition(0, 0, 0, 0))
    cur.collapseToMergedArea()
    ra = cur.getRangeAddress()
    assert (int(ra.StartColumn), int(ra.StartRow), int(ra.EndColumn), int(ra.EndRow)) == (0, 0, 2, 0)
    assert sheet.getCellRangeByName("C1:D1").getIsMerged() is False


@native_test
@with_native_doc("calc")
def test_merge_cells_refuses_single_cell_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    before_justify = sheet.getCellRangeByName("A1").getPropertyValue("HoriJustify")
    res = _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["A1"]})
    assert res.get("status") == "error" and res.get("code") == "INVALID_PARAM", res
    assert "at least two cells" in res.get("message", ""), res
    assert sheet.getCellRangeByName("A1").getPropertyValue("HoriJustify") == before_justify


@native_test
@with_native_doc("calc")
def test_locked_cells_of_a_protected_sheet_are_refused_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B2").setDataArray((("total", 10.0), ("x", 20.0)))
    protection = sheet.getCellRangeByName("D1").getPropertyValue("CellProtection")
    protection.IsLocked = False
    sheet.getCellRangeByName("D1:D3").setPropertyValue("CellProtection", protection)
    sheet.protect("")
    try:
        before = sheet.getCellRangeByName("A1:B3").getDataArray()
        calls = [
            ("write_range", {"range": ["A1:B3"], "values": [["C", 1], ["C", 2], [None, None]]}),
            ("write_range", {"range": ["A1"], "values": "C"}),
            ("write_range", {"range": ["A1:B3"], "values": ""}),
            ("write_range", {"range": ["A1"], "source": "D1:D2"}),
            ("write_range", {"range": ["D3"], "source": "D1:D2"}),
            ("write_range", {"range": ["D1"], "values": [[1, 2], [None, 4]]}),
            ("set_style", {"range": ["A1"], "bold": True}),
            ("insert_html", {"cell": "A1", "html": "<b>q</b>"}),
            ("merge_cells", {"range": ["A1:B1"]}),
            ("sort_range", {"range": ["A1:B2"], "has_header": False, "sort_column": 1, "ascending": False}),
            ("insert_structure", {"structure_type": "rows", "start": 1}),
            ("delete_structure", {"structure_type": "rows", "start": 1}),
            ("replace_cells", {"search": "total", "replace": "sum"}),
        ]
        for name, args in calls:
            result = _execute_calc_tool(doc, ctx, name, args)
            assert result["status"] == "error" and "protected" in result["message"], (name, args, result)
            assert "Sheet1" in result["message"] and "sheet_protect" in result["message"], (name, args, result)
            assert sheet.getCellRangeByName("A1:B3").getDataArray() == before, (name, args)
            assert sheet.isProtected() is True, (name, args)
        assert sheet.getCellRangeByName("D1:E2").getDataArray() == (("", ""), ("", ""))
        assert sheet.getCellByPosition(3, 2).getString() == ""

        unlocked = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1:D3"], "values": [[1], [None], [3]]})
        assert unlocked["status"] == "ok", unlocked
        assert sheet.getCellRangeByName("D1:D3").getDataArray() == ((1.0,), ("",), (3.0,))

        unlocked_style = _execute_calc_tool(doc, ctx, "set_style", {"range": ["D1:D3"], "bold": True})
        assert unlocked_style["status"] == "ok", unlocked_style
        assert sheet.getCellByPosition(3, 0).getPropertyValue("CharWeight") == FontWeight.BOLD

        unlocked_copy = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D2"], "source": "D1"})
        assert unlocked_copy["status"] == "ok", unlocked_copy
        assert sheet.getCellByPosition(3, 1).getValue() == 1.0

        unlocked_sort = _execute_calc_tool(
            doc, ctx, "sort_range", {"range": ["D1:D3"], "has_header": False, "sort_column": 0, "ascending": False}
        )
        assert unlocked_sort["status"] == "ok", unlocked_sort
        assert sheet.getCellRangeByName("D1:D3").getDataArray() == ((3.0,), (1.0,), (1.0,))

        unlocked_html = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D3", "html": "<b>ok</b>"})
        assert unlocked_html["status"] == "ok", unlocked_html
        assert sheet.getCellByPosition(3, 2).getString() == "ok"
        assert sheet.getCellByPosition(3, 2).getPropertyValue("CellProtection").IsLocked is False

        unlocked_merge = _execute_calc_tool(doc, ctx, "merge_cells", {"range": ["D1:D2"]})
        assert unlocked_merge["status"] == "ok", unlocked_merge
        assert sheet.getCellRangeByName("D1:D2").getIsMerged() is True
        assert sheet.isProtected() is True
    finally:
        sheet.unprotect("")


@native_test
@with_native_doc("calc")
def test_readonly_workbook_mutations_are_refused_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B2").setDataArray((("total", 10.0), ("x", 20.0)))
    with tempfile.TemporaryDirectory() as tmp_dir:
        ods_path = Path(tmp_dir) / "readonly.ods"
        doc.storeToURL(ods_path.resolve().as_uri(), ())
        desktop = get_desktop(ctx)
        ro_doc = desktop.loadComponentFromURL(
            ods_path.resolve().as_uri(),
            "_blank",
            0,
            (create_property_value("Hidden", True), create_property_value("ReadOnly", True)),
        )
        try:
            assert ro_doc.isReadonly() is True
            ro_sheet = ro_doc.getSheets().getByIndex(0)
            before = ro_sheet.getCellRangeByName("A1:B2").getDataArray()
            calls = [
                ("write_range", {"range": ["A1:B2"], "values": [["C", 1], ["C", None]]}),
                ("write_range", {"range": ["A1"], "values": "C"}),
                ("write_range", {"range": ["A1:B2"], "values": ""}),
                ("write_range", {"range": ["C1"], "source": "A1:B2"}),
                ("set_style", {"range": ["A1"], "bold": True}),
                ("insert_html", {"cell": "A1", "html": "<b>q</b>"}),
                ("merge_cells", {"range": ["A1:B1"]}),
                ("sort_range", {"range": ["A1:B2"], "has_header": False, "sort_column": 1, "ascending": False}),
                ("insert_structure", {"structure_type": "rows", "start": 1}),
                ("delete_structure", {"structure_type": "rows", "start": 1}),
                ("replace_cells", {"search": "total", "replace": "sum"}),
            ]
            for name, args in calls:
                result = _execute_calc_tool(ro_doc, ctx, name, args)
                assert result["status"] == "error", (name, args, result)
                assert result["code"] == "READ_ONLY", (name, args, result)
                assert "Edit Document" in result["message"], (name, args, result)
                assert ro_sheet.getCellRangeByName("A1:B2").getDataArray() == before, (name, args)
        finally:
            TestingFactory.close_doc(ro_doc)


@native_test
@with_native_doc("calc")
def test_protected_sheet_allowed_edits_and_hide_all_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B4").setDataArray(
        (("Name", "Amt"), ("x", 3.0), ("y", 1.0), ("z", 2.0))
    )
    sheet.getCellByPosition(2, 0).setString("secret")  # C1: unlocked + IsHidden ("Hide all")
    sheet.getCellByPosition(2, 1).setFormula("=1+1")   # C2: unlocked + IsFormulaHidden only

    unlocked = sheet.getCellRangeByName("A2").getPropertyValue("CellProtection")
    unlocked.IsLocked = False
    unlocked.IsHidden = False
    unlocked.IsFormulaHidden = False
    sheet.getCellRangeByName("A2:B4").setPropertyValue("CellProtection", unlocked)
    sheet.getCellRangeByName("D1:D3").setPropertyValue("CellProtection", unlocked)

    hide_all = sheet.getCellRangeByName("C1").getPropertyValue("CellProtection")
    hide_all.IsLocked = False
    hide_all.IsHidden = True
    sheet.getCellRangeByName("C1").setPropertyValue("CellProtection", hide_all)

    formula_hidden = sheet.getCellRangeByName("C2").getPropertyValue("CellProtection")
    formula_hidden.IsLocked = False
    formula_hidden.IsHidden = False
    formula_hidden.IsFormulaHidden = True
    sheet.getCellRangeByName("C2").setPropertyValue("CellProtection", formula_hidden)

    doc.getSheets().insertNewByName("Open", 1)
    open_sheet = doc.getSheets().getByName("Open")
    open_sheet.getCellByPosition(0, 0).setString("foo")

    sheet.protect("")
    try:
        # 1. Sort with a locked header over unlocked data rows succeeds; has_header=False refuses.
        refused_sort = _execute_calc_tool(
            doc, ctx, "sort_range", {"range": ["A1:B4"], "has_header": False, "sort_column": 1, "ascending": True}
        )
        assert refused_sort["status"] == "error" and refused_sort["code"] == "CELLS_PROTECTED", refused_sort

        ok_sort = _execute_calc_tool(
            doc, ctx, "sort_range", {"range": ["A1:B4"], "has_header": True, "sort_column": 1, "ascending": True}
        )
        assert ok_sort["status"] == "ok", ok_sort
        assert sheet.getCellRangeByName("A1:B4").getDataArray() == (
            ("Name", "Amt"),
            ("y", 1.0),
            ("z", 2.0),
            ("x", 3.0),
        )

        # 2. Size-only set_style works on locked cells; mixing width with a cell property is refused.
        width_ok = _execute_calc_tool(doc, ctx, "set_style", {"range": ["A1:A4"], "column_width_mm": 50})
        assert width_ok["status"] == "ok", width_ok
        width_after = int(sheet.getColumns().getByIndex(0).getPropertyValue("Width"))
        assert abs(width_after - 5000) <= 50, width_after

        mixed_refused = _execute_calc_tool(
            doc, ctx, "set_style", {"range": ["A1:A4"], "column_width_mm": 30, "bold": True}
        )
        assert mixed_refused["status"] == "error" and mixed_refused["code"] == "CELLS_PROTECTED", mixed_refused
        assert int(sheet.getColumns().getByIndex(0).getPropertyValue("Width")) == width_after
        assert sheet.getCellByPosition(0, 0).getPropertyValue("CharWeight") != FontWeight.BOLD

        # 3. Clear on an unlocked "Hide all" cell is refused; IsFormulaHidden alone stays clearable.
        hide_all_res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["C1"], "values": ""})
        assert hide_all_res["status"] == "error" and hide_all_res["code"] == "CELLS_PROTECTED", hide_all_res
        assert sheet.getCellByPosition(2, 0).getString() == "secret"

        formula_hidden_res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["C2"], "values": ""})
        assert formula_hidden_res["status"] == "ok", formula_hidden_res
        assert sheet.getCellByPosition(2, 1).getFormula() == ""

        # 4. Array formula into a single unlocked cell answers CELLS_PROTECTED when scratch cells are locked,
        #    while an explicit multi-cell unlocked range writes the array formula with a size-check warning.
        arr_res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1"], "values": "=SORT(B2:B4)"})
        assert arr_res["status"] == "error" and arr_res["code"] == "CELLS_PROTECTED", arr_res
        assert "Sheet1" in arr_res["message"] and "sheet_protect" in arr_res["message"], arr_res

        arr_explicit = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1:D3"], "values": "=SORT(B2:B4)"})
        assert arr_explicit["status"] == "ok", arr_explicit
        assert "rows" not in arr_explicit and "cols" not in arr_explicit, arr_explicit
        assert arr_explicit.get("warning"), arr_explicit
        assert sheet.getCellRangeByName("D1:D3").getDataArray() == ((1.0,), (2.0,), (3.0,))

        # 5. replace_cells with all_sheets replaces on unprotected sheets and warns about protected ones.
        rep_res = _execute_calc_tool(
            doc, ctx, "replace_cells", {"search": "foo", "replace": "bar", "all_sheets": True}
        )
        assert rep_res["status"] == "ok", rep_res
        assert rep_res["replacements"] == 1
        assert open_sheet.getCellByPosition(0, 0).getString() == "bar"
        assert any("Sheet1" in w["message"] for w in rep_res.get("warnings", [])), rep_res
    finally:
        sheet.unprotect("")


def _write_row_permitted_xlsx(path: Path) -> None:
    """Build a minimal xlsx whose protected sheet allows inserting and deleting unlocked rows."""
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Form" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>"
        ),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border/></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyProtection="1"><protection locked="0"/></xf>'
            "</cellXfs>"
            "</styleSheet>"
        ),
        "xl/worksheets/sheet1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1"><c r="F1"><f>A6</f></c></row>'
            '<row r="6" s="1" customFormat="1"><c r="A6" s="1"><v>42</v></c></row>'
            '<row r="7" s="1" customFormat="1"><c r="A7" s="1"><v>99</v></c></row>'
            "</sheetData>"
            '<sheetProtection sheet="1" insertRows="0" deleteRows="0"/>'
            "</worksheet>"
        ),
    }
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)


@native_test
def test_structure_honours_sheet_protection_permissions_uno(ctx):
    with tempfile.TemporaryDirectory() as tmp_dir:
        xlsx_path = Path(tmp_dir) / "form.xlsx"
        _write_row_permitted_xlsx(xlsx_path)
        desktop = get_desktop(ctx)
        xlsx_doc = desktop.loadComponentFromURL(
            xlsx_path.resolve().as_uri(),
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
        try:
            sheet = xlsx_doc.getSheets().getByName("Form")
            assert sheet.isProtected() is True

            # insertRows="0" permits inserting a row; A6 (42) shifts to A7 and F1 shifts to =A7.
            ins = _execute_calc_tool(xlsx_doc, ctx, "insert_structure", {"structure_type": "rows", "start": 3})
            assert ins["status"] == "ok", ins
            assert sheet.getCellByPosition(0, 6).getValue() == 42.0
            assert sheet.getCellByPosition(5, 0).getFormula() == "=A7"

            # deleteRows="0" permits deleting an unreferenced unlocked row (shifted row 8 = 99).
            del_ok = _execute_calc_tool(xlsx_doc, ctx, "delete_structure", {"structure_type": "rows", "start": 8})
            assert del_ok["status"] == "ok", del_ok
            assert sheet.getCellByPosition(0, 7).getString() == ""

            # Deleting referenced unlocked row 7 must still answer REFS_WOULD_BREAK, not CELLS_PROTECTED.
            del_ref = _execute_calc_tool(xlsx_doc, ctx, "delete_structure", {"structure_type": "rows", "start": 7})
            assert del_ref["status"] == "error", del_ref
            assert del_ref["code"] == "REFS_WOULD_BREAK", del_ref
            assert sheet.getCellByPosition(0, 6).getValue() == 42.0
            assert sheet.getCellByPosition(5, 0).getFormula() == "=A7"
        finally:
            TestingFactory.close_doc(xlsx_doc)


@native_test
@with_native_doc("calc")
def test_multi_range_refusal_after_unchanged_range_gives_no_undo_advice_uno(ctx, doc):
    """With no undo entry added, Ctrl+Z would undo the user's own last edit."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("D1:D3").setArrayFormula("=ROW(A1:A3)*2")
    sheet.getCellRangeByName("A1:A2").setDataArray(((1.0,), (2.0,)))
    before = len(doc.getUndoManager().getAllUndoActionTitles())
    bridge = CalcBridge(doc)
    manipulator = CellManipulator(bridge)

    # write_range plans every range first and refuses D1:D2 there. Planning inside
    # apply_one makes the refusal come after A1:A2 was handled.
    message = ""
    try:
        _mutate_ranges(
            doc,
            ["A1:A2", "D1:D2"],
            "WriterAgent: Write formulas",
            lambda r: manipulator.commit_write(manipulator.plan_write(r, [1, 2])),
            bridge=bridge,
        )
    except ToolExecutionError as exc:
        message = str(exc)
    assert "D1:D3" in message, f"D1:D2 was not refused: {message!r}"
    assert len(doc.getUndoManager().getAllUndoActionTitles()) == before
    assert "Ctrl+Z" not in message, message


@native_test
@with_native_doc("calc")
def test_delete_structure_refuses_when_internal_sheet_formula_breaks_uno(ctx, doc):
    sheets = doc.getSheets()
    sheet1 = sheets.getByIndex(0)
    sheets.insertNewByName("_Data", sheets.getCount())
    internal = sheets.getByName("_Data")

    for r in range(10):
        sheet1.getCellByPosition(0, r).setValue(r + 1)
    internal.getCellRangeByName("A1").setFormula("=$Sheet1.A5")
    doc.calculate()

    res_refused = _execute_calc_tool(doc, ctx, "delete_structure", {"structure_type": "rows", "start": 5})
    assert res_refused.get("status") == "error", res_refused
    assert res_refused.get("code") == "REFS_WOULD_BREAK", res_refused
    assert "_Data.A1" in res_refused.get("details", {}).get("broken_cells", []), res_refused
    assert sheet1.getCellByPosition(0, 4).getValue() == 5.0
    assert internal.getCellRangeByName("A1").getFormula() == "=$Sheet1.A5"


def _write_theme_color_xlsx(path: Path) -> None:
    """Minimal .xlsx where A1 and A5:B9 carry theme font (theme=1) and theme fill (theme=4)."""
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '<Override PartName="/xl/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
            ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>'
            "</Relationships>"
        ),
        "xl/theme/theme1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office">'
            "<a:themeElements><a:clrScheme name=\"Office\">"
            '<a:dk1><a:srgbClr val="000000"/></a:dk1>'
            '<a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
            '<a:dk2><a:srgbClr val="44546A"/></a:dk2>'
            '<a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>'
            '<a:accent1><a:srgbClr val="4472C4"/></a:accent1>'
            '<a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
            '<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3>'
            '<a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
            '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5>'
            '<a:accent6><a:srgbClr val="70AD47"/></a:accent6>'
            '<a:hlink><a:srgbClr val="0563C1"/></a:hlink>'
            '<a:folHlink><a:srgbClr val="954F72"/></a:folHlink>'
            "</a:clrScheme>"
            '<a:fontScheme name="Office"><a:majorFont><a:latin typeface="Calibri"/></a:majorFont>'
            '<a:minorFont><a:latin typeface="Calibri"/></a:minorFont></a:fontScheme>'
            '<a:fmtScheme name="Office"><a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
            '<a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
            "<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>"
            '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst></a:fmtScheme>'
            "</a:themeElements></a:theme>"
        ),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="1"><font><sz val="11"/><color theme="1"/><name val="Calibri"/></font></fonts>'
            '<fills count="3">'
            '<fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill>'
            '<fill><patternFill patternType="solid"><fgColor theme="4"/></patternFill></fill>'
            "</fills>"
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="0" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
            "</cellXfs>"
            "</styleSheet>"
        ),
        "xl/worksheets/sheet1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1"><c r="A1" s="1" t="inlineStr"><is><t>Single</t></is></c></row>'
            + "".join(
                f'<row r="{r}">'
                f'<c r="A{r}" s="1" t="inlineStr"><is><t>A{r}</t></is></c>'
                f'<c r="B{r}" s="1" t="inlineStr"><is><t>B{r}</t></is></c>'
                "</row>"
                for r in range(5, 10)
            )
            + "</sheetData></worksheet>"
        ),
    }
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)


@native_test
def test_set_style_clears_theme_colors_xlsx_roundtrip_and_undo_uno(ctx):
    """set_style on theme-coloured cells persists new RGB across .xlsx save/reopen and undoes in one step."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        src_path = Path(tmp_dir) / "themed.xlsx"
        out_path = Path(tmp_dir) / "saved.xlsx"
        _write_theme_color_xlsx(src_path)
        desktop = get_desktop(ctx)
        xlsx_doc = desktop.loadComponentFromURL(
            src_path.resolve().as_uri(),
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
        try:
            sheet = xlsx_doc.getSheets().getByIndex(0)
            a1 = sheet.getCellRangeByName("A1")
            b9 = sheet.getCellRangeByName("B9")
            orig_font_theme = a1.getPropertyValue("CharComplexColor").getThemeColorType()
            orig_bg_theme = a1.getPropertyValue("CellBackgroundComplexColor").getThemeColorType()
            orig_bg_rgb = a1.getPropertyValue("CellBackColor")
            assert orig_font_theme >= 0, orig_font_theme
            assert orig_bg_theme >= 0, orig_bg_theme

            res = _execute_calc_tool(
                xlsx_doc,
                ctx,
                "set_style",
                {"range": ["A1", "A5:B9"], "font_color": "#0000FF", "bg_color": "#CC3300"},
            )
            assert res.get("status") == "ok", res

            xlsx_doc.storeToURL(
                out_path.resolve().as_uri(),
                (create_property_value("FilterName", "Calc MS Excel 2007 XML"),),
            )
            reloaded = desktop.loadComponentFromURL(
                out_path.resolve().as_uri(),
                "_blank",
                0,
                (create_property_value("Hidden", True),),
            )
            try:
                rs = reloaded.getSheets().getByIndex(0)
                for addr in ("A1", "A5", "B9"):
                    cell = rs.getCellRangeByName(addr)
                    assert cell.getPropertyValue("CharColor") == 0x0000FF, addr
                    assert cell.getPropertyValue("CellBackColor") == 0xCC3300, addr
            finally:
                TestingFactory.close_doc(reloaded)

            # One Undo restores both the original theme font and theme fill.
            xlsx_doc.getUndoManager().undo()
            for cell in (a1, b9):
                assert cell.getPropertyValue("CharComplexColor").getThemeColorType() == orig_font_theme
                assert cell.getPropertyValue("CellBackgroundComplexColor").getThemeColorType() == orig_bg_theme
                assert cell.getPropertyValue("CellBackColor") == orig_bg_rgb
        finally:
            TestingFactory.close_doc(xlsx_doc)


@native_test
def test_delete_structure_refused_other_sheet_keeps_active_sheet_and_selection_uno(ctx):
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        sheets = doc.getSheets()
        sales = sheets.getByIndex(0)
        sales.setName("Sales")
        sheets.insertNewByName("Costs", 1)
        costs = sheets.getByName("Costs")

        costs.getCellRangeByName("A3").setValue(42)
        sales.getCellRangeByName("B1").setFormula("=Costs.A3")
        doc.calculate()

        ctrl = doc.getCurrentController()
        ctrl.setActiveSheet(sales)
        ctrl.select(sales.getCellRangeByName("C4"))

        res = _execute_calc_tool(
            doc,
            ctx,
            "delete_structure",
            {"structure_type": "rows", "start": 3, "sheet": "Costs"},
        )
        assert res.get("status") == "error" and res.get("code") == "REFS_WOULD_BREAK", res
        assert ctrl.getActiveSheet().getName() == "Sales"
        sel_addr = ctrl.getSelection().getRangeAddress()
        assert (sel_addr.Sheet, sel_addr.StartColumn, sel_addr.StartRow) == (0, 2, 3)
        assert costs.getCellRangeByName("A3").getValue() == 42.0


@native_test
@with_native_doc("calc")
def test_insert_structure_names_crossing_array_formula(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    for r in range(4):
        sheet.getCellByPosition(0, r).setValue(r + 1)
    sheet.getCellRangeByName("B1:B4").setArrayFormula("=A1:A4*2")
    sheet.getCellRangeByName("D2:F4").setArrayFormula("=TRANSPOSE(A1:C3)")
    doc.calculateAll()

    row_err = _execute_calc_tool(doc, ctx, "insert_structure", {"structure_type": "rows", "start": 3})
    assert row_err.get("status") == "error" and row_err.get("code") == "INVALID_PARAM", row_err
    assert "B1:B4" in row_err["message"] and "B3" in row_err["message"], row_err

    col_err = _execute_calc_tool(doc, ctx, "insert_structure", {"structure_type": "columns", "start": "E"})
    assert col_err.get("status") == "error" and col_err.get("code") == "INVALID_PARAM", col_err
    assert "D2:F4" in col_err["message"], col_err

    del_err = _execute_calc_tool(doc, ctx, "delete_structure", {"structure_type": "rows", "start": 3})
    assert del_err.get("status") == "error" and del_err.get("code") == "INVALID_PARAM", del_err
    assert "B1:B4" in del_err["message"], del_err

    after_ok = _execute_calc_tool(doc, ctx, "insert_structure", {"structure_type": "rows", "start": 5})
    assert after_ok.get("status") == "ok", after_ok


@native_test
@with_native_doc("calc")
def test_write_range_copy_onto_part_of_array_is_refused_uno(ctx, doc):
    """Copying onto part of an array answers an error and leaves the array intact."""
    sheet = doc.getSheets().getByIndex(0)
    for r in range(8):
        sheet.getCellByPosition(1, r + 1).setValue(r + 1)
        sheet.getCellByPosition(2, r + 1).setValue((r + 1) * 10)
    sheet.getCellRangeByName("G2:G9").setArrayFormula("=B2:B9+C2:C9")
    for r in range(4):
        for c in range(3):
            sheet.getCellByPosition(3 + c, 10 + r).setValue(100 + r * 10 + c)
    doc.calculateAll()
    before_formulas = sheet.getCellRangeByName("G2:G9").getFormulaArray()
    before_data = sheet.getCellRangeByName("G2:G9").getDataArray()
    dest_before = sheet.getCellRangeByName("E8:G11").getFormulaArray()

    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["E8"], "source": "D11:F14"})
    assert res.get("status") == "error", res
    assert "is part of array" in (res.get("message") or ""), res
    assert sheet.getCellRangeByName("G2:G9").getFormulaArray() == before_formulas
    assert sheet.getCellRangeByName("G2:G9").getDataArray() == before_data
    assert sheet.getCellRangeByName("E8:G11").getFormulaArray() == dest_before


@native_test
@with_native_doc("calc")
def test_write_range_copy_onto_merged_cells_is_refused_uno(ctx, doc):
    """A copy whose source merge lands on an already merged destination answers an error."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A6:C7").merge(True)
    for i, value in enumerate((1, 2, 3, 4, 5), start=1):
        sheet.getCellByPosition(0, i).setValue(value)
    dest_before = sheet.getCellRangeByName("B7:B11").getFormulaArray()

    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["B7"], "source": "A2:A6"})
    assert res.get("status") == "error", res
    assert sheet.getCellRangeByName("B7:B11").getFormulaArray() == dest_before
    assert sheet.getCellRangeByName("A6:C7").getIsMerged() is True


@native_test
@with_native_doc("calc")
def test_write_range_copy_covering_whole_array_succeeds_uno(ctx, doc):
    """A copy that covers an entire array formula replaces it."""
    sheet = doc.getSheets().getByIndex(0)
    for r in range(8):
        sheet.getCellByPosition(1, r + 1).setValue(r + 1)
        sheet.getCellByPosition(2, r + 1).setValue((r + 1) * 10)
        sheet.getCellByPosition(0, 19 + r).setValue(r)
    sheet.getCellRangeByName("G2:G9").setArrayFormula("=B2:B9+C2:C9")
    doc.calculateAll()

    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["G2"], "source": "A20:A27"})
    assert res.get("status") == "ok", res
    assert sheet.getCellRangeByName("G2:G9").getDataArray() == tuple((float(r),) for r in range(8))
    assert not str(sheet.getCellRangeByName("G2").getFormula()).startswith("{=")


@native_test
@with_native_doc("calc")
def test_write_range_copy_filtered_source_skips_array_below_visible_dest_uno(ctx, doc):
    """A filtered copy checks only the rows LibreOffice pastes, so an array below that block stays."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1").setString("n")
    for row in range(2, 12):
        sheet.getCellByPosition(0, row - 1).setValue(row)
    for r in range(4):
        sheet.getCellByPosition(1, 20 + r).setValue(r + 1)
    sheet.getCellRangeByName("E10:E13").setArrayFormula("=B21:B24*2")
    doc.calculateAll()
    criteria = [
        {"field": 0, "operator": "EQUAL", "value": "3", "is_numeric": True},
        {"field": 0, "operator": "EQUAL", "value": "7", "is_numeric": True, "connection": "OR"},
    ]
    assert _execute_calc_tool(doc, ctx, "sheet_apply_filter", {"range": ["A1:A11"], "criteria": criteria})["status"] == "ok"
    before_formulas = sheet.getCellRangeByName("E10:E13").getFormulaArray()

    res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["E2"], "source": "A2:A11"})
    assert res.get("status") == "ok", res
    assert res.get("rows_copied") == 2, res
    assert [row[0] for row in sheet.getCellRangeByName("E2:E3").getDataArray()] == [3.0, 7.0]
    assert sheet.getCellRangeByName("E10:E13").getFormulaArray() == before_formulas


@native_test
@with_native_doc("calc")
def test_write_range_copy_formatting_only_with_undo_locked_succeeds_uno(ctx, doc):
    """With undo locked, a copy that only changes formatting still answers ok."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1").setValue(5)
    sheet.getCellRangeByName("A1").CharWeight = 150.0
    sheet.getCellRangeByName("D1").setValue(5)
    undo_mgr = doc.getUndoManager()
    undo_mgr.lock()
    try:
        res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1"], "source": "A1"})
        assert res.get("status") == "ok", res
        assert sheet.getCellRangeByName("D1").CharWeight == 150.0
    finally:
        undo_mgr.unlock()


def _end_calc_cell_entry(doc):
    """Select another cell so an open entry is committed and closed."""
    controller = doc.getCurrentController()
    sheet = controller.getActiveSheet()
    controller.select(sheet.getCellRangeByName("A1"))


@native_test
@with_native_doc("calc", hidden=False, reuse=False)
def test_insert_html_refuses_while_user_types_uno(ctx, doc):
    """insert_html leaves an open cell entry alone and answers USER_IS_TYPING."""
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A3").setString("keep-a3")
    sheet.getCellRangeByName("B2").setString("keep-b2")
    controller = doc.getCurrentController()
    controller.select(sheet.getCellRangeByName("A3"))
    try:
        execute_dispatch(ctx, controller, ".uno:SetInputMode")
        refused = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "B2", "html": "<b>pasted</b>"})
        assert refused.get("status") == "error" and refused.get("code") == "USER_IS_TYPING", refused
        try:
            refuse_while_user_types(ctx, doc)
            raise AssertionError("refuse_while_user_types should raise while a cell entry is open")
        except CalcError as raised:
            assert raised.code == "USER_IS_TYPING"
        assert sheet.getCellRangeByName("B2").getString() == "keep-b2"
        assert sheet.getCellRangeByName("A3").getString() == "keep-a3"
    finally:
        _end_calc_cell_entry(doc)

    pasted = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "B2", "html": "<b>pasted</b>"})
    assert pasted.get("status") == "ok", pasted
    assert "pasted" in sheet.getCellRangeByName("B2").getString()


@native_test
@with_native_doc("calc", reuse=False)
def test_array_shrink_over_locked_old_block_is_refused_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B3").setArrayFormula("=SEQUENCE(3;2)")
    unlocked = sheet.getCellRangeByName("A1").getPropertyValue("CellProtection")
    unlocked.IsLocked = False
    sheet.getCellRangeByName("A1:B2").setPropertyValue("CellProtection", unlocked)
    sheet.protect("")
    try:
        res = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1:B2"], "values": "=SEQUENCE(2;2)", "array": True})
        assert res["status"] == "error" and res["code"] == "CELLS_PROTECTED", res
        assert sheet.getCellRangeByName("A1:B3").getArrayFormula() == "{=SEQUENCE(3,2)}"
    finally:
        sheet.unprotect("")
