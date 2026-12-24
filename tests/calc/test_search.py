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


def test_replace_in_spreadsheet_matched_case_sensitive():
    tool = calc_tool("replace_cells")
    sheet = MagicMock()
    sheet.isProtected.return_value = False
    rd = MagicMock()
    sheet.createReplaceDescriptor.return_value = rd
    sheet.replaceAll.return_value = 2
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = types.SimpleNamespace(doc=doc)
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(sheet, "Sheet1")]):
        prep_default = prepare_tool_call(tool, types.SimpleNamespace(doc_type="calc"), "replace_cells", {"search": "old", "replace": "new"})
        assert prep_default.error is None
        res_default = tool.execute_safe(ctx, **prep_default.kwargs)
        assert res_default["status"] == "ok"
        assert res_default["replacements"] == 2
        assert res_default["matched_case_sensitive"] is False
        assert rd.SearchCaseSensitive is False

        res_cs = tool.execute_safe(ctx, search="old", replace="new", regex=False, all_sheets=False, case_sensitive=True)
        assert res_cs["status"] == "ok"
        assert res_cs["replacements"] == 2
        assert res_cs["matched_case_sensitive"] is True
        assert rd.SearchCaseSensitive is True


def test_replace_in_spreadsheet_refuses_protected_sheet_and_readonly_doc():
    tool = calc_tool("replace_cells")
    s1 = MagicMock()
    s1.isProtected.return_value = False
    s1.getName.return_value = "Sheet1"
    s2 = MagicMock()
    s2.isProtected.return_value = True
    s2.getName.return_value = "LockedTab"
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = types.SimpleNamespace(doc=doc)

    with patch("plugin.calc.search.iter_target_sheets", return_value=[(s1, "Sheet1"), (s2, "LockedTab")]):
        res = tool.execute_safe(ctx, search="a", replace="b", regex=False, all_sheets=True)
    assert res["status"] == "error"
    assert res["code"] == "CELLS_PROTECTED"
    assert "LockedTab" in res["message"]
    assert "sheet_protect" in res["message"]
    s1.replaceAll.assert_not_called()
    s2.replaceAll.assert_not_called()

    doc.isReadonly.return_value = True
    with patch("plugin.calc.search.iter_target_sheets", return_value=[(s1, "Sheet1")]):
        res_ro = tool.execute_safe(ctx, search="a", replace="b", regex=False, all_sheets=False)
    assert res_ro["status"] == "error"
    assert res_ro["code"] == "READ_ONLY"
    assert "Edit Document" in res_ro["message"]
    s1.replaceAll.assert_not_called()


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
