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

from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, execute_calc_tool as _execute_calc_tool, with_native_doc
from com.sun.star.sheet import FilterOperator2


@native_test
@with_native_doc("calc")
def test_calc_sheet_filter_apply_get_clear(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    sheet_rows = active_sheet.getRows()

    def _visible_row_count(i0: int, i1: int) -> int:
        """Count 0-based row indices in [i0, i1] with ``TableRow.IsVisible`` true."""
        n = 0
        for ri in range(i0, i1 + 1):
            if sheet_rows.getByIndex(ri).IsVisible:
                n += 1
        return n

    # G40:I43 → header row index 39; data rows Alice/Bob/Carol at 40–42.
    data_i0, data_i1 = 40, 42

    res_write = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["G40:I43"],
        "values": [
            ["Name", "Region", "Score"],
            ["Alice", "East", "10"],
            ["Bob", "West", "20"],
            ["Carol", "East", "30"],
        ],
    })
    assert res_write.get("status") == "ok", f"write_range failed: {res_write}"

    res_apply = _execute_calc_tool(doc, ctx, "sheet_apply_filter", {
        "range": ["G40:I43"],
        "has_header": True,
        "criteria": [
            {"field": 1, "operator": "CONTAINS", "value": "East"},
        ],
    })
    assert res_apply.get("status") == "ok", f"sheet_apply_filter failed: {res_apply}"

    res_get = _execute_calc_tool(doc, ctx, "sheet_get_filter", {"range": ["G40:I43"]})
    assert res_get.get("status") == "ok", f"sheet_get_filter failed: {res_get}"
    crit = res_get.get("criteria", [])
    assert len(crit) >= 1, crit
    assert crit[0].get("operator") == "CONTAINS", crit[0]
    assert crit[0].get("field") == 1, crit[0]

    res_apply_or = _execute_calc_tool(doc, ctx, "sheet_apply_filter", {
        "range": ["G40:I43"],
        "has_header": True,
        "criteria": [
            {"field": 1, "operator": "CONTAINS", "value": "East"},
            {
                "field": 2,
                "operator": "GREATER",
                "value": "15",
                "is_numeric": True,
                "connection": "OR",
            },
        ],
    })
    assert res_apply_or.get("status") == "ok", f"sheet_apply_filter OR chain failed: {res_apply_or}"

    assert _visible_row_count(data_i0, data_i1) == 3, "OR: East or Score>15 should show all three data rows"

    res_get_or = _execute_calc_tool(doc, ctx, "sheet_get_filter", {"range": ["G40:I43"]})
    assert res_get_or.get("status") == "ok", f"sheet_get_filter after OR apply failed: {res_get_or}"
    crit_or = res_get_or.get("criteria", [])
    assert len(crit_or) == 2, crit_or
    assert crit_or[1].get("operator") == "GREATER", crit_or[1]
    assert crit_or[1].get("connection") == "OR", crit_or[1]

    res_apply_and = _execute_calc_tool(doc, ctx, "sheet_apply_filter", {
        "range": ["G40:I43"],
        "has_header": True,
        "criteria": [
            {"field": 1, "operator": "CONTAINS", "value": "East"},
            {
                "field": 2,
                "operator": "GREATER",
                "value": "15",
                "is_numeric": True,
            },
        ],
    })
    assert res_apply_and.get("status") == "ok", f"sheet_apply_filter AND chain failed: {res_apply_and}"
    assert _visible_row_count(data_i0, data_i1) == 1, "AND: only Carol matches East and Score>15"

    res_clear = _execute_calc_tool(doc, ctx, "sheet_clear_filter", {"range": ["G40:I43"], "has_header": True})
    assert res_clear.get("status") == "ok", f"sheet_clear_filter failed: {res_clear}"

    res_get2 = _execute_calc_tool(doc, ctx, "sheet_get_filter", {"range": ["G40:I43"]})
    assert res_get2.get("status") == "ok", f"sheet_get_filter after clear failed: {res_get2}"
    assert res_get2.get("count", -1) == 0, res_get2

@native_test
@with_native_doc("calc")
def test_calc_sheet_filter_invalid_range(ctx, doc):
    res_apply = _execute_calc_tool(doc, ctx, "sheet_apply_filter", {
        "range": [],
        "has_header": True,
        "criteria": [
            {"field": 1, "operator": "CONTAINS", "value": "East"},
        ],
    })
    assert res_apply.get("status") == "error", f"Expected error for empty range in sheet_apply_filter, got {res_apply}"
    assert "Pass exactly one range." in res_apply.get("message", "")

    res_get = _execute_calc_tool(doc, ctx, "sheet_get_filter", {"range": []})
    assert res_get.get("status") == "error", f"Expected error for empty range in sheet_get_filter, got {res_get}"
    assert "Pass exactly one range." in res_get.get("message", "")

    res_clear = _execute_calc_tool(doc, ctx, "sheet_clear_filter", {"range": [], "has_header": True})
    assert res_clear.get("status") == "error", f"Expected error for empty range in sheet_clear_filter, got {res_clear}"
    assert "Pass exactly one range." in res_clear.get("message", "")


@native_test
def test_filter_operator2_table_matches_live_uno(ctx):
    from plugin.calc.sheet_filter_criteria import FILTER_OPERATOR2_LABELS

    for code, name in enumerate(FILTER_OPERATOR2_LABELS):
        assert getattr(FilterOperator2, name) == code


@native_test
@with_native_doc("calc", reuse=False)
def test_copying_a_filtered_range_says_how_many_rows_were_copied_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B5").setDataArray((("n", "k"), (1.0, "a"), (2.0, "b"), (3.0, "a"), (4.0, "b")))
    criteria = [{"field": 1, "operator": "EQUAL", "value": "a"}]
    assert _execute_calc_tool(doc, ctx, "sheet_apply_filter", {"range": ["A1:B5"], "criteria": criteria})["status"] == "ok"

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1"], "source": "A1:B5"})

    assert result["status"] == "ok", result
    assert result["rows_copied"] == 3, result
    assert result["rows_filtered_out"] == 2, result
    assert "filter" in result["message"], result
    assert [row[0] for row in sheet.getCellRangeByName("D1:D5").getDataArray()] == ["n", 1.0, 3.0, "", ""]


@native_test
@with_native_doc("calc", reuse=False)
def test_copying_a_filtered_range_to_multiple_ranges_reports_filtered_rows_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B5").setDataArray((("n", "k"), (1.0, "a"), (2.0, "b"), (3.0, "a"), (4.0, "b")))
    criteria = [{"field": 1, "operator": "EQUAL", "value": "a"}]
    assert _execute_calc_tool(doc, ctx, "sheet_apply_filter", {"range": ["A1:B5"], "criteria": criteria})["status"] == "ok"

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1", "G1"], "source": "A1:B5"})

    assert result["status"] == "ok", result
    assert result["rows_copied"] == 3, result
    assert result["rows_filtered_out"] == 2, result
    assert "filter" in result["message"], result
    assert "sheet_clear_filter" in result["message"], result
    assert "2 ranges" in result["message"], result
    assert [row[0] for row in sheet.getCellRangeByName("D1:D5").getDataArray()] == ["n", 1.0, 3.0, "", ""]
    assert [row[0] for row in sheet.getCellRangeByName("G1:G5").getDataArray()] == ["n", 1.0, 3.0, "", ""]


@native_test
@with_native_doc("calc", reuse=False)
def test_copying_manually_hidden_row_copies_all_rows_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B5").setDataArray((("n", "k"), (1.0, "a"), (2.0, "b"), (3.0, "a"), (4.0, "b")))
    sheet.getRows().getByIndex(2).IsVisible = False

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1"], "source": "A1:B5"})

    assert result["status"] == "ok", result
    assert result["rows_copied"] == 5, result
    assert "rows_filtered_out" not in result, result
    assert [row[0] for row in sheet.getCellRangeByName("D1:D5").getDataArray()] == ["n", 1.0, 2.0, 3.0, 4.0]


@native_test
@with_native_doc("calc", reuse=False)
def test_copying_filtered_one_row_source_first_sheet_arrives_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B5").setDataArray((("n", "k"), (1.0, "a"), (2.0, "b"), (3.0, "a"), (4.0, "b")))
    criteria = [{"field": 1, "operator": "EQUAL", "value": "a"}]
    assert _execute_calc_tool(doc, ctx, "sheet_apply_filter", {"range": ["A1:B5"], "criteria": criteria})["status"] == "ok"
    sheet.getCellRangeByName("D1:E1").setDataArray((("old", "old"),))

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1"], "source": "A3:B3"})

    assert result["status"] == "ok", result
    assert result["rows_copied"] == 1, result
    assert "rows_filtered_out" not in result, result
    assert "filter" not in result["message"], result
    assert sheet.getCellRangeByName("D1:E1").getDataArray() == ((2.0, "b"),)


@native_test
@with_native_doc("calc", reuse=False)
def test_copying_filtered_one_row_source_second_sheet_does_not_arrive_uno(ctx, doc):
    sheets = doc.getSheets()
    sheets.insertNewByName("T", 1)
    second = sheets.getByName("T")
    second.getCellRangeByName("A1:B5").setDataArray((("n", "k"), (1.0, "a"), (2.0, "b"), (3.0, "a"), (4.0, "b")))
    criteria = [{"field": 1, "operator": "EQUAL", "value": "a"}]
    assert _execute_calc_tool(doc, ctx, "sheet_apply_filter", {"range": ["T.A1:B5"], "criteria": criteria})["status"] == "ok"
    second.getCellRangeByName("D1:E2").setDataArray((("old0", "old0"), ("old1", "old1")))

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["T.D1"], "source": "T.A3:B3"})

    assert result["status"] == "ok", result
    assert result["rows_copied"] == 0, result
    assert result["rows_filtered_out"] == 1, result
    assert "filter" in result["message"], result
    assert "first destination row was cleared" in result["message"], result
    assert second.getCellRangeByName("D1:E2").getDataArray() == (("", ""), ("old1", "old1"))


@native_test
@with_native_doc("calc", reuse=False)
def test_copying_all_filtered_rows_reports_cleared_first_dest_row_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B5").setDataArray((("n", "k"), (1.0, "a"), (2.0, "b"), (3.0, "a"), (4.0, "b")))
    criteria = [{"field": 1, "operator": "EQUAL", "value": "zzz"}]
    assert _execute_calc_tool(doc, ctx, "sheet_apply_filter", {"range": ["A1:B5"], "criteria": criteria})["status"] == "ok"
    sheet.getCellRangeByName("D1:D5").setDataArray(tuple((f"old{idx}",) for idx in range(5)))
    sheet.getCellRangeByName("G1:G5").setDataArray(tuple((f"old{idx}",) for idx in range(5)))

    result = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1", "G1"], "source": "A2:B5"})

    assert result["status"] == "ok", result
    assert result["rows_copied"] == 0, result
    assert result["rows_filtered_out"] == 4, result
    assert "whole filtered table" in result["message"], result
    assert "first destination row was cleared" in result["message"], result
    assert [row[0] for row in sheet.getCellRangeByName("D1:D5").getDataArray()] == ["", "old1", "old2", "old3", "old4"]
    assert [row[0] for row in sheet.getCellRangeByName("G1:G5").getDataArray()] == ["", "old1", "old2", "old3", "old4"]


@native_test
@with_native_doc("calc", reuse=False)
def test_sheet_filter_refused_on_protected_sheet_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B4").setDataArray((("n", "k"), (1.0, "a"), (2.0, "b"), (3.0, "a")))
    sheet.protect("")
    try:
        res_apply = _execute_calc_tool(
            doc,
            ctx,
            "sheet_apply_filter",
            {"range": ["A1:B4"], "criteria": [{"field": 1, "operator": "EQUAL", "value": "a"}]},
        )
        assert res_apply.get("status") == "error" and res_apply.get("code") == "CELLS_PROTECTED", res_apply
        assert all(sheet.getRows().getByIndex(i).IsVisible for i in range(4))

        res_clear = _execute_calc_tool(doc, ctx, "sheet_clear_filter", {"range": ["A1:B4"]})
        assert res_clear.get("status") == "error" and res_clear.get("code") == "CELLS_PROTECTED", res_clear
        assert all(sheet.getRows().getByIndex(i).IsVisible for i in range(4))
    finally:
        sheet.unprotect("")


def _write_autofilter_allowed_xlsx(ctx, path: Path, *, sha512: bool) -> None:
    """Write a protected sheet whose AutoFilter option is on (``autoFilter="0"``).

    ``sheet.protect("")`` leaves Use AutoFilter off, so the saved
    ``sheetProtection`` tag is patched with ``autoFilter="0"``. The SHA-512
    file also carries Excel 2013+ password attributes, which an ODS save
    would ask to re-type.
    """
    src = path.with_name("src.xlsx")
    with TestingFactory.native_doc(ctx, doc_type="calc", reuse=False) as doc:
        sheet = doc.getSheets().getByIndex(0)
        sheet.setName("Data")
        sheet.getCellRangeByName("A1:B5").setDataArray(
            (("n", "k"), (0.0, "b"), (1.0, "a"), (2.0, "b"), (3.0, "a"))
        )
        sheet.protect("")
        doc.storeToURL(
            src.resolve().as_uri(),
            (create_property_value("FilterName", "Calc MS Excel 2007 XML"),),
        )
    extra = b' autoFilter="0"'
    if sha512:
        extra += (
            b' algorithmName="SHA-512"'
            b' saltValue="r7CqXvRUbn4GSoSfr0bkRw=="'
            b' spinCount="100000"'
            b' hashValue="U3VwZXJTZWNyZXRIYXNoVmFsdWVGb3JUZXN0aW5nT25seTEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MA=="'
        )
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(path, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<sheetProtection ", b"<sheetProtection" + extra + b" ", 1)
            zout.writestr(item, data)


def _assert_xlsx_autofilter_allowed(ctx, *, sha512: bool) -> None:
    # Hidden documents have no view, so the ODS password re-type check is skipped.
    desktop = get_desktop(ctx)
    with tempfile.TemporaryDirectory() as tmp_dir:
        path = Path(tmp_dir) / ("sha512.xlsx" if sha512 else "nopw.xlsx")
        _write_autofilter_allowed_xlsx(ctx, path, sha512=sha512)
        doc = desktop.loadComponentFromURL(
            path.resolve().as_uri(),
            "_blank",
            0,
            (create_property_value("Hidden", False),),
        )
        try:
            sheet = doc.getSheets().getByName("Data")
            assert sheet.isProtected() is True
            res = _execute_calc_tool(
                doc,
                ctx,
                "sheet_apply_filter",
                {"range": ["A1:B5"], "criteria": [{"field": 1, "operator": "EQUAL", "value": "a"}]},
            )
            assert res.get("status") == "ok", res
            visible = [sheet.getRows().getByIndex(i).IsVisible for i in range(5)]
            assert visible == [True, False, True, False, True], visible
        finally:
            TestingFactory.close_doc(doc)


@native_test
def test_sheet_filter_allowed_when_xlsx_protection_permits_autofilter_uno(ctx):
    _assert_xlsx_autofilter_allowed(ctx, sha512=False)


@native_test
def test_sheet_filter_allowed_when_xlsx_sha512_protection_permits_autofilter_uno(ctx):
    _assert_xlsx_autofilter_allowed(ctx, sha512=True)
