# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

"""Unit tests for Calc conditional formatting tools (failure modes and error harmonization)."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from com.sun.star.uno import RuntimeException

from plugin.calc.conditional import _entry_to_dict, _inline_style_name, _read_conditional_format
from plugin.framework.tool import prepare_tool_call
from plugin.tests.testing_utils import FakeUndoManager
from tests.calc.tool_lookup import calc_tool


def test_conditional_formatting_add_validation_errors():
    doc = MagicMock()
    ctx = MagicMock()
    ctx.doc = doc

    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = True
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles

    tool = calc_tool("conditional_formatting_add")

    # 1. Unknown operator rejected by schema validator; lowercase enum coerces
    for bad_op in ("INVALID_OP", "NONE"):
        prep = prepare_tool_call(
            tool,
            SimpleNamespace(doc_type="calc"),
            "conditional_formatting_add",
            {"range": ["A1:A10"], "operator": bad_op, "style": "Result"},
        )
        assert prep.error is not None
        assert prep.error["code"] == "VALIDATION_ERROR"

    coerced = prepare_tool_call(
        tool,
        SimpleNamespace(doc_type="calc"),
        "conditional_formatting_add",
        {"range": ["A1:A10"], "operator": "greater", "style": "Result"},
    )
    assert coerced.error is None
    assert coerced.kwargs["operator"] == "GREATER"

    # 2. BETWEEN missing formula2
    res_missing_f2 = tool.execute_safe(ctx, range=["A1:A10"], operator="BETWEEN", formula1="10", formula2="", style="Result")
    assert res_missing_f2["status"] == "error"
    assert res_missing_f2["code"] == "MISSING_FORMULA"

    # 3. GREATER missing formula1
    res_missing_f1 = tool.execute_safe(ctx, range=["A1:A10"], operator="GREATER", formula1="", style="Result")
    assert res_missing_f1["status"] == "error"
    assert res_missing_f1["code"] == "MISSING_FORMULA"

    # 4. Unknown style
    cell_styles.hasByName.return_value = False
    cell_styles.getElementNames.return_value = ("Standard", "Result", "Heading")
    res_bad_style = tool.execute_safe(ctx, range=["A1:A10"], operator="GREATER", formula1="10", style="Reslt")
    assert res_bad_style["status"] == "error"
    assert res_bad_style["code"] == "INVALID_STYLE"
    assert res_bad_style["message"] == "Unknown cell style 'Reslt'."
    assert res_bad_style["details"]["similar"][0] == "Result"
    assert res_bad_style["details"]["hint"] == "Call style_list with family='CellStyles' to list names."
    assert "Close matches" not in res_bad_style["message"]

    # 5. Multiple ranges
    cell_styles.hasByName.return_value = True
    res_multi = tool.execute_safe(ctx, range=["A1:A10", "B1:B10"], operator="GREATER", formula1="10", style="Result")
    assert res_multi["status"] == "error"
    assert res_multi["code"] == "INVALID_PARAM"
    assert res_multi["message"] == "Pass exactly one range."


def test_conditional_formatting_remove_error_handling():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = MagicMock()
    ctx.doc = doc

    bridge = MagicMock()
    cell_range = MagicMock()
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    formats = MagicMock()
    formats.getCount.return_value = 0
    cell_range.getPropertyValue.return_value = formats
    bridge.resolve_range_or_address.return_value = cell_range

    tool = calc_tool("conditional_formatting_remove")

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        # 1. Remove by index when no formats exist
        res_no_formats = tool.execute_safe(ctx, range=["A1:A10"], rule_index=0)
        assert res_no_formats["status"] == "error"
        assert res_no_formats["code"] == "INVALID_PARAM"
        assert "No conditional formats" in res_no_formats["message"]

        # 2. Out of range index
        formats.getCount.return_value = 2
        res_out_of_range = tool.execute_safe(ctx, range=["A1:A10"], rule_index=5)
        assert res_out_of_range["status"] == "error"
        assert res_out_of_range["code"] == "INVALID_PARAM"
        assert "Rule index 5 not found" in res_out_of_range["message"]


def test_conditional_formatting_remove_refuses_two_ranges():
    doc = MagicMock()
    ctx = MagicMock()
    ctx.doc = doc
    formats = MagicMock()
    bridge = MagicMock()
    bridge.resolve_range_or_address.return_value.getPropertyValue.return_value = formats

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res = calc_tool("conditional_formatting_remove").execute_safe(ctx, range=["A1:A10", "B1:B10"])
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert res["message"] == "Pass exactly one range."
    formats.removeByIndex.assert_not_called()
    formats.clear.assert_not_called()


def test_conditional_formatting_list_error_handling():
    doc = MagicMock()
    ctx = MagicMock()
    ctx.doc = doc

    bridge = MagicMock()
    bridge.resolve_range_or_address.side_effect = RuntimeException("Failed to resolve range", None)

    tool = calc_tool("conditional_formatting_list")

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res = tool.execute_safe(ctx, range=["A1:A10"])
        assert res["status"] == "error"
        assert res["code"] == "TOOL_EXECUTION_ERROR"
        assert "Failed to resolve range" in res["message"]
        bridge.get_active_sheet.assert_not_called()


def test_conditional_formatting_add_operator_path():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = MagicMock()
    ctx.doc = doc

    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = True
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles

    bridge = MagicMock()
    cell_range = MagicMock()
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    ra = SimpleNamespace(Sheet=0, StartColumn=2, StartRow=4, EndColumn=2, EndRow=8)
    cell_range.getRangeAddress.return_value = ra
    formats = MagicMock()
    formats.getCount.return_value = 1
    cell_range.getPropertyValue.return_value = formats
    bridge.resolve_range_or_address.return_value = cell_range

    tool = calc_tool("conditional_formatting_add")

    with (
        patch("plugin.calc.conditional.CalcBridge", return_value=bridge),
    ):
        # 1. Standard operator -> int code and SourcePosition top-left
        res_gt = tool.execute_safe(ctx, range=["C5:C9"], operator="GREATER", formula1="5", style="Result")
        assert res_gt["status"] == "ok"
        added_props = formats.addNew.call_args[0][0]
        prop_dict = {p.Name: p.Value for p in added_props}
        assert prop_dict["Operator"] == 3
        assert prop_dict["Formula1"] == "5"
        assert prop_dict["StyleName"] == "Result"
        assert prop_dict["SourcePosition"].Sheet == 0
        assert prop_dict["SourcePosition"].Column == 2
        assert prop_dict["SourcePosition"].Row == 4

        # 2. DUPLICATE operator -> int 10 (bare string wrapped by prepare_tool_call)
        prep = prepare_tool_call(
            tool,
            SimpleNamespace(doc_type="calc"),
            "conditional_formatting_add",
            {"range": "C5:C9", "operator": "DUPLICATE", "style": "Result"},
        )
        assert prep.error is None
        assert prep.kwargs["range"] == ["C5:C9"]
        res_dup = tool.execute_safe(ctx, **prep.kwargs)
        assert res_dup["status"] == "ok"
        added_props_dup = formats.addNew.call_args[0][0]
        prop_dict_dup = {p.Name: p.Value for p in added_props_dup}
        assert prop_dict_dup["Operator"] == 10

        # 3. FORMULA -> int 9
        res_form = tool.execute_safe(ctx, range=["C5:C9"], operator="FORMULA", formula1="C5>10", style="Result")
        assert res_form["status"] == "ok"
        prop_dict_form = {p.Name: p.Value for p in formats.addNew.call_args[0][0]}
        assert prop_dict_form["Operator"] == 9

        # 4. NOT_BETWEEN -> int 8
        res_nb = tool.execute_safe(ctx, range=["C5:C9"], operator="NOT_BETWEEN", formula1="1", formula2="10", style="Result")
        assert res_nb["status"] == "ok"
        prop_dict_nb = {p.Name: p.Value for p in formats.addNew.call_args[0][0]}
        assert prop_dict_nb["Operator"] == 8

        # 5. NOT_DUPLICATE -> int 11
        res_nd = tool.execute_safe(ctx, range=["C5:C9"], operator="NOT_DUPLICATE", style="Result")
        assert res_nd["status"] == "ok"
        prop_dict_nd = {p.Name: p.Value for p in formats.addNew.call_args[0][0]}
        assert prop_dict_nd["Operator"] == 11


def test_entry_to_dict():
    entry = MagicMock()
    entry.getConditionOperator.return_value = 3  # GREATER
    entry.getFormula1.return_value = "5"
    entry.getFormula2.return_value = "0"
    entry.getStyleName.return_value = "Result"

    d = _entry_to_dict(entry, 0)
    assert d == {
        "index": 0,
        "operator_code": 3,
        "operator": "GREATER",
        "formula1": "5",
        "style": "Result",
    }

    # BETWEEN keeps formula2 even when "0"
    entry_between = MagicMock()
    entry_between.getConditionOperator.return_value = 7  # BETWEEN
    entry_between.getFormula1.return_value = "-5"
    entry_between.getFormula2.return_value = "0"
    entry_between.getStyleName.return_value = "Result"
    d_b = _entry_to_dict(entry_between, 1)
    assert d_b["formula2"] == "0"


def test_conditional_formatting_list_used_area_and_range_handling():
    doc = MagicMock()
    ctx = MagicMock()
    ctx.doc = doc

    bridge = MagicMock()
    sheet = MagicMock()
    cursor = MagicMock()
    addr = SimpleNamespace(StartColumn=0, StartRow=0, EndColumn=3, EndRow=9)
    cursor.getRangeAddress.return_value = addr
    formats = MagicMock()
    formats.getCount.return_value = 0
    cursor.getPropertyValue.return_value = formats
    sheet.createCursor.return_value = cursor
    bridge.get_active_sheet.return_value = sheet

    tool = calc_tool("conditional_formatting_list")

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        # Bare string works via prepare_tool_call wrapping
        cell_range = MagicMock()
        cell_range.getPropertyValue.return_value = formats
        bridge.resolve_range_or_address.return_value = cell_range
        prep = prepare_tool_call(
            tool,
            SimpleNamespace(doc_type="calc"),
            "conditional_formatting_list",
            {"range": "A1:D10"},
        )
        assert prep.error is None
        assert prep.kwargs["range"] == ["A1:D10"]
        res_str = tool.execute_safe(ctx, **prep.kwargs)
        assert res_str["status"] == "ok"
        assert res_str["range"] == "A1:D10"

        # Two ranges -> error, and resolve_range_or_address not called
        bridge.resolve_range_or_address.reset_mock()
        res_multi = tool.execute_safe(ctx, range=["A1:D10", "E1:H10"])
        assert res_multi["status"] == "error"
        assert res_multi["code"] == "INVALID_PARAM"
        assert res_multi["message"] == "Pass exactly one range."
        bridge.resolve_range_or_address.assert_not_called()

        # Blank item -> error
        res_blank = tool.execute_safe(ctx, range=["  "])
        assert res_blank["status"] == "error"
        assert res_blank["code"] == "INVALID_PARAM"
        assert res_blank["message"] == "Pass exactly one range."

        # Omitted or empty list -> scans used area and returns resolved address
        res_none = tool.execute_safe(ctx)
        assert res_none["status"] == "ok"
        assert res_none["range"] == "A1:D10"

        res_empty = tool.execute_safe(ctx, range=[])
        assert res_empty["status"] == "ok"
        assert res_empty["range"] == "A1:D10"


def test_conditional_sub_agent_includes_style_list_not_style_create():
    from plugin.framework.tool import ToolRegistry
    from plugin.writer.styles import StyleCreate, StyleList

    registry = ToolRegistry(MagicMock())
    registry.register(calc_tool("conditional_formatting_add"))
    registry.register(StyleList())
    registry.register(StyleCreate())
    names = {t.name for t in registry.get_tools(doc_type="calc", active_domain="conditional_formatting", exclude_tiers=())}
    assert "style_list" in names
    assert "style_create" not in names


def test_conditional_formatting_add_style_or_inline():
    doc = MagicMock()
    ctx = MagicMock()
    ctx.doc = doc
    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = True
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles
    tool = calc_tool("conditional_formatting_add")

    res_both = tool.execute_safe(ctx, range=["A1:A10"], operator="GREATER", formula1="10", style="Result", bg_color="red")
    assert res_both["status"] == "error"
    assert res_both["code"] == "INVALID_PARAM"
    doc.createInstance.assert_not_called()

    res_neither = tool.execute_safe(ctx, range=["A1:A10"], operator="GREATER", formula1="10")
    assert res_neither["status"] == "error"
    assert res_neither["code"] == "INVALID_PARAM"
    doc.createInstance.assert_not_called()

    res_bad_color = tool.execute_safe(ctx, range=["A1:A10"], operator="GREATER", formula1="10", bg_color="notacolor")
    assert res_bad_color["status"] == "error"
    assert res_bad_color["code"] == "INVALID_PARAM"
    doc.createInstance.assert_not_called()


def test_inline_style_name_is_stable():
    from plugin.calc.conditional import _inline_style_name

    first = _inline_style_name(0xFF0000, 0xFFFFFF, True)
    second = _inline_style_name(0xFF0000, 0xFFFFFF, True)
    different_bold = _inline_style_name(0xFF0000, 0xFFFFFF, False)
    assert first == second
    assert first != different_bold


def test_inline_style_reuse_reapplies_properties():
    from plugin.calc.conditional import _inline_style_name

    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = MagicMock()
    ctx.doc = doc

    style_props = {
        "CellBackColor": 0x00FF00,  # user edited from red to green
        "CharColor": 0x000000,
        "CharWeight": 100.0,
        "Hidden": False,
    }
    existing_style = MagicMock()
    existing_style.setPropertyValue.side_effect = style_props.__setitem__
    existing_style.getPropertyValue.side_effect = style_props.__getitem__
    existing_style.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")

    style_name = _inline_style_name(0xFF0000, 0xFFFFFF, True)
    cell_styles = MagicMock()
    cell_styles.hasByName.side_effect = lambda name: name == style_name
    cell_styles.getByName.return_value = existing_style
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles

    bridge = MagicMock()
    cell_range = MagicMock()
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    cell_range.getRangeAddress.return_value = SimpleNamespace(Sheet=0, StartColumn=0, StartRow=0, EndColumn=0, EndRow=9)
    formats = MagicMock()
    formats.getCount.return_value = 1
    cell_range.getPropertyValue.return_value = formats
    bridge.resolve_range_or_address.return_value = cell_range
    unprotected = MagicMock()
    unprotected.isProtected.return_value = False
    sheets = MagicMock()
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = unprotected
    doc.getSheets.return_value = sheets

    tool = calc_tool("conditional_formatting_add")
    fake_fw = SimpleNamespace(BOLD=150.0, NORMAL=100.0)
    with (
        patch("plugin.calc.conditional.CalcBridge", return_value=bridge),
        patch("plugin.calc.conditional.FontWeight", fake_fw),
    ):
        res = tool.execute_safe(
            ctx,
            range=["A1:A10"],
            operator="GREATER",
            formula1="10",
            bg_color="#FF0000",
            font_color="#FFFFFF",
            bold=True,
        )

    assert res["status"] == "ok"
    assert res["style"] == style_name
    assert res["style_created"] is False
    assert not any(c.args == ("com.sun.star.style.CellStyle",) for c in doc.createInstance.call_args_list)
    cell_styles.insertByName.assert_not_called()
    assert style_props["CellBackColor"] == 0xFF0000
    assert style_props["CharColor"] == 0xFFFFFF
    assert style_props["CharWeight"] == fake_fw.BOLD
    assert style_props["Hidden"] is True


def test_conditional_formatting_protected_sheet_returns_cells_protected():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = True
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles
    ctx = SimpleNamespace(doc=doc)

    bridge = MagicMock()
    sheet = MagicMock()
    sheet.isProtected.return_value = True
    sheet.getName.return_value = "Sheet1"
    cell_range = MagicMock()
    cell_range.getSpreadsheet.return_value = sheet
    bridge.resolve_range_or_address.return_value = cell_range

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res_add = calc_tool("conditional_formatting_add").execute_safe(
            ctx, range=["A1:A5"], operator="GREATER", formula1="10", bg_color="red"
        )
        assert res_add["status"] == "error"
        assert res_add["code"] == "CELLS_PROTECTED"
        doc.createInstance.assert_not_called()

        res_rem = calc_tool("conditional_formatting_remove").execute_safe(ctx, range=["A1:A5"])
        assert res_rem["status"] == "error"
        assert res_rem["code"] == "CELLS_PROTECTED"
        cell_range.setPropertyValue.assert_not_called()


def test_conditional_formatting_inline_refused_when_another_sheet_is_protected():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = False
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles
    locked = MagicMock()
    locked.isProtected.return_value = True
    locked.getName.return_value = "Locked"
    open_sheet = MagicMock()
    open_sheet.isProtected.return_value = False
    sheets = MagicMock()
    sheets.getCount.return_value = 2
    sheets.getByIndex.side_effect = [open_sheet, locked]
    doc.getSheets.return_value = sheets
    ctx = SimpleNamespace(doc=doc)

    bridge = MagicMock()
    cell_range = MagicMock()
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    cell_range.getRangeAddress.return_value = SimpleNamespace(Sheet=0, StartColumn=0, StartRow=0, EndColumn=0, EndRow=4)
    formats = MagicMock()
    formats.getCount.return_value = 0
    cell_range.getPropertyValue.return_value = formats
    cell_range.getPropertyState.return_value.value = "DEFAULT_VALUE"
    cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = []
    bridge.resolve_range_or_address.return_value = cell_range

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res = calc_tool("conditional_formatting_add").execute_safe(
            ctx, range=["A1:A5"], operator="GREATER", formula1="10", bg_color="#112233"
        )
    assert res["status"] == "error"
    assert res["code"] == "CELLS_PROTECTED"
    assert "Locked" in res["message"]
    assert "Good" in res["message"] and "Bad" in res["message"]
    assert not any(c.args == ("com.sun.star.style.CellStyle",) for c in doc.createInstance.call_args_list)
    cell_styles.insertByName.assert_not_called()
    assert _inline_style_name(0x112233, None, None) == "WA CF bg #112233"


def test_conditional_formatting_inline_reuses_matching_style_when_another_sheet_is_protected():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    fake_undo = FakeUndoManager()
    doc.getUndoManager.return_value = fake_undo
    style_name = _inline_style_name(0x112233, None, None)
    existing = MagicMock()
    existing.getPropertyValue.side_effect = lambda name: {"CellBackColor": 0x112233}[name]
    existing.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")
    cell_styles = MagicMock()
    cell_styles.hasByName.side_effect = lambda name: name == style_name
    cell_styles.getByName.return_value = existing
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles
    locked = MagicMock()
    locked.isProtected.return_value = True
    locked.getName.return_value = "Locked"
    sheets = MagicMock()
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = locked
    doc.getSheets.return_value = sheets
    ctx = SimpleNamespace(doc=doc)

    bridge = MagicMock()
    cell_range = MagicMock()
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    cell_range.getRangeAddress.return_value = SimpleNamespace(Sheet=0, StartColumn=0, StartRow=0, EndColumn=0, EndRow=4)
    formats = MagicMock()
    formats.getCount.return_value = 1
    cell_range.getPropertyValue.return_value = formats
    cell_range.getPropertyState.return_value.value = "DEFAULT_VALUE"
    cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = []
    bridge.resolve_range_or_address.return_value = cell_range

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res = calc_tool("conditional_formatting_add").execute_safe(
            ctx, range=["A1:A5"], operator="GREATER", formula1="10", bg_color="#112233"
        )
    assert res["status"] == "ok"
    assert res["style"] == style_name
    assert res["style_created"] is False
    existing.setPropertyValue.assert_not_called()
    assert not any(c.args == ("com.sun.star.style.CellStyle",) for c in doc.createInstance.call_args_list)
    sheets.getByIndex.assert_not_called()


def test_conditional_formatting_rolls_back_on_write_failure():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    fake_undo = FakeUndoManager()
    doc.getUndoManager.return_value = fake_undo
    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = True
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles
    ctx = SimpleNamespace(doc=doc)

    bridge = MagicMock()
    cell_range = MagicMock()
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    cell_range.getRangeAddress.return_value = SimpleNamespace(Sheet=0, StartColumn=0, StartRow=0, EndColumn=0, EndRow=5)
    formats = MagicMock()
    formats.getCount.return_value = 2
    cell_range.getPropertyValue.return_value = formats
    cell_range.setPropertyValue.side_effect = RuntimeException("write failed", None)
    bridge.resolve_range_or_address.return_value = cell_range

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res_add = calc_tool("conditional_formatting_add").execute_safe(
            ctx, range=["A1:A6"], operator="GREATER", formula1="5", style="Result"
        )
        assert res_add["status"] == "error"
        assert fake_undo.undone == 1
        cell_range.setPropertyToDefault.assert_called_with("ConditionalFormat")

        res_rem = calc_tool("conditional_formatting_remove").execute_safe(ctx, range=["A1:A6"], rule_index=0)
        assert res_rem["status"] == "error"
        assert fake_undo.undone == 2


def test_read_conditional_format_checks_source_position():
    def _entry(col: int, row: int) -> MagicMock:
        e = MagicMock()
        e.getConditionOperator.return_value = 9
        e.getFormula1.return_value = "A1>5"
        e.getFormula2.return_value = ""
        e.getStyleName.return_value = "Good"
        e.getSourcePosition.return_value = SimpleNamespace(Sheet=0, Column=col, Row=row)
        return e

    def _container(entries: list[MagicMock], label: str) -> MagicMock:
        c = MagicMock(name=label)
        c.getCount.return_value = len(entries)
        c.getByIndex.side_effect = lambda i: entries[i]
        return c

    def _group(fmt: MagicMock) -> MagicMock:
        g = MagicMock()
        g.getCount.return_value = 1
        g.getByIndex.return_value.getCellByPosition.return_value.getPropertyValue.return_value = fmt
        return g

    def _sheet_format(formula1: str = "A1>5", entry_type: int = 0) -> MagicMock:
        entry = MagicMock()
        entry.getType.return_value = entry_type
        entry.getPropertyValue.side_effect = {
            "Operator": 24,
            "Formula1": formula1,
            "Formula2": "",
            "StyleName": "Good",
        }.__getitem__
        fmt = MagicMock()
        fmt.getCount.return_value = 1
        fmt.getByIndex.return_value = entry
        fmt.getPropertyValue.return_value.queryIntersection.return_value.getCount.return_value = 1
        return fmt

    def _range_with_groups(mixed: MagicMock, groups: list[MagicMock], sheet_formats: list[MagicMock] | None = None) -> MagicMock:
        enum = MagicMock()
        enum.hasMoreElements.side_effect = [True] * len(groups) + [False]
        enum.nextElement.side_effect = groups
        rng = MagicMock()
        rng.getPropertyValue.return_value = mixed
        rng.getUniqueCellFormatRanges.return_value.createEnumeration.return_value = enum
        rng.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = sheet_formats or [_sheet_format()]
        return rng

    # Distinct SourcePositions must NOT collapse into the first group's container.
    based_a1 = _container([_entry(0, 0)], "A1:A3")
    based_a4 = _container([_entry(0, 3)], "A4:A6")
    mixed = _container([], "DONTCARE")
    assert _read_conditional_format(_range_with_groups(mixed, [_group(based_a1), _group(based_a4)])) is mixed

    # Cloned split IDs from Undo share one SourcePosition and DO recover the rules.
    split_clone = _container([_entry(0, 0)], "A4:A6 clone")
    assert _read_conditional_format(_range_with_groups(mixed, [_group(based_a1), _group(split_clone)])) is based_a1

    # Those same cell groups must NOT recover when the sheet-level formats differ,
    # or when one of them is not a classic condition (1 = color scale).
    for sheet_formats in ([_sheet_format(), _sheet_format("A1<2")], [_sheet_format(entry_type=1)]):
        rng = _range_with_groups(mixed, [_group(based_a1), _group(split_clone)], sheet_formats)
        assert _read_conditional_format(rng) is mixed


def _cf_addr(col1: int, row1: int, col2: int, row2: int) -> SimpleNamespace:
    return SimpleNamespace(Sheet=0, StartColumn=col1, StartRow=row1, EndColumn=col2, EndRow=row2)


def _cf_format(
    *addrs: SimpleNamespace,
    fmt_id: int = 1,
    rules: tuple[tuple[int, str, str, str], ...] = ((2, "10", "0", "Good"),),
) -> MagicMock:
    fmt = MagicMock()
    fmt.ID = fmt_id
    inter = fmt.getPropertyValue.return_value.queryIntersection.return_value
    inter.getCount.return_value = len(addrs)
    inter.getRangeAddresses.return_value = list(addrs)
    entries = []
    for op, f1, f2, style in rules:
        entry = MagicMock()
        entry.getType.return_value = 0
        entry.getPropertyValue.side_effect = {
            "Operator": op,
            "Formula1": f1,
            "Formula2": f2,
            "StyleName": style,
        }.__getitem__
        entries.append(entry)
    fmt.getCount.return_value = len(entries)
    fmt.getByIndex.side_effect = lambda i: entries[i]
    return fmt


def _legacy_formats(*rules: tuple[str, str] | str) -> MagicMock:
    entries = []
    for item in rules:
        formula1, style = ("10", item) if isinstance(item, str) else item
        entry = MagicMock()
        entry.getFormula1.return_value = formula1
        entry.getStyleName.return_value = style
        entry.getConditionOperator.return_value = 3
        entry.getFormula2.return_value = ""
        entry.getSourcePosition.return_value = SimpleNamespace(Sheet=0, Column=0, Row=0)
        entries.append(entry)
    formats = MagicMock()
    formats.getCount.return_value = len(entries)
    formats.getByIndex.side_effect = lambda i: entries[i]
    return formats


def test_conditional_formatting_remove_refuses_rule_index_with_overlapping_sheet_formats():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = SimpleNamespace(doc=doc)

    formats = _legacy_formats(("10", "Good"))

    cell_range = MagicMock()
    cell_range.getRangeAddress.return_value = _cf_addr(0, 3, 0, 5)  # A4:A6 (3 cells)
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [
        _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=1, rules=((2, "10", "0", "Good"),)),
        _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=2, rules=((1, "5", "0", "Bad"),)),
    ]
    cell_range.getPropertyValue.return_value = formats
    cell_range.getPropertyState.return_value.value = "DIRECT_VALUE"

    bridge = MagicMock()
    bridge.resolve_range_or_address.return_value = cell_range

    tool = calc_tool("conditional_formatting_remove")
    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res = tool.execute_safe(ctx, range=["A4:A6"], rule_index=0)
        assert res["status"] == "error"
        assert res["code"] == "INVALID_PARAM"
        formats.removeByIndex.assert_not_called()
        cell_range.setPropertyValue.assert_not_called()

        # Clear-all (no rule_index) still clears the range.
        res_clear = tool.execute_safe(ctx, range=["A4:A6"])
        assert res_clear["status"] == "ok"
        assert res_clear["cleared"] is True
        formats.clear.assert_called_once()
        cell_range.setPropertyValue.assert_called_once_with("ConditionalFormat", formats)

        # A stale entry that covers only part of the range (A5:A6 of A4:A6) must not block rule_index.
        cell_range.setPropertyValue.reset_mock()
        cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [
            _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=1, rules=((2, "10", "0", "Good"),)),
            _cf_format(_cf_addr(0, 4, 0, 5), fmt_id=2, rules=((1, "5", "0", "Bad"),)),
        ]
        res_partial = tool.execute_safe(ctx, range=["A4:A6"], rule_index=0)
        assert res_partial["status"] == "ok"
        assert res_partial["removed_index"] == 0
        formats.removeByIndex.assert_called_once_with(0)
        cell_range.setPropertyValue.assert_called_once_with("ConditionalFormat", formats)


def test_conditional_formatting_add_refuses_with_overlapping_sheet_formats():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    ctx = SimpleNamespace(doc=doc)
    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = False
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles
    unprotected = MagicMock()
    unprotected.isProtected.return_value = False
    sheets = MagicMock()
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = unprotected
    doc.getSheets.return_value = sheets

    formats = _legacy_formats(("10", "Good"))

    cell_range = MagicMock()
    cell_range.getRangeAddress.return_value = _cf_addr(0, 3, 0, 5)  # A4:A6 (3 cells)
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [
        _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=1, rules=((2, "10", "0", "Good"),)),
        _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=2, rules=((1, "5", "0", "Bad"),)),
    ]
    cell_range.getPropertyValue.return_value = formats
    cell_range.getPropertyState.return_value.value = "DIRECT_VALUE"

    bridge = MagicMock()
    bridge.resolve_range_or_address.return_value = cell_range

    tool = calc_tool("conditional_formatting_add")
    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res = tool.execute_safe(ctx, range=["A4:A6"], operator="EQUAL", formula1="7", bg_color="#FF0000")
        assert res["status"] == "error"
        assert res["code"] == "INVALID_PARAM"
        assert "Clear the range first" in res["message"]
        doc.createInstance.assert_not_called()
        formats.addNew.assert_not_called()
        cell_range.setPropertyValue.assert_not_called()

        # A stale entry that covers only part of the range (A5:A6 of A4:A6) must not block add.
        cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [
            _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=1, rules=((2, "10", "0", "Good"),)),
            _cf_format(_cf_addr(0, 4, 0, 5), fmt_id=2, rules=((1, "5", "0", "Bad"),)),
        ]
        res_partial = tool.execute_safe(ctx, range=["A4:A6"], operator="EQUAL", formula1="7", bg_color="#FF0000")
        assert res_partial["status"] == "ok"
        formats.addNew.assert_called_once()
        cell_range.setPropertyValue.assert_called_once_with("ConditionalFormat", formats)

        # Localized UI: ConditionalFormatLocal returns programmatic style names (Good/Bad)
        # while sheet entries return display names (Gut/Schlecht); equal Formula1 matches the live entry.
        formats.addNew.reset_mock()
        cell_range.setPropertyValue.reset_mock()
        localized_live = _legacy_formats(("10", "Good"), ("20", "Bad"))
        cell_range.getPropertyValue.return_value = localized_live
        cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [
            _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=1, rules=((2, "5", "0", "Gut"),)),
            _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=2, rules=((2, "10", "0", "Gut"), (2, "20", "0", "Schlecht"))),
        ]
        res_loc = tool.execute_safe(ctx, range=["A4:A6"], operator="EQUAL", formula1="7", bg_color="#FF0000")
        assert res_loc["status"] == "ok"
        localized_live.addNew.assert_called_once()

        # s2: DEFAULT_VALUE range with stale covering entries must not block add.
        formats.addNew.reset_mock()
        cell_range.setPropertyValue.reset_mock()
        cell_range.getPropertyValue.return_value = formats
        cell_range.getPropertyState.return_value.value = "DEFAULT_VALUE"
        cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [
            _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=1, rules=((2, "10", "0", "Good"),)),
            _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=2, rules=((1, "5", "0", "Bad"),)),
        ]
        res_default = tool.execute_safe(ctx, range=["A4:A6"], operator="EQUAL", formula1="7", bg_color="#FF0000")
        assert res_default["status"] == "ok"
        formats.addNew.assert_called_once()

        # Mixed range with two distinct rule groups refuses DUPLICATE / NOT_DUPLICATE
        # before creating an inline style.
        formats.addNew.reset_mock()
        doc.createInstance.reset_mock()
        empty = _legacy_formats()
        grp_a_fmt = _legacy_formats(("10", "Good"))
        grp_b_fmt = _legacy_formats(("20", "Bad"))

        def _mock_group(addr: SimpleNamespace, fmt_obj: MagicMock, sheet_fmt: MagicMock) -> MagicMock:
            sub = MagicMock()
            sub.getRangeAddress.return_value = addr
            sub.getPropertyValue.return_value = fmt_obj
            sub.getPropertyState.return_value.value = "DIRECT_VALUE"
            sub.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [sheet_fmt]
            sub.getCellByPosition.return_value.getPropertyValue.return_value = fmt_obj
            grp = MagicMock()
            grp.getCount.return_value = 1
            grp.getByIndex.return_value = sub
            grp.getRangeAddresses.return_value = (addr,)
            return grp

        grp_a = _mock_group(_cf_addr(0, 0, 0, 2), grp_a_fmt, _cf_format(_cf_addr(0, 0, 0, 2), fmt_id=1, rules=((2, "10", "0", "Good"),)))
        grp_b = _mock_group(_cf_addr(0, 3, 0, 5), grp_b_fmt, _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=2, rules=((2, "20", "0", "Bad"),)))
        cell_range.getPropertyState.return_value.value = "AMBIGUOUS_VALUE"
        cell_range.getPropertyValue.return_value = empty
        cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [
            _cf_format(_cf_addr(0, 0, 0, 2), fmt_id=1, rules=((2, "10", "0", "Good"),)),
            _cf_format(_cf_addr(0, 3, 0, 5), fmt_id=2, rules=((2, "20", "0", "Bad"),)),
        ]
        for op in ("DUPLICATE", "NOT_DUPLICATE"):
            def _mixed_enum() -> MagicMock:
                enum = MagicMock()
                enum.hasMoreElements.side_effect = [True, True, False]
                enum.nextElement.side_effect = [grp_a, grp_b]
                return enum

            cell_range.getUniqueCellFormatRanges.return_value.createEnumeration.side_effect = _mixed_enum
            res_dup = tool.execute_safe(ctx, range=["A1:A6"], operator=op, bg_color="#FF0000")
            assert res_dup["status"] == "error"
            assert res_dup["code"] == "INVALID_PARAM"
        assert not any(c.args == ("com.sun.star.style.CellStyle",) for c in doc.createInstance.call_args_list)
        grp_a_fmt.addNew.assert_not_called()
        grp_b_fmt.addNew.assert_not_called()


def _partial_special_add_mocks() -> tuple[MagicMock, MagicMock, MagicMock]:
    doc = MagicMock()
    doc.isReadonly.return_value = False
    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = True
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles

    cell_range = MagicMock()
    cell_range.getRangeAddress.return_value = _cf_addr(1, 2, 1, 3)  # B3:B4
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    bar = _cf_format(_cf_addr(1, 2, 1, 3), fmt_id=1, rules=())
    bar.getCount.return_value = 1
    bar_entry = MagicMock()
    bar_entry.getType.return_value = 2  # ConditionEntryType.DATABAR
    bar.getByIndex.side_effect = lambda _i: bar_entry
    bar.getPropertyValue.return_value.getRangeAddresses.return_value = [_cf_addr(1, 0, 1, 5)]  # B1:B6
    cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = [bar]
    cell_range.getPropertyState.return_value.value = "DIRECT_VALUE"
    local = MagicMock()
    local.getCount.return_value = 0
    cell_range.getPropertyValue.return_value = local
    group = MagicMock()
    group.getCount.return_value = 1
    group.getByIndex.return_value = cell_range

    def _enum() -> MagicMock:
        enum = MagicMock()
        enum.hasMoreElements.side_effect = [True, False]
        enum.nextElement.return_value = group
        return enum

    cell_range.getUniqueCellFormatRanges.return_value.createEnumeration.side_effect = _enum
    return doc, cell_range, bar


def test_conditional_formatting_add_leaves_partial_special_format():
    """A data bar that covers more than the add range stays put below 26.8."""
    doc, cell_range, _bar = _partial_special_add_mocks()
    ctx = SimpleNamespace(doc=doc)
    bridge = MagicMock()
    bridge.resolve_range_or_address.return_value = cell_range
    tool = calc_tool("conditional_formatting_add")
    with (
        patch("plugin.calc.conditional.CalcBridge", return_value=bridge),
        patch("plugin.calc.conditional.lo_version_below", return_value=True),
    ):
        res = tool.execute_safe(ctx, range=["B3:B4"], operator="LESS", formula1="2", style="Bad")
    assert res["status"] == "ok"
    assert "not added" in res["message"]
    cell_range.setPropertyValue.assert_not_called()
    cell_range.setPropertyToDefault.assert_not_called()
    cell_range.getSpreadsheet.return_value.ConditionalFormats.createByRange.assert_not_called()


def test_conditional_formatting_add_creates_separate_format_on_partial_special_range():
    """LibreOffice 26.8 can keep a partial data bar by adding a separate format."""
    doc, cell_range, bar = _partial_special_add_mocks()
    ctx = SimpleNamespace(doc=doc)
    sheet = cell_range.getSpreadsheet.return_value
    new_fmt = MagicMock()
    new_fmt.ID = 7
    new_fmt.getCount.return_value = 0
    created_entry = MagicMock()
    new_fmt.getByIndex.return_value = created_entry

    def _create(_ranges: Any) -> int:
        new_fmt.getCount.return_value = 0
        sheet.ConditionalFormats.getConditionalFormats.return_value = [bar, new_fmt]
        return 7

    sheet.ConditionalFormats.createByRange.side_effect = _create
    new_fmt.getPropertyValue.return_value.getRangeAddresses.return_value = [_cf_addr(1, 2, 1, 3)]
    created_entry.getType.return_value = 0
    parser = MagicMock()
    parser.parseFormula.return_value = ()
    parser.printFormula.return_value = "2"
    doc.createInstance.return_value = parser
    grown_ranges: dict[tuple[int, int, int, int], MagicMock] = {}

    def _range_by_position(start_col: int, start_row: int, end_col: int, end_row: int) -> MagicMock:
        key = (start_col, start_row, end_col, end_row)
        if key not in grown_ranges:
            rng = MagicMock()
            rng.getRangeAddress.return_value = _cf_addr(start_col, start_row, end_col, end_row)
            rng.getSpreadsheet.return_value = sheet
            grown_ranges[key] = rng
        return grown_ranges[key]

    sheet.getCellRangeByPosition.side_effect = _range_by_position
    style = MagicMock()
    style.DisplayName = "Bad"
    doc.getStyleFamilies.return_value.getByName.return_value.getByName.return_value = style
    bridge = MagicMock()
    bridge.resolve_range_or_address.return_value = cell_range
    tool = calc_tool("conditional_formatting_add")
    with (
        patch("plugin.calc.conditional.CalcBridge", return_value=bridge),
        patch("plugin.calc.conditional.lo_version_below", return_value=False),
    ):
        res = tool.execute_safe(ctx, range=["B3:B4"], operator="LESS", formula1="2", style="Bad")
    assert res["status"] == "ok"
    assert "message" not in res
    sheet.ConditionalFormats.createByRange.assert_called()
    snapshot = grown_ranges[(1, 0, 1, 5)]  # B1:B6, closed over the data bar
    snapshot.setPropertyToDefault.assert_called_with("UserDefinedAttributes")


def test_conditional_formatting_add_refuses_unreadable_formula_before_inline_style():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    doc.getSheets.return_value.getElementNames.return_value = ("Sheet1", "Bob's list")
    cell_styles = MagicMock()
    cell_styles.hasByName.return_value = False
    doc.getStyleFamilies.return_value.getByName.return_value = cell_styles
    ctx = SimpleNamespace(doc=doc, ctx=MagicMock())

    cell_range = MagicMock()
    cell_range.getSpreadsheet.return_value.isProtected.return_value = False
    cell_range.getSpreadsheet.return_value.ConditionalFormats.getConditionalFormats.return_value = ()
    cell_range.getPropertyState.return_value.value = "DEFAULT_VALUE"
    cell_range.getRangeAddress.return_value = _cf_addr(0, 0, 0, 4)
    formats = MagicMock()
    formats.getCount.return_value = 0
    cell_range.getPropertyValue.return_value = formats

    bridge = MagicMock()
    bridge.resolve_range_or_address.return_value = cell_range

    dialects = MagicMock()
    tool = calc_tool("conditional_formatting_add")
    with (
        patch("plugin.calc.conditional.CalcBridge", return_value=bridge),
        patch("plugin.calc.conditional.to_api", side_effect=lambda _d, text, _p: text),
        patch("plugin.calc.conditional.FormulaDialects", return_value=dialects),
    ):
        # Unescaped apostrophe sheet ref in FORMULA formula1
        dialects.unreadable_parts.return_value = ["'bob's list'!a1"]
        res = tool.execute_safe(
            ctx,
            range=["A1:A5"],
            operator="FORMULA",
            formula1="='Bob's list'!A1>2",
            bg_color="#FF0000",
            bold=True,
        )
        assert res["status"] == "error"
        assert res["code"] == "INVALID_PARAM"
        assert "conditional format formula1" in res["message"]
        assert res["details"]["available"] == ["Sheet1", "Bob's list"]

        # Unescaped apostrophe sheet ref in BETWEEN formula2
        dialects.unreadable_parts.side_effect = lambda expr, _p: ["'bob's list'!a1"] if "Bob" in expr else []
        res_f2 = tool.execute_safe(
            ctx,
            range=["A1:A5"],
            operator="BETWEEN",
            formula1="1",
            formula2="='Bob's list'!A1",
            bg_color="#FF0000",
        )
        assert res_f2["status"] == "error"
        assert res_f2["code"] == "INVALID_PARAM"
        assert "conditional format formula2" in res_f2["message"]

        # Unquoted text gets the double-quote hint and no sheet list
        dialects.unreadable_parts.side_effect = None
        dialects.unreadable_parts.return_value = ["done"]
        res_text = tool.execute_safe(
            ctx,
            range=["A1:A5"],
            operator="EQUAL",
            formula1="Done",
            bg_color="#FF0000",
        )
        assert res_text["status"] == "error"
        assert res_text["code"] == "INVALID_PARAM"
        assert '"Done"' in res_text["message"]
        assert "available" not in res_text.get("details", {})

        # Single-quoted text gets the double-quote hint and no sheet list
        dialects.unreadable_parts.return_value = ["'done'"]
        res_quoted_text = tool.execute_safe(
            ctx,
            range=["A1:A5"],
            operator="EQUAL",
            formula1="'Done'",
            bg_color="#FF0000",
        )
        assert res_quoted_text["status"] == "error"
        assert res_quoted_text["code"] == "INVALID_PARAM"
        assert '"Done"' in res_quoted_text["message"]
        assert "available" not in res_quoted_text.get("details", {})

        # _xlfn prefix is not mistaken for a sheet name
        dialects.unreadable_parts.return_value = ["_xlfn.xlookup"]
        res_xlfn = tool.execute_safe(
            ctx,
            range=["A1:A5"],
            operator="FORMULA",
            formula1='_xlfn.XLOOKUP(A1;A:A;B:B)="x"',
            bg_color="#FF0000",
        )
        assert res_xlfn["status"] == "error"
        assert "available" not in res_xlfn.get("details", {})

    cell_styles.insertByName.assert_not_called()
    formats.addNew.assert_not_called()


def _mock_sheet_format(fmt_id: int, col1: int, row1: int, col2: int, row2: int, op_code: int, f1: str, style: str) -> tuple[MagicMock, MagicMock]:
    entry = MagicMock()
    entry.getType.return_value = 0
    entry.getConditionOperator.return_value = op_code
    entry.getFormula1.return_value = f1
    entry.getFormula2.return_value = ""
    entry.getStyleName.return_value = style
    fmt = MagicMock()
    fmt.ID = fmt_id
    fmt.getCount.return_value = 1
    fmt.getByIndex.return_value = entry
    fmt.getPropertyValue.side_effect = lambda prop: (
        SimpleNamespace(getRangeAddresses=lambda: [_cf_addr(col1, row1, col2, row2)]) if prop == "Range" else None
    )
    table_cf = MagicMock()
    table_cf.getCount.return_value = 1
    table_cf.getByIndex.return_value = entry
    rng = MagicMock()
    rng.getRangeAddress.return_value = _cf_addr(col1, row1, col2, row2)
    rng.getPropertyState.return_value.value = "DIRECT_VALUE"
    rng.getPropertyValue.side_effect = lambda prop: table_cf if prop == "ConditionalFormat" else None
    return fmt, rng


def test_conditional_formatting_list_omitted_range_reads_formats_once():
    """Omitted range reads sheet.ConditionalFormats once (prevents the 37 s / 1000-format quadratic scan)."""
    doc = MagicMock()
    ctx = SimpleNamespace(doc=doc, ctx=MagicMock())
    sheet = MagicMock()
    cursor = MagicMock()
    cursor.getRangeAddress.return_value = _cf_addr(0, 0, 0, 0)
    sheet.createCursor.return_value = cursor

    specs = [
        (1, 0, 0, 0, 0, 3, "1", "Good"),
        (2, 2, 2, 3, 5, 3, "10", "Bad"),
        (3, 5, 0, 5, 4, 5, "2", "Neutral"),
        # Duplicate rectangle (A1:A1) must only be listed once.
        (4, 0, 0, 0, 0, 3, "1", "Good"),
    ]
    fmts: list[MagicMock] = []
    ranges_by_pos: dict[tuple[int, int, int, int], MagicMock] = {}
    for fmt_id, c1, r1, c2, r2, op_code, f1, style in specs:
        fmt, rng = _mock_sheet_format(fmt_id, c1, r1, c2, r2, op_code, f1, style)
        fmts.append(fmt)
        ranges_by_pos[(c1, r1, c2, r2)] = rng

    # Stale sheet-level row (H20:H22) with DEFAULT_VALUE must be skipped.
    stale_fmt, stale_rng = _mock_sheet_format(5, 7, 19, 7, 21, 3, "99", "Bad")
    stale_rng.getPropertyState.return_value.value = "DEFAULT_VALUE"
    fmts.append(stale_fmt)
    ranges_by_pos[(7, 19, 7, 21)] = stale_rng

    sheet.ConditionalFormats.getConditionalFormats.return_value = fmts
    sheet.getCellRangeByPosition.side_effect = lambda c1, r1, c2, r2: ranges_by_pos.get(
        (c1, r1, c2, r2),
        MagicMock(getRangeAddress=MagicMock(return_value=_cf_addr(c1, r1, c2, r2))),
    )

    bridge = MagicMock()
    bridge.get_active_sheet.return_value = sheet

    with patch("plugin.calc.conditional.CalcBridge", return_value=bridge):
        res = calc_tool("conditional_formatting_list").execute_safe(ctx)

    assert sheet.ConditionalFormats.getConditionalFormats.call_count == 1
    assert res["status"] == "ok"
    assert res["range"] == "A1:F6"
    assert res["count"] == 3
    assert [(r["range"], r["index"], r["formula1"]) for r in res["rules"]] == [
        ("A1:A1", 0, "1"),
        ("C3:D6", 0, "10"),
        ("F1:F5", 0, "2"),
    ]
