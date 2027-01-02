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
import os
import re
import tempfile
import zipfile

from plugin.calc.conditional import _formula_to_native
from plugin.calc.formula_dialect import make_cell_address
from plugin.doc.compound_undo import undo_titles
from plugin.framework.uno_context import create_property_value, get_desktop, lo_version_below
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    TestingFactory,
    calc_formula_grammar_access,
    execute_calc_tool as _execute_calc_tool,
    with_native_doc,
)
from tests.writer.doc_builders import reloaded_as
from com.sun.star.awt import FontWeight
from tests.calc.test_cells_uno import _write_theme_color_xlsx


@native_test
@with_native_doc("calc")
def test_calc_conditional_formatting(ctx, doc):
    # Write some numbers
    _execute_calc_tool(doc, ctx, "write_range", {"range": ["C20:C22"], "values": [
        [10],
        [20],
        [30]
    ]})

    # 1. Add conditional formatting rule: highlight cells greater than 15
    res_add = _execute_calc_tool(doc, ctx, "conditional_formatting_add", {
        "range": ["C20:C22"],
        "operator": "GREATER",
        "formula1": "15",
        "style": "Result"
    })
    assert res_add.get("status") == "ok", f"conditional_formatting_add failed: {res_add}"

    # 2. List formats to verify
    res_list = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["C20:C22"]})
    assert res_list.get("status") == "ok", f"conditional_formatting_list failed: {res_list}"
    rules = res_list.get("rules", [])
    assert len(rules) == 1, f"Expected 1 conditional formatting rule, found {len(rules)}"

    rule = rules[0]
    assert rule.get("operator") == "GREATER", f"Expected GREATER, got {rule.get('operator')}"
    assert rule.get("formula1") == "15", f"Expected 15, got {rule.get('formula1')}"
    assert rule.get("style") == "Result", f"Expected Result, got {rule.get('style')}"

    # 3. Clear formats (using new unified tool)
    res_clear = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["C20:C22"]})
    assert res_clear.get("status") == "ok", f"conditional_formatting_remove (clear) failed: {res_clear}"

    # 4. Verify cleared
    res_list_after = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["C20:C22"]})
    rules_after = res_list_after.get("rules", [])
    assert len(rules_after) == 0, f"Expected rules to be cleared, but found {len(rules_after)}"

    # 5. Add two rules to test removing by index
    _execute_calc_tool(doc, ctx, "conditional_formatting_add", {
        "range": ["C20:C22"], "operator": "GREATER", "formula1": "10", "style": "Result"
    })
    _execute_calc_tool(doc, ctx, "conditional_formatting_add", {
        "range": ["C20:C22"], "operator": "LESS", "formula1": "5", "style": "Result"
    })

    # 6. Remove the first rule by index
    res_remove_idx = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["C20:C22"], "rule_index": 0})
    assert res_remove_idx.get("status") == "ok", f"conditional_formatting_remove (index) failed: {res_remove_idx}"

    # 7. Verify only 1 rule remains
    res_list_final = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["C20:C22"]})
    rules_final = res_list_final.get("rules", [])
    assert len(rules_final) == 1, f"Expected 1 rule remaining after removing by index, found {len(rules_final)}"

    # 8. BETWEEN + list round-trip (extended operator uses operator_code in list when available)
    _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["C20:C22"]})
    _execute_calc_tool(doc, ctx, "write_range", {"range": ["C20:C22"], "values": [[5], [10], [15]]})
    res_between = _execute_calc_tool(doc, ctx, "conditional_formatting_add", {
        "range": ["C20:C22"],
        "operator": "BETWEEN",
        "formula1": "6",
        "formula2": "12",
        "style": "Result",
    })
    assert res_between.get("status") == "ok", f"BETWEEN add failed: {res_between}"
    res_lb = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["C20:C22"]})
    br = res_lb.get("rules", [])
    assert len(br) == 1 and br[0].get("operator") == "BETWEEN", br
    assert br[0].get("formula1") == "6" and br[0].get("formula2") == "12", br[0]

    # 9. DUPLICATE (LibreOffice ConditionOperator2) — empty formula1
    _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["E20:E22"]})
    _execute_calc_tool(doc, ctx, "write_range", {"range": ["E20:E22"], "values": [[1], [1], [2]]})
    res_dup = _execute_calc_tool(doc, ctx, "conditional_formatting_add", {
        "range": ["E20:E22"],
        "operator": "DUPLICATE",
        "style": "Result",
    })
    assert res_dup.get("status") == "ok", f"DUPLICATE add failed: {res_dup}"
    res_ld = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["E20:E22"]})
    dr = res_ld.get("rules", [])
    assert len(dr) == 1, dr
    assert dr[0].get("operator") == "DUPLICATE", dr[0]
    assert dr[0].get("operator_code") == 10, dr[0]


@native_test
@with_native_doc("calc")
def test_calc_conditional_formula_source_position(ctx, doc):
    _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["C5:C9"],
        "values": [[50], [150], [80], [200], [90]],
    })
    res_add = _execute_calc_tool(doc, ctx, "conditional_formatting_add", {
        "range": ["C5:C9"],
        "operator": "FORMULA",
        "formula1": "C5>100",
        "style": "Result",
    })
    assert res_add.get("status") == "ok"
    res_list = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["C5:C9"]})
    rules = res_list.get("rules", [])
    assert len(rules) == 1
    assert rules[0]["operator"] == "FORMULA"
    assert rules[0]["formula1"] == "C5>100"


@native_test
@with_native_doc("calc")
def test_conditional_formatting_inline_style(ctx, doc):
    _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["C1:C3"],
        "values": [[10], [200], [50]],
    })
    res1 = _execute_calc_tool(doc, ctx, "conditional_formatting_add", {
        "range": ["C1:C3"],
        "operator": "GREATER",
        "formula1": "100",
        "bg_color": "red",
        "bold": True,
    })
    assert res1.get("status") == "ok", res1
    assert res1.get("style") == "WA CF bg #FF0000 bold"
    assert res1.get("style_created") is True

    cell_styles = doc.getStyleFamilies().getByName("CellStyles")
    assert cell_styles.hasByName("WA CF bg #FF0000 bold")
    st = cell_styles.getByName("WA CF bg #FF0000 bold")
    assert st.getPropertyValue("Hidden") is True
    assert int(st.getPropertyValue("CellBackColor")) == 0xFF0000
    assert st.getPropertyValue("CharWeight") == FontWeight.BOLD

    res_list = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["C1:C3"]})
    rules = res_list.get("rules", [])
    assert len(rules) == 1
    assert rules[0]["style"] == "WA CF bg #FF0000 bold"

    res2 = _execute_calc_tool(doc, ctx, "conditional_formatting_add", {
        "range": ["C1:C3"],
        "operator": "LESS",
        "formula1": "20",
        "bg_color": "red",
        "bold": True,
    })
    assert res2.get("status") == "ok", res2
    assert res2.get("style") == "WA CF bg #FF0000 bold"
    assert res2.get("style_created") is False
    wa_cf_names = [n for n in cell_styles.getElementNames() if n.startswith("WA CF")]
    assert wa_cf_names == ["WA CF bg #FF0000 bold"]


@native_test
@with_native_doc("calc")
def test_conditional_formatting_refused_on_protected_sheet_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    res_seed = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A3"], "operator": "GREATER", "formula1": "5", "style": "Result"},
    )
    assert res_seed.get("status") == "ok", res_seed

    sheet.protect("")
    try:
        res_add = _execute_calc_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {"range": ["B1:B3"], "operator": "GREATER", "formula1": "10", "bg_color": "#112233"},
        )
        assert res_add.get("status") == "error" and res_add.get("code") == "CELLS_PROTECTED", res_add
        cell_styles = doc.getStyleFamilies().getByName("CellStyles")
        assert not cell_styles.hasByName("WA CF bg #112233")

        res_rem = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["A1:A3"]})
        assert res_rem.get("status") == "error" and res_rem.get("code") == "CELLS_PROTECTED", res_rem

        rules = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["A1:A3"]}).get("rules", [])
        assert len(rules) == 1, rules
    finally:
        sheet.unprotect("")


@native_test
@with_native_doc("calc")
def test_conditional_formatting_inline_refused_when_another_sheet_is_protected_uno(ctx, doc):
    sheets = doc.getSheets()
    open_sheet = sheets.getByIndex(0)
    target = [f"{open_sheet.getName()}.E1:E3"]
    sheets.insertNewByName("Locked", 1)
    locked = sheets.getByName("Locked")
    locked.protect("")
    try:
        res_color = _execute_calc_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {"range": target, "operator": "GREATER", "formula1": "5", "bg_color": "#112233"},
        )
        assert res_color.get("status") == "error" and res_color.get("code") == "CELLS_PROTECTED", res_color
        assert "Locked" in res_color.get("message", ""), res_color
        assert "Good" in res_color.get("message", "") and "Bad" in res_color.get("message", ""), res_color
        cell_styles = doc.getStyleFamilies().getByName("CellStyles")
        assert not cell_styles.hasByName("WA CF bg #112233")

        res_style = _execute_calc_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {"range": target, "operator": "GREATER", "formula1": "5", "style": "Good"},
        )
        assert res_style.get("status") == "ok", res_style
        rules = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": target}).get("rules", [])
        assert len(rules) == 1 and rules[0].get("style") == "Good", rules
    finally:
        locked.unprotect("")
        assert open_sheet.isProtected() is False


@native_test
@with_native_doc("calc")
def test_conditional_formatting_inline_reuses_existing_style_when_another_sheet_is_protected_uno(ctx, doc):
    sheets = doc.getSheets()
    open_sheet = sheets.getByIndex(0)
    open_name = str(open_sheet.getName())
    sheets.insertNewByName("Locked", 1)
    locked = sheets.getByName("Locked")
    res_seed = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": [f"{open_name}.A1:A3"], "operator": "GREATER", "formula1": "5", "bg_color": "#112233"},
    )
    assert res_seed.get("status") == "ok", res_seed
    assert res_seed.get("style") == "WA CF bg #112233"
    locked.protect("")
    try:
        res_reuse = _execute_calc_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {"range": [f"{open_name}.B1:B3"], "operator": "GREATER", "formula1": "5", "bg_color": "#112233"},
        )
        assert res_reuse.get("status") == "ok", res_reuse
        assert res_reuse.get("style") == "WA CF bg #112233"
        assert res_reuse.get("style_created") is False
        rules = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": [f"{open_name}.B1:B3"]}).get("rules", [])
        assert len(rules) == 1, rules
    finally:
        locked.unprotect("")


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_inline_rewrites_empty_not_bold_style_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:A3").setDataArray(((1.0,), (2.0,), (3.0,)))
    sheet.getCellRangeByName("A1:A3").CharWeight = FontWeight.BOLD
    cell_styles = doc.getStyleFamilies().getByName("CellStyles")
    empty = doc.createInstance("com.sun.star.style.CellStyle")
    cell_styles.insertByName("WA CF not bold", empty)

    res = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A3"], "operator": "GREATER", "formula1": "0", "bold": False},
    )
    assert res.get("status") == "ok", res
    st = cell_styles.getByName("WA CF not bold")
    assert st.getPropertyState("CharWeight").value == "DIRECT_VALUE"


@native_test
def test_conditional_formatting_inline_clears_theme_colors_xlsx_uno(ctx):
    """Inline conditional formatting clears inherited Default theme colours so saved <dxfs> keeps RGB."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        src_path = Path(tmp_dir) / "themed_cf.xlsx"
        out_path = Path(tmp_dir) / "saved_cf.xlsx"
        _write_theme_color_xlsx(src_path)
        desktop = get_desktop(ctx)
        xlsx_doc = desktop.loadComponentFromURL(
            src_path.resolve().as_uri(),
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
        try:
            cell_styles = xlsx_doc.getStyleFamilies().getByName("CellStyles")
            default_style = cell_styles.getByName("Default")
            a1 = xlsx_doc.getSheets().getByIndex(0).getCellRangeByName("A1")
            default_style.setPropertyValue("CharComplexColor", a1.getPropertyValue("CharComplexColor"))
            default_style.setPropertyValue(
                "CellBackgroundComplexColor", a1.getPropertyValue("CellBackgroundComplexColor")
            )

            res = _execute_calc_tool(
                xlsx_doc,
                ctx,
                "conditional_formatting_add",
                {
                    "range": ["A5:B9"],
                    "operator": "FORMULA",
                    "formula1": "TRUE()",
                    "bg_color": "#CC3300",
                    "font_color": "#0000FF",
                },
            )
            assert res.get("status") == "ok", res
            cf_style = cell_styles.getByName(res["style"])
            assert cf_style.getPropertyValue("CharComplexColor").getThemeColorType() == -1
            assert cf_style.getPropertyValue("CellBackgroundComplexColor").getThemeColorType() == -1

            xlsx_doc.storeToURL(
                out_path.resolve().as_uri(),
                (create_property_value("FilterName", "Calc MS Excel 2007 XML"),),
            )
            with zipfile.ZipFile(out_path) as zf:
                styles_xml = zf.read("xl/styles.xml").decode("utf-8")
            dxfs_match = re.search(r"<dxfs\b.*?</dxfs>", styles_xml, re.DOTALL)
            assert dxfs_match is not None, styles_xml
            dxfs_xml = dxfs_match.group(0)
            assert "theme=" not in dxfs_xml, dxfs_xml
            assert "0000FF" in dxfs_xml.upper(), dxfs_xml
            assert "CC3300" in dxfs_xml.upper(), dxfs_xml
        finally:
            TestingFactory.close_doc(xlsx_doc)


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_undo_cases_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)

    def _cell_rules(row: int) -> list[tuple[int, str, str]]:
        cf = sheet.getCellByPosition(0, row).getPropertyValue("ConditionalFormat")
        return [
            (
                int(cf.getByIndex(i).getConditionOperator()),
                str(cf.getByIndex(i).getFormula1()),
                str(cf.getByIndex(i).getStyleName()),
            )
            for i in range(cf.getCount())
        ]

    def _all_rules() -> dict[int, list[tuple[int, str, str]]]:
        return {row: _cell_rules(row) for row in range(6)}

    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A6"], "operator": "GREATER", "formula1": "10", "style": "Good"},
    ).get("status") == "ok"
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A6"], "operator": "LESS", "formula1": "5", "style": "Bad"},
    ).get("status") == "ok"

    baseline = _all_rules()
    assert all(len(rules) == 2 for rules in baseline.values()), baseline

    # 1. Remove by rule_index and undo: both rules return on every cell.
    res_rem_one = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["A1:A6"], "rule_index": 0})
    assert res_rem_one.get("status") == "ok", res_rem_one
    assert all(len(_cell_rules(r)) == 1 for r in range(6))
    doc.getUndoManager().undo()
    assert _all_rules() == baseline

    # 2. Clear all rules, undo, and redo: undo restores both rules and redo clears sheet.ConditionalFormats too.
    res_clear = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["A1:A6"]})
    assert res_clear.get("status") == "ok", res_clear
    assert all(len(_cell_rules(r)) == 0 for r in range(6))
    assert len(sheet.ConditionalFormats.getConditionalFormats()) == 0
    doc.getUndoManager().undo()
    assert _all_rules() == baseline
    doc.getUndoManager().redo()
    assert all(len(_cell_rules(r)) == 0 for r in range(6))
    assert len(sheet.ConditionalFormats.getConditionalFormats()) == 0
    doc.getUndoManager().undo()
    assert _all_rules() == baseline

    # Clearing a plain range with no rules leaves the undo stack untouched.
    before_plain = undo_titles(doc)
    res_plain = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["D1:D5"]})
    assert res_plain.get("status") == "ok", res_plain
    assert undo_titles(doc) == before_plain

    # 3. Add a rule on a sub-range A3:A4 and undo: A3:A4 keeps its original two rules.
    res_sub = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A3:A4"], "operator": "EQUAL", "formula1": "7", "style": "Warning"},
    )
    assert res_sub.get("status") == "ok", res_sub
    assert len(_cell_rules(2)) == 3 and len(_cell_rules(3)) == 3
    doc.getUndoManager().undo()
    assert _all_rules() == baseline

    # Listing and adding on A1:A6 still see both rules even when Undo left split IDs.
    res_list = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["A1:A6"]})
    assert len(res_list.get("rules", [])) == 2, res_list
    res_third = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A6"], "operator": "EQUAL", "formula1": "9", "style": "Warning"},
    )
    assert res_third.get("status") == "ok" and res_third.get("rule_count") == 3, res_third


def _touching_sheet_formats(sheet, range_name: str) -> list:
    addr = sheet.getCellRangeByName(range_name).getRangeAddress()
    return [
        fmt
        for fmt in sheet.ConditionalFormats.getConditionalFormats()
        if fmt.getPropertyValue("Range").queryIntersection(addr).getCount()
    ]


def _create_sheet_format(doc, sheet, range_name: str, entry_type: int):
    """Add a format to ``sheet.ConditionalFormats``; reload the document before expecting the cells to use it.

    ``ScCondFormatsObj::createByRange`` (``sc/source/ui/unoobj/condformatuno.cxx``)
    only adds to the sheet's list on LibreOffice 26.2, so no cell carries the format
    there. The ODS import calls ``AddCondFormatData`` for every listed format
    (``sc/source/filter/xml/xmlcondformat.cxx``), which puts it on the cells.
    """
    ranges = doc.createInstance("com.sun.star.sheet.SheetCellRanges")
    ranges.addRangeAddress(sheet.getCellRangeByName(range_name).getRangeAddress(), False)
    cf_id = sheet.ConditionalFormats.createByRange(ranges)
    fmt = next(cf for cf in sheet.ConditionalFormats.getConditionalFormats() if int(cf.ID) == int(cf_id))
    fmt.createEntry(entry_type, 0)
    return fmt


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_clear_removes_color_scale_and_data_bar_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    # ConditionEntryType: 1 = COLORSCALE, 2 = DATABAR, 3 = ICONSET.
    cases = (("G1:G4", 1), ("H1:H4", 2), ("I1:I4", 3))
    for range_name, entry_type in cases:
        _create_sheet_format(doc, sheet, range_name, entry_type)

    with reloaded_as(ctx, doc, ".ods", "calc8") as loaded:
        loaded_sheet = loaded.getSheets().getByIndex(0)
        for range_name, entry_type in cases:
            before_touching = _touching_sheet_formats(loaded_sheet, range_name)
            assert len(before_touching) == 1 and int(before_touching[0].getByIndex(0).getType()) == entry_type

            res = _execute_calc_tool(loaded, ctx, "conditional_formatting_remove", {"range": [range_name]})
            assert res.get("status") == "ok", res
            assert _touching_sheet_formats(loaded_sheet, range_name) == []

            loaded.getUndoManager().undo()
            restored = _touching_sheet_formats(loaded_sheet, range_name)
            assert len(restored) == 1 and int(restored[0].getByIndex(0).getType()) == entry_type

    # Clearing A1:A2 out of a rule on A1:A6 can leave a sheet-level entry that still
    # covers A2, so clearing those rule-free cells again must add no undo step.
    res_add = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A6"], "operator": "GREATER", "formula1": "10", "style": "Good"},
    )
    assert res_add.get("status") == "ok", res_add
    res = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["A1:A2"]})
    assert res.get("status") == "ok", res
    before_titles = list(undo_titles(doc))
    res = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["A1:A2"]})
    assert res.get("status") == "ok", res
    assert list(undo_titles(doc)) == before_titles


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_overlapping_rules_not_hidden_or_deleted_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)

    # Rule R on A1:A6 via tool, then rule S on overlapping A4:A6 via XConditionalFormats.
    res_add = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A6"], "operator": "GREATER", "formula1": "10", "style": "Good"},
    )
    assert res_add.get("status") == "ok", res_add

    fmt_s = _create_sheet_format(doc, sheet, "A4:A6", 0)  # ConditionEntryType.CONDITION
    entry_s = fmt_s.getByIndex(0)
    entry_s.setPropertyValue("Operator", 1)  # ConditionFormatOperator.LESS
    entry_s.setPropertyValue("Formula1", "5")
    entry_s.setPropertyValue("StyleName", "Bad")

    # p3: color scale + classic "Good" overlapping another classic "Good" must not drop the first format.
    fmt_p3a = _create_sheet_format(doc, sheet, "D1:D6", 1)  # ConditionEntryType.COLORSCALE
    fmt_p3a.createEntry(0, 1)
    p3a_entry = fmt_p3a.getByIndex(1)
    p3a_entry.setPropertyValue("Operator", 2)  # ConditionFormatOperator.GREATER
    p3a_entry.setPropertyValue("Formula1", "10")
    p3a_entry.setPropertyValue("StyleName", "Good")
    fmt_p3b = _create_sheet_format(doc, sheet, "D1:D6", 0)
    p3b_entry = fmt_p3b.getByIndex(0)
    p3b_entry.setPropertyValue("Operator", 2)
    p3b_entry.setPropertyValue("Formula1", "5")
    p3b_entry.setPropertyValue("StyleName", "Good")

    with reloaded_as(ctx, doc, ".ods", "calc8") as loaded:
        loaded_sheet = loaded.getSheets().getByIndex(0)
        assert len(_touching_sheet_formats(loaded_sheet, "A1:A6")) == 2

        res_list = _execute_calc_tool(loaded, ctx, "conditional_formatting_list", {"range": ["A1:A6"]})
        assert res_list.get("status") == "ok" and res_list.get("rules") == [], res_list

        res_rem = _execute_calc_tool(loaded, ctx, "conditional_formatting_remove", {"range": ["A1:A6"], "rule_index": 0})
        assert res_rem.get("status") == "error" and res_rem.get("code") == "INVALID_PARAM", res_rem
        assert len(_touching_sheet_formats(loaded_sheet, "A1:A6")) == 2

        res_rem_overlap = _execute_calc_tool(loaded, ctx, "conditional_formatting_remove", {"range": ["A4:A6"], "rule_index": 0})
        assert res_rem_overlap.get("status") == "error" and res_rem_overlap.get("code") == "INVALID_PARAM", res_rem_overlap
        assert len(_touching_sheet_formats(loaded_sheet, "A4:A6")) == 2

        res_add_overlap = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A4:A6"], "operator": "EQUAL", "formula1": "7", "style": "Warning"},
        )
        assert res_add_overlap.get("status") == "error" and res_add_overlap.get("code") == "INVALID_PARAM", res_add_overlap
        touching = _touching_sheet_formats(loaded_sheet, "A4:A6")
        assert len(touching) == 2
        assert {fmt.getByIndex(0).getPropertyValue("StyleName") for fmt in touching} == {"Good", "Bad"}

        res_add_whole = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A1:A6"], "operator": "EQUAL", "formula1": "7", "style": "Warning"},
        )
        assert res_add_whole.get("status") == "error" and res_add_whole.get("code") == "INVALID_PARAM", res_add_whole
        assert len(_touching_sheet_formats(loaded_sheet, "A1:A6")) == 2

        res_add_p3 = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["D1:D6"], "operator": "EQUAL", "formula1": "7", "style": "Warning"},
        )
        # Color scale + classic on the same range as another classic: keep both formats and add beside them.
        assert res_add_p3.get("status") == "ok", res_add_p3
        p3_formats = _touching_sheet_formats(loaded_sheet, "D1:D6")
        assert len(p3_formats) == 2
        assert any(int(fmt.getByIndex(0).getType()) != 0 for fmt in p3_formats)


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_remove_index_with_stale_partial_entry_uno(ctx, doc):
    # Adding a rule on A1:A3 over A1:A6 leaves a stale A2:A6 entry from handleOneRange
    # that still touches A1:A3; removing rule_index=1 on A1:A3 must still succeed.
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A6"], "operator": "GREATER", "formula1": "10", "style": "Good"},
    ).get("status") == "ok"
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A3"], "operator": "GREATER", "formula1": "20", "style": "Good"},
    ).get("status") == "ok"

    res_rem = _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["A1:A3"], "rule_index": 1})
    assert res_rem.get("status") == "ok", res_rem
    res_list = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {"range": ["A1:A3"]})
    assert res_list.get("status") == "ok" and res_list.get("count") == 1, res_list


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_add_stale_and_mixed_ranges_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)

    def _cell_styles(col: int) -> list[list[str]]:
        out: list[list[str]] = []
        for row in range(6):
            cf = sheet.getCellByPosition(col, row).getPropertyValue("ConditionalFormat")
            out.append([str(cf.getByIndex(i).getStyleName()) for i in range(cf.getCount())])
        return out

    # s1: stale handleOneRange entry with a two-argument FORMULA rule (separator differs
    # between legacy and sheet-level views even in en-US) must not block adding on A2:A3.
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A6"], "operator": "FORMULA", "formula1": "AND($A1>1;$A1<5)", "style": "Good"},
    ).get("status") == "ok"
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A3"], "operator": "GREATER", "formula1": "20", "style": "Bad"},
    ).get("status") == "ok"
    res_s1 = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A2:A3"], "operator": "EQUAL", "formula1": "7", "style": "Neutral"},
    )
    assert res_s1.get("status") == "ok", res_s1
    assert _cell_styles(0) == [
        ["Good", "Bad"],
        ["Good", "Bad", "Neutral"],
        ["Good", "Bad", "Neutral"],
        ["Good"],
        ["Good"],
        ["Good"],
    ]

    # s3: identical split-ID entries left by Undo must not block adding on B2:B3.
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["B1:B6"], "operator": "GREATER", "formula1": "10", "style": "Good"},
    ).get("status") == "ok"
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["B1:B3"], "operator": "GREATER", "formula1": "20", "style": "Bad"},
    ).get("status") == "ok"
    doc.getUndoManager().undo()
    res_s3 = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["B2:B3"], "operator": "EQUAL", "formula1": "7", "style": "Neutral"},
    )
    assert res_s3.get("status") == "ok", res_s3
    assert _cell_styles(1) == [
        ["Good"],
        ["Good", "Neutral"],
        ["Good", "Neutral"],
        ["Good"],
        ["Good"],
        ["Good"],
    ]

    # s4: adding over a range with mixed rules preserves each group's rules, Undo, and Redo.
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["C1:C6"], "operator": "GREATER", "formula1": "10", "style": "Good"},
    ).get("status") == "ok"
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["C4:C6"], "operator": "LESS", "formula1": "5", "style": "Bad"},
    ).get("status") == "ok"
    before_s4 = _cell_styles(2)
    res_s4 = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["C1:C6"], "operator": "EQUAL", "formula1": "7", "style": "Neutral"},
    )
    assert res_s4.get("status") == "ok", res_s4
    after_s4 = [
        ["Good", "Neutral"],
        ["Good", "Neutral"],
        ["Good", "Neutral"],
        ["Good", "Bad", "Neutral"],
        ["Good", "Bad", "Neutral"],
        ["Good", "Bad", "Neutral"],
    ]
    assert _cell_styles(2) == after_s4
    doc.getUndoManager().undo()
    assert _cell_styles(2) == before_s4
    doc.getUndoManager().redo()
    assert _cell_styles(2) == after_s4

    # Same style name re-added on a cleared top sub-range with two-argument FORMULA rules
    # (Formula1 from ConditionalFormatLocal distinguishes stale from live entry).
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["D1:D6"], "operator": "FORMULA", "formula1": "AND($D1>1;$D1<5)", "style": "Good"},
    ).get("status") == "ok"
    assert _execute_calc_tool(doc, ctx, "conditional_formatting_remove", {"range": ["D1:D3"]}).get("status") == "ok"
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["D1:D3"], "operator": "FORMULA", "formula1": "AND($D1>2;$D1<8)", "style": "Good"},
    ).get("status") == "ok"
    res_p1 = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["D2:D3"], "operator": "EQUAL", "formula1": "7", "style": "Neutral"},
    )
    assert res_p1.get("status") == "ok", res_p1
    assert _cell_styles(3) == [
        ["Good"],
        ["Good", "Neutral"],
        ["Good", "Neutral"],
        ["Good"],
        ["Good"],
        ["Good"],
    ]

    # A differently formatted (bold) cell inside a DUPLICATE rule must not split that rule
    # when adding a rule across a larger range.
    assert _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["E1:E6"], "operator": "DUPLICATE", "style": "Bad"},
    ).get("status") == "ok"
    sheet.getCellByPosition(4, 2).CharWeight = FontWeight.BOLD
    res_bold = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["E1:E8"], "operator": "GREATER", "formula1": "100", "style": "Neutral"},
    )
    assert res_bold.get("status") == "ok", res_bold
    e_formats = _touching_sheet_formats(sheet, "E1:E6")
    assert len(e_formats) == 1
    e_range = e_formats[0].getPropertyValue("Range")
    e_addr = sheet.getCellRangeByName("E1:E6").getRangeAddress()
    e_inter = e_range.queryIntersection(e_addr)
    covered_cells = sum((a.EndColumn - a.StartColumn + 1) * (a.EndRow - a.StartRow + 1) for a in e_inter.getRangeAddresses())
    assert covered_cells == 6, e_range.getRangeAddressesAsString()
    assert len(e_range.getRangeAddresses()) == 1, e_range.getRangeAddressesAsString()


_SPECIAL_FODS = """<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" xmlns:calcext="urn:org:documentfoundation:names:experimental:calc:xmlns:calcext:1.0" office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.spreadsheet">
<office:body><office:spreadsheet><table:table table:name="Sheet1">
<table:table-row><table:table-cell office:value-type="float" office:value="1"><text:p>1</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="1"><text:p>1</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="1"><text:p>1</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="1"><text:p>1</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="1"><text:p>1</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="6"><text:p>6</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="1"><text:p>1</text:p></table:table-cell></table:table-row>
<table:table-row><table:table-cell office:value-type="float" office:value="2"><text:p>2</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="2"><text:p>2</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="2"><text:p>2</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="2"><text:p>2</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="2"><text:p>2</text:p></table:table-cell><table:table-cell/><table:table-cell office:value-type="float" office:value="2"><text:p>2</text:p></table:table-cell></table:table-row>
<table:table-row><table:table-cell office:value-type="float" office:value="3"><text:p>3</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="3"><text:p>3</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="3"><text:p>3</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="3"><text:p>3</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="3"><text:p>3</text:p></table:table-cell><table:table-cell/><table:table-cell office:value-type="float" office:value="3"><text:p>3</text:p></table:table-cell></table:table-row>
<table:table-row><table:table-cell office:value-type="float" office:value="4"><text:p>4</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="4"><text:p>4</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="4"><text:p>4</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="4"><text:p>4</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="4"><text:p>4</text:p></table:table-cell><table:table-cell/><table:table-cell office:value-type="float" office:value="4"><text:p>4</text:p></table:table-cell></table:table-row>
<table:table-row><table:table-cell office:value-type="float" office:value="5"><text:p>5</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="5"><text:p>5</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="5"><text:p>5</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="5"><text:p>5</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="5"><text:p>5</text:p></table:table-cell><table:table-cell/><table:table-cell office:value-type="float" office:value="5"><text:p>5</text:p></table:table-cell></table:table-row>
<table:table-row><table:table-cell office:value-type="float" office:value="6"><text:p>6</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="6"><text:p>6</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="6"><text:p>6</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="6"><text:p>6</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="6"><text:p>6</text:p></table:table-cell><table:table-cell/><table:table-cell office:value-type="float" office:value="6"><text:p>6</text:p></table:table-cell></table:table-row>
<calcext:conditional-formats>
<calcext:conditional-format calcext:target-range-address="Sheet1.A1:Sheet1.A6"><calcext:data-bar calcext:max-length="80" calcext:negative-color="#ff0000" calcext:positive-color="#00aa00" calcext:axis-color="#0000ff"><calcext:formatting-entry calcext:value="1" calcext:type="number"/><calcext:formatting-entry calcext:value="90" calcext:type="percent"/></calcext:data-bar></calcext:conditional-format>
<calcext:conditional-format calcext:target-range-address="Sheet1.B1:Sheet1.B6"><calcext:color-scale><calcext:color-scale-entry calcext:value="0" calcext:type="minimum" calcext:color="#ff0000"/><calcext:color-scale-entry calcext:value="50" calcext:type="percentile" calcext:color="#ffff00"/><calcext:color-scale-entry calcext:value="0" calcext:type="maximum" calcext:color="#00ff00"/></calcext:color-scale></calcext:conditional-format>
<calcext:conditional-format calcext:target-range-address="Sheet1.C1:Sheet1.C6"><calcext:icon-set calcext:icon-set-type="3TrafficLights1"><calcext:formatting-entry calcext:value="0" calcext:type="percent"/><calcext:formatting-entry calcext:value="3" calcext:type="number"/><calcext:formatting-entry calcext:value="5" calcext:type="number"/></calcext:icon-set></calcext:conditional-format>
<calcext:conditional-format calcext:target-range-address="Sheet1.D1:Sheet1.D6"><calcext:data-bar calcext:positive-color="#aa00aa" calcext:axis-color="#000000"><calcext:formatting-entry calcext:value="0" calcext:type="number"/><calcext:formatting-entry calcext:value="[.$F$1]" calcext:type="formula"/></calcext:data-bar></calcext:conditional-format>
<calcext:conditional-format calcext:target-range-address="Sheet1.G1:Sheet1.G6"><calcext:data-bar calcext:positive-color="#0088aa" calcext:axis-color="#000000"><calcext:formatting-entry calcext:value="0" calcext:type="number"/><calcext:formatting-entry calcext:value="6" calcext:type="number"/></calcext:data-bar></calcext:conditional-format>
</calcext:conditional-formats></table:table></office:spreadsheet></office:body></office:document>
"""


def _saved_fods(doc) -> str:
    fd, path = tempfile.mkstemp(suffix=".fods")
    os.close(fd)
    try:
        doc.storeToURL(Path(path).as_uri(), (create_property_value("FilterName", "OpenDocument Spreadsheet Flat XML"),))
        return Path(path).read_text(encoding="utf-8")
    finally:
        os.unlink(path)


def _conditional_format_xml(saved: str, range_token: str) -> str:
    blocks = re.findall(r"<calcext:conditional-format\b[^>]*>.*?</calcext:conditional-format>", saved, re.DOTALL)
    hits = [block for block in blocks if range_token in block.split(">", 1)[0]]
    assert len(hits) == 1, (range_token, hits)
    return hits[0]


def _all_conditional_format_xml(saved: str) -> list[str]:
    return sorted(re.findall(r"<calcext:conditional-format\b[^>]*>.*?</calcext:conditional-format>", saved, re.DOTALL))


def _apply_style_names(block: str) -> list[str]:
    return re.findall(r'apply-style-name="([^"]*)"', block)


def _cell_styles(sheet, col: int, row: int) -> list[str]:
    cf = sheet.getCellByPosition(col, row).getPropertyValue("ConditionalFormat")
    return [str(cf.getByIndex(i).getStyleName()) for i in range(cf.getCount())]


def _load_special_fods(ctx):
    fd, path = tempfile.mkstemp(suffix=".fods")
    os.write(fd, _SPECIAL_FODS.encode("utf-8"))
    os.close(fd)
    desktop = get_desktop(ctx)
    loaded = desktop.loadComponentFromURL(Path(path).as_uri(), "_blank", 0, (create_property_value("Hidden", True),))
    return loaded, path


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_add_keeps_data_bar_color_scale_icon_set_uno(ctx, doc):
    loaded, path = _load_special_fods(ctx)
    try:
        sheet = loaded.getSheets().getByIndex(0)
        saved_before = _saved_fods(loaded)
        before = {
            "A1:A6": _conditional_format_xml(saved_before, "A1:"),
            "B1:B6": _conditional_format_xml(saved_before, "B1:"),
            "C1:C6": _conditional_format_xml(saved_before, "C1:"),
            "D1:D6": _conditional_format_xml(saved_before, "D1:"),
        }
        assert 'max-length="80"' in before["A1:A6"]
        assert "3TrafficLights1" in before["C1:C6"]
        assert 'type="formula"' in before["D1:D6"]

        for range_name, token in (("A1:A6", "A1:"), ("B1:B6", "B1:"), ("C1:C6", "C1:"), ("D1:D6", "D1:")):
            res = _execute_calc_tool(
                loaded,
                ctx,
                "conditional_formatting_add",
                {"range": [range_name], "operator": "GREATER", "formula1": "1", "style": "Good"},
            )
            assert res.get("status") == "ok", res
            listed = _execute_calc_tool(loaded, ctx, "conditional_formatting_list", {"range": [range_name]})
            assert listed.get("count") == 1, listed
            loaded.getUndoManager().undo()
            assert _conditional_format_xml(_saved_fods(loaded), token) == before[range_name]

        res = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A1:A6"], "operator": "GREATER", "formula1": "4", "style": "Good"},
        )
        assert res.get("status") == "ok", res
        loaded.getUndoManager().undo()
        leak = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["E1:E2"], "operator": "LESS", "formula1": "2", "style": "Bad"},
        )
        assert leak.get("status") == "ok", leak
        assert _conditional_format_xml(_saved_fods(loaded), "A1:") == before["A1:A6"]
        e_formats = _touching_sheet_formats(sheet, "A1:A6")
        assert len(e_formats) == 1

        res = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["B3:B4"], "operator": "LESS", "formula1": "2", "style": "Bad"},
        )
        if lo_version_below(26, 8):
            assert res.get("status") == "ok", res
            assert "not added" in res.get("message", "")
            assert _conditional_format_xml(_saved_fods(loaded), "B1:") == before["B1:B6"]
        else:
            assert res.get("status") == "ok" and "message" not in res, res
            listed = _execute_calc_tool(loaded, ctx, "conditional_formatting_list", {"range": ["B3:B4"]})
            assert listed.get("count") == 1, listed
            loaded.getUndoManager().undo()
            assert _conditional_format_xml(_saved_fods(loaded), "B1:") == before["B1:B6"]

        assert _execute_calc_tool(loaded, ctx, "conditional_formatting_remove", {"range": ["A1:A3"]}).get("status") == "ok"
        first = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A1:A3"], "operator": "GREATER", "formula1": "1", "style": "Good"},
        )
        second = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A1:A3"], "operator": "GREATER", "formula1": "2", "style": "Bad"},
        )
        assert first.get("status") == "ok" and "message" not in first, first
        assert second.get("status") == "ok" and "message" not in second, second
        listed = _execute_calc_tool(loaded, ctx, "conditional_formatting_list", {"range": ["A1:A3"]})
        assert listed.get("count") == 2, listed

        loaded.getUndoManager().undo()
        loaded.getUndoManager().undo()
        loaded.getUndoManager().undo()
        res = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["C1:C6"], "operator": "GREATER", "formula1": "1", "style": "Good"},
        )
        assert res.get("status") == "ok", res
        removed = _execute_calc_tool(loaded, ctx, "conditional_formatting_remove", {"range": ["C1:C6"], "rule_index": 0})
        assert removed.get("status") == "error" and removed.get("code") == "INVALID_PARAM", removed
        assert "not removed" in removed.get("message", "")
        assert "3TrafficLights1" in _conditional_format_xml(_saved_fods(loaded), "C1:")
    finally:
        TestingFactory.close_doc(loaded)
        os.unlink(path)


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_keep_special_undo_neighbors_uno(ctx, doc):
    loaded, path = _load_special_fods(ctx)
    grammar_before = None
    try:
        sheet = loaded.getSheets().getByIndex(0)

        heading_plain = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["F1:F6"], "operator": "GREATER", "formula1": "1", "style": "Heading1"},
        )
        heading_bar = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A1:A6"], "operator": "GREATER", "formula1": "1", "style": "Heading1"},
        )
        assert heading_plain.get("status") == "ok", heading_plain
        assert heading_bar.get("status") == "ok", heading_bar
        saved_heading = _saved_fods(loaded)
        assert _apply_style_names(_conditional_format_xml(saved_heading, "A1:")) == _apply_style_names(
            _conditional_format_xml(saved_heading, "F1:")
        )
        loaded.getUndoManager().undo()
        loaded.getUndoManager().undo()

        icon_only = _execute_calc_tool(loaded, ctx, "conditional_formatting_remove", {"range": ["C1:C6"], "rule_index": 0})
        assert icon_only.get("status") == "error" and icon_only.get("code") == "INVALID_PARAM", icon_only
        assert "No conditional formats" in icon_only.get("message", "")

        if lo_version_below(26, 8):
            sheet.getCellRangeByName("A1:B2").setArrayFormula("=ROW(A1:B2)")
            array_add = _execute_calc_tool(
                loaded,
                ctx,
                "conditional_formatting_add",
                {"range": ["A1:A6"], "operator": "GREATER", "formula1": "1", "style": "Good"},
            )
            assert array_add.get("status") == "ok", array_add
            loaded.getUndoManager().undo()
            assert 'max-length="80"' in _saved_fods(loaded)
            return

        fmt_h = _create_sheet_format(loaded, sheet, "H4:H20", 0)
        entry_h = fmt_h.getByIndex(0)
        entry_h.setPropertyValue("Operator", 2)
        entry_h.setPropertyValue("Formula1", "1")
        entry_h.setPropertyValue("StyleName", "Good")
        neighbour_before = _all_conditional_format_xml(_saved_fods(loaded))
        neighbour = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["G1:H3"], "operator": "GREATER", "formula1": "100", "style": "Good"},
        )
        assert neighbour.get("status") == "ok" and "message" not in neighbour, neighbour
        loaded.getUndoManager().undo()
        assert _all_conditional_format_xml(_saved_fods(loaded)) == neighbour_before

        fmt_overlap = _create_sheet_format(loaded, sheet, "G5:G10", 0)
        entry_overlap = fmt_overlap.getByIndex(0)
        entry_overlap.setPropertyValue("Operator", 1)
        entry_overlap.setPropertyValue("Formula1", "9")
        entry_overlap.setPropertyValue("StyleName", "Bad")
        overlap_before = _all_conditional_format_xml(_saved_fods(loaded))
        overlap = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["G1:G3"], "operator": "GREATER", "formula1": "1", "style": "Good"},
        )
        assert overlap.get("status") == "ok" and "message" not in overlap, overlap
        loaded.getUndoManager().undo()
        assert _all_conditional_format_xml(_saved_fods(loaded)) == overlap_before

        first_wide = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["F1:G6"], "operator": "GREATER", "formula1": "1", "style": "Good"},
        )
        second_wide = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["F1:G6"], "operator": "GREATER", "formula1": "2", "style": "Bad"},
        )
        third_col = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["F1:F6"], "operator": "GREATER", "formula1": "3", "style": "Neutral"},
        )
        assert first_wide.get("status") == "ok" and "message" not in first_wide, first_wide
        assert second_wide.get("status") == "ok" and second_wide.get("rule_count") == 2, second_wide
        assert third_col.get("status") == "ok" and third_col.get("rule_count") == 3, third_col

        partial = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A1:A3"], "operator": "LESS", "formula1": "9", "style": "Warning"},
        )
        assert partial.get("status") == "ok", partial
        separate_remove = _execute_calc_tool(
            loaded, ctx, "conditional_formatting_remove", {"range": ["A1:A3"], "rule_index": 0}
        )
        assert separate_remove.get("status") == "error" and separate_remove.get("code") == "INVALID_PARAM", separate_remove
        assert "not removed" in separate_remove.get("message", "")
        loaded.getUndoManager().undo()

        assert _execute_calc_tool(loaded, ctx, "conditional_formatting_remove", {"range": ["A1:A3"]}).get("status") == "ok"
        cleared_add = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A2:A6"], "operator": "LESS", "formula1": "9", "style": "Good"},
        )
        assert cleared_add.get("status") == "ok" and "message" not in cleared_add, cleared_add
        assert "Good" in _cell_styles(sheet, 0, 1)
        assert "Good" in _cell_styles(sheet, 0, 2)

        sheets = loaded.getSheets()
        sheets.insertNewByName("S", sheets.getCount())
        sheets.getByName("S").getCellRangeByName("F1").setValue(4)
        grammar_access = calc_formula_grammar_access(ctx, False)
        grammar_raw = grammar_access.getPropertyValue("Grammar")
        # Unset Grammar is nillable and means Calc A1 (0).
        grammar_before = 0 if grammar_raw is None else int(grammar_raw)
        grammar_update = calc_formula_grammar_access(ctx, True)
        grammar_update.setPropertyValue("Grammar", 1)
        grammar_update.commitChanges()
        excel_add = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["B1:B6"], "operator": "FORMULA", "formula1": "B1>S.$F$1", "style": "Good"},
        )
        assert excel_add.get("status") == "ok", excel_add
        excel_xml = _conditional_format_xml(_saved_fods(loaded), "B1:")
        assert "S.$F$1" in excel_xml or "$S.$F$1" in excel_xml, excel_xml
        assert "formula-is" in excel_xml

        restore = calc_formula_grammar_access(ctx, True)
        restore.setPropertyValue("Grammar", grammar_before)
        restore.commitChanges()
        grammar_before = None

        sheet.getCellRangeByName("A1:B2").setArrayFormula("=ROW(A1:B2)")
        array_add = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A1:A6"], "operator": "GREATER", "formula1": "1", "style": "Good"},
        )
        assert array_add.get("status") == "ok", array_add
        loaded.getUndoManager().undo()
        assert 'max-length="80"' in _saved_fods(loaded)
    finally:
        if grammar_before is not None:
            restore = calc_formula_grammar_access(ctx, True)
            restore.setPropertyValue("Grammar", grammar_before)
            restore.commitChanges()
        TestingFactory.close_doc(loaded)
        os.unlink(path)


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_undo_keeps_earlier_rule_after_later_id_restore_uno(ctx, doc):
    if lo_version_below(26, 8):
        return
    loaded, path = _load_special_fods(ctx)
    try:
        sheet = loaded.getSheets().getByIndex(0)
        # The H rule must exist before the F1:G6 adds so Undo can renumber a
        # format whose ID sits above the snapshot box.
        fmt_h = _create_sheet_format(loaded, sheet, "H4:H20", 0)
        entry_h = fmt_h.getByIndex(0)
        entry_h.setPropertyValue("Operator", 2)
        entry_h.setPropertyValue("Formula1", "1")
        entry_h.setPropertyValue("StyleName", "Good")
        first = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["F1:G6"], "operator": "GREATER", "formula1": "1", "style": "Good"},
        )
        second = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["F1:G6"], "operator": "GREATER", "formula1": "2", "style": "Bad"},
        )
        assert first.get("status") == "ok" and "message" not in first, first
        assert second.get("status") == "ok" and "message" not in second, second
        loaded.getUndoManager().undo()
        listed = _execute_calc_tool(loaded, ctx, "conditional_formatting_list", {"range": ["F1"]})
        assert listed.get("count") == 1, listed
        assert listed["rules"][0].get("formula1") == "1", listed
        third = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["F1:F6"], "operator": "GREATER", "formula1": "3", "style": "Neutral"},
        )
        assert third.get("status") == "ok" and "message" not in third, third
        listed_after = _execute_calc_tool(loaded, ctx, "conditional_formatting_list", {"range": ["F1"]})
        formulas = [rule.get("formula1") for rule in listed_after.get("rules", [])]
        assert listed_after.get("count") == 2, listed_after
        assert formulas == ["1", "3"], listed_after
    finally:
        TestingFactory.close_doc(loaded)
        os.unlink(path)


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_list_omitted_range_and_unreadable_formulas_uno(ctx, doc):
    """No-range list finds rules on blank cells with per-range indices; unreadable formulas are refused."""
    doc.getSheets().insertNewByName("Bob's list", 1)
    cell_styles = doc.getStyleFamilies().getByName("CellStyles")

    bad_f1 = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A3"], "operator": "FORMULA", "formula1": "='Bob's list'!A1>2", "bg_color": "#FF0000"},
    )
    assert bad_f1.get("status") == "error" and bad_f1.get("code") == "INVALID_PARAM", bad_f1

    bad_f2 = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A1:A3"], "operator": "BETWEEN", "formula1": "1", "formula2": "='Bob's list'!A1", "bg_color": "#00FF00"},
    )
    assert bad_f2.get("status") == "error" and bad_f2.get("code") == "INVALID_PARAM", bad_f2
    assert not any(str(name).startswith("WA CF") for name in cell_styles.getElementNames())

    good_doubled = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["C3:D6"], "operator": "FORMULA", "formula1": "='Bob''s list'!A1>2", "style": "Good"},
    )
    assert good_doubled.get("status") == "ok", good_doubled

    second = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["F1:F5"], "operator": "GREATER", "formula1": "5", "style": "Bad"},
    )
    assert second.get("status") == "ok", second

    listed = _execute_calc_tool(doc, ctx, "conditional_formatting_list", {})
    assert listed.get("status") == "ok", listed
    by_range = {(r.get("range"), r.get("index")): r for r in listed.get("rules", [])}
    assert ("C3:D6", 0) in by_range, listed
    assert ("F1:F5", 0) in by_range, listed

    removed = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_remove",
        {"range": ["F1:F5"], "rule_index": by_range[("F1:F5", 0)]["index"]},
    )
    assert removed.get("status") == "ok", removed


@native_test
@with_native_doc("calc", reuse=False)
def test_conditional_formatting_add_after_partial_clear_covers_cleared_cells_uno(ctx, doc):
    if lo_version_below(26, 8):
        return
    loaded, path = _load_special_fods(ctx)
    try:
        sheet = loaded.getSheets().getByIndex(0)
        first = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A1:A8"], "operator": "GREATER", "formula1": "99", "style": "Bad"},
        )
        assert first.get("status") == "ok" and "message" not in first, first
        assert _execute_calc_tool(loaded, ctx, "conditional_formatting_remove", {"range": ["A1:A3"]}).get("status") == "ok"
        second = _execute_calc_tool(
            loaded,
            ctx,
            "conditional_formatting_add",
            {"range": ["A2:A8"], "operator": "GREATER", "formula1": "50", "style": "Good"},
        )
        assert second.get("status") == "ok" and "message" not in second, second
        assert "Good" in _cell_styles(sheet, 0, 1)
        assert "Good" in _cell_styles(sheet, 0, 2)
    finally:
        TestingFactory.close_doc(loaded)
        os.unlink(path)


@native_test
def test_formula_to_native_quotes_apostrophe_sheet_names_uno(ctx):
    grammar_raw = calc_formula_grammar_access(ctx, False).getPropertyValue("Grammar")
    grammar_before = 0 if grammar_raw is None else int(grammar_raw)
    desktop = get_desktop(ctx)
    try:
        for code, expected in (
            (0, "$'Bob''s'.A1>1"),
            (1, "'Bob''s'!A1>1"),
            (2, "'Bob''s'!RC>1"),
        ):
            upd = calc_formula_grammar_access(ctx, True)
            upd.setPropertyValue("Grammar", code)
            upd.commitChanges()
            doc = desktop.loadComponentFromURL(
                "private:factory/scalc", "_blank", 0, (create_property_value("Hidden", True),)
            )
            try:
                sheets = doc.getSheets()
                sheets.getByIndex(0).setName("Bob's")
                sheets.insertNewByName("Sheet2", 1)
                got = _formula_to_native(doc, "$'Bob''s'.A1>1", make_cell_address(1, 0, 0))
                assert got == expected, (code, got, expected)
            finally:
                TestingFactory.close_doc(doc)
    finally:
        restore = calc_formula_grammar_access(ctx, True)
        restore.setPropertyValue("Grammar", grammar_before)
        restore.commitChanges()
