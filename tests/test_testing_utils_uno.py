# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the pooled document wipe in tests/testing_utils.py."""

from __future__ import annotations

from com.sun.star.awt import Size
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AT_PAGE

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, execute_calc_tool

_USER_STYLE = "WipeCheckUserStyle"


def _dirty_writer_doc(doc) -> None:
    """Leave the body, styles, page header and change tracking in a state tests commonly leave."""
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "first paragraph", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(2, 2)
    text.insertTextContent(cur, table, False)
    table.getCellByName("A1").setString("cell")
    cur.gotoEnd(False)
    text.insertString(cur, "after table", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    doc.setPropertyValue("RecordChanges", True)
    text.insertString(cur, "tracked insertion", False)
    cur.gotoStartOfParagraph(True)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
    cur.setPropertyValue("CharStyleName", "Emphasis")
    cur.setPropertyValue("CharWeight", 150.0)
    cur.setPropertyValue("CharStrikeout", 1)
    # An untracked table of contents built from the outline: its entries sit in sections that
    # deleting the body empties and the wipe then removes.
    doc.setPropertyValue("RecordChanges", False)
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    toc = doc.createInstance("com.sun.star.text.ContentIndex")
    toc.setPropertyValue("CreateFromOutline", True)
    text.insertTextContent(cur, toc, False)
    toc.update()
    doc.setPropertyValue("RecordChanges", True)

    families = doc.getStyleFamilies()
    page = families.getByName("PageStyles").getByName("Standard")
    for region in ("Header", "Footer"):
        page.setPropertyValue(f"{region}IsOn", True)
        page.setPropertyValue("FirstIsShared", False)
        for text_prop in (f"{region}Text", f"{region}TextFirst"):
            region_text = page.getPropertyValue(text_prop)
            region_text.setString("leftover")
            region_cur = region_text.createTextCursor()
            region_cur.setPropertyValue("ParaStyleName", "Heading 1")
            region_cur.setPropertyValue("ParaLeftMargin", 1000)

    para_styles = families.getByName("ParagraphStyles")
    para_styles.insertByName(_USER_STYLE, doc.createInstance("com.sun.star.style.ParagraphStyle"))
    para_styles.getByName("Standard").setPropertyValue("CharWeight", 150.0)
    # A marked draw shape leaves Writer in the draw shell; wiping the text does not leave it.
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(2000, 2000))
    doc.getDrawPage().add(shape)
    shape.setPropertyValue("AnchorType", AT_PAGE)
    doc.getCurrentController().select(shape)
    # Reading the selection applies a pending shell change at once, so the wipe
    # always starts from the draw shell this shape selection is meant to leave.
    sel = doc.getCurrentController().getSelection()
    assert sel.supportsService("com.sun.star.drawing.ShapeCollection")
    assert sel.getCount() == 1


@native_test
def test_pooled_writer_wipe_leaves_next_document_clean(ctx):
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        _dirty_writer_doc(doc)
        wipe_cur = doc.getText().createTextCursor()
        wipe_cur.gotoStart(False)
        wipe_cur.setPropertyValue("PageDescName", "Standard")
        wipe_cur.setPropertyValue("PageNumberOffset", 2)

    with TestingFactory.native_doc(ctx, doc_type="writer") as reused:
        # A wipe that leaves the pool dirty makes native_doc close it and open a new document.
        assert reused is doc
        assert reused.getText().getString() == ""
        assert not reused.getDocumentIndexes().hasElements()
        assert not reused.getTextSections().hasElements()
        assert not reused.getTextTables().hasElements()
        assert not reused.getRedlines().createEnumeration().hasMoreElements()
        assert reused.getPropertyValue("RecordChanges") is False
        assert reused.getDrawPage().getCount() == 0
        # gotoEnd raises "no text selection" if the wipe left the draw shell in place.
        reused.getCurrentController().getViewCursor().gotoEnd(False)

        cur = reused.getText().createTextCursor()
        cur.gotoStart(False)
        assert cur.getPropertyValue("PageNumberOffset") is None
        assert cur.getPropertyValue("ParaStyleName") == "Standard"
        assert cur.getPropertyValue("NumberingStyleName") == ""
        assert cur.getPropertyValue("CharStyleName") == ""
        assert cur.getPropertyValue("CharWeight") == 100.0
        assert cur.getPropertyValue("CharStrikeout") == 0

        families = reused.getStyleFamilies()
        page = families.getByName("PageStyles").getByName("Standard")
        assert page.getPropertyValues(("HeaderIsOn", "FooterIsOn")) == (False, False)
        for region in ("Header", "Footer"):
            page.setPropertyValue(f"{region}IsOn", True)
        assert page.getPropertyValue("FirstIsShared") is True
        # While the first page is shared, HeaderTextFirst returns the main header text.
        page.setPropertyValue("FirstIsShared", False)
        for region in ("Header", "Footer"):
            for text_prop in (f"{region}Text", f"{region}TextFirst"):
                region_text = page.getPropertyValue(text_prop)
                assert region_text.getString() == ""
                region_cur = region_text.createTextCursor()
                assert region_cur.getPropertyValue("ParaStyleName") == region
                assert region_cur.getPropertyValue("ParaLeftMargin") == 0
        para_styles = families.getByName("ParagraphStyles")
        assert not para_styles.hasByName(_USER_STYLE)
        assert para_styles.getByName("Standard").getPropertyValue("CharWeight") == 100.0


@native_test
def test_pooled_calc_wipe_drops_pivot_tables(ctx):
    with TestingFactory.native_doc(ctx, doc_type="calc") as doc:
        sn = doc.getSheets().getByIndex(0).getName()
        res_write = execute_calc_tool(
            doc,
            ctx,
            "write_range",
            {
                "range": "A1:B4",
                "values": [
                    ["Month", "Sales"],
                    ["Jan", "100"],
                    ["Feb", "150"],
                    ["Mar", "200"],
                ],
            },
        )
        assert res_write.get("status") == "ok", f"write_range failed: {res_write}"
        res_pivot = execute_calc_tool(
            doc,
            ctx,
            "pivot_table_create",
            {
                "name": "WA_WipePivot",
                "source_range": "A1:B4",
                "source_sheet": sn,
                "destination_sheet": sn,
                "destination_cell": "D1",
                "row_fields": ["Month"],
                "column_fields": [],
                "data_fields": ["Sales"],
                "page_fields": [],
            },
        )
        assert res_pivot.get("status") == "ok", f"pivot_table_create failed: {res_pivot}"

    with TestingFactory.native_doc(ctx, doc_type="calc") as reused:
        assert reused is doc
        sheets = reused.getSheets()
        for i in range(sheets.getCount()):
            assert sheets.getByIndex(i).getDataPilotTables().getElementNames() == ()


@native_test
def test_pooled_calc_wipe_shows_filtered_and_hidden_cells(ctx):
    with TestingFactory.native_doc(ctx, doc_type="calc") as doc:
        sheet = doc.getSheets().getByIndex(0)
        sheet.getCellRangeByName("A1:A3").setDataArray((("n",), (1.0,), (2.0,)))
        criteria = [{"field": 0, "operator": "EQUAL", "value": "none"}]
        res = execute_calc_tool(doc, ctx, "sheet_apply_filter", {"range": ["A1:A3"], "criteria": criteria})
        assert res["status"] == "ok", res
        assert sheet.getRows().getByIndex(1).IsFiltered
        sheet.getColumns().getByIndex(1).IsVisible = False

    with TestingFactory.native_doc(ctx, doc_type="calc") as reused:
        assert reused is doc
        sheet = reused.getSheets().getByIndex(0)
        assert not sheet.getRows().getByIndex(1).IsFiltered
        assert sheet.getColumns().getByIndex(1).IsVisible
        controller = reused.getCurrentController()
        controller.select(sheet.getCellRangeByName("A1:C3"))
        assert controller.getSelection().getRangeAddress().EndRow == 2


@native_test
def test_pooled_calc_wipe_clears_conditional_format_outside_used_area(ctx):
    """A rule on an empty cell sits outside the used area and must not survive reuse."""
    with TestingFactory.native_doc(ctx, doc_type="calc") as doc:
        sheet = doc.getSheets().getByIndex(0)
        sheet.getCellByPosition(0, 0).setValue(1)
        added = execute_calc_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {"range": ["Sheet1.Z20"], "operator": "GREATER", "formula1": "0", "style": "Result"},
        )
        assert added.get("status") == "ok", added

    with TestingFactory.native_doc(ctx, doc_type="calc") as reused:
        assert reused is doc
        sheet = reused.getSheets().getByIndex(0)
        leftover = [
            (int(addr.StartColumn), int(addr.StartRow), int(addr.EndColumn), int(addr.EndRow))
            for fmt in sheet.ConditionalFormats.getConditionalFormats()
            for addr in fmt.getPropertyValue("Range").getRangeAddresses()
        ]
        assert leftover == [], leftover
        assert sheet.getCellRangeByName("Z20").getPropertyState("ConditionalFormat").value == "DEFAULT_VALUE"
