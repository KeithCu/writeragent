# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Calc search tools."""

from __future__ import annotations

import types
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.send_cancellation import SendCancellation
from plugin.framework.tool import prepare_tool_call
from tests.calc.tool_lookup import calc_tool


@pytest.mark.parametrize("bad_max", [0, -1])
def test_search_in_spreadsheet_invalid_max_results(bad_max):
    tool = calc_tool("search_cells")
    ctx = types.SimpleNamespace(doc=MagicMock(), send_cancellation=None)
    with patch("plugin.calc.search.search_spreadsheet_cells") as mock_search:
        res = tool.execute_safe(ctx, pattern="test", regex=False, max_results=bad_max, all_sheets=False)
        assert res["status"] == "error"
        assert res["code"] == "INVALID_PARAM"
        assert "max_results" in res["message"]
        mock_search.assert_not_called()


@pytest.mark.parametrize("bad_max", ["five", True])
def test_search_cells_schema_rejects_non_int_max_results(bad_max):
    tool = calc_tool("search_cells")
    prep = prepare_tool_call(
        tool,
        types.SimpleNamespace(doc_type="calc"),
        "search_cells",
        {"pattern": "test", "max_results": bad_max},
    )
    assert prep.error is not None
    assert prep.error["code"] == "VALIDATION_ERROR"


def test_search_in_spreadsheet_valid_max_results():
    tool = calc_tool("search_cells")
    ctx = types.SimpleNamespace(doc=MagicMock(), send_cancellation=None)
    with patch("plugin.calc.search.search_spreadsheet_cells", return_value=[{"cell": "A1", "value": "test"}]) as mock_search:
        res = tool.execute_safe(ctx, pattern="test", regex=False, max_results=5, all_sheets=False)
        assert res["status"] == "ok"
        assert res["count"] == 1
        assert res["matched_case_sensitive"] is False
        assert mock_search.call_args.kwargs["max_results"] == 5
        assert mock_search.call_args.kwargs["case_sensitive"] is False


def test_search_in_spreadsheet_forwards_cancel():
    tool = calc_tool("search_cells")
    scope = SendCancellation()
    ctx = types.SimpleNamespace(doc=MagicMock(), send_cancellation=scope)
    with patch("plugin.calc.search.search_spreadsheet_cells", return_value=[]) as mock_search:
        res = tool.execute_safe(ctx, pattern="test", regex=False, max_results=50, all_sheets=False)
        assert res["status"] == "ok"
        assert res["matched_case_sensitive"] is False
        assert mock_search.call_args.kwargs["cancel"] is scope


def test_search_in_spreadsheet_case_sensitive_explicit():
    tool = calc_tool("search_cells")
    ctx = types.SimpleNamespace(doc=MagicMock(), send_cancellation=None)
    with patch("plugin.calc.search.search_spreadsheet_cells", return_value=[]) as mock_search:
        res = tool.execute_safe(ctx, pattern="test", regex=False, max_results=50, all_sheets=False, case_sensitive=True)
        assert res["status"] == "ok"
        assert res["matched_case_sensitive"] is True
        assert mock_search.call_args.kwargs["case_sensitive"] is True


def _wire_replace_sheet(sheet, *, replacements=2, formula_hits=()):
    """Give a MagicMock sheet the used-area queryContentCells path replace_cells uses."""
    sheet.isProtected.return_value = False
    cursor = MagicMock()
    used_addr = types.SimpleNamespace(StartColumn=0, StartRow=0, EndColumn=1, EndRow=10)
    cursor.getRangeAddress.return_value = used_addr
    sheet.createCursor.return_value = cursor
    used = MagicMock()
    sheet.getCellRangeByName.return_value = used
    value_cells = MagicMock()
    value_cells.getRangeAddresses.return_value = (used_addr,)
    value_cells.replaceAll.return_value = replacements
    formula_cells = MagicMock()
    hit_cells = []
    for col, row, formula in formula_hits:
        cell = MagicMock()
        cell.getCellAddress.return_value = types.SimpleNamespace(Column=col, Row=row)
        cell.getFormula.return_value = formula
        hit_cells.append(cell)
    if hit_cells:
        formula_cells.getRangeAddresses.return_value = (used_addr,)
        formula_cells.findFirst.return_value = hit_cells[0]

        def _find_next(cell, _sd):
            try:
                idx = hit_cells.index(cell)
            except ValueError:
                return None
            if idx + 1 < len(hit_cells):
                return hit_cells[idx + 1]
            return None

        formula_cells.findNext.side_effect = _find_next
    else:
        formula_cells.getRangeAddresses.return_value = ()
    used.queryContentCells.side_effect = lambda flags: formula_cells if flags == 16 else value_cells
    found = MagicMock()
    found.getRangeAddresses.return_value = ()
    empty_enum = MagicMock()
    empty_enum.hasMoreElements.return_value = False
    found.getCells.return_value.createEnumeration.return_value = empty_enum
    used.queryFormulaCells.return_value = found
    rd = MagicMock()
    sheet.createReplaceDescriptor.return_value = rd
    sheet.createSearchDescriptor.return_value = MagicMock()
    sheet.replaceAll.return_value = replacements
    return rd, value_cells


def test_replace_in_spreadsheet_matched_case_sensitive():
    tool = calc_tool("replace_cells")
    sheet = MagicMock()
    rd, value_cells = _wire_replace_sheet(sheet)
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = types.SimpleNamespace(doc=doc)
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(sheet, "Sheet1")]):
        prep_default = prepare_tool_call(tool, types.SimpleNamespace(doc_type="calc"), "replace_cells", {"search": "old", "replace": "new"})
        assert prep_default.error is None
        assert prep_default.kwargs["include_formulas"] is False
        res_default = tool.execute_safe(ctx, **prep_default.kwargs)
        assert res_default["status"] == "ok"
        assert res_default["replacements"] == 2
        assert res_default["matched_case_sensitive"] is False
        assert rd.SearchCaseSensitive is False
        assert rd.SearchFiltered is True
        value_cells.replaceAll.assert_called()
        sheet.replaceAll.assert_not_called()

        res_cs = tool.execute_safe(ctx, search="old", replace="new", regex=False, all_sheets=False, include_formulas=False, case_sensitive=True)
        assert res_cs["status"] == "ok"
        assert res_cs["replacements"] == 2
        assert res_cs["matched_case_sensitive"] is True
        assert rd.SearchCaseSensitive is True


def test_replace_cells_reports_unchanged_formulas():
    tool = calc_tool("replace_cells")
    sheet = MagicMock()
    _rd, value_cells = _wire_replace_sheet(sheet, replacements=2, formula_hits=((1, 10, "=SUM(B3:B10)"),))
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = types.SimpleNamespace(doc=doc)
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(sheet, "Sheet1")]):
        res = tool.execute_safe(ctx, search="10", replace="11", regex=False, all_sheets=False, include_formulas=False)
    assert res["status"] == "ok"
    assert res["replacements"] == 2
    assert res["unchanged_formulas"] == 1
    assert res["unchanged_formula_cells"] == ["B11"]
    value_cells.replaceAll.assert_called_once()
    sheet.replaceAll.assert_not_called()


def test_replace_cells_include_formulas_replaces_on_the_sheet():
    tool = calc_tool("replace_cells")
    sheet = MagicMock()
    _rd, value_cells = _wire_replace_sheet(sheet, replacements=3)
    sheet.replaceAll.return_value = 3
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = types.SimpleNamespace(doc=doc)
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(sheet, "Sheet1")]):
        res = tool.execute_safe(ctx, search="10", replace="11", regex=False, all_sheets=False, include_formulas=True)
    assert res["status"] == "ok"
    assert res["replacements"] == 3
    sheet.replaceAll.assert_called_once()
    value_cells.replaceAll.assert_not_called()
    assert "unchanged_formulas" not in res


def test_replace_in_spreadsheet_protected_sheets_and_readonly_doc():
    tool = calc_tool("replace_cells")
    s1 = MagicMock()
    s1.getName.return_value = "Open"
    _rd, s1_values = _wire_replace_sheet(s1, replacements=3)
    s2 = MagicMock()
    s2.isProtected.return_value = True
    s2.getName.return_value = "LockedTab"
    s3 = MagicMock()
    s3.isProtected.return_value = True
    s3.getName.return_value = "LockedTwo"
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = types.SimpleNamespace(doc=doc)

    # all_sheets skips protected sheets with a warning when editable sheets exist.
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(s1, "Open"), (s2, "LockedTab")]):
        res = tool.execute_safe(ctx, search="a", replace="b", regex=False, all_sheets=True, include_formulas=False)
    assert res["status"] == "ok"
    assert res["replacements"] == 3
    s1_values.replaceAll.assert_called_once()
    s2.replaceAll.assert_not_called()
    assert len(res["warnings"]) == 1
    assert "LockedTab" in res["warnings"][0]["message"]
    assert "sheet_protect" in res["warnings"][0]["message"]
    assert doc.isReadonly.call_count == 1

    # Single protected sheet is refused.
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(s2, "LockedTab")]):
        res_single = tool.execute_safe(ctx, search="a", replace="b", regex=False, all_sheets=False, include_formulas=False)
    assert res_single["status"] == "error"
    assert res_single["code"] == "CELLS_PROTECTED"
    assert "LockedTab" in res_single["message"]
    assert "sheet_protect" in res_single["message"]

    # all_sheets refuses when every target sheet is protected.
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(s2, "LockedTab"), (s3, "LockedTwo")]):
        res_all = tool.execute_safe(ctx, search="a", replace="b", regex=False, all_sheets=True, include_formulas=False)
    assert res_all["status"] == "error"
    assert res_all["code"] == "CELLS_PROTECTED"
    assert "LockedTab" in res_all["message"] and "LockedTwo" in res_all["message"]

    # Read-only workbook is refused before touching any sheet.
    s1_values.replaceAll.reset_mock()
    doc.isReadonly.return_value = True
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(s1, "Open")]):
        res_ro = tool.execute_safe(ctx, search="a", replace="b", regex=False, all_sheets=False, include_formulas=False)
    assert res_ro["status"] == "error"
    assert res_ro["code"] == "READ_ONLY"
    assert "Edit Document" in res_ro["message"]
    s1_values.replaceAll.assert_not_called()


def test_search_in_spreadsheet_invalid_regex():
    tool = calc_tool("search_cells")
    ctx = types.SimpleNamespace(doc=MagicMock(), ctx=MagicMock(), send_cancellation=None)
    ctx.ctx.ServiceManager.createInstanceWithContext.return_value.searchForward.return_value.subRegExpressions = 0
    res = tool.execute_safe(ctx, pattern="([a-", regex=True, max_results=50)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_REGEX"


def test_replace_in_spreadsheet_invalid_regex():
    tool = calc_tool("replace_cells")
    ctx = types.SimpleNamespace(doc=MagicMock(), ctx=MagicMock())
    ctx.ctx.ServiceManager.createInstanceWithContext.return_value.searchForward.return_value.subRegExpressions = 0
    res = tool.execute_safe(ctx, search="([a-", replace="x", regex=True)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_REGEX"


def test_search_cells_empty_pattern_is_invalid_param():
    tool = calc_tool("search_cells")
    ctx = types.SimpleNamespace(doc=MagicMock(), ctx=MagicMock(), send_cancellation=None)
    res = tool.execute_safe(ctx, pattern="")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    ctx.doc.getSheets.assert_not_called()
