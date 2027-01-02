# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO coverage for nested Writer text-table relationships."""
import base64
import contextlib
import os
import tempfile
import zipfile

import uno  # noqa: F401
import unohelper
from com.sun.star.util import XRefreshListener

from plugin.doc.compound_undo import undo_titles
from plugin.doc.text_helpers import iter_elements, normalize_linebreaks
from plugin.doc.visual_helpers import flush_writer_layout
from plugin.framework import config
from plugin.framework.uno_context import create_property_value, enum_has_more, uno_any
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, pinned_writer_tool_context, TestingFactory, with_native_doc
from plugin.writer import review_authors, write_report
from plugin.writer.record_changes import is_recording_changes
from plugin.writer.replace_refusals import OWN_FORMAT_CHANGE_WARNING
from plugin.writer.specialized.tables import (
    ManageTableStructure,
    TableDelete,
    TableGetCells,
    TableInsert,
    TableList,
    TableMergeCells,
    TableSetCell,
    TableSplitCell,
)
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from plugin.writer.table_nesting import host_paragraphs
from tests.writer.doc_builders import (
    accept_all_changes,
    body_paragraphs,
    insert_form_field,
    insert_named_table,
    list_redline_types,
    list_redlines,
    load_word_docx,
    merged_portions,
    recording_as,
    reject_all_changes,
    reloaded_as,
    reloaded_as_docx,
    strike_substring,
    word_field,
    word_run,
)
from com.sun.star.awt.FontSlant import ITALIC
from com.sun.star.lang import Locale
from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.text.ControlCharacter import LINE_BREAK, PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_PARAGRAPH
from com.sun.star.util.NumberFormat import PERCENT


@native_test
@with_native_doc("writer")
def test_table_get_cells_reads_tracked_row_anchor_as_empty_uno(ctx, doc):
    """A row inserted while recording holds U+200D in its first cell, which reads as "".

    Clearing that cell is a no-op that keeps the anchor LibreOffice tracks the row by, and
    the anchor stays after the row's insertion is accepted.
    """
    doc.getText().setString("")
    tbl = insert_named_table(doc, "AnchorRow", 2, 2, {"A1": "a1", "B1": "b1", "A2": "a2", "B2": "b2"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ManageTableStructure().execute(tool_ctx, action="insert", axis="row", name="AnchorRow", index=1)
        assert res["status"] == "ok", res
        assert tbl.getCellByName("A2").getString() == "\u200d"
        cells = TableGetCells().execute(tool_ctx, name="AnchorRow")["cells"]
        assert (cells["A2"], cells["B2"], cells["A3"]) == ("", "", "a2"), cells

        redlines = doc.getRedlines().getCount()
        cleared = TableSetCell().execute(tool_ctx, name="AnchorRow", cell="A2", text="")
        assert (cleared["status"], cleared["old_text"]) == ("ok", ""), cleared
        assert tbl.getCellByName("A2").getString() == "\u200d"
        assert doc.getRedlines().getCount() == redlines

        accept_all_changes(doc, ctx)
        assert tbl.getCellByName("A2").getString() == "\u200d"
    finally:
        doc.setPropertyValue("RecordChanges", False)
        reject_all_changes(doc, ctx)


@native_test
@with_native_doc("writer")
def test_table_get_cells_reports_nested_parent_relation_uno(ctx, doc):
    """A nested table reports its direct parent table/cell; a top-level table does not."""
    outer = insert_named_table(doc, "FixtureOuter", 2, 2, {"A1": "OUTER_ALPHA"})

    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(2, 2)
    host = outer.getCellByName("B2")
    host.insertTextContent(host.getStart(), nested, False)
    nested.setName("FixtureNested")
    nested.getCellByName("A1").setString("NESTED_ALPHA")
    nested.getCellByName("B2").setString("NESTED_OMEGA")

    insert_named_table(doc, "FixtureStandalone", 1, 2, {"A1": "STANDALONE_ALPHA"})

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    nested_res = TableGetCells().execute(tool_ctx, name="FixtureNested")
    assert nested_res.get("status") == "ok", nested_res
    assert "matrix" not in nested_res
    assert nested_res["cells"]["A1"] == "NESTED_ALPHA"
    assert nested_res["cells"]["B2"] == "NESTED_OMEGA"
    assert nested_res["nesting"] == {
        "is_nested": True,
        "parent_table": "FixtureOuter",
        "parent_cell": "B2",
    }
    assert nested_res["nested_in_cells"] == {}

    standalone_res = TableGetCells().execute(tool_ctx, name="FixtureStandalone")
    assert standalone_res.get("status") == "ok", standalone_res
    assert standalone_res["cells"]["A1"] == "STANDALONE_ALPHA"
    assert "matrix" not in standalone_res
    assert standalone_res["nesting"] == {
        "is_nested": False,
        "parent_table": None,
        "parent_cell": None,
    }

    outer_res = TableGetCells().execute(tool_ctx, name="FixtureOuter")
    assert outer_res.get("status") == "ok", outer_res
    assert outer_res["nesting"] == {
        "is_nested": False,
        "parent_table": None,
        "parent_cell": None,
    }
    assert outer_res["nested_in_cells"] == {"B2": ["FixtureNested"]}
    # Host slot is host paragraphs only — not NESTED_ALPHA concatenated in.
    assert "NESTED_ALPHA" not in (outer_res["cells"].get("B2") or "")
    assert "matrix" not in outer_res

    listed = TableList().execute(tool_ctx)
    assert listed.get("status") == "ok", listed
    by = {t["name"]: t for t in listed["tables"]}
    assert by["FixtureNested"]["nesting"] == nested_res["nesting"]
    assert by["FixtureOuter"]["nested_in_cells"] == outer_res["nested_in_cells"]
    assert by["FixtureStandalone"]["nesting"]["is_nested"] is False

    wipe = TableSetCell().execute(tool_ctx, name="FixtureOuter", cell="B2", text="HOST_CAPTION")
    assert wipe.get("status") == "ok", wipe
    assert nested.getName() == "FixtureNested"
    assert nested.getCellByName("A1").getString() == "NESTED_ALPHA"

    del_row = ManageTableStructure().execute(
        tool_ctx, action="delete", axis="row", name="FixtureOuter", index=1
    )
    assert del_row.get("status") == "error" and "FixtureNested" in del_row.get("message", ""), del_row
    assert outer.getRows().getCount() == 2


@native_test
@with_native_doc("writer")
def test_table_insert_parent_cell_nests_and_table_delete_removes_uno(ctx, doc):
    """table_insert(parent, cell) nests; table_delete removes nested and top-level tables."""
    insert_named_table(doc, "InsertOuter", 2, 2, {"A1": "KEEP_HOST"})

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    nested = TableInsert().execute(
        tool_ctx, rows=2, columns=2, parent="InsertOuter", cell="B2",
        data=[["N1", "N2"], ["N3", "N4"]],
    )
    assert nested.get("status") == "ok", nested
    nested_name = nested["table_name"]
    assert nested_name
    assert nested["nesting"] == {
        "is_nested": True,
        "parent_table": "InsertOuter",
        "parent_cell": "B2",
    }
    assert doc.getTextTables().hasByName(nested_name)
    listed = TableList().execute(tool_ctx)
    by = {t["name"]: t for t in listed["tables"]}
    assert by[nested_name]["nesting"] == nested["nesting"]
    assert by["InsertOuter"]["nested_in_cells"] == {"B2": [nested_name]}
    cells = TableGetCells().execute(tool_ctx, name=nested_name)
    assert cells["cells"]["A1"] == "N1" and cells["cells"]["B2"] == "N4"
    assert "matrix" not in cells

    deleted = TableDelete().execute(tool_ctx, name=nested_name)
    assert deleted.get("status") == "ok", deleted
    assert not doc.getTextTables().hasByName(nested_name)
    assert doc.getTextTables().hasByName("InsertOuter")
    after = TableList().execute(tool_ctx)
    after_by = {t["name"]: t for t in after["tables"]}
    assert after_by["InsertOuter"]["nested_in_cells"] == {}
    # Host cell is writable again once the nested table is gone.
    set_host = TableSetCell().execute(tool_ctx, name="InsertOuter", cell="B2", text="host-again")
    assert set_host.get("status") == "ok", set_host

    top = TableInsert().execute(tool_ctx, rows=1, columns=2)
    assert top.get("status") == "ok", top
    top_name = top["table_name"]
    assert top["nesting"]["is_nested"] is False
    assert doc.getTextTables().hasByName(top_name)
    gone = TableDelete().execute(tool_ctx, name=top_name)
    assert gone.get("status") == "ok", gone
    assert not doc.getTextTables().hasByName(top_name)
    assert doc.getTextTables().hasByName("InsertOuter")


@native_test
@with_native_doc("writer")
def test_table_set_cell_host_keeps_nested_table_uno(ctx, doc):
    """table_set_cell on a host cell rewrites the caption and leaves the nested table."""
    outer = insert_named_table(doc, "HostOuter", 2, 2)
    host = outer.getCellByName("B2")
    host.setString("OLD_CAPTION")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    host.insertTextContent(host.getEnd(), nested, False)
    nested.setName("HostNested")
    nested.getCellByName("A1").setString("INNER")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_host = TableSetCell().execute(
        tool_ctx, name="HostOuter", cell="B2", text="NEW_CAPTION"
    )
    assert set_host.get("status") == "ok", set_host
    assert doc.getTextTables().hasByName("HostNested")
    assert nested.getCellByName("A1").getString() == "INNER"
    cells = TableGetCells().execute(tool_ctx, name="HostOuter")
    assert cells["cells"]["B2"] == "NEW_CAPTION"
    assert "matrix" not in cells
    assert cells["nested_in_cells"] == {"B2": ["HostNested"]}


@native_test
@with_native_doc("writer")
def test_table_set_cell_host_crlf_single_linebreak_uno(ctx, doc):
    """CRLF in table_set_cell on a nested-table host cell writes one line break, not two."""
    outer = insert_named_table(doc, "HostCrlfOuter", 2, 2)
    host = outer.getCellByName("B2")
    host.setString("OLD_CAPTION")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    host.insertTextContent(host.getEnd(), nested, False)
    nested.setName("HostCrlfNested")
    nested.getCellByName("A1").setString("INNER")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = TableSetCell().execute(
        tool_ctx, name="HostCrlfOuter", cell="B2", text="L1\r\nL2"
    )
    assert res.get("status") == "ok", res
    assert doc.getTextTables().hasByName("HostCrlfNested")
    assert nested.getCellByName("A1").getString() == "INNER"
    cells = TableGetCells().execute(tool_ctx, name="HostCrlfOuter")
    assert cells["cells"]["B2"] == "L1\nL2", repr(cells["cells"]["B2"])


@native_test
@with_native_doc("writer")
def test_table_in_frame_not_in_cell_xtext_is_not_hosted_uno(ctx, doc):
    """A TextFrame inserted into a cell is not in that cell's XText (probed).

    The frame is anchored to the cell, but the cell enum is Paragraph only
    and portions have TextFrame=None. table_list therefore does not nest it.
    table_set_cell replaces the cell's text in place, so the anchored frame
    and the table inside it stay intact. In-cell frames that *do* appear as
    as-character portions are covered by the unit walk.
    """
    outer = insert_named_table(doc, "FrameOuter", 2, 2)
    host = outer.getCellByName("B2")
    frame = doc.createInstance("com.sun.star.text.TextFrame")

    frame.setPropertyValue("AnchorType", AS_CHARACTER)
    frame.setPropertyValue("Width", 5000)
    frame.setPropertyValue("Height", 3000)
    host.insertTextContent(host.getEnd(), frame, False)
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    frame.getText().insertTextContent(frame.getText().getEnd(), inner, False)
    inner.setName("FrameNested")
    inner.getCellByName("A1").setString("FRAMED")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    listed = TableList().execute(tool_ctx)
    assert listed.get("status") == "ok", listed
    by = {t["name"]: t for t in listed["tables"]}
    assert by["FrameNested"]["nesting"]["is_nested"] is False
    assert by["FrameOuter"]["nested_in_cells"] == {}
    wipe = TableSetCell().execute(tool_ctx, name="FrameOuter", cell="B2", text="wipe")
    assert wipe.get("status") == "ok", wipe
    assert doc.getTextTables().hasByName("FrameNested")
    assert doc.getTextFrames().getCount() == 1
    assert TableGetCells().execute(tool_ctx, name="FrameOuter")["cells"]["B2"] == "wipe"


def _merge_a1_d1(table):
    """Merge the first row into one banner cell (discussion #821 fixture)."""
    cursor = table.createCursorByCellName("A1")
    cursor.gotoCellByName("D1", True)
    cursor.mergeRange()


@native_test
@with_native_doc("writer")
def test_table_get_cells_merged_banner_reports_d2_uno(ctx, doc):
    """5×4 + merge A1:D1: getColumns() is 1, but D2 is a real cell (discussion #821)."""
    table = insert_named_table(doc, "MergedBanner", 5, 4, {"A1": "Title"})
    _merge_a1_d1(table)
    table.getCellByName("D2").setString("Telèfon responsable")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    listed = TableList().execute(tool_ctx)
    assert listed.get("status") == "ok", listed
    by = {t["name"]: t for t in listed["tables"]}
    entry = by["MergedBanner"]
    # Hypothesis (verified): getColumns() is SwXTableColumns::getCount — first-row
    # box count — so a merged banner reports cols=1 while getRows() stays 5.
    assert entry["rows"] == 5
    assert entry["cols"] == 1
    assert entry["cell_count"] == 17

    cells = TableGetCells().execute(tool_ctx, name="MergedBanner")
    assert cells.get("status") == "ok", cells
    assert cells["rows"] == 5 and cells["cols"] == 1
    assert "matrix" not in cells
    assert cells["cells"]["D2"] == "Telèfon responsable"
    assert "B1" not in cells["cells"]
    assert "B1" not in cells["cell_names"]
    assert "D2" in cells["cell_names"]

    one = TableGetCells().execute(tool_ctx, name="MergedBanner", cell="D2")
    assert one.get("status") == "ok", one
    assert one["cell"] == "D2"
    assert one["cells"]["D2"] == "Telèfon responsable"
    assert one["cell_names"] == ["D2"]
    assert "matrix" not in one


@native_test
@with_native_doc("writer")
def test_delete_row_refuses_nested_table_in_merged_d2_uno(ctx, doc):
    """Nest in D2 after A1:D1 merge; delete that row must name the child."""
    outer = insert_named_table(doc, "MergedHost", 5, 4)
    _merge_a1_d1(outer)
    host = outer.getCellByName("D2")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    host.insertTextContent(host.getEnd(), nested, False)
    nested.setName("MergedChild")
    nested.getCellByName("A1").setString("INNER")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    del_row = ManageTableStructure().execute(
        tool_ctx, action="delete", axis="row", name="MergedHost", index=1
    )
    assert del_row.get("status") == "error" and "MergedChild" in del_row.get("message", ""), del_row
    assert outer.getRows().getCount() == 5
    assert doc.getTextTables().hasByName("MergedChild")


@native_test
@with_native_doc("writer")
def test_table_merge_cells_joins_text_renumbers_and_undoes_uno(ctx, doc):
    """Merge B2:A1 (lower case, reversed) joins text, renumbers C1 -> B1, and undoes in one step."""
    table = insert_named_table(doc, "MergeGrid", 3, 3)
    for cell_name in table.getCellNames():
        table.getCellByName(cell_name).setString("v" + cell_name)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    merged = TableMergeCells().execute(tool_ctx, name="MergeGrid", cell_range="b2:a1")
    assert merged.get("status") == "ok", merged
    assert merged["merged_cell"] == "A1"

    cells = TableGetCells().execute(tool_ctx, name="MergeGrid")
    assert cells.get("status") == "ok", cells
    assert cells["cells"]["A1"] == "vA1\nvB1\nvA2\nvB2"
    assert cells["cells"]["B1"] == "vC1"
    expected_names = ["A1", "B1", "B2", "A3", "B3", "C3"]
    assert cells["cell_names"] == expected_names
    assert merged["cell_names"] == expected_names

    doc.getUndoManager().undo()
    restored = TableGetCells().execute(tool_ctx, name="MergeGrid")
    assert restored.get("status") == "ok", restored
    assert len(restored["cell_names"]) == 9


@native_test
@with_native_doc("writer")
def test_table_merge_cells_keeps_nested_table_uno(ctx, doc):
    """Merging across a host cell preserves the nested table; splitting keeps it in the first cell."""
    outer = insert_named_table(doc, "Outer", 2, 2)
    host = outer.getCellByName("B2")
    host.setString("host")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    host.insertTextContent(host.getEnd(), inner, False)
    inner.setName("Inner")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    merged = TableMergeCells().execute(tool_ctx, name="Outer", cell_range="A1:B2")
    assert merged.get("status") == "ok", merged
    listed = TableList().execute(tool_ctx)
    assert any(t["name"] == "Inner" for t in listed["tables"])
    after_merge = TableGetCells().execute(tool_ctx, name="Outer")
    assert after_merge["nested_in_cells"] == {"A1": ["Inner"]}

    split_res = TableSplitCell().execute(tool_ctx, name="Outer", cell="A1", direction="columns", parts=2)
    assert split_res.get("status") == "ok", split_res
    after_split = TableGetCells().execute(tool_ctx, name="Outer")
    assert after_split["nested_in_cells"] == {"A1": ["Inner"]}
    assert after_split["cells"]["B1"] == ""


@native_test
@with_native_doc("writer")
def test_table_split_cell_rows_and_unmerge_uno(ctx, doc):
    """Split into rows stacks empty cells; splitting a merged cell restores the split names."""
    t1 = insert_named_table(doc, "SplitRows", 2, 2)
    for cell_name in t1.getCellNames():
        t1.getCellByName(cell_name).setString("v" + cell_name)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    split_res = TableSplitCell().execute(tool_ctx, name="SplitRows", cell="A1", direction="rows", parts=3)
    assert split_res.get("status") == "ok", split_res
    assert split_res["rows"] == 4
    assert split_res["cell_names"] == ["A1", "B1", "A2", "A3", "A4", "B4"]
    cells = TableGetCells().execute(tool_ctx, name="SplitRows")
    assert cells["cells"]["A1"] == "vA1"
    assert cells["cells"]["A2"] == ""
    assert cells["cells"]["A4"] == "vA2"

    insert_named_table(doc, "Unmerge", 3, 2)
    merged = TableMergeCells().execute(tool_ctx, name="Unmerge", cell_range="A2:A3")
    assert merged.get("status") == "ok", merged
    assert merged["merged_cell"] == "A2"
    unmerged = TableSplitCell().execute(tool_ctx, name="Unmerge", cell="A2", direction="rows", parts=2)
    assert unmerged.get("status") == "ok", unmerged
    assert len(unmerged["cell_names"]) == 6
    cells2 = TableGetCells().execute(tool_ctx, name="Unmerge")
    assert cells2["cells"]["A3"] == ""


@native_test
@with_native_doc("writer", reuse=False)
def test_manage_table_structure_delete_tracked_variants_uno(ctx, doc):
    """Row and column deletes while recording are tracked across full, empty, mixed, and colspan tables."""
    from plugin.framework.config import get_config, save

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()

    for case_idx, (axis, cells_init, idx) in enumerate([
        ("row", {"A1": "r0a", "B1": "r0b", "A2": "r1a", "B2": "r1b"}, 0),
        ("row", {"A1": "r0a", "B1": "r0b"}, 1),  # empty row
        ("row", {"A1": "r0a", "A2": "r1a"}, 0),  # mixed (col B empty)
        ("column", {"A1": "c0r0", "B1": "c1r0", "A2": "c0r1", "B2": "c1r1"}, 1),
        ("column", {"A1": "c0r0", "A2": "c0r1"}, 1),  # empty col
    ]):
        doc.getText().setString("")
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(2, 2)
        text.insertTextContent(text.getEnd(), tbl, False)
        tbl.setName(f"Band{case_idx}")
        for k, v in cells_init.items():
            tbl.getCellByName(k).setString(v)

        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ManageTableStructure().execute(
                tool_ctx, action="delete", axis=axis, name=f"Band{case_idx}", index=idx
            )
            assert res["status"] == "ok", (axis, idx, res)
            assert res["tracked"] is True and res["pending_review"] is True
            assert doc.getRedlines().getCount() > 0

            reject_all_changes(doc, ctx)
            assert doc.getRedlines().getCount() == 0
            assert tbl.getRows().getCount() == 2 and tbl.getColumns().getCount() == 2
            for k, v in cells_init.items():
                assert tbl.getCellByName(k).getString() == v

            res2 = ManageTableStructure().execute(
                tool_ctx, action="delete", axis=axis, name=f"Band{case_idx}", index=idx
            )
            assert res2["status"] == "ok", res2
            accept_all_changes(doc, ctx)
            assert doc.getRedlines().getCount() == 0
            if axis == "row":
                assert tbl.getRows().getCount() == 1
            else:
                assert tbl.getColumns().getCount() == 1
        finally:
            doc.setPropertyValue("RecordChanges", False)

    # Colspan column delete
    doc.getText().setString("")
    colspan_tbl = insert_named_table(doc, "ColspanTbl", 2, 3)
    for n in colspan_tbl.getCellNames():
        colspan_tbl.getCellByName(n).setString(n)
    TableMergeCells().execute(tool_ctx, name="ColspanTbl", cell_range="A1:B1")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res_cs = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="column", name="ColspanTbl", index=0
        )
        assert res_cs["status"] == "error", res_cs
        assert res_cs["code"] == "COLUMN_HAS_SPANNING_CELL", res_cs
        assert colspan_tbl.getColumns().getCount() == 2
        assert len(colspan_tbl.getCellNames()) == 5
        assert normalize_linebreaks(colspan_tbl.getCellByName("A1").getString()) == "A1\nB1"
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Re-deleting an already marked row with a two-paragraph cell must succeed

    doc.getText().setString("")
    two_para_tbl = insert_named_table(doc, "TwoParaTbl", 2, 2)
    a1_cell = two_para_tbl.getCellByName("A1")
    a1_cur = a1_cell.createTextCursor()
    a1_cell.insertString(a1_cur, "first para", False)
    a1_cell.insertControlCharacter(a1_cur, PARAGRAPH_BREAK, False)
    a1_cell.insertString(a1_cur, "second para", False)
    para_count = 0
    para_enum = a1_cell.createEnumeration()
    while enum_has_more(para_enum):
        para_enum.nextElement()
        para_count += 1
    assert para_count == 2
    two_para_tbl.getCellByName("A2").setString("keep")
    doc.setPropertyValue("RecordChanges", True)
    try:
        first_del = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name="TwoParaTbl", index=0
        )
        assert first_del["status"] == "ok" and first_del["tracked"] is True
        re_del = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name="TwoParaTbl", index=0
        )
        assert re_del["status"] == "ok", re_del
        assert "tracked" not in re_del and re_del["pending_review"] is True, re_del
        assert "already marked for deletion" in re_del["message"], re_del
        accept_all_changes(doc, ctx)
        assert two_para_tbl.getRows().getCount() == 1
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Record mode restores RecordChanges=False
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        doc.getText().setString("")
        rec_tbl = insert_named_table(doc, "RecTbl", 2, 2, {"A1": "keep", "A2": "drop"})
        assert doc.getPropertyValue("RecordChanges") is False
        res_rec = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name="RecTbl", index=1
        )
        assert res_rec["status"] == "ok", res_rec
        assert res_rec["tracked"] is True
        assert doc.getPropertyValue("RecordChanges") is False
        accept_all_changes(doc, ctx)
        assert rec_tbl.getRows().getCount() == 1
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_tracked_table_and_band_delete_failures_and_nested_uno(ctx, doc):
    """Pending-insertion refusal, hidden-section refusal, and A1-nested table_delete."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()

    # 1. Row whose text is a pending insertion -> error, text and redlines unchanged
    tbl = insert_named_table(doc, "PendingText", 2, 2, {"A1": "stay"})
    doc.setPropertyValue("RecordChanges", True)
    try:
        tbl.getCellByName("A2").setString("user_ins")
        before_rl = doc.getRedlines().getCount()
        err = ManageTableStructure().execute_safe(
            tool_ctx, action="delete", axis="row", name="PendingText", index=1
        )
        assert err["status"] == "error" and err["code"] == "TABLE_DELETE_NOT_TRACKABLE"
        assert tbl.getCellByName("A2").getString() == "user_ins"
        assert doc.getRedlines().getCount() == before_rl
        accept_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 2. Pending inserted table -> both band delete and table_delete fail and keep text
    doc.getText().setString("")
    doc.setPropertyValue("RecordChanges", True)
    try:
        ptbl = insert_named_table(doc, "PendingTbl", 2, 2, {"A1": "p1", "A2": "p2"})
        before_rl = doc.getRedlines().getCount()
        err_band = ManageTableStructure().execute_safe(
            tool_ctx, action="delete", axis="row", name="PendingTbl", index=0
        )
        assert err_band["status"] == "error" and err_band["code"] == "TABLE_DELETE_NOT_TRACKABLE"
        assert ptbl.getCellByName("A1").getString() == "p1"
        assert all(t == "Insert" for t in list_redline_types(doc))
        err_tbl = TableDelete().execute_safe(tool_ctx, name="PendingTbl")
        assert err_tbl["status"] == "error" and err_tbl["code"] == "TABLE_DELETE_NOT_TRACKABLE"
        assert ptbl.getCellByName("A1").getString() == "p1"
        assert ptbl.getCellByName("A2").getString() == "p2"
        assert all(t == "Insert" for t in list_redline_types(doc))
        # The refusals dispatched nothing, so the table's own insertion is intact and Reject All removes it.
        reject_all_changes(doc, ctx)
        assert doc.getRedlines().getCount() == 0
        assert not doc.getTextTables().hasByName("PendingTbl")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 3. Hidden section table + visible other table -> error, other table untouched, 0 redlines
    doc.getText().setString("")
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setPropertyValue("IsVisible", False)
    text.insertTextContent(text.getEnd(), sec, False)
    hidden_tbl = doc.createInstance("com.sun.star.text.TextTable")
    hidden_tbl.initialize(1, 1)
    sec_cur = sec.getAnchor().getText().createTextCursorByRange(sec.getAnchor().getStart())
    sec.getAnchor().getText().insertTextContent(sec_cur, hidden_tbl, False)
    hidden_tbl.setName("HiddenTbl")
    hidden_tbl.getCellByName("A1").setString("hidden")

    vis_tbl = insert_named_table(doc, "VisibleTbl", 1, 1, {"A1": "keep me"})

    doc.setPropertyValue("RecordChanges", True)
    try:
        err_hid = TableDelete().execute_safe(tool_ctx, name="HiddenTbl")
        assert err_hid["status"] == "error" and err_hid["code"] == "TABLE_DELETE_NOT_TRACKABLE"
        assert doc.getRedlines().getCount() == 0
        assert vis_tbl.getCellByName("A1").getString() == "keep me"
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 4. Outer table whose A1 starts with a nested table -> outer table goes on Accept
    doc.getText().setString("")
    outer = insert_named_table(doc, "OuterA1", 1, 2)
    a1 = outer.getCellByName("A1")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    a1.insertTextContent(a1.getStart(), inner, False)
    inner.setName("InnerA1")
    outer.getCellByName("B1").setString("outer_b1")
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_outer = TableDelete().execute(tool_ctx, name="OuterA1")
        assert del_outer["status"] == "ok" and del_outer["pending_review"] is True
        reject_all_changes(doc, ctx)
        assert doc.getTextTables().hasByName("OuterA1")
        assert doc.getTextTables().hasByName("InnerA1")
        assert outer.getCellByName("B1").getString() == "outer_b1"

        del_outer2 = TableDelete().execute(tool_ctx, name="OuterA1")
        assert del_outer2["status"] == "ok" and del_outer2["pending_review"] is True
        accept_all_changes(doc, ctx)
        assert not doc.getTextTables().hasByName("OuterA1")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_record_mode_table_row_col_delete_tagged_as_one_change_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.writer.review_scan import is_agent_token

    prev = get_config("doc.agent_edit_review_mode")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t_name = TableInsert().execute(tool_ctx, rows=3, columns=3, data=[["a", "b", "c"], ["d", "e", "f"], ["g", "h", "i"]])["table_name"]
    save({"doc.agent_edit_review_mode": "record"})
    try:
        res_row = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t_name, index=1)
        assert res_row["status"] == "ok" and res_row.get("pending_review") is True, res_row
        tokens_row = {r["RedlineComment"] for r in list_redlines(doc)}
        assert len(tokens_row) == 1 and all(is_agent_token(t) for t in tokens_row)
        reject_all_changes(doc, ctx)

        res_col = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=t_name, index=1)
        assert res_col["status"] == "ok" and res_col["pending_review"] is True
        tokens_col = {r["RedlineComment"] for r in list_redlines(doc)}
        assert len(tokens_col) == 1 and all(is_agent_token(t) for t in tokens_col)
        reject_all_changes(doc, ctx)

        res_tbl = TableDelete().execute_safe(tool_ctx, name=t_name)
        assert res_tbl["status"] == "ok" and res_tbl["pending_review"] is True
        tokens_tbl = {r["RedlineComment"] for r in list_redlines(doc)}
        assert len(tokens_tbl) == 1 and all(is_agent_token(t) for t in tokens_tbl)
        accept_all_changes(doc, ctx)
        assert not doc.getTextTables().hasByName(t_name)
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_colspan_column_delete_preserves_nested_table_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    outer_name = TableInsert().execute(tool_ctx, rows=2, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"]])["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=outer_name, cell_range="A1:B1")
    outer = doc.getTextTables().getByName(outer_name)
    b2_text = outer.getCellByName("B2").getText()
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    nested.setName("Inner")
    b2_text.insertTextContent(b2_text.createTextCursor(), nested, False)

    # Column 0 spans A1:B1 -> includes B2's nested table (refused both untracked and tracked).
    res_untracked = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=outer_name, index=0)
    assert res_untracked["status"] == "error" and "Inner" in res_untracked["message"]
    assert doc.getTextTables().hasByName("Inner")

    doc.setPropertyValue("RecordChanges", True)
    try:
        res_tracked = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=outer_name, index=0)
        assert res_tracked["status"] == "error" and "Inner" in res_tracked["message"]
        assert doc.getTextTables().hasByName("Inner")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Column 1 (C2) must succeed when the nested table is in B2.
    ok_col1 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=outer_name, index=1)
    assert ok_col1["status"] == "ok", ok_col1
    assert doc.getTextTables().hasByName("Inner")

    # C2 host with column 1 (index=1 of A1:B1 merged 2x3) must refuse (tracked and untracked).
    outer2_name = TableInsert().execute(tool_ctx, rows=2, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"]])["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=outer2_name, cell_range="A1:B1")
    outer2 = doc.getTextTables().getByName(outer2_name)
    c2_text = outer2.getCellByName("C2").getText()
    nested2 = doc.createInstance("com.sun.star.text.TextTable")
    nested2.initialize(1, 1)
    nested2.setName("InnerC2")
    c2_text.insertTextContent(c2_text.createTextCursor(), nested2, False)

    ref_c2 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=outer2_name, index=1)
    assert ref_c2["status"] == "error" and "InnerC2" in ref_c2["message"]
    assert doc.getTextTables().hasByName("InnerC2")

    doc.setPropertyValue("RecordChanges", True)
    try:
        ref_c2_tr = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=outer2_name, index=1)
        assert ref_c2_tr["status"] == "error" and "InnerC2" in ref_c2_tr["message"]
        assert doc.getTextTables().hasByName("InnerC2")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_column_delete_refuses_wider_cell_and_split_recovers_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    # 1. Header merge A1:B1 in 3-col table -> col 0 refused, cells unchanged
    t1 = TableInsert().execute(tool_ctx, rows=2, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"]])["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=t1, cell_range="A1:B1")
    tbl1 = doc.getTextTables().getByName(t1)
    before1 = {n: tbl1.getCellByName(n).getString() for n in tbl1.getCellNames()}
    res1 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=t1, index=0)
    assert res1["status"] == "error"
    assert res1["code"] == "COLUMN_HAS_SPANNING_CELL"
    assert {n: tbl1.getCellByName(n).getString() for n in tbl1.getCellNames()} == before1

    # 2. Full-width row A3:C3 in 3-col table, col 1 -> refused tracked and untracked; table survives
    t2 = TableInsert().execute(
        tool_ctx, rows=3, columns=3,
        data=[["a1", "b1", "c1"], ["a2", "b2", "c2"], ["a3", "b3", "c3"]],
    )["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=t2, cell_range="A3:C3")
    for rec in (False, True):
        doc.setPropertyValue("RecordChanges", rec)
        try:
            res2 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=t2, index=1)
            assert res2["status"] == "error"
            assert res2["code"] == "COLUMN_HAS_SPANNING_CELL"
            assert doc.getTextTables().hasByName(t2)
        finally:
            doc.setPropertyValue("RecordChanges", False)

    # 3. Split A1:B1 -> 2 columns, then delete col 0 keeps b and c
    t3 = TableInsert().execute(tool_ctx, rows=2, columns=3, data=[["a", "b", "c"], ["a2", "b2", "c2"]])["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=t3, cell_range="A1:B1")
    split_res = TableSplitCell().execute_safe(tool_ctx, name=t3, cell="A1", direction="columns", parts=2)
    assert split_res["status"] == "ok", split_res
    del_res = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=t3, index=0)
    assert del_res["status"] == "ok", del_res
    tbl3 = doc.getTextTables().getByName(t3)
    assert tbl3.getColumns().getCount() == 2
    texts3 = {n: tbl3.getCellByName(n).getString() for n in tbl3.getCellNames()}
    assert texts3 == {"A1": "", "B1": "c", "A2": "b2", "B2": "c2"}, texts3

    # 4. Staggered merges B1:C1 and C2:D2 in 3x5 -> col 1 names B1 (spans 2) affecting 3 columns; split 2 recovers
    t4 = TableInsert().execute(
        tool_ctx, rows=3, columns=5,
        data=[
            ["a1", "b1", "c1", "d1", "e1"],
            ["a2", "b2", "c2", "d2", "e2"],
            ["a3", "b3", "c3", "d3", "e3"],
        ],
    )["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=t4, cell_range="B1:C1")
    TableMergeCells().execute_safe(tool_ctx, name=t4, cell_range="C2:D2")
    res4 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=t4, index=1)
    assert res4["status"] == "error"
    assert res4["code"] == "COLUMN_HAS_SPANNING_CELL"
    assert "'B1' spans 2 columns, so 3 columns" in res4["message"], res4["message"]
    split4 = TableSplitCell().execute_safe(tool_ctx, name=t4, cell="B1", direction="columns", parts=2)
    assert split4["status"] == "ok", split4
    del4 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=t4, index=1)
    assert del4["status"] == "ok", del4
    tbl4 = doc.getTextTables().getByName(t4)
    row1 = [tbl4.getCellByName(c).getString() for c in ("A1", "B1", "C1", "D1")]
    assert row1 == ["a1", "", "d1", "e1"], row1


@native_test
@with_native_doc("writer")
def test_column_delete_refuses_beside_vertical_merge_uno(ctx, doc):
    """Deleting a column beside a covered vertical-merge box must refuse instead of taking B3."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t_name = TableInsert().execute(
        tool_ctx,
        rows=3,
        columns=3,
        data=[["a1", "b1", "c1"], ["a2", "b2", "c2"], ["a3", "b3", "c3"]],
    )["table_name"]
    table = doc.getTextTables().getByName(t_name)
    _set_table_separators(table, (6399, 7199))
    assert TableMergeCells().execute_safe(tool_ctx, name=t_name, cell_range="B1:C1")["status"] == "ok"
    assert TableMergeCells().execute_safe(tool_ctx, name=t_name, cell_range="C2:C3")["status"] == "ok"
    assert TableMergeCells().execute_safe(tool_ctx, name=t_name, cell_range="A2:B2")["status"] == "ok"
    before = {n: table.getCellByName(n).getString() for n in table.getCellNames()}

    res = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=t_name, index=1)
    assert res["status"] == "error", res
    assert res["code"] == "COLUMN_HAS_SPANNING_CELL", res
    assert {n: table.getCellByName(n).getString() for n in table.getCellNames()} == before


@native_test
@with_native_doc("writer")
def test_tall_first_cell_row_delete_refused_and_covered_row_deletes_own_cells_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tall_name = TableInsert().execute(tool_ctx, rows=3, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"], ["a3", "b3", "c3"]])["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=tall_name, cell_range="A1:A2")
    doc.setPropertyValue("RecordChanges", True)
    try:
        refused = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=tall_name, index=0)
        assert refused["status"] == "error"
        assert refused["code"] == "ROW_HAS_SPANNING_CELL"
        assert doc.getRedlines().getCount() == 0

        ok = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=tall_name, index=1)
        assert ok["status"] == "ok"
        assert doc.getRedlines().getCount() == 2
        accept_all_changes(doc, ctx)
        assert doc.getTextTables().getByName(tall_name).getRows().getCount() == 2
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_tall_cell_row_delete_untracked_and_middle_tracked_and_after_split_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t1 = TableInsert().execute(
        tool_ctx, rows=3, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"], ["a3", "b3", "c3"]]
    )["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=t1, cell_range="A1:A2")
    tbl1 = doc.getTextTables().getByName(t1)

    refused_untracked = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t1, index=0)
    assert refused_untracked["status"] == "error"
    assert refused_untracked["code"] == "ROW_HAS_SPANNING_CELL"
    assert tbl1.getRows().getCount() == 3
    assert normalize_linebreaks(tbl1.getCellByName("A1").getString()) == "a1\na2"

    # Deleting covered row 1 keeps A1's merged content.
    ok_cov = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t1, index=1)
    assert ok_cov["status"] == "ok"
    assert normalize_linebreaks(tbl1.getCellByName("A1").getString()) == "a1\na2"

    # Middle tall cell (B1:B2) while recording is also refused; after split, row 0 deletes cleanly.
    t2 = TableInsert().execute(
        tool_ctx, rows=3, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"], ["a3", "b3", "c3"]]
    )["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=t2, cell_range="B1:B2")
    doc.setPropertyValue("RecordChanges", True)
    try:
        refused_mid = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t2, index=0)
        assert refused_mid["status"] == "error"
        assert refused_mid["code"] == "ROW_HAS_SPANNING_CELL"
    finally:
        doc.setPropertyValue("RecordChanges", False)

    split_res = TableSplitCell().execute_safe(tool_ctx, name=t2, cell="B1", direction="rows", parts=2)
    assert split_res["status"] == "ok"
    ok_after_split = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t2, index=0)
    assert ok_after_split["status"] == "ok"
    assert doc.getTextTables().getByName(t2).getRows().getCount() == 2


@native_test
@with_native_doc("writer")
def test_table_cell_reads_hide_multi_para_tracked_deletion_uno(ctx, doc):
    from plugin.doc.text_helpers import DeletionState, visible_range_text
    from plugin.tests.testing_utils import strike_across_paragraphs
    from plugin.writer.table_nesting import cell_plain_siblings

    tbl = insert_named_table(doc, "T1", 1, 2)

    cell_a1 = tbl.getCellByName("A1")
    strike_across_paragraphs(doc, cell_a1)
    assert "gone" not in cell_plain_siblings(cell_a1, DeletionState())
    assert "Keep" in cell_plain_siblings(cell_a1, DeletionState())

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
    res = TableGetCells().execute(tctx, name="T1")
    assert res["status"] == "ok", res
    assert "gone" not in res["cells"]["A1"], res["cells"]
    assert "Tail" in res["cells"]["A1"], res["cells"]

    # visible_range_text is empty for a cell whose three paragraphs are one Delete.
    cell_b1 = tbl.getCellByName("B1")
    b_cur = cell_b1.createTextCursor()
    for idx, line in enumerate(["d1", "d2", "d3"]):
        if idx > 0:
            cell_b1.insertControlCharacter(b_cur, 0, False)
        cell_b1.insertString(b_cur, line, False)
    b_cur.gotoStart(False)
    b_cur.gotoEnd(True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        b_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert doc.getRedlines().getCount() == 2  # 1 in A1 + 1 in B1
    b_enum = cell_b1.createEnumeration()
    b_paras = []
    while enum_has_more(b_enum):
        b_paras.append(b_enum.nextElement())
    mid_enum = b_paras[1].createEnumeration()
    while enum_has_more(mid_enum):
        assert mid_enum.nextElement().getPropertyValue("TextPortionType") != "Redline"
    assert visible_range_text(doc, cell_b1).strip("\n") == ""


@native_test
@with_native_doc("writer", reuse=False)
def test_table_get_cells_hides_struck_table_uno(ctx, doc):
    from plugin.tests.testing_utils import strike_all_after_leading_table

    tbl = strike_all_after_leading_table(doc, ctx)
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
    res = TableGetCells().execute(tctx, name=tbl.getName())
    assert res["status"] == "ok", res
    assert res["cells"]["A1"] == "", res["cells"]


def _make_3x3_lettered_table(doc, name):
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(3, 3)
    text = doc.getText()
    text.insertTextContent(text.getEnd(), tbl, False)
    tbl.setName(name)
    for row in range(1, 4):
        for col in "abc":
            cell_name = f"{col.upper()}{row}"
            tbl.getCellByName(cell_name).setString(f"{col}{row}")
    return tbl


@native_test
@with_native_doc("writer", reuse=False)
def test_empty_tall_cell_row_delete_untracked_keeps_rows_below_uno(ctx, doc):
    """Untracked row delete succeeds when a vertically merged cell is empty, unless it holds a frame."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = _make_3x3_lettered_table(doc, "UntrackedSpan")
    tbl.getCellByName("A1").setString("")
    tbl.getCellByName("A2").setString("")
    merge_res = TableMergeCells().execute(tool_ctx, name="UntrackedSpan", cell_range="A1:A2")
    assert merge_res["status"] == "ok", merge_res

    del_res = ManageTableStructure().execute(
        tool_ctx, action="delete", axis="row", name="UntrackedSpan", index=0
    )
    assert del_res["status"] == "ok", del_res
    cells = TableGetCells().execute(tool_ctx, name="UntrackedSpan")
    assert cells["cells"] == {"A1": "", "B1": "b2", "C1": "c2", "A2": "a3", "B2": "b3", "C2": "c3"}

    # An at-paragraph TextFrame inside an otherwise empty spanning cell must keep the refusal.
    tbl2 = _make_3x3_lettered_table(doc, "UntrackedFrameSpan")
    tbl2.getCellByName("A1").setString("")
    tbl2.getCellByName("A2").setString("")
    merge2 = TableMergeCells().execute(tool_ctx, name="UntrackedFrameSpan", cell_range="A1:A2")
    assert merge2["status"] == "ok", merge2
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", uno.Enum("com.sun.star.text.TextContentAnchorType", "AT_PARAGRAPH"))
    a1 = tbl2.getCellByName("A1")
    a1.insertTextContent(a1.getStart(), frame, False)
    assert doc.getTextFrames().getCount() == 1

    refused = ManageTableStructure().execute_safe(
        tool_ctx, action="delete", axis="row", name="UntrackedFrameSpan", index=0
    )
    assert refused["status"] == "error"
    assert refused["code"] == "ROW_HAS_SPANNING_CELL"
    assert doc.getTextFrames().getCount() == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_empty_tall_cell_row_delete_tracked_inner_allowed_edge_refused_uno(ctx, doc):
    """Tracked row delete allows an empty interior span, refuses empty edge spans until split."""
    from plugin.framework.config import get_config, save

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    prev_mode = get_config("doc.agent_edit_review_mode")
    try:
        # Interior empty span B1:B2: allowed while recording; reject restores, accept drops only row 0.
        inner = _make_3x3_lettered_table(doc, "InnerSpan")
        inner.getCellByName("B1").setString("")
        inner.getCellByName("B2").setString("")
        assert TableMergeCells().execute(tool_ctx, name="InnerSpan", cell_range="B1:B2")["status"] == "ok"
        before_cells = TableGetCells().execute(tool_ctx, name="InnerSpan")["cells"]

        doc.setPropertyValue("RecordChanges", True)
        res_inner = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name="InnerSpan", index=0
        )
        assert res_inner["status"] == "ok", res_inner
        assert res_inner["tracked"] is True
        doc.setPropertyValue("RecordChanges", False)

        reject_all_changes(doc, ctx)
        assert TableGetCells().execute(tool_ctx, name="InnerSpan")["cells"] == before_cells

        doc.setPropertyValue("RecordChanges", True)
        res_inner2 = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name="InnerSpan", index=0
        )
        assert res_inner2["status"] == "ok", res_inner2
        doc.setPropertyValue("RecordChanges", False)
        accept_all_changes(doc, ctx)
        assert TableGetCells().execute(tool_ctx, name="InnerSpan")["cells"] == {
            "A1": "a2",
            "B1": "",
            "C1": "c2",
            "A2": "a3",
            "B2": "b3",
            "C2": "c3",
        }

        # Empty edge spans A1:A2 and C1:C2: refused while recording, leaving 0 redlines.
        for edge_name, edge_col in (("EdgeASpan", "A"), ("EdgeCSpan", "C")):
            edge_tbl = _make_3x3_lettered_table(doc, edge_name)
            edge_tbl.getCellByName(f"{edge_col}1").setString("")
            edge_tbl.getCellByName(f"{edge_col}2").setString("")
            assert (
                TableMergeCells().execute(
                    tool_ctx, name=edge_name, cell_range=f"{edge_col}1:{edge_col}2"
                )["status"]
                == "ok"
            )
            snapshot = TableGetCells().execute(tool_ctx, name=edge_name)["cells"]
            doc.setPropertyValue("RecordChanges", True)
            refused = ManageTableStructure().execute_safe(
                tool_ctx, action="delete", axis="row", name=edge_name, index=0
            )
            doc.setPropertyValue("RecordChanges", False)
            assert refused["status"] == "error"
            assert refused["code"] == "ROW_HAS_SPANNING_CELL"
            assert TableGetCells().execute(tool_ctx, name=edge_name)["cells"] == snapshot
            assert doc.getRedlines().getCount() == 0

        # Splitting EdgeASpan A1 into 2 rows lets tracked delete + Accept keep row 2.
        assert TableSplitCell().execute(tool_ctx, name="EdgeASpan", cell="A1", direction="rows", parts=2)["status"] == "ok"
        doc.setPropertyValue("RecordChanges", True)
        ok_after_split = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name="EdgeASpan", index=0
        )
        doc.setPropertyValue("RecordChanges", False)
        assert ok_after_split["status"] == "ok", ok_after_split
        accept_all_changes(doc, ctx)
        assert TableGetCells().execute(tool_ctx, name="EdgeASpan")["cells"] == {
            "A1": "",
            "B1": "b2",
            "C1": "c2",
            "A2": "a3",
            "B2": "b3",
            "C2": "c3",
        }

        # Review mode "record" with RecordChanges off must still refuse edge span inside delete_band_tracked.
        rec_edge = _make_3x3_lettered_table(doc, "ReviewEdgeSpan")
        rec_edge.getCellByName("A1").setString("")
        rec_edge.getCellByName("A2").setString("")
        assert TableMergeCells().execute(tool_ctx, name="ReviewEdgeSpan", cell_range="A1:A2")["status"] == "ok"
        rec_snapshot = TableGetCells().execute(tool_ctx, name="ReviewEdgeSpan")["cells"]
        assert doc.getPropertyValue("RecordChanges") is False
        save({"doc.agent_edit_review_mode": "record"})
        refused_rec = ManageTableStructure().execute_safe(
            tool_ctx, action="delete", axis="row", name="ReviewEdgeSpan", index=0
        )
        assert refused_rec["status"] == "error"
        assert refused_rec["code"] == "ROW_HAS_SPANNING_CELL"
        assert TableGetCells().execute(tool_ctx, name="ReviewEdgeSpan")["cells"] == rec_snapshot
        assert doc.getRedlines().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer")
def test_table_insert_uses_pinned_caret_uno(ctx, doc):
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Alpha beta gamma", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Second para", False)
    cur.gotoStart(False)
    cur.goRight(6, False)
    controller = doc.getCurrentController()
    controller.select(cur)

    tctx = pinned_writer_tool_context(doc, ctx)
    controller.getViewCursor().gotoEnd(False)

    res = TableInsert().execute(tctx, rows=1, columns=1)
    assert res["status"] == "ok", res

    items = []
    enum = text.createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        items.append("<TABLE>" if el.supportsService("com.sun.star.text.TextTable") else el.getString())
    assert items == ["Alpha ", "<TABLE>", "beta gamma", "Second para"], items


@native_test
@with_native_doc("writer", reuse=False)
def test_table_insert_while_typing_keeps_word_and_caret_uno(ctx, doc):
    """Inserting a table while typing at word end or mid-word keeps the word whole, the caret on it, and heading breaks intact."""
    text = doc.getText()
    controller = doc.getCurrentController()
    tctx = native_writer_tool_context(doc, ctx)

    def _body_elements():
        return list(iter_elements(text.createEnumeration()))

    def _body_items():
        return [
            "<TABLE>" if el.supportsService("com.sun.star.text.TextTable") else el.getString()
            for el in _body_elements()
        ]

    for record in (False, True):
        for initial, offset, typed, expected, snapped in (
            ("qxu", 3, "zkwvjqxzu", "qxuzkwvjqxzu", False),
            ("qxu", 2, "zkw", "qxzkwu", True),
        ):
            text.setString("")
            doc.setPropertyValue("RecordChanges", record)
            try:
                cur = text.createTextCursor()
                text.insertString(cur, initial, False)
                cur.gotoStart(False)
                cur.goRight(offset, False)
                controller.getViewCursor().gotoRange(cur, False)

                res = TableInsert().execute(tctx, rows=2, columns=2)
                assert res["status"] == "ok", (record, initial, offset, res)
                assert doc.getPropertyValue("RecordChanges") is record
                assert bool(res.get("snapped_to_paragraph")) is snapped
                if record:
                    assert res.get("tracked") is True
                text.insertString(controller.getViewCursor(), typed, False)
                assert _body_items() == [expected, "<TABLE>", ""], (record, initial, offset)
                if record:
                    doc.setPropertyValue("RecordChanges", False)
                    reject_all_changes(doc, ctx)
                    assert doc.getTextTables().getCount() == 0, (record, initial, offset)
                else:
                    # Undo the typed text, then the table insert.
                    doc.getUndoManager().undo()
                    doc.getUndoManager().undo()
                    assert _body_items() == [initial], (record, initial, offset)
            finally:
                doc.setPropertyValue("RecordChanges", False)

    # Heading with a page break: table goes below in FollowStyle, and Reject keeps PAGE_BEFORE.
    follow = (
        doc.getStyleFamilies()
        .getByName("ParagraphStyles")
        .getByName("Heading 1")
        .getPropertyValue("FollowStyle")
    )
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "First page", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Quarterly results", False)
    cur.gotoStartOfParagraph(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    cur.setPropertyValue("BreakType", PAGE_BEFORE)
    cur.gotoEndOfParagraph(False)
    controller.getViewCursor().gotoRange(cur, False)
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = TableInsert().execute(tctx, rows=1, columns=1)
        assert res["status"] == "ok", res
        assert res.get("tracked") is True
        assert "snapped_to_paragraph" not in res
        els = _body_elements()
        assert [
            "<TABLE>" if el.supportsService("com.sun.star.text.TextTable") else el.getString()
            for el in els
        ] == ["First page", "Quarterly results", "<TABLE>", ""]
        assert els[3].getPropertyValue("ParaStyleName") == follow
    finally:
        doc.setPropertyValue("RecordChanges", False)
    reject_all_changes(doc, ctx)
    assert doc.getTextTables().getCount() == 0
    assert str(_body_elements()[1].getPropertyValue("BreakType").value) == "PAGE_BEFORE"


@native_test
@with_native_doc("writer")
def test_table_insert_refuses_cursor_in_header_uno(ctx, doc):
    """A caret in a page header or footer gets a coded refusal naming the header/footer tool."""
    doc.getText().setString("Body text")
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    controller = doc.getCurrentController()
    for region in ("Header", "Footer"):
        style.setPropertyValue(region + "IsOn", True)
        region_text = style.getPropertyValue(region + "Text")
        region_text.setString(region + " words")
        controller.getViewCursor().gotoRange(region_text.getEnd(), False)
        assert controller.getViewCursor().getText() == region_text

        res = TableInsert().execute_safe(native_writer_tool_context(doc, ctx), rows=2, columns=2)

        assert res["status"] == "error" and res["code"] == "CURSOR_NOT_IN_BODY", res
        assert "%s (page style" % region.lower() in res["message"], res
        assert "page_set_header_footer_text" in res["message"], res
        assert region_text.getString() == region + " words"
        assert doc.getText().getString() == "Body text"
        assert doc.getTextTables().getCount() == 0


@native_test
@with_native_doc("writer")
def test_table_insert_refuses_cursor_in_table_cell_uno(ctx, doc):
    """A caret in a table cell is refused with the cell named, so the caller can pass parent and cell."""
    table = insert_named_table(doc, "CaretHost", 2, 2, {"B2": "host"})
    doc.getCurrentController().getViewCursor().gotoRange(table.getCellByName("B2").getEnd(), False)

    res = TableInsert().execute_safe(native_writer_tool_context(doc, ctx), rows=1, columns=1)

    assert res["status"] == "error" and res["code"] == "CURSOR_NOT_IN_BODY", res
    assert "table 'CaretHost' cell B2" in res["message"], res
    assert table.getCellByName("B2").getString() == "host"
    assert doc.getTextTables().getCount() == 1


@native_test
@with_native_doc("writer")
def test_table_insert_in_protected_cell_reports_location_not_protection_uno(ctx, doc):
    """A caret in a protected cell gets the location refusal: unprotecting would not allow the insert."""
    cell = insert_named_table(doc, "ProtHost", 2, 2, {"B2": "host"}).getCellByName("B2")
    cell.setPropertyValue("IsProtected", True)
    doc.getCurrentController().getViewCursor().gotoRange(cell.getStart(), False)

    res = TableInsert().execute_safe(native_writer_tool_context(doc, ctx), rows=1, columns=1)

    assert res["status"] == "error" and res["code"] == "CURSOR_NOT_IN_BODY", res
    assert doc.getTextTables().getCount() == 1


@native_test
@with_native_doc("writer")
def test_table_insert_refuses_selected_frame_uno(ctx, doc):
    """A selected text frame is not a text position, so the insert is refused with a code."""
    text = doc.getText()
    text.setString("Body text")
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    text.insertTextContent(text.getEnd(), frame, False)
    doc.getCurrentController().select(frame)

    res = TableInsert().execute_safe(native_writer_tool_context(doc, ctx), rows=1, columns=1)

    assert res["status"] == "error" and res["code"] == "SELECTION_NOT_TEXT", res
    assert text.getString() == "Body text"
    assert doc.getTextTables().getCount() == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_protected_cell_band_delete_refused_and_covered_band_not_deleted_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = _make_3x3_lettered_table(doc, "ProtTbl")
    tbl.getCellByName("B1").setPropertyValue("IsProtected", True)
    before_cells = TableGetCells().execute(tool_ctx, name="ProtTbl")["cells"]

    for rec in (False, True):
        doc.setPropertyValue("RecordChanges", rec)
        try:
            for axis, idx in (("row", 0), ("column", 1)):
                res = ManageTableStructure().execute_safe(
                    tool_ctx, action="delete", axis=axis, name="ProtTbl", index=idx
                )
                assert res["status"] == "error", res
                assert res["code"] == "CELLS_PROTECTED", res
                assert "B1" in res["message"]
                assert tbl.getRows().getCount() == 3
                assert tbl.getColumns().getCount() == 3
                assert TableGetCells().execute(tool_ctx, name="ProtTbl")["cells"] == before_cells
                assert doc.getRedlines().getCount() == 0
        finally:
            doc.setPropertyValue("RecordChanges", False)

    tbl.getCellByName("B1").setPropertyValue("IsProtected", False)
    ok_res = ManageTableStructure().execute_safe(
        tool_ctx, action="delete", axis="row", name="ProtTbl", index=0
    )
    assert ok_res["status"] == "ok", ok_res
    assert tbl.getRows().getCount() == 2

    # Protect A1, then merge A1:A2 via UNO (TableMergeCells refuses protected cells):
    # row 1 holds only B2, C2, so precheck passes and LO skips the protected covered box.
    cov_tbl = _make_3x3_lettered_table(doc, "CoveredProt")
    cov_tbl.getCellByName("A1").setPropertyValue("IsProtected", True)
    cov_cur = cov_tbl.createCursorByCellName("A1")
    cov_cur.gotoCellByName("A2", True)
    assert cov_cur.mergeRange()
    cov_res = ManageTableStructure().execute_safe(
        tool_ctx, action="delete", axis="row", name="CoveredProt", index=1
    )
    assert cov_res["status"] == "error", cov_res
    assert cov_res["code"] == "TABLE_BAND_NOT_DELETED", cov_res
    assert cov_tbl.getRows().getCount() == 3

    # Empty spanning cell holding only a comment: refusal names a comment and keeps it.
    ann_tbl = _make_3x3_lettered_table(doc, "CommentSpan")
    ann_tbl.getCellByName("A1").setString("")
    ann_tbl.getCellByName("A2").setString("")
    assert TableMergeCells().execute(tool_ctx, name="CommentSpan", cell_range="A1:A2")["status"] == "ok"
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.Content = "keep me"
    a1 = ann_tbl.getCellByName("A1")
    a1.insertTextContent(a1.getStart(), ann, False)
    ann_res = ManageTableStructure().execute_safe(
        tool_ctx, action="delete", axis="row", name="CommentSpan", index=0
    )
    assert ann_res["status"] == "error", ann_res
    assert ann_res["code"] == "ROW_HAS_SPANNING_CELL", ann_res
    assert "comment" in ann_res["message"]
    portions = list(iter_elements(a1.createEnumeration().nextElement().createEnumeration()))
    assert any(p.getPropertyValue("TextPortionType") == "Annotation" for p in portions)


def _set_table_separators(table, positions):
    seps = []
    for pos in positions:
        sep = uno.createUnoStruct("com.sun.star.text.TableColumnSeparator")
        sep.Position = pos
        sep.IsVisible = True
        seps.append(sep)
    uno.invoke(
        table,
        "setPropertyValue",
        ("TableColumnSeparators", uno.Any("[]com.sun.star.text.TableColumnSeparator", tuple(seps))),
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_column_refusal_unequal_widths_says_do_not_split_uno(ctx, doc):
    import os
    import tempfile
    from plugin.framework.uno_context import create_property_value

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t_name = TableInsert().execute(
        tool_ctx, rows=2, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"]]
    )["table_name"]
    table = doc.getTextTables().getByName(t_name)
    _set_table_separators(table, (1500, 6000))
    got_seps = [int(s.Position) for s in table.getRows().getByIndex(1).getPropertyValue("TableColumnSeparators")]
    assert abs(got_seps[0] - 1500) <= 1 and abs(got_seps[1] - 6000) <= 1, got_seps

    assert TableMergeCells().execute_safe(tool_ctx, name=t_name, cell_range="A1:B1")["status"] == "ok"
    before_cells = TableGetCells().execute(tool_ctx, name=t_name)["cells"]
    before_row1_seps = [int(s.Position) for s in table.getRows().getByIndex(1).getPropertyValue("TableColumnSeparators")]

    ref = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name=t_name, index=0)
    assert ref["status"] == "error" and ref["code"] == "COLUMN_HAS_SPANNING_CELL", ref
    assert "parts=" not in ref["message"], ref["message"]
    assert "table_set_cell" in ref["message"], ref["message"]
    assert TableGetCells().execute(tool_ctx, name=t_name)["cells"] == before_cells
    after_row1_seps = [int(s.Position) for s in table.getRows().getByIndex(1).getPropertyValue("TableColumnSeparators")]
    assert after_row1_seps == before_row1_seps

    # DOCX round trip: widths 1000/4000/9000 with A1:D1 and B2:C2 merged
    doc.getText().setString("")
    docx_tbl_name = TableInsert().execute(
        tool_ctx,
        rows=3,
        columns=4,
        data=[["h1", "h2", "h3", "h4"], ["a2", "b2", "c2", "d2"], ["a3", "b3", "c3", "d3"]],
    )["table_name"]
    docx_tbl = doc.getTextTables().getByName(docx_tbl_name)
    _set_table_separators(docx_tbl, (1000, 4000, 9000))
    assert TableMergeCells().execute_safe(tool_ctx, name=docx_tbl_name, cell_range="A1:D1")["status"] == "ok"
    assert TableMergeCells().execute_safe(tool_ctx, name=docx_tbl_name, cell_range="B2:C2")["status"] == "ok"

    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    fd, docx_path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    reloaded = None
    try:
        docx_url = uno.systemPathToFileUrl(docx_path)
        doc.storeToURL(docx_url, (create_property_value("FilterName", "MS Word 2007 XML"),))
        reloaded = desktop.loadComponentFromURL(
            docx_url, "_blank", 0, (create_property_value("Hidden", True),)
        )
        r_ctx = TestingFactory.create_context(doc=reloaded, ctx=ctx, env="native")
        r_names = list(reloaded.getTextTables().getElementNames())
        assert len(r_names) == 1, r_names
        r_name = r_names[0]
        assert normalize_linebreaks(reloaded.getTextTables().getByName(r_name).getCellByName("A1").getString()) == "h1\nh2\nh3\nh4"
        r_ref = ManageTableStructure().execute_safe(r_ctx, action="delete", axis="column", name=r_name, index=0)
        assert r_ref["status"] == "error" and r_ref["code"] == "COLUMN_HAS_SPANNING_CELL", r_ref
        assert "parts=" not in r_ref["message"], r_ref["message"]
        assert "table_set_cell" in r_ref["message"], r_ref["message"]
    finally:
        if reloaded is not None:
            TestingFactory.close_doc(reloaded)
        if os.path.exists(docx_path):
            os.remove(docx_path)


@native_test
@with_native_doc("writer", reuse=False)
def test_nested_refusal_followed_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    outer = TableInsert().execute(tool_ctx, rows=2, columns=2, data=[["a1", "b1"], ["a2", "b2"]])["table_name"]
    inner = TableInsert().execute(tool_ctx, rows=1, columns=1, parent=outer, cell="B2", data=[["in"]])["table_name"]

    # Untracked: delete nested table, then row delete succeeds
    ref1 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=outer, index=1)
    assert ref1["status"] == "error" and "table_delete" in ref1["message"], ref1
    assert TableDelete().execute_safe(tool_ctx, name=inner)["status"] == "ok"
    ok1 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=outer, index=1)
    assert ok1["status"] == "ok", ok1

    # Recording: tracked delete of nested table keeps refusal until user accepts
    outer2 = TableInsert().execute(tool_ctx, rows=2, columns=2, data=[["a1", "b1"], ["a2", "b2"]])["table_name"]
    inner2 = TableInsert().execute(tool_ctx, rows=1, columns=1, parent=outer2, cell="B2", data=[["in"]])["table_name"]
    doc.setPropertyValue("RecordChanges", True)
    try:
        ref2 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=outer2, index=1)
        assert ref2["status"] == "error" and "table_delete" in ref2["message"], ref2
        del_inner = TableDelete().execute_safe(tool_ctx, name=inner2)
        assert del_inner["status"] == "ok" and del_inner["pending_review"] is True, del_inner
        ref2_after = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=outer2, index=1)
        assert ref2_after["status"] == "error" and inner2 in ref2_after["message"], ref2_after
        accept_all_changes(doc, ctx)
        ok2 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=outer2, index=1)
        assert ok2["status"] == "ok" and ok2["pending_review"] is True, ok2
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_tall_cell_refusal_followed_while_recording_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t_name = TableInsert().execute(
        tool_ctx, rows=3, columns=2, data=[["tall", "b1"], ["", "b2"], ["a3", "b3"]]
    )["table_name"]
    assert TableMergeCells().execute_safe(tool_ctx, name=t_name, cell_range="A1:A2")["status"] == "ok"
    assert TableSetCell().execute_safe(tool_ctx, name=t_name, cell="A1", text="keep")["status"] == "ok"

    doc.setPropertyValue("RecordChanges", True)
    try:
        ref = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t_name, index=0)
        assert ref["status"] == "error" and ref["code"] == "ROW_HAS_SPANNING_CELL", ref
        assert "table_split_cell" in ref["message"] and "table_set_cell" in ref["message"]

        split = TableSplitCell().execute_safe(tool_ctx, name=t_name, cell="A1", direction="rows", parts=2)
        assert split["status"] == "ok", split
        assert TableSetCell().execute_safe(tool_ctx, name=t_name, cell="A2", text="keep")["status"] == "ok"
        del_res = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t_name, index=0)
        assert del_res["status"] == "ok" and del_res["pending_review"] is True, del_res
        accept_all_changes(doc, ctx)
        cells = TableGetCells().execute(tool_ctx, name=t_name)["cells"]
        assert cells == {"A1": "keep", "B1": "b2", "A2": "a3", "B2": "b3"}, cells
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_tracked_row_deletes_keep_indexes_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t_name = TableInsert().execute(
        tool_ctx,
        rows=4,
        columns=2,
        data=[["r1", "b1"], ["r2", "b2"], ["r3", "b3"], ["r4", "b4"]],
    )["table_name"]

    doc.setPropertyValue("RecordChanges", True)
    try:
        d1 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t_name, index=1)
        assert d1["status"] == "ok" and d1["rows"] == 4 and d1["tracked"] is True and d1["pending_review"] is True, d1
        assert "later indexes do not shift" in d1["message"], d1

        d2 = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name=t_name, index=2)
        assert d2["status"] == "ok" and d2["rows"] == 4 and d2["tracked"] is True and d2["pending_review"] is True, d2
        assert "later indexes do not shift" in d2["message"], d2

        cells = TableGetCells().execute(tool_ctx, name=t_name)["cells"]
        assert cells == {"A1": "r1", "B1": "b1", "A2": "", "B2": "", "A3": "", "B3": "", "A4": "r4", "B4": "b4"}, cells

        accept_all_changes(doc, ctx)
        after_accept = TableGetCells().execute(tool_ctx, name=t_name)["cells"]
        assert after_accept == {"A1": "r1", "B1": "b1", "A2": "r4", "B2": "b4"}, after_accept

        # Row insert while recording shifts indexes at once
        ins = ManageTableStructure().execute_safe(tool_ctx, action="insert", axis="row", name=t_name, index=1)
        assert ins["status"] == "ok" and ins["rows"] == 3, ins
        after_ins = TableGetCells().execute(tool_ctx, name=t_name)["cells"]
        assert after_ins["A3"] == "r4", after_ins
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_protected_section_refusal_while_recording_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    text.insertString(text.getEnd(), "Before section\n", False)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("ProtSec")
    text.insertTextContent(text.getEnd(), sec, False)

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    tbl.setName("SecTbl")
    sec_anchor = sec.getAnchor()
    sec_anchor.getText().insertTextContent(sec_anchor.getStart(), tbl, False)
    tbl.getCellByName("A1").setString("s1")
    tbl.getCellByName("A2").setString("s2")
    sec.setPropertyValue("IsProtected", True)

    try:
        for recording in (False, True):
            doc.setPropertyValue("RecordChanges", recording)
            err_cell = TableSetCell().execute_safe(tool_ctx, name="SecTbl", cell="A1", text="changed")
            assert err_cell["status"] == "error" and err_cell["code"] == "PROTECTED_SECTION", (recording, err_cell)
            assert tbl.getCellByName("A1").getString() == "s1"

            err_row = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name="SecTbl", index=0)
            assert err_row["status"] == "error" and err_row["code"] == "PROTECTED_SECTION", (recording, err_row)
            assert "ProtSec" in err_row["message"], err_row
            assert tbl.getRows().getCount() == 2
            assert tbl.getCellByName("A2").getString() == "s2"

            err_tbl = TableDelete().execute_safe(tool_ctx, name="SecTbl")
            assert err_tbl["status"] == "error" and err_tbl["code"] == "PROTECTED_SECTION", (recording, err_tbl)
            assert "ProtSec" in err_tbl["message"], err_tbl
            assert doc.getTextTables().hasByName("SecTbl")
            assert tbl.getCellByName("A1").getString() == "s1"
            assert tbl.getCellByName("A2").getString() == "s2"

        doc.setPropertyValue("RecordChanges", True)
        sec.setPropertyValue("IsProtected", False)
        ok_row = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name="SecTbl", index=0)
        assert ok_row["status"] == "ok" and ok_row["pending_review"] is True, ok_row
    finally:
        sec.setPropertyValue("IsProtected", False)
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_delete_protected_cell_refused_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()

    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(2, 2)
    text.insertTextContent(text.getEnd(), outer, False)
    outer.setName("ProtOuter")
    outer.getCellByName("A1").setString("o1")
    outer.getCellByName("B1").setString("o2")
    outer.getCellByName("A2").setString("o3")
    outer.getCellByName("B2").setString("o4")

    undo_mgr = doc.getUndoManager()
    try:
        for recording in (False, True):
            doc.setPropertyValue("RecordChanges", recording)
            outer.getCellByName("B2").setPropertyValue("IsProtected", True)
            cells_before = {c: outer.getCellByName(c).getString() for c in ("A1", "B1", "A2", "B2")}
            undo_before = list(undo_mgr.getAllUndoActionTitles())
            redlines_before = doc.getRedlines().getCount()

            res = TableDelete().execute_safe(tool_ctx, name="ProtOuter")
            assert res["status"] == "error" and res["code"] == "CELLS_PROTECTED", res
            assert "B2" in res["message"]
            assert doc.getTextTables().hasByName("ProtOuter")
            assert {
                c: outer.getCellByName(c).getString() for c in ("A1", "B1", "A2", "B2")
            } == cells_before
            assert doc.getRedlines().getCount() == redlines_before
            assert list(undo_mgr.getAllUndoActionTitles()) == undo_before

            outer.getCellByName("B2").setPropertyValue("IsProtected", False)
            inner = doc.createInstance("com.sun.star.text.TextTable")
            inner.initialize(1, 1)
            host = outer.getCellByName("B2")
            doc.setPropertyValue("RecordChanges", False)
            host.insertTextContent(host.getEnd(), inner, False)
            doc.setPropertyValue("RecordChanges", recording)
            inner.setName("ProtInner")
            inner.getCellByName("A1").setString("in1")
            host.setPropertyValue("IsProtected", True)
            redlines_before_in = doc.getRedlines().getCount()

            res_in = TableDelete().execute_safe(tool_ctx, name="ProtInner")
            assert res_in["status"] == "error" and res_in["code"] == "CELLS_PROTECTED", res_in
            assert "ProtOuter" in res_in["message"]
            assert doc.getTextTables().hasByName("ProtInner")
            assert doc.getRedlines().getCount() == redlines_before_in

            if not recording:
                host.setPropertyValue("IsProtected", False)
                TableDelete().execute_safe(tool_ctx, name="ProtInner")
                assert not doc.getTextTables().hasByName("ProtInner")

        # Protected child cell does not block deleting the outer table.
        host.setPropertyValue("IsProtected", False)
        inner.getCellByName("A1").setPropertyValue("IsProtected", True)
        res_outer = TableDelete().execute_safe(tool_ctx, name="ProtOuter")
        assert res_outer["status"] == "ok" and res_outer["pending_review"] is True, res_outer
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_table_insert_reports_tracked_when_recorded_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    res_plain = TableInsert().execute(tool_ctx, rows=1, columns=1)
    assert res_plain.get("status") == "ok", res_plain
    assert "tracked" not in res_plain
    assert doc.getTextTables().getCount() == 1

    doc.setPropertyValue("RecordChanges", True)
    try:
        res_rec = TableInsert().execute(tool_ctx, rows=1, columns=1)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert res_rec.get("status") == "ok", res_rec
    assert res_rec.get("tracked") is True
    assert res_rec.get("pending_review") is True
    assert "review_mode" not in res_rec
    assert doc.getTextTables().getCount() == 2

    reject_all_changes(doc, ctx)
    assert doc.getTextTables().getCount() == 1


def _cell_portions(cell):
    from plugin.framework.uno_context import enum_has_more

    runs = []
    paras = cell.createEnumeration()
    while enum_has_more(paras):
        portions = paras.nextElement().createEnumeration()
        while enum_has_more(portions):
            p = portions.nextElement()
            if p.getPropertyValue("TextPortionType") == "Text":
                runs.append(
                    (
                        p.getString(),
                        p.getPropertyValue("CharWeight"),
                        p.getPropertyValue("HyperLinkURL"),
                    )
                )
    return runs


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_keeps_run_formatting_one_undo_step_uno(ctx, doc):
    """Plain-text table_set_cell preserves run formatting/links and lands as one undo step."""
    table = insert_named_table(doc, "FmtTable", 1, 2)
    cell = table.getCellByName("A1")
    cur = cell.createTextCursor()
    cell.insertString(cur, "Fee: ", False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 150.0)
    cell.insertString(cur, "100", False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 100.0)
    cell.insertString(cur, " see ", False)
    cur.gotoEnd(False)
    cell.insertString(cur, "terms", True)
    cur.setPropertyValue("HyperLinkURL", "https://example.com")

    doc.setPropertyValue("RecordChanges", False)
    undo_mgr = doc.getUndoManager()
    titles_before = list(undo_mgr.getAllUndoActionTitles())

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = TableSetCell().execute_safe(tool_ctx, name="FmtTable", cell="A1", text="Fee: 200 see terms")
    assert res["status"] == "ok", res
    assert "tracked" not in res
    assert "pending_review" not in res

    runs = _cell_portions(cell)
    assert any(text == "Fee: " and weight == 100.0 for text, weight, _url in runs), runs
    assert any(text == "200" and weight == 150.0 for text, weight, _url in runs), runs
    assert any(text == " see " and weight == 100.0 for text, weight, _url in runs), runs
    assert any(text == "terms" and url == "https://example.com" for text, _w, url in runs), runs

    titles_after = list(undo_mgr.getAllUndoActionTitles())
    assert len(titles_after) == len(titles_before) + 1, (titles_before, titles_after)
    assert titles_after[0] == "WriterAgent: Set table cell", titles_after

    undo_mgr.undo()
    assert cell.getString() == "Fee: 100 see terms"
    restored = _cell_portions(cell)
    assert any(text == "100" and weight == 150.0 for text, weight, _url in restored), restored


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_recorded_while_user_records_uno(ctx, doc):
    """With RecordChanges on and review mode off, table_set_cell records and flags tracked/pending_review."""
    from plugin.framework.config import get_config, save

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        table = insert_named_table(doc, "UserRecTable", 1, 1)
        cell = table.getCellByName("A1")
        cur = cell.createTextCursor()
        cell.insertString(cur, "Fee ", False)
        cur.gotoEnd(False)
        cur.setPropertyValue("CharWeight", 150.0)
        cell.insertString(cur, "100", False)

        doc.setPropertyValue("RecordChanges", True)
        tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
        res = TableSetCell().execute_safe(tool_ctx, name="UserRecTable", cell="A1", text="Fee 200")
        assert res["status"] == "ok", res
        assert res.get("tracked") is True, res
        assert res.get("pending_review") is True, res
        assert "review_mode" not in res, res
        assert TableGetCells().execute(tool_ctx, name="UserRecTable")["cells"]["A1"] == "Fee 200"

        reject_all_changes(doc, ctx)
        assert cell.getString() == "Fee 100"
        runs = _cell_portions(cell)
        assert any(text == "100" and weight == 150.0 for text, weight, _url in runs), runs
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_review_record_mode_tags_agent_change_uno(ctx, doc):
    """In review record mode, table_set_cell records an agent-authored change and restores RecordChanges."""
    from plugin.framework.config import get_config, save
    from plugin.framework.uno_context import enum_has_more
    from plugin.writer import review_authors

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        table = insert_named_table(doc, "ReviewRecTable", 1, 1, {"A1": "Fee 100"})
        doc.setPropertyValue("RecordChanges", False)

        tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
        res = TableSetCell().execute_safe(tool_ctx, name="ReviewRecTable", cell="A1", text="Fee 200")
        assert res["status"] == "ok", res
        assert res.get("review_mode") == "record", res
        assert res.get("pending_review") is True, res
        assert doc.getPropertyValue("RecordChanges") is False

        redlines = doc.getRedlines().createEnumeration()
        found_agent_insert = False
        while enum_has_more(redlines):
            r = redlines.nextElement()
            if r.getPropertyValue("RedlineType") == "Insert" and r.getPropertyValue("RedlineAuthor") == review_authors.INSERT_AUTHOR:
                found_agent_insert = True
        assert found_agent_insert

        accept_all_changes(doc, ctx)
        assert table.getCellByName("A1").getString() == "Fee 200"
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_refuses_protected_cell_uno(ctx, doc):
    """table_set_cell refuses a protected cell or a cell inside a protected host cell."""
    outer = insert_named_table(doc, "ProtSetOuter", 2, 2, {"A1": "locked", "B1": "open"})
    outer.getCellByName("A1").setPropertyValue("IsProtected", True)

    host = outer.getCellByName("B2")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    host.insertTextContent(host.getStart(), inner, False)
    inner.setName("ProtSetInner")
    inner.getCellByName("A1").setString("nested")
    host.setPropertyValue("IsProtected", True)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res_a1 = TableSetCell().execute_safe(tool_ctx, name="ProtSetOuter", cell="A1", text="changed")
    assert res_a1["status"] == "error" and res_a1["code"] == "CELLS_PROTECTED", res_a1
    assert outer.getCellByName("A1").getString() == "locked"

    res_a1_noop = TableSetCell().execute_safe(tool_ctx, name="ProtSetOuter", cell="A1", text="locked")
    assert res_a1_noop["status"] == "ok" and res_a1_noop["old_text"] == "locked", res_a1_noop
    assert outer.getCellByName("A1").getString() == "locked"

    res_in = TableSetCell().execute_safe(tool_ctx, name="ProtSetInner", cell="A1", text="changed")
    assert res_in["status"] == "error" and res_in["code"] == "CELLS_PROTECTED", res_in
    assert inner.getCellByName("A1").getString() == "nested"

    res_b1 = TableSetCell().execute_safe(tool_ctx, name="ProtSetOuter", cell="B1", text="updated")
    assert res_b1["status"] == "ok", res_b1
    assert outer.getCellByName("B1").getString() == "updated"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_pending_deletion_uno(ctx, doc):
    """Pending deletion: refused on rewrite when Track Changes off, no-op on visible text, allowed when recording."""
    table = insert_named_table(doc, "DelCellTable", 1, 1, {"A1": "Fee 100 net"})
    cell = table.getCellByName("A1")
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur = cell.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(4, False)
        cur.goRight(4, True)
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    redlines_before = doc.getRedlines().getCount()
    assert redlines_before >= 1

    refused = TableSetCell().execute_safe(tool_ctx, name="DelCellTable", cell="A1", text="Total")
    assert refused["status"] == "error" and refused["code"] == "MATCH_CROSSES_DELETION", refused
    assert doc.getRedlines().getCount() == redlines_before
    assert TableGetCells().execute(tool_ctx, name="DelCellTable")["cells"]["A1"] == "Fee net"

    noop = TableSetCell().execute_safe(tool_ctx, name="DelCellTable", cell="A1", text="Fee net")
    assert noop["status"] == "ok" and noop["old_text"] == "Fee net", noop
    assert doc.getRedlines().getCount() == redlines_before

    doc.setPropertyValue("RecordChanges", True)
    try:
        rec = TableSetCell().execute_safe(tool_ctx, name="DelCellTable", cell="A1", text="Fee 500 net")
        assert rec["status"] == "ok" and rec.get("pending_review") is True, rec
        assert TableGetCells().execute(tool_ctx, name="DelCellTable")["cells"]["A1"] == "Fee 500 net"
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_formula_cell_becomes_text_uno(ctx, doc):
    """Writing to a formula cell clears its formula so later updates do not overwrite it."""
    table = insert_named_table(doc, "FormulaTable", 3, 1)
    table.getCellByName("A1").setValue(100)
    table.getCellByName("A2").setValue(250)
    a3 = table.getCellByName("A3")
    a3.setFormula("sum <A1:A2>")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = TableSetCell().execute_safe(tool_ctx, name="FormulaTable", cell="A3", text="999")
    assert res["status"] == "ok", res
    assert a3.getFormula() == ""
    assert write_report.CELL_RESET_WARNING.strip() in res.get("warnings", []), res

    um = doc.getUndoManager()
    um.undo()
    assert a3.getType().value == "FORMULA"
    assert a3.getFormula() == "sum <A1:A2>"
    assert a3.getString() == "350"
    um.redo()
    assert a3.getType().value == "TEXT"
    assert a3.getFormula() == ""
    assert a3.getString() == "999"

    table.getCellByName("A1").setValue(150)
    assert a3.getString() == "999"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_value_and_formula_crlf_single_linebreak_uno(ctx, doc):
    """CRLF in table_set_cell on a value or formula cell writes one line break, not two."""
    table = insert_named_table(doc, "ValueCrlfTable", 3, 1)
    a1 = table.getCellByName("A1")
    a1.setValue(100)
    a2 = table.getCellByName("A2")
    a2.setValue(250)
    a3 = table.getCellByName("A3")
    a3.setFormula("sum <A1:A2>")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res_val = TableSetCell().execute_safe(tool_ctx, name="ValueCrlfTable", cell="A1", text="L1\r\nL2")
    assert res_val["status"] == "ok", res_val
    res_fml = TableSetCell().execute_safe(tool_ctx, name="ValueCrlfTable", cell="A3", text="L3\r\nL4")
    assert res_fml["status"] == "ok", res_fml
    assert a3.getFormula() == ""
    assert normalize_linebreaks(a1.getString()) == "L1\nL2", repr(a1.getString())
    assert normalize_linebreaks(a3.getString()) == "L3\nL4", repr(a3.getString())


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_keeps_picture_uno(ctx, doc):
    """Writing '' or new text in a picture-only cell keeps the as-character graphic."""
    import base64
    import os
    import tempfile

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    table = insert_named_table(doc, "PicTable", 1, 1)
    cell = table.getCellByName("A1")
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(png)
        img_path = f.name
    try:
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", AS_CHARACTER)
        g.setPropertyValue("Width", 500)
        g.setPropertyValue("Height", 500)
        cell.insertTextContent(cell.getStart(), g, False)
    finally:
        os.unlink(img_path)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    empty_res = TableSetCell().execute_safe(tool_ctx, name="PicTable", cell="A1", text="")
    assert empty_res["status"] == "ok", empty_res
    assert doc.getGraphicObjects().getCount() == 1

    cap_res = TableSetCell().execute_safe(tool_ctx, name="PicTable", cell="A1", text="Caption")
    assert cap_res["status"] == "ok", cap_res
    assert doc.getGraphicObjects().getCount() == 1
    assert cell.getString() == "Caption"


@contextlib.contextmanager
def _review_mode(doc, mode):
    """'record': WriterAgent's Record review mode; 'user': review Off while the user records."""
    from plugin.framework.config import get_config, save

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record" if mode == "record" else "off"})
    doc.setPropertyValue("RecordChanges", mode == "user")
    try:
        yield
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev})


def _dispatch_in_cell(doc, ctx, table, cell_name, command):
    from plugin.framework.uno_context import execute_dispatch

    controller = doc.getCurrentController()
    controller.select(table.getCellByName(cell_name).getEnd())
    controller.getSelection()
    execute_dispatch(ctx, controller, command)


def _lettered_table(doc, name="T1"):
    """'Before.' / 3x3 table aa0..ii8 / 'After.'"""
    doc.getText().setString("Before.")
    table = _make_3x3_lettered_table(doc, name)
    doc.getText().insertString(doc.getText().getEnd(), "After.", False)
    return table


def _cells(table):
    return {n: table.getCellByName(n).getString() for n in table.getCellNames()}


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_keeps_tracked_row_insertion_anchor_uno(ctx, doc):
    """A recorded write into the first cell of a tracked inserted row keeps the row's U+200D Insert."""
    table = _lettered_table(doc)
    with recording_as(doc, ctx):
        _dispatch_in_cell(doc, ctx, table, "A1", ".uno:InsertRowsAfter")
    assert table.getRows().getCount() == 4
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    assert TableGetCells().execute(tool_ctx, name="T1", cell="A2")["cells"] == {"A2": ""}
    with _review_mode(doc, "record"):
        res = TableSetCell().execute_safe(tool_ctx, name="T1", cell="A2", text="new")
    assert res["status"] == "ok" and res["old_text"] == "" and res["tracked"] is True, res
    reject_all_changes(doc, ctx)
    assert table.getRows().getCount() == 3, _cells(table)


@native_test
@with_native_doc("writer", reuse=False)
def test_refused_delete_of_own_pending_table_keeps_its_insertion_uno(ctx, doc):
    """table_delete on the agent's own pending table refuses without dispatching; filling its cells still works."""
    _lettered_table(doc)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with _review_mode(doc, "record"):
        ins = TableInsert().execute_safe(tool_ctx, rows=2, columns=2, data=[["x1", "x2"], ["", "x4"]])
        assert ins["status"] == "ok", ins
        filled = TableSetCell().execute_safe(tool_ctx, name=ins["table_name"], cell="A2", text="x3")
        changed = TableSetCell().execute_safe(tool_ctx, name=ins["table_name"], cell="A1", text="y1")
        assert filled["status"] == "ok" and changed["status"] == "ok", (filled, changed)
        before = list_redlines(doc)
        res = TableDelete().execute_safe(tool_ctx, name=ins["table_name"])
    assert res["status"] == "error" and res["code"] == "TABLE_DELETE_NOT_TRACKABLE", res
    assert list_redlines(doc) == before
    reject_all_changes(doc, ctx)
    assert not doc.getTextTables().hasByName(ins["table_name"])


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_of_other_authors_pending_table_and_row_refused_uno(ctx, doc):
    """Deleting a table or a row that another author inserted is refused; Reject All still removes them."""
    table = _lettered_table(doc)
    with recording_as(doc, ctx):
        insert_named_table(doc, "TA", 2, 2, {"A1": "q1", "B1": "q2", "A2": "q3", "B2": "q4"})
        _dispatch_in_cell(doc, ctx, table, "A1", ".uno:InsertRowsAfter")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = list_redlines(doc)
    for mode in ("record", "user"):
        with _review_mode(doc, mode):
            res_table = TableDelete().execute_safe(tool_ctx, name="TA")
            res_row = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name="T1", index=1)
        assert res_table["status"] == "error" and res_table["code"] == "TABLE_DELETE_NOT_TRACKABLE", res_table
        assert res_row["status"] == "error" and res_row["code"] == "TABLE_DELETE_NOT_TRACKABLE", res_row
        assert list_redlines(doc) == before
    reject_all_changes(doc, ctx)
    assert not doc.getTextTables().hasByName("TA")
    assert table.getRows().getCount() == 3, _cells(table)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_of_table_holding_other_authors_pending_row_refused_uno(ctx, doc):
    """Deleting a table that holds another author's pending row insertion is refused; Reject All removes the row."""
    table = _lettered_table(doc)
    with recording_as(doc, ctx):
        _dispatch_in_cell(doc, ctx, table, "A1", ".uno:InsertRowsAfter")
        b2 = table.getCellByName("B2")
        b2.insertString(b2.getEnd(), "alice", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = list_redlines(doc)
    with _review_mode(doc, "record"):
        res = TableDelete().execute_safe(tool_ctx, name="T1")
    assert res["status"] == "error" and res["code"] == "TABLE_DELETE_NOT_TRACKABLE", res
    assert list_redlines(doc) == before
    reject_all_changes(doc, ctx)
    assert table.getRows().getCount() == 3, _cells(table)


@native_test
@with_native_doc("writer", reuse=False)
def test_column_delete_in_table_holding_pending_row_refused_uno(ctx, doc):
    """Deleting a column in a table holding a pending row insertion is refused; Reject All removes the row."""
    table = _lettered_table(doc)
    with recording_as(doc, ctx):
        _dispatch_in_cell(doc, ctx, table, "A1", ".uno:InsertRowsAfter")
        b2 = table.getCellByName("B2")
        b2.insertString(b2.getEnd(), "alice", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = list_redlines(doc)
    with _review_mode(doc, "record"):
        res = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="column", name="T1", index=2)
    assert res["status"] == "error" and res["code"] == "TABLE_DELETE_NOT_TRACKABLE", res
    assert list_redlines(doc) == before
    reject_all_changes(doc, ctx)
    assert table.getRows().getCount() == 3, _cells(table)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_of_table_whose_nested_table_holds_pending_row_refused_uno(ctx, doc):
    """Deleting a host table whose nested table holds a pending row insertion is refused; Reject All removes the row."""
    doc.getText().setString("Before.")
    host = insert_named_table(doc, "TH", 2, 2, {"B1": "hb1", "A2": "ha2", "B2": "hb2"})
    nested = insert_named_table(
        doc, "TN", 2, 2, {"A1": "n1", "B1": "n2", "A2": "n3", "B2": "n4"}, at=host.getCellByName("A1").getEnd()
    )
    with recording_as(doc, ctx):
        _dispatch_in_cell(doc, ctx, nested, "A1", ".uno:InsertRowsAfter")
        b2 = nested.getCellByName("B2")
        b2.insertString(b2.getEnd(), "alice", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = list_redlines(doc)
    with _review_mode(doc, "record"):
        res = TableDelete().execute_safe(tool_ctx, name="TH")
    assert res["status"] == "error" and res["code"] == "TABLE_DELETE_NOT_TRACKABLE", res
    assert list_redlines(doc) == before
    reject_all_changes(doc, ctx)
    assert nested.getRows().getCount() == 2, _cells(nested)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_of_table_holding_nested_pending_table_refused_uno(ctx, doc):
    """Deleting a host table that holds a nested pending table insertion is refused; Reject All removes the nested table."""
    doc.getText().setString("Before.")
    host = insert_named_table(doc, "TH", 2, 2, {"B1": "hb1", "A2": "ha2", "B2": "hb2"})
    with recording_as(doc, ctx, author="WriterAgent"):
        insert_named_table(doc, "TN", 1, 1, {"A1": "n"}, at=host.getCellByName("A1").getEnd())
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = list_redlines(doc)
    with _review_mode(doc, "record"):
        res = TableDelete().execute_safe(tool_ctx, name="TH")
    assert res["status"] == "error" and res["code"] == "TABLE_DELETE_NOT_TRACKABLE", res
    assert list_redlines(doc) == before
    reject_all_changes(doc, ctx)
    tables = doc.getTextTables()
    assert not tables.hasByName("TN")
    assert tables.hasByName("TH")


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_of_table_holding_own_pending_row_refused_uno(ctx, doc):
    """Deleting a table that holds the agent's own pending row insertion is refused; Reject All removes the row."""
    table = _lettered_table(doc)
    with recording_as(doc, ctx, author="WriterAgent"):
        _dispatch_in_cell(doc, ctx, table, "A1", ".uno:InsertRowsAfter")
        b2 = table.getCellByName("B2")
        b2.insertString(b2.getEnd(), "agent", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = list_redlines(doc)
    with _review_mode(doc, "record"):
        res = TableDelete().execute_safe(tool_ctx, name="T1")
    assert res["status"] == "error" and res["code"] == "TABLE_DELETE_NOT_TRACKABLE", res
    assert list_redlines(doc) == before
    reject_all_changes(doc, ctx)
    assert table.getRows().getCount() == 3, _cells(table)


@native_test
@with_native_doc("writer", reuse=False)
def test_struck_row_reported_and_write_refused_uno(ctx, doc):
    """A row pending deletion is listed in deleted_rows and table_set_cell refuses to write into it."""
    table = _lettered_table(doc)
    with recording_as(doc, ctx):
        _dispatch_in_cell(doc, ctx, table, "A2", ".uno:DeleteRows")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    cells = TableGetCells().execute(tool_ctx, name="T1")
    assert cells["deleted_rows"] == [1] and cells["cells"]["B2"] == "", cells
    listed = {t["name"]: t for t in TableList().execute(tool_ctx)["tables"]}
    assert listed["T1"]["deleted_rows"] == [1], listed
    for mode in ("record", "user", "off"):
        with _review_mode(doc, mode):
            res = TableSetCell().execute_safe(tool_ctx, name="T1", cell="B2", text="filled")
        assert res["status"] == "error" and res["code"] == "MATCH_CROSSES_DELETION", res
    accept_all_changes(doc, ctx)
    assert table.getRows().getCount() == 2, _cells(table)
    assert "deleted_rows" not in TableGetCells().execute(tool_ctx, name="T1")


@native_test
def test_recorded_set_cell_keeps_as_character_picture_uno(ctx):
    """A recorded table_set_cell strikes only the text of a cell, so Accept All keeps its picture."""
    for resolve, expected in ((accept_all_changes, "pic text"), (reject_all_changes, "c2")):
        with TestingFactory.native_doc(ctx, doc_type="writer", hidden=True, reuse=False) as d:
            cell = _lettered_table(d).getCellByName("C2")
            graphic = d.createInstance("com.sun.star.text.TextGraphicObject")
            graphic.setPropertyValue("AnchorType", AS_CHARACTER)
            cell.insertTextContent(cell.getEnd(), graphic, False)
            tool_ctx = TestingFactory.create_context(doc=d, ctx=ctx, env="native")
            with _review_mode(d, "record"):
                res = TableSetCell().execute_safe(tool_ctx, name="T1", cell="C2", text="pic text")
            assert res["status"] == "ok" and res["tracked"] is True, res
            resolve(d, ctx)
            assert d.getGraphicObjects().getCount() == 1
            assert cell.getString() == expected


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_refuses_formula_and_value_cells_uno(ctx, doc):
    """While recording, a formula or number cell is refused because Reject would not bring it back."""
    table = insert_named_table(doc, "FormulaTable", 3, 1)
    table.getCellByName("A1").setValue(1)
    table.getCellByName("A2").setValue(2)
    total = table.getCellByName("A3")
    total.setFormula("sum <A1:A2>")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    for mode in ("record", "user"):
        for cell_name in ("A1", "A3"):
            with _review_mode(doc, mode):
                res = TableSetCell().execute_safe(tool_ctx, name="FormulaTable", cell=cell_name, text="total")
            assert res["status"] == "error" and res["code"] == "CELL_VALUE_NOT_TRACKABLE", res
    assert total.getFormula() == "sum <A1:A2>"
    assert table.getCellByName("A1").getValue() == 1
    assert doc.getRedlines().getCount() == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_refuses_other_authors_inserted_table_or_row_text_uno(ctx, doc):
    """Recorded writes over another author's pending table or row insertion are refused; Reject All still removes them."""
    table = _lettered_table(doc)
    with recording_as(doc, ctx):
        insert_named_table(doc, "TA", 2, 2, {"A1": "q1", "B1": "q2", "A2": "q3", "B2": "q4"})
        _dispatch_in_cell(doc, ctx, table, "A1", ".uno:InsertRowsAfter")
        b2 = table.getCellByName("B2")
        b2.insertString(b2.getEnd(), "alice", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = list_redlines(doc)
    for mode in ("record", "user"):
        with _review_mode(doc, mode):
            res_table = TableSetCell().execute_safe(tool_ctx, name="TA", cell="A1", text="zz")
            res_row = TableSetCell().execute_safe(tool_ctx, name="T1", cell="B2", text="zz")
        assert res_table["status"] == "error" and res_table["code"] == "CELL_IN_PENDING_INSERTION", res_table
        assert res_row["status"] == "error" and res_row["code"] == "CELL_IN_PENDING_INSERTION", res_row
        assert list_redlines(doc) == before
    with _review_mode(doc, "record"):
        res_empty = TableSetCell().execute_safe(tool_ctx, name="T1", cell="C2", text="zz")
    assert res_empty["status"] == "ok" and res_empty["tracked"] is True, res_empty
    reject_all_changes(doc, ctx)
    assert not doc.getTextTables().hasByName("TA")
    assert table.getRows().getCount() == 3, _cells(table)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_refuses_other_authors_inserted_nested_host_uno(ctx, doc):
    """Recorded table_set_cell on a host cell of another author's pending table insertion is refused."""
    with recording_as(doc, ctx):
        ta = insert_named_table(doc, "TA", 2, 2, {"A1": "q1", "B1": "q2", "A2": "q3", "B2": "q4"})
        cell = ta.getCellByName("A1")
        nested = doc.createInstance("com.sun.star.text.TextTable")
        nested.initialize(1, 1)
        cell.insertTextContent(cell.getEnd(), nested, False)
        nested.setName("TN")
        nested.getCellByName("A1").setString("inner")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = list_redlines(doc)
    for mode in ("record", "user"):
        with _review_mode(doc, mode):
            res = TableSetCell().execute_safe(tool_ctx, name="TA", cell="A1", text="zz")
        assert res["status"] == "error" and res["code"] == "CELL_IN_PENDING_INSERTION", res
        assert list_redlines(doc) == before
    reject_all_changes(doc, ctx)
    assert not doc.getTextTables().hasByName("TA")


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_refuses_word_inserted_row_text_uno(ctx, doc):
    """A Word row insertion (row_changes.docx) refuses a recorded write over its text."""
    import tempfile
    from pathlib import Path

    from tests.writer.corpus_fixture import ROW_CHANGES

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "row_changes.docx"
        ROW_CHANGES.write(path)
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as d:
            table = d.getTextTables().getByIndex(0)
            tool_ctx = TestingFactory.create_context(doc=d, ctx=ctx, env="native")
            with _review_mode(d, "record"):
                res = TableSetCell().execute_safe(tool_ctx, name=table.getName(), cell="A2", text="Newer")
            assert res["status"] == "error" and res["code"] == "CELL_IN_PENDING_INSERTION", res
            reject_all_changes(d, ctx)
            assert table.getRows().getCount() == 3, _cells(table)


@native_test
@with_native_doc("writer", reuse=False)
def test_own_table_stays_writable_beside_foreign_table_inserted_at_document_start_uno(ctx, doc):
    """Another author's table insertion that starts at a table node does not block the agent's own table."""
    text = doc.getText()
    text.setString("After.")
    with recording_as(doc, ctx):
        table = doc.createInstance("com.sun.star.text.TextTable")
        table.initialize(1, 2)
        text.insertTextContent(text.getStart(), table, False)
        table.setName("TA")
        table.getCellByName("A1").setString("q1")
    doc.getCurrentController().select(text.getEnd())
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with _review_mode(doc, "record"):
        ins = TableInsert().execute_safe(tool_ctx, rows=1, columns=2, data=[["x1", ""]])
        assert ins["status"] == "ok", ins
        res = TableSetCell().execute_safe(tool_ctx, name=ins["table_name"], cell="B1", text="x2")
    assert res["status"] == "ok" and res["tracked"] is True, res


def _grid(table):
    return [(name, table.getCellByName(name).getString()) for name in table.getCellNames()]


@native_test
@with_native_doc("writer", reuse=False)
def test_row_insert_in_record_mode_is_tracked_and_merge_is_flagged_uno(ctx, doc):
    """Record mode: a row insert is recorded and Reject All removes it; a merge says it is not tracked."""
    table = insert_named_table(doc, "RecBand", 2, 2, {"A1": "a1", "B1": "b1", "A2": "a2", "B2": "b2"})
    before = _grid(table)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with _review_mode(doc, "record"):
        inserted = ManageTableStructure().execute(tool_ctx, action="insert", axis="row", name="RecBand", index=1)
        merged = TableMergeCells().execute(tool_ctx, name="RecBand", cell_range="A1:B1")
    assert inserted["status"] == "ok", inserted
    assert inserted.get("tracked") is True and inserted.get("pending_review") is True, inserted
    assert merged["status"] == "ok", merged
    assert merged.get("tracked") is False and merged.get("warning"), merged
    assert doc.getPropertyValue("RecordChanges") is False

    doc.getUndoManager().undo()  # the merge, which Reject cannot take back
    reject_all_changes(doc, ctx)
    assert _grid(doc.getTextTables().getByName("RecBand")) == before


@native_test
@with_native_doc("writer", reuse=False)
def test_set_cell_to_its_struck_text_is_refused_uno(ctx, doc):
    """A cell whose text is a pending deletion cannot be "set" back to that text: nothing would be written."""
    table = insert_named_table(doc, "StruckSet", 1, 2, {"A1": "keep", "B1": "ee4"})
    strike_substring(doc, table.getCellByName("B1"), "ee4", ctx=ctx, author="Alice")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with _review_mode(doc, "record"):
        res = TableSetCell().execute_safe(tool_ctx, name="StruckSet", cell="B1", text="ee4")
    assert res["status"] == "error", res
    assert res.get("code") == "CELL_TEXT_IS_PENDING_DELETION", res


@native_test
@with_native_doc("writer", reuse=False)
def test_deleting_an_already_struck_table_reports_nothing_new_uno(ctx, doc):
    """Deleting a table that is already a pending tracked deletion is not reported as a new tracked change."""
    table = insert_named_table(doc, "AliceGone", 1, 2, {"A1": "one", "B1": "two"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.setPropertyValue("RecordChanges", True)
    try:
        first = TableDelete().execute(tool_ctx, name="AliceGone")
        assert first.get("tracked") is True, first
        second = TableDelete().execute(tool_ctx, name="AliceGone")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert second["status"] == "ok", second
    assert "tracked" not in second and second.get("pending_review") is True, second
    assert "already marked for deletion" in second["message"], second
    assert doc.getTextTables().hasByName("AliceGone") and table.getCellByName("A1").getString() == "one"


@native_test
@with_native_doc("writer", reuse=False)
def test_band_delete_refuses_a_table_nested_in_a_protected_cell_uno(ctx, doc):
    """A row of a table nested in a protected host cell is protected too, as for table_set_cell."""
    outer = insert_named_table(doc, "ProtHostOuter", 1, 1)
    host = outer.getCellByName("A1")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(2, 1)
    host.insertTextContent(host.getStart(), inner, False)
    inner.setName("ProtHostInner")
    inner.getCellByName("A1").setString("Inner 1")
    inner.getCellByName("A2").setString("Inner 2")
    host.setPropertyValue("IsProtected", True)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="ProtHostInner", index=0)
    assert res["status"] == "error" and res.get("code") == "CELLS_PROTECTED", res
    assert inner.getRows().getCount() == 2


@native_test
@with_native_doc("writer", reuse=False)
def test_apply_content_refuses_a_match_in_a_protected_cell_uno(ctx, doc):
    """apply_content refuses to change text in a protected cell, as table_set_cell does."""
    table = insert_named_table(doc, "ProtApply", 1, 2, {"A1": "open text", "B1": "locked ee4"})
    table.getCellByName("B1").setPropertyValue("IsProtected", True)
    tool_ctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="ee4", content=["ee5"])
    assert res["status"] == "error" and res.get("code") == "CELLS_PROTECTED", res
    assert table.getCellByName("B1").getString() == "locked ee4"
    ok = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="open", content=["free"])
    assert ok["status"] == "ok", ok


@native_test
@with_native_doc("writer", reuse=False)
def test_split_and_column_insert_in_record_mode_report_what_was_recorded_uno(ctx, doc):
    """Record mode: a split into rows and a column insert are tracked and Reject All removes them;
    a split into columns is not recorded and says so."""
    rows_table = insert_named_table(doc, "RecSplitRows", 2, 2, {"A1": "a1", "B1": "b1", "A2": "a2", "B2": "b2"})
    insert_named_table(doc, "RecSplitCols", 1, 2, {"A1": "x1", "B1": "y1"})
    rows_before = _grid(rows_table)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with _review_mode(doc, "record"):
        split_rows = TableSplitCell().execute(tool_ctx, name="RecSplitRows", cell="B2", direction="rows", parts=2)
        col_insert = ManageTableStructure().execute(tool_ctx, action="insert", axis="column", name="RecSplitRows", index=1)
        split_cols = TableSplitCell().execute(tool_ctx, name="RecSplitCols", cell="B1", direction="columns", parts=2)
    assert split_rows["status"] == "ok", split_rows
    assert split_rows.get("tracked") is True and split_rows.get("pending_review") is True, split_rows
    assert col_insert["status"] == "ok", col_insert
    assert col_insert.get("tracked") is True and col_insert.get("pending_review") is True, col_insert
    assert split_cols["status"] == "ok", split_cols
    assert split_cols.get("tracked") is False and "not into columns" in split_cols.get("warning", ""), split_cols
    assert doc.getPropertyValue("RecordChanges") is False

    reject_all_changes(doc, ctx)
    assert _grid(doc.getTextTables().getByName("RecSplitRows")) == rows_before
    assert len(doc.getTextTables().getByName("RecSplitCols").getCellNames()) == 3


@native_test
@with_native_doc("writer", reuse=False)
def test_table_insert_with_data_is_one_undo_step_with_review_off_uno(ctx, doc):
    """With review Off, one Undo removes the table and every filled cell, with or without the user's recording."""
    from plugin.framework.config import get_config, save

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        for user_records in (False, True):
            doc.setPropertyValue("RecordChanges", user_records)
            try:
                res = TableInsert().execute(tool_ctx, rows=2, columns=2, data=[["a", "b"], ["c", "d"]])
            finally:
                doc.setPropertyValue("RecordChanges", False)
            assert res.get("status") == "ok", res
            assert doc.getTextTables().getCount() == 1

            doc.getUndoManager().undo()

            assert doc.getTextTables().getCount() == 0, user_records
            assert doc.getRedlines().getCount() == 0, user_records
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_merge_refuses_protected_cell_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    tbl.setName("MergeProt")
    doc.getText().insertTextContent(doc.getText().getEnd(), tbl, False)
    tbl.getCellByName("B1").setPropertyValue("IsProtected", True)
    before = tuple(tbl.getCellNames())

    res = TableMergeCells().execute_safe(tool_ctx, name="MergeProt", cell_range="A1:B1")
    assert res["status"] == "error" and res["code"] == "CELLS_PROTECTED", res
    assert tuple(tbl.getCellNames()) == before


@native_test
@with_native_doc("writer", reuse=False)
def test_unrecorded_set_cell_refuses_other_authors_inserted_text_uno(ctx, doc):
    """With Track Changes off, table_set_cell refuses another author's row-insertion anchor, inserted cell text, and inserted table."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t1 = _lettered_table(doc, "T1")
    with recording_as(doc, ctx, author="Alice"):
        _dispatch_in_cell(doc, ctx, t1, "A1", ".uno:InsertRowsAfter")
        t1.getCellByName("B2").setString("alice")
        insert_named_table(doc, "TA", 2, 2, {"A1": "ta1"})

    assert t1.getRows().getCount() == 4
    redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
    with _review_mode(doc, "off"):
        for tbl_name, cell_name in (("T1", "A2"), ("T1", "B2"), ("TA", "A1"), ("TA", "B2")):
            res = TableSetCell().execute_safe(tool_ctx, name=tbl_name, cell=cell_name, text="zz")
            assert res.get("status") == "error", (tbl_name, cell_name, res)
            assert res.get("code") == "MATCH_IN_PENDING_INSERTION", (tbl_name, cell_name, res)
            assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

    reject_all_changes(doc, ctx)
    assert t1.getRows().getCount() == 3
    assert not doc.getTextTables().hasByName("TA")


@native_test
@with_native_doc("writer", reuse=False)
def test_table_insert_refuses_protected_host_and_section_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()

    host = doc.createInstance("com.sun.star.text.TextTable")
    host.initialize(1, 1)
    host.setName("HostProt")
    text.insertTextContent(text.getEnd(), host, False)
    host.getCellByName("A1").setPropertyValue("IsProtected", True)

    res_host = TableInsert().execute_safe(tool_ctx, rows=1, columns=1, parent="HostProt", cell="A1")
    assert res_host["status"] == "error" and res_host["code"] == "CELLS_PROTECTED", res_host
    assert doc.getTextTables().getCount() == 1

    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("ProtInsertSec")
    text.insertTextContent(text.getEnd(), sec, False)
    sec.getAnchor().setString("Inside section")
    sec.setPropertyValue("IsProtected", True)
    caret = sec.getAnchor().getStart()
    doc.getCurrentController().select(caret)

    res_sec = TableInsert().execute_safe(tool_ctx, rows=1, columns=1)
    assert res_sec["status"] == "error" and res_sec["code"] == "PROTECTED_SECTION", res_sec
    assert doc.getTextTables().getCount() == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_unrecorded_set_cell_host_checks_host_paragraphs_uno(ctx, doc):
    """With Track Changes off, a nested-host cell checks its host paragraphs for pending deletions and foreign insertions, not the nested table."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    def _setup_host():
        reject_all_changes(doc, ctx)
        doc.getText().setString("")
        outer = insert_named_table(doc, "Outer", 2, 2, {"A1": "a1", "B2": "host text here"})
        res_ins = TableInsert().execute(
            tool_ctx, parent="Outer", cell="B2", rows=1, columns=1, data=[["N1"]]
        )
        assert res_ins.get("status") == "ok", res_ins
        return outer, doc.getTextTables().getByName(res_ins["table_name"])

    with _review_mode(doc, "off"):
        # (a) Alice's deletion in host text is refused with MATCH_CROSSES_DELETION.
        outer, _inner = _setup_host()
        with recording_as(doc, ctx, author="Alice"):
            strike_substring(doc, outer.getCellByName("B2"), "here")
        res_del = TableSetCell().execute_safe(tool_ctx, name="Outer", cell="B2", text="rewritten")
        assert res_del.get("status") == "error" and res_del.get("code") == "MATCH_CROSSES_DELETION", res_del
        reject_all_changes(doc, ctx)
        assert TableGetCells().execute(tool_ctx, name="Outer")["cells"]["B2"] == "host text here"

        # (b) Alice's insertion in host text is refused with MATCH_IN_PENDING_INSERTION.
        outer, _inner = _setup_host()
        host_cell = outer.getCellByName("B2")
        cur = host_cell.createTextCursor()
        cur.gotoStart(False)
        with recording_as(doc, ctx, author="Alice"):
            host_cell.insertString(cur, "ALICE ", False)
        res_ins_host = TableSetCell().execute_safe(tool_ctx, name="Outer", cell="B2", text="rewritten")
        assert res_ins_host.get("status") == "error" and res_ins_host.get("code") == "MATCH_IN_PENDING_INSERTION", res_ins_host
        reject_all_changes(doc, ctx)
        assert TableGetCells().execute(tool_ctx, name="Outer")["cells"]["B2"] == "host text here"

        # (c) Alice's insertion only inside the nested table does not block rewriting the host paragraphs.
        _outer, inner = _setup_host()
        inner_cell = inner.getCellByName("A1")
        icur = inner_cell.createTextCursor()
        icur.gotoEnd(False)
        with recording_as(doc, ctx, author="Alice"):
            inner_cell.insertString(icur, " alice", False)
        res_ok = TableSetCell().execute_safe(tool_ctx, name="Outer", cell="B2", text="rewritten")
        assert res_ok.get("status") == "ok", res_ok
        assert TableGetCells().execute(tool_ctx, name="Outer")["cells"]["B2"] == "rewritten"
        assert inner.getCellByName("A1").getString() == "N1 alice"


@native_test
@with_native_doc("writer", reuse=False)
def test_unrecorded_set_cell_refuses_cell_of_other_authors_inserted_row_uno(ctx, doc):
    """With Track Changes off, writing into an empty cell of another author's inserted row is refused; own/office rows stay editable and recorded writes work."""
    from plugin.writer import review_authors

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t1 = _lettered_table(doc, "T1")
    with recording_as(doc, ctx, author="Alice"):
        _dispatch_in_cell(doc, ctx, t1, "A1", ".uno:InsertRowsAfter")

    with _review_mode(doc, "off"):
        res = TableSetCell().execute_safe(tool_ctx, name="T1", cell="C2", text="zz")
        assert res.get("status") == "error", res
        assert res.get("code") == "MATCH_IN_PENDING_INSERTION", res
    reject_all_changes(doc, ctx)
    assert t1.getRows().getCount() == 3

    # Agent's own row and the office user's own row remain editable with Track Changes off.
    for idx, own_author in enumerate((review_authors.INSERT_AUTHOR, review_authors.office_author(ctx)), start=2):
        tbl_name = f"T{idx}"
        tbl = _lettered_table(doc, tbl_name)
        with recording_as(doc, ctx, author=own_author):
            _dispatch_in_cell(doc, ctx, tbl, "A1", ".uno:InsertRowsAfter")
        with _review_mode(doc, "off"):
            res_own = TableSetCell().execute_safe(tool_ctx, name=tbl_name, cell="C2", text="ok")
            assert res_own.get("status") == "ok", (own_author, res_own)
        reject_all_changes(doc, ctx)

    # With Track Changes on, writing into Alice's inserted row succeeds and Reject All removes the row.
    t4 = _lettered_table(doc, "T4")
    with recording_as(doc, ctx, author="Alice"):
        _dispatch_in_cell(doc, ctx, t4, "A1", ".uno:InsertRowsAfter")
    with _review_mode(doc, "record"):
        res_rec = TableSetCell().execute_safe(tool_ctx, name="T4", cell="C2", text="zz")
        assert res_rec.get("status") == "ok", res_rec
    reject_all_changes(doc, ctx)
    assert t4.getRows().getCount() == 3


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_refuses_other_authors_format_change_uno(ctx, doc):
    """While recording, table_set_cell refuses a cell carrying another author's pending Format redline."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t1 = _lettered_table(doc, "T1")
    b1 = t1.getCellByName("B1")
    cur = b1.createTextCursor()
    cur.gotoEnd(True)
    before_weight = cur.getPropertyValue("CharWeight")
    with recording_as(doc, ctx, author="Bob"):
        cur.setPropertyValue("CharWeight", 150.0)
    assert cur.getPropertyValue("CharWeight") == 150.0
    redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
    assert redlines_before == [("Format", "Bob")], redlines_before

    with _review_mode(doc, "record"):
        res = TableSetCell().execute_safe(tool_ctx, name="T1", cell="B1", text="new text")
        assert res.get("status") == "error", res
        assert res.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

    with _review_mode(doc, "off"):
        res_off = TableSetCell().execute_safe(tool_ctx, name="T1", cell="B1", text="new text")
        assert res_off.get("status") == "error", res_off
        assert res_off.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res_off
        assert b1.getString() == "b1"
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

    reject_all_changes(doc, ctx)
    assert b1.getString() == "b1"
    after_cur = b1.createTextCursor()
    after_cur.gotoEnd(True)
    assert after_cur.getPropertyValue("CharWeight") == before_weight, (
        before_weight,
        after_cur.getPropertyValue("CharWeight"),
    )


def _bold_as_bob(doc, ctx, cell, word):
    """Select *word* in *cell* and make it bold as another author, leaving a pending Format redline."""
    cur = cell.createTextCursor()
    cur.gotoEnd(False)
    cur.goLeft(len(word), True)
    assert cur.getString() == word
    before = cur.getPropertyValue("CharWeight")
    with recording_as(doc, ctx, author="Bob"):
        cur.setPropertyValue("CharWeight", 150.0)
    return cur, before


@native_test
@with_native_doc("writer", reuse=False)
def test_set_cell_edits_beside_other_authors_format_change_uno(ctx, doc):
    """table_set_cell edits words away from another author's Format redline; overlapping words refuse."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(doc, "BesideFmt", 1, 1, {"A1": "alpha beta gamma"})
    cell = tbl.getCellByName("A1")
    cur, before_weight = _bold_as_bob(doc, ctx, cell, "gamma")
    redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
    assert redlines_before == [("Format", "Bob")], redlines_before

    with _review_mode(doc, "off"):
        res = TableSetCell().execute_safe(tool_ctx, name="BesideFmt", cell="A1", text="omega beta gamma")
        assert res.get("status") == "ok", res
        assert cell.getString() == "omega beta gamma"
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        res_over = TableSetCell().execute_safe(tool_ctx, name="BesideFmt", cell="A1", text="omega beta delta")
        assert res_over.get("status") == "error", res_over
        assert res_over.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res_over
        assert cell.getString() == "omega beta gamma"

    with _review_mode(doc, "record"):
        res_rec = TableSetCell().execute_safe(tool_ctx, name="BesideFmt", cell="A1", text="omega zeta gamma")
        assert res_rec.get("status") == "ok", res_rec
        assert res_rec.get("tracked") is True, res_rec

    reject_all_changes(doc, ctx)
    assert cell.getString() == "omega beta gamma"
    after = cell.createTextCursor()
    after.gotoEnd(False)
    after.goLeft(5, True)
    assert after.getString() == "gamma"
    assert after.getPropertyValue("CharWeight") == before_weight


@native_test
@with_native_doc("writer", reuse=False)
def test_set_cell_multi_paragraph_checks_written_lines_only_uno(ctx, doc):
    """A multi-line table_set_cell checks the changed lines and the paragraphs a trim deletes, not the whole cell.
    A refused trim undoes the lines it already wrote, and in Record mode leaves none of their Delete/Insert redlines."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(doc, "MultiFmt", 1, 1, {"A1": "alpha"})
    cell = tbl.getCellByName("A1")
    cur = cell.createTextCursor()
    for line in ("beta", "gamma"):
        cur.gotoEnd(False)
        cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cell.insertString(cur, line, False)
    first = cell.createTextCursor()
    first.goRight(5, True)
    assert first.getString() == "alpha"
    with recording_as(doc, ctx, author="Bob"):
        first.setPropertyValue("CharWeight", 150.0)

    def _paras():
        return [el.getString() for el in iter_elements(cell.createEnumeration())]

    with _review_mode(doc, "off"):
        res = TableSetCell().execute_safe(tool_ctx, name="MultiFmt", cell="A1", text="alpha\nbeta2\ngamma")
        assert res.get("status") == "ok", res
        assert _paras() == ["alpha", "beta2", "gamma"]
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Format", "Bob")]

        last = cell.createTextCursor()
        last.gotoEnd(False)
        last.goLeft(5, True)
        assert last.getString() == "gamma"
        with recording_as(doc, ctx, author="Bob"):
            last.setPropertyValue("CharWeight", 150.0)

        res_trim = TableSetCell().execute_safe(tool_ctx, name="MultiFmt", cell="A1", text="alpha\nbeta3")
        assert res_trim.get("status") == "error", res_trim
        assert res_trim.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res_trim
        assert _paras() == ["alpha", "beta2", "gamma"]

    with _review_mode(doc, "record"):
        res_rec = TableSetCell().execute_safe(tool_ctx, name="MultiFmt", cell="A1", text="alpha\nbeta3")
    assert res_rec.get("status") == "error", res_rec
    assert res_rec.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res_rec
    assert _paras() == ["alpha", "beta2", "gamma"]
    assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Format", "Bob"), ("Format", "Bob")]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_over_own_format_change_flags_style_unreviewed_uno(ctx, doc):
    """Over the agent's own pending Format redline, table_set_cell goes ahead with style_unreviewed and a warning."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(doc, "OwnFmt", 1, 1, {"A1": "b1 old"})
    cell = tbl.getCellByName("A1")
    cur = cell.createTextCursor()
    cur.gotoEnd(False)
    cur.goLeft(3, True)
    assert cur.getString() == "old"
    with recording_as(doc, ctx, review_authors.INSERT_AUTHOR):
        cur.setPropertyValue("CharWeight", 150.0)

    with _review_mode(doc, "record"):
        res = TableSetCell().execute_safe(tool_ctx, name="OwnFmt", cell="A1", text="b1 new")
    assert res.get("status") == "ok", res
    assert res.get("style_unreviewed") is True, res
    assert OWN_FORMAT_CHANGE_WARNING in res.get("warnings", []), res


@native_test
@with_native_doc("writer", reuse=False)
def test_split_and_insert_refuse_protected_content_uno(ctx, doc):
    """table_split_cell and table_manage_structure insert refuse protected cells, sections, and host cells."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    for idx, mode in enumerate(("off", "record")):
        doc.getText().setString("")
        t_name = f"Prot_{idx}"
        tbl = insert_named_table(doc, t_name, 2, 2, {"A1": "a1", "B1": "b1", "A2": "a2", "B2": "b2"})
        tbl.getCellByName("A1").setPropertyValue("IsProtected", True)
        try:
            with _review_mode(doc, mode):
                cells_before = len(tbl.getCellNames())
                rows_before = tbl.getRows().getCount()
                cols_before = tbl.getColumns().getCount()

                split_res = TableSplitCell().execute_safe(
                    tool_ctx, name=t_name, cell="A1", direction="rows", parts=2
                )
                assert split_res.get("code") == "CELLS_PROTECTED", split_res
                assert len(tbl.getCellNames()) == cells_before

                row_res = ManageTableStructure().execute_safe(
                    tool_ctx, action="insert", axis="row", name=t_name, index=0
                )
                assert row_res.get("code") == "CELLS_PROTECTED", row_res
                assert tbl.getRows().getCount() == rows_before

                col_res = ManageTableStructure().execute_safe(
                    tool_ctx, action="insert", axis="column", name=t_name, index=0
                )
                assert col_res.get("code") == "CELLS_PROTECTED", col_res
                assert tbl.getColumns().getCount() == cols_before

                ok_row = ManageTableStructure().execute_safe(
                    tool_ctx, action="insert", axis="row", name=t_name, index=1
                )
                assert ok_row.get("status") == "ok", ok_row
                assert tbl.getRows().getCount() == rows_before + 1
        finally:
            tbl.getCellByName("A1").setPropertyValue("IsProtected", False)

        if mode == "record":
            reject_all_changes(doc, ctx)

        # Table in a protected section
        sec_t_name = f"SecT_{idx}"
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName(f"LockedSec_{idx}")
        doc.getText().insertTextContent(doc.getText().getEnd(), sec, False)
        sec_tbl = doc.createInstance("com.sun.star.text.TextTable")
        sec_tbl.initialize(2, 2)
        sec_tbl.setName(sec_t_name)
        sec_anchor = sec.getAnchor()
        sec_anchor.getText().insertTextContent(sec_anchor.getStart(), sec_tbl, False)
        sec_tbl.getCellByName("A1").setString("x")
        sec.setPropertyValue("IsProtected", True)
        try:
            with _review_mode(doc, mode):
                assert (
                    TableSplitCell()
                    .execute_safe(tool_ctx, name=sec_t_name, cell="A1", direction="columns", parts=2)
                    .get("code")
                    == "PROTECTED_SECTION"
                )
                assert (
                    ManageTableStructure()
                    .execute_safe(tool_ctx, action="insert", axis="row", name=sec_t_name, index=0)
                    .get("code")
                    == "PROTECTED_SECTION"
                )
        finally:
            sec.setPropertyValue("IsProtected", False)

        # Nested table in a protected host cell
        host_name = f"Host_{idx}"
        nested_name = f"Nested_{idx}"
        host_tbl = insert_named_table(doc, host_name, 2, 2, {"B2": ""})
        host_cell = host_tbl.getCellByName("B2")
        nested = doc.createInstance("com.sun.star.text.TextTable")
        nested.setName(nested_name)
        nested.initialize(1, 1)
        host_cell.insertTextContent(host_cell.createTextCursor(), nested, False)
        host_cell.setPropertyValue("IsProtected", True)
        try:
            with _review_mode(doc, mode):
                n_res = TableSplitCell().execute_safe(
                    tool_ctx, name=nested_name, cell="A1", direction="rows", parts=2
                )
                assert n_res.get("code") == "CELLS_PROTECTED", n_res
                assert "B2" in n_res.get("message", ""), n_res
        finally:
            host_cell.setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_beside_objects_keeps_alignment_and_refuses_overwrite_uno(ctx, doc):
    """table_set_cell keeps comments, pictures, frames, footnotes, and fields aligned and refuses overwriting them."""
    doc.setPropertyValue("RecordChanges", False)
    tbl = insert_named_table(doc, "ObjCells", 2, 3)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()

    def _annotation_count() -> int:
        n = 0
        e = doc.getTextFields().createEnumeration()
        while enum_has_more(e):
            if e.nextElement().supportsService("com.sun.star.text.textfield.Annotation"):
                n += 1
        return n

    def _non_annotation_field_count() -> int:
        n = 0
        e = doc.getTextFields().createEnumeration()
        while enum_has_more(e):
            if not e.nextElement().supportsService("com.sun.star.text.textfield.Annotation"):
                n += 1
        return n

    # A1: range comment on "clause" -> edit word after comment.
    a1 = tbl.getCellByName("A1")
    a1.setString("Reviewed clause text")
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.setPropertyValue("Author", "Al")
    ann.setPropertyValue("Content", "check")
    c = a1.createTextCursor()
    c.gotoStart(False)
    c.goRight(9, False)
    c.goRight(6, True)
    a1.insertTextContent(c, ann, True)
    r = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="A1", text="Reviewed clause wording")
    assert r.get("status") == "ok", r
    assert a1.getString() == "Reviewed clause wording"
    assert _annotation_count() == 1

    # B1: as-character picture -> edit word after picture.
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGP4z8DAwMDAxMAAAAYGAQHq0s1OAAAAAElFTkSuQmCC"
    )
    b1 = tbl.getCellByName("B1")
    b1.setString("Signature:  (authorised)")
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.write(fd, png)
    os.close(fd)
    try:
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", AS_CHARACTER)
        g.setPropertyValue("Width", 400)
        g.setPropertyValue("Height", 400)
        c = b1.createTextCursor()
        c.gotoStart(False)
        c.goRight(11, False)
        b1.insertTextContent(c, g, False)
    finally:
        os.unlink(img_path)
    r = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="B1", text="Signature:  (approved)")
    assert r.get("status") == "ok", r
    assert b1.getString() == "Signature:  (approved)"
    assert doc.getGraphicObjects().getCount() == 1

    # C1: as-character frame -> edit word before frame; crossing frame refuses naming Frame.
    c1 = tbl.getCellByName("C1")
    c1.setString("object  inline")
    fr = doc.createInstance("com.sun.star.text.TextFrame")
    fr.setPropertyValue("AnchorType", AS_CHARACTER)
    c = c1.createTextCursor()
    c.gotoStart(False)
    c.goRight(7, False)
    c1.insertTextContent(c, fr, False)
    r = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="C1", text="thing  inline")
    assert r.get("status") == "ok", r
    assert c1.getString() == "thing  inline"
    assert doc.getTextFrames().getCount() == 1
    ref_fr = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="C1", text="replaced")
    assert ref_fr.get("status") == "error", ref_fr
    assert ref_fr.get("code") == "OBJECT_IN_REPLACE_RANGE", ref_fr
    assert "Frame" in ref_fr.get("message", ""), ref_fr
    assert c1.getString() == "thing  inline"
    assert doc.getTextFrames().getCount() == 1

    # A2: footnote -> edit word before and after footnote; dropping label refuses naming Footnote.
    a2 = tbl.getCellByName("A2")
    a2.setString("Price per unit (EUR)")
    fn = doc.createInstance("com.sun.star.text.Footnote")
    c = a2.createTextCursor()
    c.gotoStart(False)
    c.goRight(14, False)
    a2.insertTextContent(c, fn, False)
    fn.setString("Net of tax.")
    r = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="A2", text="Cost per unit1 (EUR)")
    assert r.get("status") == "ok", r
    assert a2.getString() == "Cost per unit1 (EUR)"
    assert doc.getFootnotes().getCount() == 1
    r = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="A2", text="Cost per unit1 (USD)")
    assert r.get("status") == "ok", r
    assert a2.getString() == "Cost per unit1 (USD)"
    assert doc.getFootnotes().getCount() == 1
    ref_fn = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="A2", text="Cost per unit (USD)")
    assert ref_fn.get("status") == "error", ref_fn
    assert ref_fn.get("code") == "OBJECT_IN_REPLACE_RANGE", ref_fn
    assert "Footnote" in ref_fn.get("message", ""), ref_fn
    assert doc.getFootnotes().getCount() == 1

    # B2: 1-char PageCount field -> edit before field keeps live field.
    b2 = tbl.getCellByName("B2")
    b2.setString("Total pages:  approx")
    pf = doc.createInstance("com.sun.star.text.textfield.PageCount")
    pf.setPropertyValue("NumberingType", 4)
    c = b2.createTextCursor()
    c.gotoStart(False)
    c.goRight(13, False)
    b2.insertTextContent(c, pf, False)
    r = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="B2", text="Sum of pages: 1 approx")
    assert r.get("status") == "ok", r
    assert b2.getString() == "Sum of pages: 1 approx"
    assert _non_annotation_field_count() == 1

    # C2: multi-char Author field -> edit after field succeeds; editing field value refuses naming TextField.
    c2 = tbl.getCellByName("C2")
    c2.setString("Signed by  on behalf")
    af = doc.createInstance("com.sun.star.text.textfield.Author")
    af.setPropertyValue("IsFixed", True)
    af.setPropertyValue("Content", "Jane Roe")
    c = c2.createTextCursor()
    c.gotoStart(False)
    c.goRight(10, False)
    c2.insertTextContent(c, af, False)
    r = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="C2", text="Signed by Jane Roe on account")
    assert r.get("status") == "ok", r
    assert c2.getString() == "Signed by Jane Roe on account"
    assert _non_annotation_field_count() == 2
    ref_fld = set_cell.execute_safe(tool_ctx, name="ObjCells", cell="C2", text="Signed by John Doe on account")
    assert ref_fld.get("status") == "error", ref_fld
    assert ref_fld.get("code") == "OBJECT_IN_REPLACE_RANGE", ref_fld
    assert "TextField" in ref_fld.get("message", ""), ref_fld
    assert c2.getString() == "Signed by Jane Roe on account"
    assert _non_annotation_field_count() == 2


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_refuses_bookmark_delete_and_host_or_value_cell_objects_uno(ctx, doc):
    """table_set_cell refuses deleting a bookmark or overwriting objects in nested-host or VALUE cells."""
    from plugin.writer.specialized.tables import TableSetCell

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 3)
    text.insertTextContent(text.getStart(), tbl, False)
    tbl.setName("GuardCells")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()

    # A1: range bookmark -> empty replace refuses naming the bookmark.
    a1 = tbl.getCellByName("A1")
    a1.setString("Bookmarked cell")
    c = a1.createTextCursor()
    c.gotoStart(False)
    c.gotoEnd(True)
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("CellMark")
    a1.insertTextContent(c, bm, True)
    r_bm = set_cell.execute_safe(tool_ctx, name="GuardCells", cell="A1", text="")
    assert r_bm.get("code") == "OBJECT_IN_REPLACE_RANGE", r_bm
    assert "CellMark" in r_bm.get("message", ""), r_bm
    assert doc.getBookmarks().hasByName("CellMark")
    assert a1.getString() == "Bookmarked cell"

    # B1: host cell with a nested table AND a comment in its host paragraph -> refuses naming comment.
    b1 = tbl.getCellByName("B1")
    b1.setString("Host text")
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.setPropertyValue("Author", "Alice")
    ann.setPropertyValue("Content", "note")
    bc = b1.createTextCursor()
    bc.gotoStart(False)
    bc.goRight(4, False)
    b1.insertTextContent(bc, ann, False)
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    b1.insertTextContent(b1.getEnd(), inner, False)
    r_host = set_cell.execute_safe(tool_ctx, name="GuardCells", cell="B1", text="Changed host")
    assert r_host.get("code") == "OBJECT_IN_REPLACE_RANGE", r_host
    assert "Alice" in r_host.get("message", ""), r_host
    assert doc.getTextTables().getCount() == 2

    # C1: VALUE cell with a comment -> refuses naming comment.
    c1 = tbl.getCellByName("C1")
    c1.setValue(42.0)
    ann2 = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann2.setPropertyValue("Author", "Bob")
    ann2.setPropertyValue("Content", "price note")
    c1.insertTextContent(c1.getStart(), ann2, False)
    r_val = set_cell.execute_safe(tool_ctx, name="GuardCells", cell="C1", text="99")
    assert r_val.get("code") == "OBJECT_IN_REPLACE_RANGE", r_val
    assert "Bob" in r_val.get("message", ""), r_val
    assert c1.getValue() == 42.0


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_multi_paragraph_plain_and_rich_refusal_uno(ctx, doc):
    """table_set_cell keeps multi-paragraph plain text as paragraphs and refuses rich multi-paragraph cells."""
    doc.setPropertyValue("RecordChanges", False)
    tbl = insert_named_table(doc, "MultiParaTbl", 2, 2)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()

    def _cell_para_texts(c) -> list[str]:
        out: list[str] = []
        e = c.createEnumeration()
        while enum_has_more(e):
            out.append(e.nextElement().getString())
        return out

    a1 = tbl.getCellByName("A1")
    cur = a1.createTextCursor()
    a1.insertString(cur, "one", False)
    for line in ("two", "three"):
        cur.gotoEnd(False)
        a1.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        a1.insertString(cur, line, False)

    res_edit = set_cell.execute_safe(tool_ctx, name="MultiParaTbl", cell="A1", text="one\ntwo and more\nthree")
    assert res_edit["status"] == "ok", res_edit
    assert _cell_para_texts(a1) == ["one", "two and more", "three"]

    res_add = set_cell.execute_safe(tool_ctx, name="MultiParaTbl", cell="A1", text="one\ntwo and more\nthree\nfour")
    assert res_add["status"] == "ok", res_add
    assert _cell_para_texts(a1) == ["one", "two and more", "three", "four"]

    res_del = set_cell.execute_safe(tool_ctx, name="MultiParaTbl", cell="A1", text="one\nfour")
    assert res_del["status"] == "ok", res_del
    assert _cell_para_texts(a1) == ["one", "four"]

    # Track Changes on: multi-paragraph cell keeps paragraphs instead of merging via line breaks.
    doc.setPropertyValue("RecordChanges", True)
    try:
        res_tc = set_cell.execute_safe(tool_ctx, name="MultiParaTbl", cell="A1", text="one\nfour updated")
        assert res_tc["status"] == "ok", res_tc
        assert res_tc.get("tracked") is True, res_tc
        assert len(_cell_para_texts(a1)) == 2
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Multi-paragraph cell with uniform direct font size succeeds and preserves that size.
    a2 = tbl.getCellByName("A2")
    a2cur = a2.createTextCursor()
    a2.insertString(a2cur, "Line one", False)
    a2cur.gotoEnd(False)
    a2.insertControlCharacter(a2cur, PARAGRAPH_BREAK, False)
    a2.insertString(a2cur, "Line two", False)
    a2cur.gotoStart(False)
    a2cur.gotoEnd(True)
    a2cur.setPropertyValue("CharHeight", 14.0)
    res_font = set_cell.execute_safe(tool_ctx, name="MultiParaTbl", cell="A2", text="Line one\nLine two edited")
    assert res_font["status"] == "ok", res_font
    assert _cell_para_texts(a2) == ["Line one", "Line two edited"]
    e_a2 = a2.createEnumeration()
    while enum_has_more(e_a2):
        p = e_a2.nextElement()
        assert p.createEnumeration().nextElement().getPropertyValue("CharHeight") == 14.0

    # Multi-paragraph cell with a hyperlink is refused as rich content.
    b1 = tbl.getCellByName("B1")
    bcur = b1.createTextCursor()
    b1.insertString(bcur, "See terms", False)
    bcur.gotoStart(False)
    bcur.gotoEnd(True)
    bcur.setPropertyValue("HyperLinkURL", "https://example.com")
    bcur.gotoEnd(False)
    b1.insertControlCharacter(bcur, PARAGRAPH_BREAK, False)
    b1.insertString(bcur, "Second line", False)

    res_rich = set_cell.execute_safe(tool_ctx, name="MultiParaTbl", cell="B1", text="Plain\nSecond line")
    assert res_rich["status"] == "error", res_rich
    assert res_rich["code"] == "RICH_CONTENT_NOT_SUPPORTED", res_rich
    assert "more than plain text" in res_rich["message"], res_rich
    assert _cell_para_texts(b1) == ["See terms", "Second line"]


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_multi_paragraph_in_tracked_inserted_row_rejects_cleanly_uno(ctx, doc):
    """Writing multi-paragraph text into a tracked-inserted row keeps the U+200D anchor so Reject All removes the row."""
    doc.setPropertyValue("RecordChanges", False)
    tbl = insert_named_table(doc, "InsRowMultiTbl", 2, 2)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.setPropertyValue("RecordChanges", True)
    try:
        ins = ManageTableStructure().execute_safe(
            tool_ctx, action="insert", axis="row", name="InsRowMultiTbl", index=2
        )
        assert ins["status"] == "ok", ins
        assert tbl.getRows().getCount() == 3

        res = TableSetCell().execute_safe(
            tool_ctx, name="InsRowMultiTbl", cell="B3", text="Acme LLP\n1 Main Street"
        )
        assert res["status"] == "ok", res
        assert res.get("tracked") is True, res
    finally:
        doc.setPropertyValue("RecordChanges", False)

    reject_all_changes(doc, ctx)
    assert tbl.getRows().getCount() == 2


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_leaves_line_with_others_deletion_alone_uno(ctx, doc):
    """A recorded multi-line table_set_cell skips an unchanged line holding another author's pending deletion."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    def _cell_paras(cell):
        out = []
        enum = cell.createEnumeration()
        while enum_has_more(enum):
            out.append(enum.nextElement())
        return out

    def _seed(name):
        doc.setPropertyValue("RecordChanges", False)
        tables = doc.getTextTables()
        while tables.getCount() > 0:
            tables.getByIndex(0).dispose()
        doc.getText().setString("")
        tbl = insert_named_table(doc, name, 1, 1)
        cell = tbl.getCellByName("A1")
        cur = cell.createTextCursor()
        cell.insertString(cur, "Keep GONE line", False)
        cur.gotoEnd(False)
        cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cell.insertString(cur, "Second", False)
        strike_substring(doc, cell, "GONE ", ctx=ctx, author="Alice")
        return cell

    cell = _seed("KeepLine")
    with _review_mode(doc, "user"):
        res = TableSetCell().execute_safe(
            tool_ctx, name="KeepLine", cell="A1", text="Keep line\nSecond changed"
        )
        assert res.get("status") == "ok", res
        assert res.get("tracked") is True, res

    redlines = list_redlines(doc)
    assert len(redlines) == 2, redlines
    assert sum(1 for r in redlines if r["RedlineAuthor"] == "Alice") == 1, redlines

    para0 = _cell_paras(cell)[0]
    para0_redline_authors = []
    enum = para0.createEnumeration()
    while enum_has_more(enum):
        portion = enum.nextElement()
        if portion.getPropertyValue("TextPortionType") == "Redline":
            para0_redline_authors.append(str(portion.getPropertyValue("RedlineAuthor")))
    assert para0_redline_authors and set(para0_redline_authors) == {"Alice"}, para0_redline_authors

    accept_all_changes(doc, ctx)
    assert [p.getString() for p in _cell_paras(cell)] == ["Keep line", "Second changed"]

    cell = _seed("KeepLine")
    with _review_mode(doc, "user"):
        res = TableSetCell().execute_safe(
            tool_ctx, name="KeepLine", cell="A1", text="Keep line\nSecond changed"
        )
        assert res.get("status") == "ok", res
        assert res.get("tracked") is True, res
    reject_all_changes(doc, ctx)
    assert [p.getString() for p in _cell_paras(cell)] == ["Keep GONE line", "Second"]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_changed_line_with_others_deletion_edits_surgically_uno(ctx, doc):
    """A recorded multi-line table_set_cell edits a changed line surgically so another author's pending deletion on that line stays untouched."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    def _cell_paras(cell):
        out = []
        enum = cell.createEnumeration()
        while enum_has_more(enum):
            out.append(enum.nextElement())
        return out

    def _seed(name):
        doc.setPropertyValue("RecordChanges", False)
        tables = doc.getTextTables()
        while tables.getCount() > 0:
            tables.getByIndex(0).dispose()
        doc.getText().setString("")
        tbl = insert_named_table(doc, name, 1, 1)
        cell = tbl.getCellByName("A1")
        cur = cell.createTextCursor()
        cell.insertString(cur, "Keep GONE alpha beta", False)
        cur.gotoEnd(False)
        cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cell.insertString(cur, "Second", False)
        strike_substring(doc, cell, "GONE ", ctx=ctx, author="Alice")
        return cell

    cell = _seed("SurgLine")
    with _review_mode(doc, "user"):
        res = TableSetCell().execute_safe(
            tool_ctx, name="SurgLine", cell="A1", text="Keep alpha GAMMA\nSecond"
        )
        assert res.get("status") == "ok", res
        assert res.get("tracked") is True, res

    redlines = list_redlines(doc)
    alice_del = [r for r in redlines if r["RedlineAuthor"] == "Alice"]
    other = [r for r in redlines if r["RedlineAuthor"] != "Alice"]
    assert len(alice_del) == 1 and alice_del[0]["type"] == "Delete", redlines
    # Only "beta" -> "GAMMA" was changed surgically; "Keep alpha " was not rewritten.
    assert sorted(r["type"] for r in other) == ["Delete", "Insert"], redlines
    accept_all_changes(doc, ctx)
    assert [p.getString() for p in _cell_paras(cell)] == ["Keep alpha GAMMA", "Second"]

    cell = _seed("SurgLine")
    with _review_mode(doc, "user"):
        res = TableSetCell().execute_safe(
            tool_ctx, name="SurgLine", cell="A1", text="Keep alpha GAMMA\nSecond"
        )
        assert res.get("status") == "ok", res
    reject_all_changes(doc, ctx)
    assert [p.getString() for p in _cell_paras(cell)] == ["Keep GONE alpha beta", "Second"]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_multiline_set_cell_all_struck_refuses_pending_deletion_uno(ctx, doc):
    """Recorded multi-line table_set_cell raises CELL_TEXT_IS_PENDING_DELETION when no line is written because raw text matches."""
    tbl = insert_named_table(doc, "StruckMulti", 1, 1)
    cell = tbl.getCellByName("A1")
    cur = cell.createTextCursor()
    cell.insertString(cur, "Keep", False)
    cur.gotoEnd(False)
    cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cell.insertString(cur, "ee4", False)
    strike_substring(doc, cell, "ee4", ctx=ctx, author="Alice")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with _review_mode(doc, "record"):
        res = TableSetCell().execute_safe(tool_ctx, name="StruckMulti", cell="A1", text="Keep\nee4")
    assert res["status"] == "error", res
    assert res.get("code") == "CELL_TEXT_IS_PENDING_DELETION", res


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_set_cell_partly_struck_line_refuses_pending_deletion_uno(ctx, doc):
    """Re-sending a partly struck single-line or multi-line cell while recording refuses CELL_TEXT_IS_PENDING_DELETION instead of inserting a duplicate."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    # Single-line cell: "100 " is Alice's pending deletion inside "Pay 100 dollars".
    tbl1 = insert_named_table(doc, "PartStruck1", 1, 1, {"A1": "Pay 100 dollars"})
    strike_substring(doc, tbl1.getCellByName("A1"), "100 ", ctx=ctx, author="Alice")
    before_single = list_redlines(doc)
    with _review_mode(doc, "record"):
        res_single = TableSetCell().execute_safe(
            tool_ctx, name="PartStruck1", cell="A1", text="Pay 100 dollars"
        )
    assert res_single["status"] == "error", res_single
    assert res_single.get("code") == "CELL_TEXT_IS_PENDING_DELETION", res_single
    assert list_redlines(doc) == before_single

    # Multi-line cell: line 0 unchanged, line 1 has Alice's partial deletion "100 ".
    tbl2 = insert_named_table(doc, "PartStruck2", 1, 1)
    cell2 = tbl2.getCellByName("A1")
    cur = cell2.createTextCursor()
    cell2.insertString(cur, "Keep", False)
    cur.gotoEnd(False)
    cell2.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cell2.insertString(cur, "Pay 100 dollars", False)
    strike_substring(doc, cell2, "100 ", ctx=ctx, author="Alice")
    before_multi = list_redlines(doc)
    with _review_mode(doc, "record"):
        res_multi = TableSetCell().execute_safe(
            tool_ctx, name="PartStruck2", cell="A1", text="Keep\nPay 100 dollars"
        )
    assert res_multi["status"] == "error", res_multi
    assert res_multi.get("code") == "CELL_TEXT_IS_PENDING_DELETION", res_multi
    assert list_redlines(doc) == before_multi

    # Mixed multi-line cell: line 0 has Alice's partial deletion "100 ", line 1 differs normally.
    tbl3 = insert_named_table(doc, "PartStruck3", 1, 1)
    cell3 = tbl3.getCellByName("A1")
    cur3 = cell3.createTextCursor()
    cell3.insertString(cur3, "Pay 100 dollars", False)
    cur3.gotoEnd(False)
    cell3.insertControlCharacter(cur3, PARAGRAPH_BREAK, False)
    cell3.insertString(cur3, "Second", False)
    strike_substring(doc, cell3, "100 ", ctx=ctx, author="Alice")
    before_mixed = list_redlines(doc)
    with _review_mode(doc, "record"):
        res_mixed = TableSetCell().execute_safe(
            tool_ctx, name="PartStruck3", cell="A1", text="Pay 100 dollars\nSecond changed"
        )
    assert res_mixed["status"] == "error", res_mixed
    assert res_mixed.get("code") == "CELL_TEXT_IS_PENDING_DELETION", res_mixed
    assert list_redlines(doc) == before_mixed
    assert [p.getString() for p in iter_elements(cell3.createEnumeration())] == [
        "Pay 100 dollars",
        "Second",
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_mixed_format_reports_remapped_and_flattened_uno(ctx, doc):
    """Single-paragraph mixed-format cells keep formatting on surgical edits and report remapped/flattened on full rewrites."""

    def _seed(name):
        doc.setPropertyValue("RecordChanges", False)
        tables = doc.getTextTables()
        while tables.getCount() > 0:
            tables.getByIndex(0).dispose()
        doc.getText().setString("")
        tbl = insert_named_table(doc, name, 1, 1)
        cell = tbl.getCellByName("A1")
        cur = cell.createTextCursor()
        cell.insertString(cur, "Fee: ", False)
        cur.gotoEnd(False)
        cur.setPropertyValue("CharWeight", 150.0)
        cell.insertString(cur, "100", False)
        cur.gotoEnd(False)
        cur.setPropertyValue("CharWeight", 100.0)
        cell.insertString(cur, " due", False)
        return cell

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    # Surgical untracked edit keeps formatting without warning.
    cell = _seed("MixedCell")
    with _review_mode(doc, "off"):
        res_surg = TableSetCell().execute_safe(tool_ctx, name="MixedCell", cell="A1", text="Fee: 200 due")
    assert res_surg["status"] == "ok", res_surg
    assert "warnings" not in res_surg, res_surg
    assert any(text == "200" and weight == 150.0 for text, weight, _url in _cell_portions(cell))

    # Full untracked rewrite over mixed runs reports REMAPPED_WARNING.
    _seed("MixedCell")
    with _review_mode(doc, "off"):
        res_remap = TableSetCell().execute_safe(
            tool_ctx, name="MixedCell", cell="A1", text="Completely different text here"
        )
    assert res_remap["status"] == "ok", res_remap
    assert write_report.REMAPPED_WARNING.strip() in res_remap.get("warnings", []), res_remap

    # Full recorded rewrite over mixed runs reports FLATTENED_WARNING.
    _seed("MixedCell")
    with _review_mode(doc, "record"):
        res_flat = TableSetCell().execute_safe(
            tool_ctx, name="MixedCell", cell="A1", text="Completely different text here"
        )
    assert res_flat["status"] == "ok", res_flat
    assert res_flat.get("tracked") is True, res_flat
    assert write_report.FLATTENED_WARNING.strip() in res_flat.get("warnings", []), res_flat


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_edits_beside_pending_changes_untracked_uno(ctx, doc):
    """With Track Changes off, table_set_cell edits words away from pending insertions/deletions and refuses overlapping ones."""
    table = insert_named_table(
        doc,
        "NarrowPendingCell",
        1,
        2,
        {"A1": "See Smith v Jones ruling", "B1": "See Smith Jones ruling"},
    )
    cell_del = table.getCellByName("A1")
    cell_ins = table.getCellByName("B1")
    with recording_as(doc, ctx, author="Bob"):
        cur = cell_del.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("See Smith "), False)
        cur.goRight(len("v "), True)
        assert cur.getString() == "v "
        cur.setString("")

        ins = cell_ins.createTextCursor()
        ins.gotoEnd(False)
        cell_ins.insertString(ins, " today", False)

    redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with _review_mode(doc, "off"):
        ok_del = TableSetCell().execute_safe(
            tool_ctx, name="NarrowPendingCell", cell="A1", text="Cf. Smith Jones ruling"
        )
        assert ok_del["status"] == "ok", ok_del
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        ref_del = TableSetCell().execute_safe(
            tool_ctx, name="NarrowPendingCell", cell="A1", text="Entirely new cell"
        )
        assert ref_del["status"] == "error" and ref_del["code"] == "MATCH_CROSSES_DELETION", ref_del

        ok_ins = TableSetCell().execute_safe(
            tool_ctx, name="NarrowPendingCell", cell="B1", text="Cf. Smith Jones ruling today"
        )
        assert ok_ins["status"] == "ok", ok_ins
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        ref_ins = TableSetCell().execute_safe(
            tool_ctx, name="NarrowPendingCell", cell="B1", text="Cf. Smith Jones ruling tomorrow"
        )
        assert ref_ins["status"] == "error" and ref_ins["code"] == "MATCH_IN_PENDING_INSERTION", ref_ins

    reject_all_changes(doc, ctx)
    assert cell_del.getString() == "Cf. Smith v Jones ruling"
    assert cell_ins.getString() == "Cf. Smith Jones ruling"


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_table_set_cell_beside_footnote_keeps_note_uno(ctx, doc):
    """Recorded table_set_cell beside a footnote keeps the note on Accept All and Reject All."""
    def _make_table_with_note(name: str):
        tbl = insert_named_table(doc, name, 1, 1, {"A1": "Deliver the Goods now."})
        cell = tbl.getCellByName("A1")
        cur = cell.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("Deliver the Goods"), False)
        fn = doc.createInstance("com.sun.star.text.Footnote")
        cell.insertTextContent(cur, fn, False)
        fn.setString("note body")
        return cell

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()

    cell_accept = _make_table_with_note("NoteAcceptCell")
    with _review_mode(doc, "record"):
        res = set_cell.execute_safe(tool_ctx, name="NoteAcceptCell", cell="A1", text="Deliver the Products1 now.")
    assert res["status"] == "ok", res
    assert not res.get("warnings"), res
    accept_all_changes(doc, ctx)
    assert cell_accept.getString() == "Deliver the Products1 now."
    assert doc.getFootnotes().getCount() == 1
    assert doc.getFootnotes().getByIndex(0).getString() == "note body"

    cell_reject = _make_table_with_note("NoteRejectCell")
    with _review_mode(doc, "record"):
        res2 = set_cell.execute_safe(tool_ctx, name="NoteRejectCell", cell="A1", text="Deliver the Products2 now.")
    assert res2["status"] == "ok", res2
    assert not res2.get("warnings"), res2
    reject_all_changes(doc, ctx)
    assert cell_reject.getString() == "Deliver the Goods2 now."
    assert doc.getFootnotes().getCount() == 2
    assert doc.getFootnotes().getByIndex(1).getString() == "note body"


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_table_set_cell_whole_rewrite_over_note_uno(ctx, doc):
    """Recorded whole-cell table_set_cell refuses when keeping a note number and strikes when dropping it."""
    def _make_table_with_note(name: str):
        tbl = insert_named_table(doc, name, 1, 1, {"A1": "Deliver the Goods now."})
        cell = tbl.getCellByName("A1")
        cur = cell.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("Deliver the Goods"), False)
        fn = doc.createInstance("com.sun.star.text.Footnote")
        cell.insertTextContent(cur, fn, False)
        fn.setString("note body")
        return cell

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()

    # Whole-cell rewrite keeping the note number refuses before writing.
    cell_keep = _make_table_with_note("NoteKeepCell")
    with _review_mode(doc, "record"):
        res_keep = set_cell.execute_safe(
            tool_ctx, name="NoteKeepCell", cell="A1", text="Ship every single crate1 by Friday please."
        )
    assert res_keep["status"] == "error", res_keep
    assert res_keep["code"] == "OBJECT_IN_REPLACE_RANGE", res_keep
    assert "Footnote" in res_keep.get("message", ""), res_keep
    assert list_redlines(doc) == []
    accept_all_changes(doc, ctx)
    assert cell_keep.getString() == "Deliver the Goods1 now."
    assert doc.getFootnotes().getCount() == 1
    assert doc.getFootnotes().getByIndex(0).getString() == "note body"

    # Whole-cell rewrite dropping the note number strikes it: Accept deletes it, Reject restores it.
    cell_drop_accept = _make_table_with_note("NoteDropAccept")
    with _review_mode(doc, "record"):
        res_drop_accept = set_cell.execute_safe(
            tool_ctx, name="NoteDropAccept", cell="A1", text="Ship every single crate by Friday please."
        )
    assert res_drop_accept["status"] == "ok", res_drop_accept
    accept_all_changes(doc, ctx)
    assert cell_drop_accept.getString() == "Ship every single crate by Friday please."
    assert doc.getFootnotes().getCount() == 1

    cell_drop_reject = _make_table_with_note("NoteDropReject")
    before_drop_reject = cell_drop_reject.getString()
    assert before_drop_reject == "Deliver the Goods2 now."
    with _review_mode(doc, "record"):
        res_drop_reject = set_cell.execute_safe(
            tool_ctx, name="NoteDropReject", cell="A1", text="Ship every single crate by Friday please."
        )
    assert res_drop_reject["status"] == "ok", res_drop_reject
    reject_all_changes(doc, ctx)
    assert cell_drop_reject.getString() == before_drop_reject
    assert doc.getFootnotes().getCount() == 2
    assert doc.getFootnotes().getByIndex(1).getString() == "note body"


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_table_set_cell_nested_host_over_note_uno(ctx, doc):
    """Recorded table_set_cell on a nested host refuses a kept note number and strikes a dropped one."""

    def _host_with_note(name, lines):
        outer = insert_named_table(doc, name, 1, 1)
        cell = outer.getCellByName("A1")
        cell.setString(lines[0])
        for line in lines[1:]:
            cell.insertControlCharacter(cell.getEnd(), PARAGRAPH_BREAK, False)
            cell.insertString(cell.getEnd(), line, False)
        nested = doc.createInstance("com.sun.star.text.TextTable")
        nested.initialize(1, 1)
        cell.insertTextContent(cell.getEnd(), nested, False)
        nested.setName(name + "Inner")
        nested.getCellByName("A1").setString("inner")
        host = next(para for para in host_paragraphs(cell) if "Goods" in para.getString())
        offset = host.getString().index("Goods") + len("Goods")
        cursor = cell.createTextCursorByRange(host.getStart())
        cursor.goRight(offset, False)
        fn = doc.createInstance("com.sun.star.text.Footnote")
        cell.insertTextContent(cursor, fn, False)
        fn.setString("note body")
        label = fn.getAnchor().getString()
        assert label
        return cell, nested, label, fn

    def _host_text(cell):
        # A nested table leaves a blank host paragraph after it; the visible lines are the rest.
        return [para.getString() for para in host_paragraphs(cell) if para.getString()]

    def _note_bodies():
        notes = doc.getFootnotes()
        return [notes.getByIndex(i).getString() for i in range(notes.getCount())]

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()

    # Keeping the number in the only host paragraph refuses before anything is written.
    cell_keep, nested_keep, label_keep, fn_keep = _host_with_note("NestKeep", ["Deliver the Goods now."])
    assert _host_text(cell_keep) == [f"Deliver the Goods{label_keep} now."]
    notes_keep = doc.getFootnotes().getCount()
    with _review_mode(doc, "record"):
        res_keep = set_cell.execute_safe(
            tool_ctx, name="NestKeep", cell="A1", text=f"Ship every crate{label_keep} by Friday."
        )
    assert res_keep["status"] == "error" and res_keep["code"] == "OBJECT_IN_REPLACE_RANGE", res_keep
    assert "Footnote" in res_keep.get("message", ""), res_keep
    assert list_redlines(doc) == []
    accept_all_changes(doc, ctx)
    assert _host_text(cell_keep) == [f"Deliver the Goods{label_keep} now."]
    assert doc.getFootnotes().getCount() == notes_keep
    assert fn_keep.getString() == "note body"
    assert nested_keep.getCellByName("A1").getString() == "inner"

    # The note sits in a later host paragraph, checked against the whole new text.
    cell_later, nested_later, label_later, fn_later = _host_with_note(
        "NestLater", ["Intro line", "See the Goods here"]
    )
    assert _host_text(cell_later) == ["Intro line", f"See the Goods{label_later} here"]
    notes_later = doc.getFootnotes().getCount()
    with _review_mode(doc, "record"):
        res_later = set_cell.execute_safe(
            tool_ctx,
            name="NestLater",
            cell="A1",
            text=f"Intro line\nSee the Goods{label_later} here updated",
        )
    assert res_later["status"] == "error" and res_later["code"] == "OBJECT_IN_REPLACE_RANGE", res_later
    assert list_redlines(doc) == []
    accept_all_changes(doc, ctx)
    assert _host_text(cell_later) == ["Intro line", f"See the Goods{label_later} here"]
    assert doc.getFootnotes().getCount() == notes_later
    assert fn_later.getString() == "note body"
    assert nested_later.getCellByName("A1").getString() == "inner"

    # Dropping the number strikes the note: Accept All deletes it and keeps the nested table.
    cell_drop, nested_drop, _label_drop, _fn_drop = _host_with_note("NestDropAccept", ["Deliver the Goods now."])
    notes_drop = doc.getFootnotes().getCount()
    with _review_mode(doc, "record"):
        res_drop = set_cell.execute_safe(
            tool_ctx, name="NestDropAccept", cell="A1", text="Ship every crate by Friday."
        )
    assert res_drop["status"] == "ok", res_drop
    accept_all_changes(doc, ctx)
    assert _host_text(cell_drop) == ["Ship every crate by Friday."]
    assert doc.getFootnotes().getCount() == notes_drop - 1
    assert _note_bodies() == ["note body"] * (notes_drop - 1)
    assert nested_drop.getCellByName("A1").getString() == "inner"

    # The same drop on a fresh host restores the note and its number on Reject All.
    cell_reject, nested_reject, label_reject, fn_reject = _host_with_note(
        "NestDropReject", ["Deliver the Goods now."]
    )
    original = [f"Deliver the Goods{label_reject} now."]
    assert _host_text(cell_reject) == original
    notes_reject = doc.getFootnotes().getCount()
    with _review_mode(doc, "record"):
        res_reject = set_cell.execute_safe(
            tool_ctx, name="NestDropReject", cell="A1", text="Ship every crate by Friday."
        )
    assert res_reject["status"] == "ok", res_reject
    reject_all_changes(doc, ctx)
    assert _host_text(cell_reject) == original
    assert doc.getFootnotes().getCount() == notes_reject
    assert fn_reject.getString() == "note body"
    assert nested_reject.getCellByName("A1").getString() == "inner"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_untracked_keeps_checkbox_uno(ctx, doc):
    """With Track Changes off, table_set_cell keeps a cell checkbox, treats omitted-glyph no-ops as ok, and refuses changing a checkbox-only cell."""
    tbl = insert_named_table(doc, "CheckboxCell", 1, 1)
    cell = tbl.getCellByName("A1")
    insert_form_field(doc, cell.getStart(), "checkbox")
    cell.insertString(cell.getEnd(), " Yes, the Buyer agrees.", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()
    read_before = TableGetCells().execute(tool_ctx, name="CheckboxCell")["cells"]["A1"]
    assert read_before == "☐ Yes, the Buyer agrees.", read_before

    # Omitting the checkbox glyph with otherwise unchanged text is a no-op (not CELL_TEXT_IS_PENDING_DELETION).
    with _review_mode(doc, "off"):
        res_noop = set_cell.execute_safe(
            tool_ctx,
            name="CheckboxCell",
            cell="A1",
            text=" Yes, the Buyer agrees.",
        )
    assert res_noop["status"] == "ok", res_noop
    assert merged_portions(body_paragraphs(cell)[0]) == [
        ("TextFieldStartEnd", "☐"),
        ("Text", " Yes, the Buyer agrees."),
    ]

    with _review_mode(doc, "off"):
        res = set_cell.execute_safe(
            tool_ctx,
            name="CheckboxCell",
            cell="A1",
            text=read_before.replace("Buyer", "Seller"),
        )
    assert res["status"] == "ok", res
    assert "warnings" not in res, res
    assert merged_portions(body_paragraphs(cell)[0]) == [
        ("TextFieldStartEnd", "☐"),
        ("Text", " Yes, the Seller agrees."),
    ]
    read_after = TableGetCells().execute(tool_ctx, name="CheckboxCell")["cells"]["A1"]
    assert read_after == "☐ Yes, the Seller agrees.", read_after

    # A checkbox-only cell (raw getString() == "") refuses a changed glyph instead of writing next to the field.
    only_tbl = insert_named_table(doc, "CheckboxOnlyCell", 1, 1)
    only_cell = only_tbl.getCellByName("A1")
    insert_form_field(doc, only_cell.getStart(), "checkbox")
    with _review_mode(doc, "off"):
        res_only = set_cell.execute_safe(
            tool_ctx,
            name="CheckboxOnlyCell",
            cell="A1",
            text="☒",
        )
    assert res_only["status"] == "error", res_only
    assert res_only.get("code") == "OBJECT_IN_REPLACE_RANGE", res_only
    assert merged_portions(body_paragraphs(only_cell)[0]) == [("TextFieldStartEnd", "☐")]


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_checkbox_cell_both_modes_uno(ctx, doc):
    """table_set_cell keeps echoed checkboxes in user/record modes and handles checkbox-only cells across off/user/record."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()
    get_cells = TableGetCells()

    def _run_set(mode: str, table_name: str, new_text: str):
        if mode == "off":
            with _review_mode(doc, "off"):
                return set_cell.execute_safe(tool_ctx, name=table_name, cell="A1", text=new_text)
        if mode == "user":
            with _review_mode(doc, "off"):
                doc.setPropertyValue("RecordChanges", True)
                try:
                    return set_cell.execute_safe(tool_ctx, name=table_name, cell="A1", text=new_text)
                finally:
                    doc.setPropertyValue("RecordChanges", False)
        with _review_mode(doc, "record"):
            return set_cell.execute_safe(tool_ctx, name=table_name, cell="A1", text=new_text)

    def _seed_table(table_name: str, *, checked: bool = False, tail: str = ""):
        tbl = insert_named_table(doc, table_name, 1, 1)
        cell = tbl.getCellByName("A1")
        insert_form_field(doc, cell.getStart(), "checkbox", checked=checked)
        if tail:
            cell.insertString(cell.getEnd(), tail, False)
        return cell

    for mode in ("user", "record"):
        for checked, glyph in ((False, "☐"), (True, "☒")):
            tag = (mode, checked)
            t_acc = f"CbEchoAcc_{mode}_{int(checked)}"
            cell_acc = _seed_table(t_acc, checked=checked, tail=" Yes, the Buyer agrees.")
            read_before = get_cells.execute(tool_ctx, name=t_acc)["cells"]["A1"]
            assert read_before == f"{glyph} Yes, the Buyer agrees.", (tag, read_before)

            res = _run_set(mode, t_acc, read_before.replace("Buyer", "Seller"))
            assert res["status"] == "ok", (tag, res)
            accept_all_changes(doc, ctx)
            assert get_cells.execute(tool_ctx, name=t_acc)["cells"]["A1"] == f"{glyph} Yes, the Seller agrees.", tag
            assert merged_portions(body_paragraphs(cell_acc)[0]) == [
                ("TextFieldStartEnd", glyph),
                ("Text", " Yes, the Seller agrees."),
            ], tag

            t_rej = f"CbEchoRej_{mode}_{int(checked)}"
            cell_rej = _seed_table(t_rej, checked=checked, tail=" Yes, the Buyer agrees.")
            res_rej = _run_set(mode, t_rej, read_before.replace("Buyer", "Seller"))
            assert res_rej["status"] == "ok", (tag, res_rej)
            reject_all_changes(doc, ctx)
            assert get_cells.execute(tool_ctx, name=t_rej)["cells"]["A1"] == f"{glyph} Yes, the Buyer agrees.", tag
            assert merged_portions(body_paragraphs(cell_rej)[0]) == [
                ("TextFieldStartEnd", glyph),
                ("Text", " Yes, the Buyer agrees."),
            ], tag

    for mode in ("off", "user", "record"):
        t_tick = f"CbOnlyTick_{mode}"
        cell_tick = _seed_table(t_tick)
        res_tick = _run_set(mode, t_tick, "☒")
        assert res_tick["status"] == "error", (mode, res_tick)
        assert res_tick.get("code") == "OBJECT_IN_REPLACE_RANGE", (mode, res_tick)
        assert merged_portions(body_paragraphs(cell_tick)[0]) == [("TextFieldStartEnd", "☐")], mode
        assert list_redlines(doc) == [], mode

        t_yes = f"CbOnlyYes_{mode}"
        cell_yes = _seed_table(t_yes)
        res_yes = _run_set(mode, t_yes, "☐ Yes")
        assert res_yes["status"] == "ok", (mode, res_yes)
        if mode == "off":
            assert get_cells.execute(tool_ctx, name=t_yes)["cells"]["A1"] == "☐ Yes", mode
            assert merged_portions(body_paragraphs(cell_yes)[0]) == [
                ("TextFieldStartEnd", "☐"),
                ("Text", " Yes"),
            ], mode
        else:
            accept_all_changes(doc, ctx)
            assert get_cells.execute(tool_ctx, name=t_yes)["cells"]["A1"] == "☐ Yes", mode
            assert merged_portions(body_paragraphs(cell_yes)[0]) == [
                ("TextFieldStartEnd", "☐"),
                ("Text", " Yes"),
            ], mode

            t_yes_rej = f"CbOnlyYesRej_{mode}"
            cell_yes_rej = _seed_table(t_yes_rej)
            res_yes_rej = _run_set(mode, t_yes_rej, "☐ Yes")
            assert res_yes_rej["status"] == "ok", (mode, res_yes_rej)
            reject_all_changes(doc, ctx)
            assert get_cells.execute(tool_ctx, name=t_yes_rej)["cells"]["A1"] == "☐", mode
            assert merged_portions(body_paragraphs(cell_yes_rej)[0]) == [("TextFieldStartEnd", "☐")], mode


def _seed_form_field_lines(doc, table_name, kind, tails):
    """Create a 1x1 table whose A1 holds one paragraph per *tail*, each starting with a *kind* form field."""
    tbl = insert_named_table(doc, table_name, 1, 1)
    cell = tbl.getCellByName("A1")
    for idx, tail in enumerate(tails):
        if idx:
            cell.insertControlCharacter(cell.getEnd(), PARAGRAPH_BREAK, False)
        insert_form_field(doc, cell.getEnd(), kind)
        if tail:
            cell.insertString(cell.getEnd(), tail, False)
    return cell


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_multi_line_keeps_checkboxes_and_dropdowns_uno(ctx, doc):
    """Multi-line table_set_cell writes around checkboxes and drop-downs in off, user, and record modes."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()
    get_cells = TableGetCells()

    cases = (
        ("checkbox", "☐", (" Yes", " No"), "☐ Yes, agreed\n☐ No", (" Yes, agreed", " No")),
        ("dropdown", "Yes", (" now", " later"), "Yes right now\nYes later", (" right now", " later")),
    )

    for mode in ("off", "user", "record"):
        for kind, shown, orig_tails, new_text, new_tails in cases:
            tag = (mode, kind)
            expected_before_read = f"{shown}{orig_tails[0]}\n{shown}{orig_tails[1]}"
            expected_before_portions = [
                [("TextFieldStartEnd", shown), ("Text", orig_tails[0])],
                [("TextFieldStartEnd", shown), ("Text", orig_tails[1])],
            ]
            expected_after_portions = [
                [("TextFieldStartEnd", shown), ("Text", new_tails[0])],
                [("TextFieldStartEnd", shown), ("Text", new_tails[1])],
            ]

            t_acc = f"MlKeepAcc_{kind}_{mode}"
            cell_acc = _seed_form_field_lines(doc, t_acc, kind, orig_tails)
            read_before = get_cells.execute(tool_ctx, name=t_acc)["cells"]["A1"]
            assert read_before == expected_before_read, (tag, read_before)

            with _review_mode(doc, mode):
                res = set_cell.execute_safe(tool_ctx, name=t_acc, cell="A1", text=new_text)
            assert res["status"] == "ok", (tag, res)
            if mode != "off":
                accept_all_changes(doc, ctx)
            assert [merged_portions(p) for p in body_paragraphs(cell_acc)] == expected_after_portions, tag
            assert get_cells.execute(tool_ctx, name=t_acc)["cells"]["A1"] == new_text, tag

            if mode != "off":
                t_rej = f"MlKeepRej_{kind}_{mode}"
                cell_rej = _seed_form_field_lines(doc, t_rej, kind, orig_tails)
                with _review_mode(doc, mode):
                    res_rej = set_cell.execute_safe(tool_ctx, name=t_rej, cell="A1", text=new_text)
                assert res_rej["status"] == "ok", (tag, res_rej)
                reject_all_changes(doc, ctx)
                assert [merged_portions(p) for p in body_paragraphs(cell_rej)] == expected_before_portions, tag
                assert get_cells.execute(tool_ctx, name=t_rej)["cells"]["A1"] == expected_before_read, tag

    # With Track Changes off, omitting checkbox glyphs still keeps both checkboxes in place.
    cell_omit = _seed_form_field_lines(doc, "MlKeepOmitGlyphs", "checkbox", (" Yes", " No"))
    with _review_mode(doc, "off"):
        res_omit = set_cell.execute_safe(tool_ctx, name="MlKeepOmitGlyphs", cell="A1", text=" Yes, agreed\n No")
    assert res_omit["status"] == "ok", res_omit
    assert [merged_portions(p) for p in body_paragraphs(cell_omit)] == [
        [("TextFieldStartEnd", "☐"), ("Text", " Yes, agreed")],
        [("TextFieldStartEnd", "☐"), ("Text", " No")],
    ]
    assert get_cells.execute(tool_ctx, name="MlKeepOmitGlyphs")["cells"]["A1"] == "☐ Yes, agreed\n☐ No"


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_table_set_cell_multi_line_refuses_striking_or_dropping_form_field_uno(ctx, doc):
    """Multi-line table_set_cell refuses dropping or striking a form field, and appending after a struck one, while allowed edits survive ODT export."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    set_cell = TableSetCell()
    get_cells = TableGetCells()

    two_cb_portions = [
        [("TextFieldStartEnd", "☐"), ("Text", " Yes")],
        [("TextFieldStartEnd", "☐"), ("Text", " No")],
    ]

    # R3: dropping a line holding a checkbox refuses in off, user, and record modes.
    for mode in ("off", "user", "record"):
        t_trim = f"MlTrimCb_{mode}"
        cell_trim = _seed_form_field_lines(doc, t_trim, "checkbox", (" Yes", " No"))
        with _review_mode(doc, mode):
            res_trim = set_cell.execute_safe(tool_ctx, name=t_trim, cell="A1", text="☐ Yes")
        assert res_trim["status"] == "error", (mode, res_trim)
        assert res_trim.get("code") == "OBJECT_IN_REPLACE_RANGE", (mode, res_trim)
        assert [merged_portions(p) for p in body_paragraphs(cell_trim)] == two_cb_portions, mode
        assert get_cells.execute(tool_ctx, name=t_trim)["cells"]["A1"] == "☐ Yes\n☐ No", mode
        assert list_redlines(doc) == [], mode

    # R3 for drop-downs: dropping a line holding a drop-down refuses with Track Changes off.
    cell_trim_dd = _seed_form_field_lines(doc, "MlTrimDd_off", "dropdown", (" now", " later"))
    with _review_mode(doc, "off"):
        res_trim_dd = set_cell.execute_safe(tool_ctx, name="MlTrimDd_off", cell="A1", text="Yes now")
    assert res_trim_dd["status"] == "error", res_trim_dd
    assert res_trim_dd.get("code") == "OBJECT_IN_REPLACE_RANGE", res_trim_dd
    assert [merged_portions(p) for p in body_paragraphs(cell_trim_dd)] == [
        [("TextFieldStartEnd", "Yes"), ("Text", " now")],
        [("TextFieldStartEnd", "Yes"), ("Text", " later")],
    ]
    assert get_cells.execute(tool_ctx, name="MlTrimDd_off")["cells"]["A1"] == "Yes now\nYes later"
    assert list_redlines(doc) == []

    # R1: while recording, striking a checkbox refuses (two-line rewrite and one-line-to-two-line split).
    for mode in ("user", "record"):
        t_strike = f"MlStrikeCb_{mode}"
        cell_strike = _seed_form_field_lines(doc, t_strike, "checkbox", (" Yes", " No"))
        with _review_mode(doc, mode):
            res_strike = set_cell.execute_safe(tool_ctx, name=t_strike, cell="A1", text="Accept\n☐ No")
        assert res_strike["status"] == "error", (mode, res_strike)
        assert res_strike.get("code") == "OBJECT_IN_REPLACE_RANGE", (mode, res_strike)
        assert [merged_portions(p) for p in body_paragraphs(cell_strike)] == two_cb_portions, mode
        assert list_redlines(doc) == [], mode

        t_split = f"MlSplitStrikeCb_{mode}"
        cell_split = _seed_form_field_lines(doc, t_split, "checkbox", (" Yes",))
        with _review_mode(doc, mode):
            res_split = set_cell.execute_safe(tool_ctx, name=t_split, cell="A1", text="Accept\n☐ No")
        assert res_split["status"] == "error", (mode, res_split)
        assert res_split.get("code") == "OBJECT_IN_REPLACE_RANGE", (mode, res_split)
        assert [merged_portions(p) for p in body_paragraphs(cell_split)] == [
            [("TextFieldStartEnd", "☐"), ("Text", " Yes")],
        ], mode
        assert list_redlines(doc) == [], mode

    # R1 rollback: a refusal on line 1 rolls back an earlier line 0 edit.
    cell_rb = _seed_form_field_lines(doc, "MlRollbackCb", "checkbox", (" Yes", " No"))
    with _review_mode(doc, "user"):
        res_rb = set_cell.execute_safe(tool_ctx, name="MlRollbackCb", cell="A1", text="☐ Yes, agreed\nNope")
    assert res_rb["status"] == "error", res_rb
    assert res_rb.get("code") == "OBJECT_IN_REPLACE_RANGE", res_rb
    assert [merged_portions(p) for p in body_paragraphs(cell_rb)] == two_cb_portions
    assert list_redlines(doc) == []

    # R2: appending after a last line whose checkbox is already struck by another author refuses.
    cell_r2 = _seed_form_field_lines(doc, "MlAppendAfterStruck", "checkbox", (" Yes", " No"))
    last_para = body_paragraphs(cell_r2)[-1]
    cur = cell_r2.createTextCursorByRange(last_para.getStart())
    cur.gotoRange(last_para.getEnd(), True)
    with recording_as(doc, ctx, "Alice"):
        cur.setString("")
    read_r2 = get_cells.execute(tool_ctx, name="MlAppendAfterStruck")["cells"]["A1"]
    with _review_mode(doc, "user"):
        res_r2 = set_cell.execute_safe(tool_ctx, name="MlAppendAfterStruck", cell="A1", text=read_r2 + "\nMore")
    assert res_r2["status"] == "error", res_r2
    assert res_r2.get("code") == "OBJECT_IN_REPLACE_RANGE", res_r2
    assert list_redline_types(doc) == ["Delete"], list_redline_types(doc)
    assert len(body_paragraphs(cell_r2)) == 2
    reject_all_changes(doc, ctx)

    # R2 off-mode: with Track Changes off, appending after Alice's struck checkbox line is allowed
    # and survives an ODT export + Accept All and Reject All without throwing.
    for action in ("accept", "reject"):
        t_off_r2 = f"MlOffAppendAfterStruck_{action}"
        cell_off_r2 = _seed_form_field_lines(doc, t_off_r2, "checkbox", (" Yes", " No"))
        last_p = body_paragraphs(cell_off_r2)[-1]
        cur_off = cell_off_r2.createTextCursorByRange(last_p.getStart())
        cur_off.gotoRange(last_p.getEnd(), True)
        with recording_as(doc, ctx, "Alice"):
            cur_off.setString("")
        read_off_r2 = get_cells.execute(tool_ctx, name=t_off_r2)["cells"]["A1"]
        with _review_mode(doc, "off"):
            res_off_r2 = set_cell.execute_safe(tool_ctx, name=t_off_r2, cell="A1", text=read_off_r2 + "\nMore")
        assert res_off_r2["status"] == "ok", (action, res_off_r2)
        with reloaded_as(ctx, doc, ".odt", "writer8"):
            pass
        if action == "accept":
            accept_all_changes(doc, ctx)
            assert [merged_portions(p) for p in body_paragraphs(cell_off_r2)] == [
                [("TextFieldStartEnd", "☐"), ("Text", " Yes")],
                [("Text", "")],
                [("Text", "More")],
            ]
        else:
            reject_all_changes(doc, ctx)
            after_rej = [merged_portions(p) for p in body_paragraphs(cell_off_r2)]
            assert len(after_rej) == 3, after_rej
            assert after_rej[0] == [("TextFieldStartEnd", "☐"), ("Text", " Yes")]
            assert after_rej[1][0][0] == "TextFieldStartEnd" and after_rej[1][1:] == [("Text", " No")], after_rej
            assert after_rej[2] == [("Text", "More")]
        assert list_redlines(doc) == [], action

    # Allowed path: editing beside a live checkbox and appending a line survives an ODT export + Accept/Reject All.
    cell_ok = _seed_form_field_lines(doc, "MlAllowedExport", "checkbox", (" Yes", " No"))
    with _review_mode(doc, "user"):
        res_ok = set_cell.execute_safe(
            tool_ctx, name="MlAllowedExport", cell="A1", text="☐ Yes\n☐ No, never\nMore"
        )
    assert res_ok["status"] == "ok", res_ok
    with reloaded_as(ctx, doc, ".odt", "writer8"):
        pass
    accept_all_changes(doc, ctx)
    assert [merged_portions(p) for p in body_paragraphs(cell_ok)] == [
        [("TextFieldStartEnd", "☐"), ("Text", " Yes")],
        [("TextFieldStartEnd", "☐"), ("Text", " No, never")],
        [("Text", "More")],
    ]

    cell_ok_rej = _seed_form_field_lines(doc, "MlAllowedExportRej", "checkbox", (" Yes", " No"))
    with _review_mode(doc, "user"):
        res_ok_rej = set_cell.execute_safe(
            tool_ctx, name="MlAllowedExportRej", cell="A1", text="☐ Yes\n☐ No, never\nMore"
        )
    assert res_ok_rej["status"] == "ok", res_ok_rej
    with reloaded_as(ctx, doc, ".odt", "writer8"):
        pass
    reject_all_changes(doc, ctx)
    assert [merged_portions(p) for p in body_paragraphs(cell_ok_rej)] == two_cb_portions


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_nested_host_preserves_formatting_uno(ctx, doc):
    """With Track Changes off, table_set_cell on a nested-table host cell keeps per-run formatting."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    outer = insert_named_table(doc, "FmtHost", 1, 1)
    cell = outer.getCellByName("A1")
    cur = cell.createTextCursor()
    cur.gotoStart(False)
    cell.insertString(cur, "plain ", False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 150.0)
    cell.insertString(cur, "bold", False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 100.0)
    cell.insertString(cur, " ", False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharPosture", ITALIC)
    cell.insertString(cur, "italic", False)

    ins = TableInsert().execute(
        tool_ctx, parent="FmtHost", cell="A1", rows=1, columns=1, data=[["Inner"]]
    )
    assert ins["status"] == "ok", ins
    inner_name = ins["table_name"]

    def _runs(para):
        return [
            (
                p.getString(),
                float(p.getPropertyValue("CharWeight")),
                p.getPropertyValue("CharPosture").value,
            )
            for p in iter_elements(para.createEnumeration())
            if p.getPropertyValue("TextPortionType") == "Text" and p.getString()
        ]

    res = TableSetCell().execute(tool_ctx, name="FmtHost", cell="A1", text="plain bold italics")
    assert res["status"] == "ok", res
    assert "warnings" not in res, res
    hosts = list(host_paragraphs(cell))
    assert _runs(hosts[0]) == [
        ("plain ", 100.0, "NONE"),
        ("bold", 150.0, "NONE"),
        (" ", 100.0, "NONE"),
        ("italics", 100.0, "ITALIC"),
    ]
    assert doc.getTextTables().getByName(inner_name).getCellByName("A1").getString() == "Inner"

    # Adding a second line keeps first-line formatting and the nested table.
    res_multi = TableSetCell().execute(
        tool_ctx, name="FmtHost", cell="A1", text="plain bold italics\nsecond line"
    )
    assert res_multi["status"] == "ok", res_multi
    non_empty = [h for h in host_paragraphs(cell) if h.getString()]
    assert [h.getString() for h in non_empty] == ["plain bold italics", "second line"]
    assert _runs(non_empty[0]) == [
        ("plain ", 100.0, "NONE"),
        ("bold", 150.0, "NONE"),
        (" ", 100.0, "NONE"),
        ("italics", 100.0, "ITALIC"),
    ]
    assert doc.getTextTables().getByName(inner_name).getCellByName("A1").getString() == "Inner"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_nested_host_keeps_soft_break_uno(ctx, doc):
    """A soft line break in the first of two nested-table host paragraphs stays a soft break and keeps alignment."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    outer = insert_named_table(doc, "SoftHost", 1, 1)
    cell = outer.getCellByName("A1")
    cur = cell.createTextCursor()
    cur.gotoStart(False)
    cell.insertString(cur, "Acme Ltd", False)
    cur.gotoEnd(False)
    cell.insertControlCharacter(cur, LINE_BREAK, False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 150.0)
    cell.insertString(cur, "Springfield", False)
    cur.gotoEnd(False)
    cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 100.0)
    cur.setPropertyValue("CharPosture", ITALIC)
    cell.insertString(cur, "c three", False)

    ins = TableInsert().execute(
        tool_ctx, parent="SoftHost", cell="A1", rows=1, columns=1, data=[["Inner"]]
    )
    assert ins["status"] == "ok", ins
    inner_name = ins["table_name"]

    res = TableSetCell().execute(
        tool_ctx, name="SoftHost", cell="A1", text="Acme Ltd\nShelbyville\nc four"
    )
    assert res["status"] == "ok", res

    def _runs(para):
        return [
            (
                normalize_linebreaks(p.getString()),
                float(p.getPropertyValue("CharWeight")),
                p.getPropertyValue("CharPosture").value,
            )
            for p in iter_elements(para.createEnumeration())
            if p.getPropertyValue("TextPortionType") == "Text" and p.getString()
        ]

    non_empty = [h for h in host_paragraphs(cell) if h.getString()]
    assert [normalize_linebreaks(h.getString()) for h in non_empty] == [
        "Acme Ltd\nShelbyville",
        "c four",
    ]
    assert _runs(non_empty[0]) == [
        ("Acme Ltd\n", 100.0, "NONE"),
        ("Shelbyville", 150.0, "NONE"),
    ]
    assert _runs(non_empty[1]) == [
        ("c four", 100.0, "ITALIC"),
    ]
    assert doc.getTextTables().getByName(inner_name).getCellByName("A1").getString() == "Inner"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_nested_host_blank_line_keeps_formatting_and_idempotence_uno(ctx, doc):
    """A blank line in new text stays attached to the host paragraph above so later formatting and idempotence hold."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    outer = insert_named_table(doc, "BlankHost", 1, 1)
    cell = outer.getCellByName("A1")
    cur = cell.createTextCursor()
    cur.gotoStart(False)
    cell.insertString(cur, "Terms", False)
    cur.gotoEnd(False)
    cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.gotoEnd(False)
    cell.insertString(cur, "Net ", False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 150.0)
    cell.insertString(cur, "30", False)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 100.0)
    cell.insertString(cur, " days", False)

    ins = TableInsert().execute(
        tool_ctx, parent="BlankHost", cell="A1", rows=1, columns=1, data=[["Inner"]]
    )
    assert ins["status"] == "ok", ins
    hosts_before = len(list(host_paragraphs(cell)))

    for _attempt in range(2):
        res = TableSetCell().execute(
            tool_ctx, name="BlankHost", cell="A1", text="Terms\n\nNet 30 days"
        )
        assert res["status"] == "ok", res

    hosts_after = list(host_paragraphs(cell))
    assert len(hosts_after) == hosts_before
    non_empty = [h for h in hosts_after if h.getString()]
    assert [
        (p.getString(), float(p.getPropertyValue("CharWeight")))
        for p in iter_elements(non_empty[1].createEnumeration())
        if p.getPropertyValue("TextPortionType") == "Text" and p.getString()
    ] == [("Net ", 100.0), ("30", 150.0), (" days", 100.0)]
    assert TableGetCells().execute(tool_ctx, name="BlankHost")["cells"]["A1"] == "Terms\n\nNet 30 days"


class _RefreshSpy(unohelper.Base, XRefreshListener):
    """Counts XRefreshable.refresh() notifications on TextFields."""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def refreshed(self, _event) -> None:
        self.count += 1

    def disposing(self, _event) -> None:
        pass


@native_test
@with_native_doc("writer", reuse=False)
def test_table_formula_recalculates_on_cell_edits_and_undoes_uno(ctx, doc):
    """Editing a cell updates dependent table formulas in the doc, get_content and .docx, and one Undo restores both."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(
        doc,
        "Totals",
        5,
        2,
        {
            "A1": "Item", "B1": "Amount",
            "A2": "Alpha", "B2": "10",
            "A3": "Beta", "B3": "20",
            "A4": "Gamma", "B4": "30",
            "A5": "Total",
        },
    )
    tbl.getCellByName("B5").setFormula("sum <B2:B4>")
    assert tbl.getCellByName("B5").getString() == "60"

    um = doc.getUndoManager()
    um.clear()

    # 1. table_set_cell updates B5 in the open doc, get_content, and saved .docx; one Undo restores both.
    res_set = TableSetCell().execute(tool_ctx, name="Totals", cell="B2", text="77")
    assert res_set["status"] == "ok", res_set
    assert tbl.getCellByName("B5").getString() == "127"
    content_after_set = GetDocumentContent().execute(tool_ctx, scope="full")["content"]
    assert "127" in content_after_set
    assert "60" not in content_after_set
    with reloaded_as_docx(ctx, doc) as docx_doc:
        assert _reloaded_total(docx_doc, "B5") == "127"
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
    um.undo()
    assert tbl.getCellByName("B2").getString() == "10"
    assert tbl.getCellByName("B5").getString() == "60"
    assert (undo_titles(doc) or ()) == ()

    # 2. apply_content(target='search') updates B5 in the open doc, get_content, and saved .docx; one Undo restores both.
    res_search = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="10", content="77"
    )
    assert res_search["status"] == "ok", res_search
    assert tbl.getCellByName("B5").getString() == "127"
    content_after_search = GetDocumentContent().execute(tool_ctx, scope="full")["content"]
    assert "127" in content_after_search
    assert "60" not in content_after_search
    with reloaded_as_docx(ctx, doc) as docx_doc:
        assert _reloaded_total(docx_doc, "B5") == "127"
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
    um.undo()
    assert tbl.getCellByName("B2").getString() == "10"
    assert tbl.getCellByName("B5").getString() == "60"
    assert (undo_titles(doc) or ()) == ()
    um.redo()
    assert tbl.getCellByName("B2").getString() == "77"
    assert tbl.getCellByName("B5").getString() == "127"
    um.undo()
    assert tbl.getCellByName("B2").getString() == "10"
    assert tbl.getCellByName("B5").getString() == "60"

    # 2b. apply_content(target='search', all_matches=True) updates B5, undoes and redoes cleanly.
    res_all = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="10", content="77", all_matches=True
    )
    assert res_all["status"] == "ok", res_all
    assert tbl.getCellByName("B5").getString() == "127"
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
    um.undo()
    assert tbl.getCellByName("B2").getString() == "10"
    assert tbl.getCellByName("B5").getString() == "60"
    um.redo()
    assert tbl.getCellByName("B2").getString() == "77"
    assert tbl.getCellByName("B5").getString() == "127"
    um.undo()
    assert tbl.getCellByName("B2").getString() == "10"
    assert tbl.getCellByName("B5").getString() == "60"

    # 2c. No-op search and all_matches edits (exact and lenient) leave the undo stack and Redo untouched.
    for old_text, new_text in (("Alpha", "Alpha"), ("alpha", "alpha")):
        for kw in ({}, {"all_matches": True}):
            um.clear()
            tbl.getCellByName("A3").setString("Beta2")
            um.undo()
            assert (undo_titles(doc) or ()) == ()
            assert um.isRedoPossible() is True
            res_noop = ApplyDocumentContent().execute(
                tool_ctx, target="search", old_content=old_text, content=new_text, **kw
            )
            assert res_noop["status"] == "ok", res_noop
            assert (undo_titles(doc) or ()) == (), undo_titles(doc)
            assert um.isRedoPossible() is True

    # 3. apply_content(target='selection') inside a cell updates B5 and undoes cleanly.
    vc = doc.getCurrentController().getViewCursor()
    b3 = tbl.getCellByName("B3")
    cur_b3 = b3.createTextCursor()
    cur_b3.gotoStart(False)
    cur_b3.gotoEnd(True)
    vc.gotoRange(cur_b3.getStart(), False)
    vc.gotoRange(cur_b3.getEnd(), True)
    res_sel = ApplyDocumentContent().execute(tool_ctx, target="selection", content="50")
    assert res_sel["status"] == "ok", res_sel
    assert tbl.getCellByName("B5").getString() == "90"
    um.undo()
    assert tbl.getCellByName("B3").getString() == "20"
    assert tbl.getCellByName("B5").getString() == "60"

    # 4. apply_content with start_anchor/end_anchor inside a cell updates B5.
    res_anchor = ApplyDocumentContent().execute(
        tool_ctx, target="search", start_anchor="3", end_anchor="0", content="40"
    )
    assert res_anchor["status"] == "ok", res_anchor
    assert tbl.getCellByName("B5").getString() == "70"
    um.undo()
    assert tbl.getCellByName("B4").getString() == "30"
    assert tbl.getCellByName("B5").getString() == "60"

    # 5. table_insert into an empty cell does not refresh and corrupt the outer formula.
    res_clear = TableSetCell().execute(tool_ctx, name="Totals", cell="B2", text="")
    assert res_clear["status"] == "ok", res_clear
    assert tbl.getCellByName("B5").getString() == "50"
    res_nested = TableInsert().execute(
        tool_ctx, parent="Totals", cell="B2", rows=1, columns=1, data=[["5"]]
    )
    assert res_nested["status"] == "ok", res_nested
    assert tbl.getCellByName("B5").getString() == "50"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_without_formulas_does_not_refresh_unfixed_date_field_uno(ctx, doc):
    """Editing a formula-free table does not refresh an unfixed DateTime field."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()

    dt_field = doc.createInstance("com.sun.star.text.TextField.DateTime")
    dt_field.setPropertyValue("IsDate", True)
    dt_field.setPropertyValue("IsFixed", False)
    text.insertTextContent(text.getEnd(), dt_field, False)
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)

    tbl = insert_named_table(doc, "PlainTbl", 2, 2, {"A1": "Item", "B1": "10", "A2": "Other", "B2": "20"})
    date_para = body_paragraphs(text)[0]
    date_before = date_para.getString()
    assert date_before, "DateTime field should render a date"

    fields = doc.getTextFields()
    spy = _RefreshSpy()
    fields.addRefreshListener(spy)
    try:
        res_set = TableSetCell().execute(tool_ctx, name="PlainTbl", cell="B1", text="77")
        assert res_set["status"] == "ok", res_set
        res_search = ApplyDocumentContent().execute(
            tool_ctx, target="search", old_content="77", content="88"
        )
        assert res_search["status"] == "ok", res_search

        assert spy.count == 0
        assert date_para.getString() == date_before
        assert dt_field.getPropertyValue("IsFixed") is False

        # Once a table formula exists, editing a cell does trigger TextFields.refresh().
        tbl.getCellByName("B2").setFormula("=<B1>")
        res_with_formula = TableSetCell().execute(tool_ctx, name="PlainTbl", cell="B1", text="99")
        assert res_with_formula["status"] == "ok", res_with_formula
        assert spy.count == 1
        assert tbl.getCellByName("B2").getString() == "99"
    finally:
        fields.removeRefreshListener(spy)


def _write_word_formula_docx(path: str) -> None:
    """Create a minimal .docx with a Word ``=SUM(ABOVE)`` total and a second table to edit."""
    def _run(text: str) -> str:
        return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'

    def _cell(inner: str) -> str:
        return f'<w:tc><w:tcPr><w:tcW w:w="3000" w:type="dxa"/></w:tcPr><w:p>{inner}</w:p></w:tc>'

    fld = (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> =SUM(ABOVE) \\# "$#,##0.00" </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        + _run("$1,500.50")
        + '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )
    grid = '<w:tblPr/><w:tblGrid><w:gridCol w:w="3000"/><w:gridCol w:w="3000"/></w:tblGrid>'
    fee_rows = "".join(
        f"<w:tr>{_cell(_run(a))}{_cell(b)}</w:tr>"
        for a, b in (
            ("Fee", _run("USD 1,200.00")),
            ("Tax", _run("USD 300.50")),
            ("Total", fld),
        )
    )
    party_row = f"<w:tr>{_cell(_run('Party'))}{_cell(_run('Supplier'))}</w:tr>"
    body = f"<w:p>{_run('Contract')}</w:p><w:tbl>{grid}{fee_rows}</w:tbl><w:p/><w:tbl>{grid}{party_row}</w:tbl><w:p/>"
    ct = "http://schemas.openxmlformats.org/package/2006/"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            f'<?xml version="1.0"?><Types xmlns="{ct}content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            f'<?xml version="1.0"?><Relationships xmlns="{ct}relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>',
        )


@native_test
def test_word_docx_table_formula_untouched_by_cell_edits_uno(ctx):
    """Cell edits and refused edits do not recalculate Word TableFormula fields."""
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    fd, path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    try:
        _write_word_formula_docx(path)
        wdoc = desktop.loadComponentFromURL(
            uno.systemPathToFileUrl(path),
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
        try:
            tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
            total_cell = wdoc.getTextTables().getByIndex(0).getCellByName("B3")
            assert total_cell.getString() == "$1,500.50"

            res_edit = ApplyDocumentContent().execute(
                tool_ctx, target="search", old_content="Supplier", content="Vendor"
            )
            assert res_edit["status"] == "ok", res_edit
            assert total_cell.getString() == "$1,500.50"
            with reloaded_as_docx(ctx, wdoc) as saved:
                assert saved.getTextTables().getByIndex(0).getCellByName("B3").getString() == "$1,500.50"
            wdoc.getUndoManager().undo()
            assert total_cell.getString() == "$1,500.50"

            res_refused = ApplyDocumentContent().execute(
                tool_ctx,
                target="search",
                old_content="Supplier",
                content="<table><tr><td>a</td></tr></table>",
            )
            assert res_refused["status"] == "error", res_refused
            assert total_cell.getString() == "$1,500.50"
        finally:
            TestingFactory.close_doc(wdoc)
    finally:
        if os.path.exists(path):
            os.unlink(path)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_formula_recording_and_later_undo_redlines_uno(ctx, doc):
    """Recorded cell edits keep the total intact on Reject All, and later Undo/Redo adds no redline."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()
    prev_mode = config.get_config("doc.agent_edit_review_mode")

    try:
        # 1. Recorded edits (user Track Changes and review mode 'record') keep '60' after Reject All.
        for idx, (mode, tool) in enumerate(
            (("off", "set_cell"), ("off", "search"), ("record", "set_cell"), ("record", "search")),
            1,
        ):
            tbl = insert_named_table(
                doc,
                f"Rec{idx}",
                5,
                2,
                {"B2": "10", "B3": "20", "B4": "30"},
            )
            tbl.getCellByName("B5").setFormula("sum <B2:B4>")
            config.save({"doc.agent_edit_review_mode": mode})
            try:
                def _run(tname: str = f"Rec{idx}", kind: str = tool) -> dict:
                    if kind == "set_cell":
                        return TableSetCell().execute(tool_ctx, name=tname, cell="B2", text="77")
                    return ApplyDocumentContent().execute(
                        tool_ctx, target="search", old_content="10", content="77"
                    )

                if mode == "off":
                    with recording_as(doc, ctx, "Bob"):
                        res = _run()
                else:
                    res = _run()
                assert res["status"] == "ok", res
            finally:
                config.save({"doc.agent_edit_review_mode": "off"})
            reject_all_changes(doc, ctx)
            assert tbl.getCellByName("B2").getString() == "10"
            assert tbl.getCellByName("B5").getString() == "60"
            tbl.dispose()

        # 2. Unrecorded edit followed by Undo and Redo while Track Changes is on adds no redline.
        tbl2 = insert_named_table(doc, "LaterTC", 5, 2, {"B2": "10", "B3": "20", "B4": "30"})
        tbl2.getCellByName("B5").setFormula("sum <B2:B4>")
        um.clear()
        res2 = TableSetCell().execute(tool_ctx, name="LaterTC", cell="B2", text="77")
        assert res2["status"] == "ok", res2
        assert tbl2.getCellByName("B5").getString() == "127"

        with recording_as(doc, ctx, "Bob"):
            um.undo()
            assert tbl2.getCellByName("B2").getString() == "10"
            assert tbl2.getCellByName("B5").getString() == "60"
            assert len(list_redlines(doc)) == 0
            assert is_recording_changes(doc) is True

            um.redo()
            assert tbl2.getCellByName("B2").getString() == "77"
            assert tbl2.getCellByName("B5").getString() == "127"
            assert len(list_redlines(doc)) == 0
            assert is_recording_changes(doc) is True
        tbl2.dispose()
    finally:
        config.save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer", reuse=False)
def test_table_formula_selection_number_cell_updates_total_and_odt_uno(ctx, doc):
    """apply_content(target='selection') on a VALUE cell updates B5, keeps the new value on .odt reload, and undoes in one step."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(doc, "NumSel", 5, 2, {"A2": "Alpha", "A5": "Total"})
    for cell_name, num in (("B2", 10), ("B3", 20), ("B4", 30)):
        tbl.getCellByName(cell_name).setValue(num)
    tbl.getCellByName("B5").setFormula("sum <B2:B4>")
    assert tbl.getCellByName("B2").getType().value == "VALUE"
    assert tbl.getCellByName("B5").getString() == "60"

    um = doc.getUndoManager()
    um.clear()
    vc = doc.getCurrentController().getViewCursor()
    b2 = tbl.getCellByName("B2")
    cur = b2.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    vc.gotoRange(cur.getStart(), False)
    vc.gotoRange(cur.getEnd(), True)

    res = ApplyDocumentContent().execute(tool_ctx, target="selection", content="77")
    assert res["status"] == "ok", res
    assert tbl.getCellByName("B2").getString() == "77"
    assert tbl.getCellByName("B5").getString() == "127"
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
    with reloaded_as(ctx, doc, ".odt", "writer8") as odt_doc:
        odt_tbl = odt_doc.getTextTables().getByIndex(0)
        assert odt_tbl.getCellByName("B2").getString() == "77"
        assert _reloaded_total(odt_doc, "B5") == "127"

    um.undo()
    assert tbl.getCellByName("B2").getString() == "10"
    assert tbl.getCellByName("B5").getString() == "60"
    um.redo()
    assert tbl.getCellByName("B2").getString() == "77"
    assert tbl.getCellByName("B5").getString() == "127"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_formula_selection_format_keeps_formula_and_reset_warns_uno(ctx, doc):
    """Formatting-only selection edit keeps a formula cell intact; text-changing reset warns."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(doc, "SelFmt", 5, 2, {"A2": "Alpha", "A5": "Total"})
    for cell_name, num in (("B2", 10), ("B3", 20), ("B4", 30)):
        tbl.getCellByName(cell_name).setValue(num)
    b5 = tbl.getCellByName("B5")
    b5.setFormula("sum <B2:B4>")
    assert b5.getString() == "60"

    vc = doc.getCurrentController().getViewCursor()

    # 1. Selecting the total and making it bold keeps the formula and adds no reset warning.
    cur_b5 = b5.createTextCursor()
    cur_b5.gotoStart(False)
    cur_b5.gotoEnd(True)
    vc.gotoRange(cur_b5.getStart(), False)
    vc.gotoRange(cur_b5.getEnd(), True)
    res_bold = ApplyDocumentContent().execute(tool_ctx, target="selection", content="<b>60</b>")
    assert res_bold["status"] == "ok", res_bold
    assert write_report.CELL_RESET_WARNING not in res_bold["message"]
    b5_runs = [
        (p.getString(), float(p.getPropertyValue("CharWeight")))
        for para in iter_elements(b5.createEnumeration())
        for p in iter_elements(para.createEnumeration())
        if p.getString()
    ]
    assert b5_runs == [("60", 150.0)], b5_runs
    assert b5.getType().value == "FORMULA"
    assert b5.getFormula() == "sum <B2:B4>"

    res_set = TableSetCell().execute(tool_ctx, name="SelFmt", cell="B2", text="77")
    assert res_set["status"] == "ok", res_set
    assert b5.getString() == "127"

    # 2. Caret insert into a number cell with mixed formatting resets the cell and reports CELL_RESET_WARNING.
    b3 = tbl.getCellByName("B3")
    cur_first = b3.createTextCursor()
    cur_first.gotoStart(False)
    cur_first.goRight(1, True)
    cur_first.setPropertyValue("CharWeight", 150.0)
    cur_end = b3.createTextCursor()
    cur_end.gotoEnd(False)
    vc.gotoRange(cur_end.getStart(), False)
    res_net = ApplyDocumentContent().execute(tool_ctx, target="selection", content=" net")
    assert res_net["status"] == "ok", res_net
    assert write_report.CELL_RESET_WARNING in res_net["message"], res_net["message"]
    assert b3.getString() == "20 net"
    assert b3.getType().value == "TEXT"

    # Plain text cell selection edit carries no reset warning.
    a2 = tbl.getCellByName("A2")
    cur_a2 = a2.createTextCursor()
    cur_a2.gotoEnd(False)
    vc.gotoRange(cur_a2.getStart(), False)
    res_plain = ApplyDocumentContent().execute(tool_ctx, target="selection", content="!")
    assert res_plain["status"] == "ok", res_plain
    assert write_report.CELL_RESET_WARNING not in res_plain["message"]


@native_test
@with_native_doc("writer", reuse=False)
def test_table_currency_value_keeps_format_and_formula_html_uno(ctx, doc):
    """Currency VALUE cells keep their NumberFormat and total across table_set_cell, search, selection, .odt reload, and Undo/Redo; HTML on a formula cell preserves it when text is unchanged and warns + undoes when text changes."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    nf = doc.getNumberFormats()
    loc = Locale("en", "US", "")
    fmt = '"USD "#,##0.00'
    key = nf.queryKey(fmt, loc, False)
    if key == -1:
        key = nf.addNew(fmt, loc)

    tbl = insert_named_table(doc, "Budget", 4, 2, {"A1": "Item", "B1": "Amount", "A2": "A", "A3": "B", "A4": "Total"})
    b2, b3, b4 = tbl.getCellByName("B2"), tbl.getCellByName("B3"), tbl.getCellByName("B4")
    for cell, val in ((b2, 1200.0), (b3, 300.0)):
        cell.setPropertyValue("NumberFormat", key)
        cell.setValue(val)
    b4.setPropertyValue("NumberFormat", key)
    b4.setFormula("sum <B2:B3>")
    assert b4.getString() == "USD 1,500.00"

    um = doc.getUndoManager()
    um.clear()

    # 1. table_set_cell keeps NumberFormat, updates total, persists in .odt, and Undo/Redo restore cleanly.
    res_set = TableSetCell().execute_safe(tool_ctx, name="Budget", cell="B2", text="USD 1,300.00")
    assert res_set["status"] == "ok", res_set
    assert write_report.CELL_RESET_WARNING.strip() not in res_set.get("warnings", []), res_set
    assert b2.getType().value == "VALUE"
    assert b2.getPropertyValue("NumberFormat") == key
    assert b2.getString() == "USD 1,300.00"
    assert b4.getString() == "USD 1,600.00"
    with reloaded_as(ctx, doc, ".odt", "writer8") as odt_doc:
        odt_tbl = odt_doc.getTextTables().getByName("Budget")
        assert odt_tbl.getCellByName("B2").getType().value == "VALUE"
        assert odt_tbl.getCellByName("B2").getString() == "USD 1,300.00"
        assert odt_tbl.getCellByName("B4").getString() == "USD 1,600.00"
    um.undo()
    assert b2.getType().value == "VALUE" and b2.getString() == "USD 1,200.00"
    assert b2.getPropertyValue("NumberFormat") == key
    assert b4.getString() == "USD 1,500.00"
    um.redo()
    assert b2.getType().value == "VALUE" and b2.getString() == "USD 1,300.00"
    assert b4.getString() == "USD 1,600.00"
    um.undo()

    # 2. apply_content(target='search') partial replace keeps NumberFormat and total.
    res_search = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="1,200.00", content="1,300.00"
    )
    assert res_search["status"] == "ok", res_search
    assert write_report.CELL_RESET_WARNING not in res_search["message"], res_search
    assert b2.getType().value == "VALUE" and b2.getPropertyValue("NumberFormat") == key
    assert b2.getString() == "USD 1,300.00"
    assert b4.getString() == "USD 1,600.00"
    um.undo()
    assert b2.getType().value == "VALUE" and b2.getString() == "USD 1,200.00"
    assert b4.getString() == "USD 1,500.00"

    # 3. apply_content(target='selection') keeps NumberFormat and total.
    vc = doc.getCurrentController().getViewCursor()
    cur = b2.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    vc.gotoRange(cur.getStart(), False)
    vc.gotoRange(cur.getEnd(), True)
    res_sel = ApplyDocumentContent().execute(tool_ctx, target="selection", content="USD 1,300.00")
    assert res_sel["status"] == "ok", res_sel
    assert write_report.CELL_RESET_WARNING not in res_sel["message"], res_sel
    assert b2.getType().value == "VALUE" and b2.getPropertyValue("NumberFormat") == key
    assert b2.getString() == "USD 1,300.00"
    assert b4.getString() == "USD 1,600.00"
    um.undo()
    assert b2.getType().value == "VALUE" and b2.getString() == "USD 1,200.00"
    assert b4.getString() == "USD 1,500.00"

    # 4. HTML search edit on a formula cell: same text preserves formula; changed text warns and Undo restores formula.
    tbl_f = insert_named_table(doc, "HtmlFml", 3, 1)
    tbl_f.getCellByName("A1").setValue(20)
    tbl_f.getCellByName("A2").setValue(40)
    a3 = tbl_f.getCellByName("A3")
    a3.setFormula("sum <A1:A2>")
    res_keep = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="60", content="<b>60</b>"
    )
    assert res_keep["status"] == "ok", res_keep
    assert write_report.CELL_RESET_WARNING not in res_keep["message"], res_keep
    assert a3.getType().value == "FORMULA" and a3.getFormula() == "sum <A1:A2>"

    res_chg = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="60", content="<b>65</b>"
    )
    assert res_chg["status"] == "ok", res_chg
    assert write_report.CELL_RESET_WARNING in res_chg["message"], res_chg
    assert a3.getType().value == "TEXT" and a3.getFormula() == ""
    assert a3.getString() == "65"
    um.undo()
    assert a3.getType().value == "FORMULA" and a3.getFormula() == "sum <A1:A2>"
    assert a3.getString() == "60"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_builtin_format_restored_on_undo_uno(ctx, doc):
    """Undo restores built-in non-General NumberFormats on VALUE and FORMULA cells after non-numeric text writes."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    pct_key = doc.getNumberFormats().getStandardFormat(PERCENT, Locale("en", "US", ""))
    tbl = insert_named_table(doc, "BuiltinFmt", 3, 1)
    a1, a2, a3 = tbl.getCellByName("A1"), tbl.getCellByName("A2"), tbl.getCellByName("A3")
    a1.setValue(0.15)
    a1.setPropertyValue("NumberFormat", pct_key)
    a2.setValue(0.25)
    a2.setPropertyValue("NumberFormat", pct_key)
    a3.setFormula("sum <A1:A2>")
    a3.setPropertyValue("NumberFormat", pct_key)

    before_val = (a1.getType().value, a1.getPropertyValue("NumberFormat"), a1.getString())
    before_fml = (a3.getType().value, a3.getPropertyValue("NumberFormat"), a3.getString())

    um = doc.getUndoManager()
    um.clear()

    res_val = TableSetCell().execute_safe(tool_ctx, name="BuiltinFmt", cell="A1", text="TBD")
    assert res_val["status"] == "ok", res_val
    assert a1.getType().value == "TEXT"
    um.undo()
    assert (a1.getType().value, a1.getPropertyValue("NumberFormat"), a1.getString()) == before_val

    res_fml = TableSetCell().execute_safe(tool_ctx, name="BuiltinFmt", cell="A3", text="TBD")
    assert res_fml["status"] == "ok", res_fml
    assert a3.getType().value == "TEXT"
    um.undo()
    assert (a3.getType().value, a3.getPropertyValue("NumberFormat"), a3.getString()) == before_fml


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_value_cell_inexact_shapes_undo_uno(ctx, doc):
    """Value cells with an AT_PARAGRAPH graphic or multiple paragraphs use recorded setString so Undo restores them."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()

    # (i) VALUE cell with an AT_PARAGRAPH graphic cleared with text="" -> Undo restores the graphic and text.
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    tbl1 = insert_named_table(doc, "ParaGphVal", 1, 1)
    c1 = tbl1.getCellByName("A1")
    c1.setValue(500.0)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(png)
        img_path = f.name
    try:
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", AT_PARAGRAPH)
        g.setPropertyValue("Width", 400)
        g.setPropertyValue("Height", 400)
        c1.insertTextContent(c1.getStart(), g, False)
    finally:
        os.unlink(img_path)

    assert doc.getGraphicObjects().getCount() == 1
    um.clear()
    res_empty = TableSetCell().execute_safe(tool_ctx, name="ParaGphVal", cell="A1", text="")
    assert res_empty["status"] == "ok", res_empty
    um.undo()
    assert doc.getGraphicObjects().getCount() == 1
    assert c1.getString() == "500"

    # (ii) Two-paragraph VALUE cell -> Undo restores both paragraphs' text.
    tbl2 = insert_named_table(doc, "MultiParaVal", 1, 1)
    c2 = tbl2.getCellByName("A1")
    c2.setValue(42.0)
    cur = c2.createTextCursor()
    cur.gotoEnd(False)
    c2.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    c2.insertString(cur, "second line", False)
    before_paras = [p.getString() for p in iter_elements(c2.createEnumeration())]
    assert before_paras == ["42", "second line"], before_paras

    um.clear()
    res_mp = TableSetCell().execute_safe(tool_ctx, name="MultiParaVal", cell="A1", text="TBD")
    assert res_mp["status"] == "ok", res_mp
    um.undo()
    after_paras = [p.getString() for p in iter_elements(c2.createEnumeration())]
    assert after_paras == before_paras, after_paras


@native_test
@with_native_doc("writer", reuse=False)
def test_table_formula_refused_set_cell_keeps_redo_and_skips_refresh_uno(ctx, doc):
    """Refused untracked cell edits leave the undo stack, Redo, and fields untouched."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(
        doc,
        "RefusedTotals",
        5,
        2,
        {
            "A1": "Item", "B1": "Amount",
            "A2": "Alpha", "B2": "10",
            "A3": "Beta", "B3": "20",
            "A4": "Gamma", "B4": "30",
            "A5": "Total",
        },
    )
    tbl.getCellByName("B5").setFormula("sum <B2:B4>")
    assert tbl.getCellByName("B5").getString() == "60"

    # A2: another author's pending insertion.
    a2 = tbl.getCellByName("A2")
    with recording_as(doc, ctx, author="Alice"):
        cur = a2.createTextCursor()
        cur.gotoEnd(False)
        a2.insertString(cur, " note", False)

    # A4: comment inside the word "Gamma".
    a4 = tbl.getCellByName("A4")
    c_cur = a4.createTextCursor()
    c_cur.gotoStart(False)
    c_cur.goRight(2, False)
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.Content = "review note"
    a4.insertTextContent(c_cur, ann, False)

    # A1: cell hosting a nested table.
    a1 = tbl.getCellByName("A1")
    insert_named_table(doc, "Inner", 1, 1, {"A1": "inner"}, at=a1.getEnd())

    um = doc.getUndoManager()
    fields = doc.getTextFields()
    spy = _RefreshSpy()
    fields.addRefreshListener(spy)

    def _prime_redo() -> None:
        um.clear()
        tbl.getCellByName("A3").setString("Beta2")
        um.undo()
        assert (undo_titles(doc) or ()) == ()
        assert um.isRedoPossible() is True

    def _assert_refused(res: dict, code: str) -> None:
        assert res["status"] == "error", res
        assert res["code"] == code, res
        assert (undo_titles(doc) or ()) == (), undo_titles(doc)
        assert um.isRedoPossible() is True
        assert spy.count == 0

    try:
        with _review_mode(doc, "off"):
            # 1. table_set_cell over Alice's pending insertion.
            _prime_redo()
            _assert_refused(
                TableSetCell().execute_safe(
                    tool_ctx, name="RefusedTotals", cell="A2", text="Alpha changed"
                ),
                "MATCH_IN_PENDING_INSERTION",
            )

            # 2. table_set_cell and plain search over a comment inside changed words.
            _prime_redo()
            _assert_refused(
                TableSetCell().execute_safe(
                    tool_ctx, name="RefusedTotals", cell="A4", text="Delta"
                ),
                "OBJECT_IN_REPLACE_RANGE",
            )
            _prime_redo()
            _assert_refused(
                ApplyDocumentContent().execute_safe(
                    tool_ctx, target="search", old_content="Gamma", content="Delta"
                ),
                "OBJECT_IN_REPLACE_RANGE",
            )

            # 3. Plain search, HTML search, and selection edit in a cell hosting a nested table.
            _prime_redo()
            _assert_refused(
                ApplyDocumentContent().execute_safe(
                    tool_ctx, target="search", old_content="Item", content="Heading"
                ),
                "NESTED_TABLE_IN_CELL",
            )
            _prime_redo()
            _assert_refused(
                ApplyDocumentContent().execute_safe(
                    tool_ctx, target="search", old_content="Item", content="<b>Heading</b>"
                ),
                "NESTED_TABLE_IN_CELL",
            )
            _prime_redo()
            vc = doc.getCurrentController().getViewCursor()
            sel_cur = a1.createTextCursor()
            sel_cur.gotoStart(False)
            sel_cur.goRight(len("Item"), True)
            vc.gotoRange(sel_cur.getStart(), False)
            vc.gotoRange(sel_cur.getEnd(), True)
            _assert_refused(
                ApplyDocumentContent().execute_safe(
                    tool_ctx, target="selection", content="<b>Heading</b>"
                ),
                "NESTED_TABLE_IN_CELL",
            )
    finally:
        fields.removeRefreshListener(spy)


def _reloaded_total(doc, cell: str) -> str:
    """Read a reloaded table's total after laying out the table and recalculating fields.

    A total saved from a native cell formula reads 0 after reload until fields are
    recalculated, and ``SwTableFormula::GetBoxes`` (``sw/source/core/fields/cellfml.cxx``)
    finds the summed cells only once the table is laid out.
    """
    flush_writer_layout(doc)
    doc.getTextFields().refresh()
    return doc.getTextTables().getByIndex(0).getCellByName(cell).getString()


def _items_total_table(doc, name: str):
    tbl = insert_named_table(
        doc,
        name,
        5,
        2,
        {
            "A1": "Item", "B1": "Cost",
            "A2": "a", "B2": "10",
            "A3": "b", "B3": "20",
            "A4": "c", "B4": "30",
            "A5": "Total",
        },
    )
    tbl.getCellByName("B5").setFormula("sum <B2:B4>")
    return tbl


def _cols_total_table(doc, name: str):
    tbl = insert_named_table(
        doc,
        name,
        2,
        5,
        {"A1": "Item", "B1": "10", "C1": "20", "D1": "30", "E1": "Total"},
    )
    tbl.getCellByName("B2").setValue(10)
    tbl.getCellByName("C2").setValue(20)
    tbl.getCellByName("D2").setValue(30)
    tbl.getCellByName("E2").setFormula("sum <B2:D2>")
    return tbl


@native_test
@with_native_doc("writer", reuse=False)
def test_table_row_delete_repairs_end_of_sum_range_uno(ctx, doc):
    """Deleting the first or last item shrinks sum ranges in this table and another; Undo restores them."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()
    cases = (
        ("first", 1, "50", "sum <B2:B3>"),
        ("middle", 2, "40", "sum <B2:B3>"),
        ("last", 3, "30", "sum <B2:B3>"),
    )
    for label, index, total, formula in cases:
        tbl = _items_total_table(doc, "Items_%s" % label)
        other = insert_named_table(doc, "Other_%s" % label, 1, 1)
        other.getCellByName("A1").setFormula("sum <Items_%s.B2:B4>" % label)
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name="Items_%s" % label, index=index
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B4").getFormula() == formula, (label, tbl.getCellByName("B4").getFormula())
        assert tbl.getCellByName("B4").getString() == total, (label, tbl.getCellByName("B4").getString())
        assert other.getCellByName("A1").getFormula() == "sum <Items_%s.B2:B3>" % label
        assert other.getCellByName("A1").getString() == total
        assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
        um.undo()
        assert tbl.getCellByName("B5").getFormula() == "sum <B2:B4>"
        assert tbl.getCellByName("B5").getString() == "60"
        assert tbl.getCellByName("B2").getString() == "10"
        assert other.getCellByName("A1").getFormula() == "sum <Items_%s.B2:B4>" % label
        assert other.getCellByName("A1").getString() == "60"
        tbl.dispose()
        other.dispose()


@native_test
@with_native_doc("writer", reuse=False)
def test_table_column_delete_repairs_end_of_sum_range_uno(ctx, doc):
    """Deleting the first or last summed column shrinks the range; Undo restores values and formulas."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()
    cases = (
        ("first", 1, "50"),
        ("middle", 2, "40"),
        ("last", 3, "30"),
    )
    for label, index, total in cases:
        tbl = _cols_total_table(doc, "Cols_%s" % label)
        other = insert_named_table(doc, "OtherCols_%s" % label, 1, 1)
        other.getCellByName("A1").setFormula("sum <Cols_%s.B2:D2>" % label)
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="column", name="Cols_%s" % label, index=index
        )
        assert res["status"] == "ok", res
        total_cell = tbl.getCellByName("D2")
        assert total_cell.getFormula() == "sum <B2:C2>", (label, total_cell.getFormula())
        assert total_cell.getString() == total, (label, total_cell.getString())
        assert other.getCellByName("A1").getFormula() == "sum <Cols_%s.B2:C2>" % label
        assert other.getCellByName("A1").getString() == total
        assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
        um.undo()
        assert tbl.getCellByName("E2").getFormula() == "sum <B2:D2>"
        assert tbl.getCellByName("E2").getString() == "60"
        assert other.getCellByName("A1").getFormula() == "sum <Cols_%s.B2:D2>" % label
        assert other.getCellByName("A1").getString() == "60"
        tbl.dispose()
        other.dispose()


@native_test
@with_native_doc("writer", reuse=False)
def test_table_delete_warns_when_formula_loses_its_only_cell_uno(ctx, doc):
    """A formula that named the deleted cell alone, or a range with nothing left, stays broken and is named in a warning."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(doc, "Single", 3, 2, {"B1": "10", "B2": "20"})
    tbl.getCellByName("A3").setFormula("<B2>*2")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="Single", index=1)
    assert res["status"] == "ok", res
    leftover = tbl.getCellByName("A2")
    assert leftover.getFormula() == "<?>*2"
    warnings = " ".join(res.get("warnings") or [])
    assert "A2" in warnings and "Single" in warnings and "<?>*2" in warnings, res

    tbl2 = insert_named_table(doc, "OneItem", 3, 2, {"B2": "10", "A3": "Total"})
    tbl2.getCellByName("B3").setFormula("sum <B2:B2>")
    res2 = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="OneItem", index=1)
    assert res2["status"] == "ok", res2
    leftover2 = tbl2.getCellByName("B2")
    assert leftover2.getFormula() == "sum <?:?>"
    warnings2 = " ".join(res2.get("warnings") or [])
    assert "B2" in warnings2 and "OneItem" in warnings2 and "<?:?>" in warnings2, res2


@native_test
@with_native_doc("writer", reuse=False)
def test_table_without_formulas_delete_is_one_undo_uno(ctx, doc):
    """Deleting a row from a formula-free table adds no extra undo step."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    plain = insert_named_table(doc, "Plain", 3, 2, {"A1": "a", "B1": "1", "A2": "b", "B2": "2"})
    other = insert_named_table(doc, "HasFormula", 2, 2, {"A1": "x", "B1": "1", "A2": "Total"})
    other.getCellByName("B2").setFormula("sum <B1:B1>")
    um = doc.getUndoManager()
    um.clear()
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="Plain", index=1)
    assert res["status"] == "ok", res
    assert "warnings" not in res
    assert list(undo_titles(doc) or ()) == ["WriterAgent: Delete row"]
    um.undo()
    assert plain.getRows().getCount() == 3
    assert other.getCellByName("B2").getString() == "1"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_row_delete_saved_docx_keeps_repaired_total_uno(ctx, doc):
    """A saved .docx after deleting the first item has the repaired total, including a Word TableFormula field."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = _items_total_table(doc, "DocxItems")
    res = ManageTableStructure().execute(
        tool_ctx, action="delete", axis="row", name="DocxItems", index=1
    )
    assert res["status"] == "ok", res
    assert tbl.getCellByName("B4").getString() == "50"
    with reloaded_as_docx(ctx, doc) as docx_doc:
        assert _reloaded_total(docx_doc, "B4") == "50"

    doc.getText().setString("")
    native = _items_total_table(doc, "WordSrc")
    assert native.getCellByName("B5").getString() == "60"
    with reloaded_as_docx(ctx, doc) as word_doc:
        word_tbl = word_doc.getTextTables().getByIndex(0)
        word_ctx = TestingFactory.create_context(doc=word_doc, ctx=ctx, env="native")
        word_um = word_doc.getUndoManager()
        word_um.clear()
        word_res = ManageTableStructure().execute(
            word_ctx, action="delete", axis="row", name=word_tbl.getName(), index=1
        )
        assert word_res["status"] == "ok", word_res
        # After reopen the Writer formula is a TableFormula field; the repaired total is 50.
        assert word_tbl.getCellByName("B4").getString() == "50", word_tbl.getCellByName("B4").getString()
        word_um.undo()
        assert word_tbl.getCellByName("B5").getString() == "60", word_tbl.getCellByName("B5").getString()
        word_um.redo()
        assert word_tbl.getCellByName("B4").getString() == "50", word_tbl.getCellByName("B4").getString()
        with reloaded_as_docx(ctx, word_doc) as saved:
            assert _reloaded_total(saved, "B4") == "50"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_insert_above_total_notes_range_excludes_new_row_uno(ctx, doc):
    """A row inserted immediately above the total is not part of the sum; the answer notes that."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = _items_total_table(doc, "InsertAbove")
    res = ManageTableStructure().execute(
        tool_ctx, action="insert", axis="row", name="InsertAbove", index=4
    )
    assert res["status"] == "ok", res
    assert tbl.getCellByName("B6").getFormula() == "sum <B2:B4>"
    assert tbl.getCellByName("B6").getString() == "60"
    warnings = " ".join(res.get("warnings") or [])
    assert "B6" in warnings and "B2:B4" in warnings and "new row 5" in warnings, res


@native_test
@with_native_doc("writer", reuse=False)
def test_table_insert_formula_notes_skip_widened_range_and_row_total_uno(ctx, doc):
    """Insert notes follow the range end: a widened sum, a row total, and a running total stay quiet; a total above the range is named."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = _items_total_table(doc, "InsertInside")
    res = ManageTableStructure().execute(
        tool_ctx, action="insert", axis="row", name="InsertInside", index=2
    )
    assert res["status"] == "ok", res
    assert tbl.getCellByName("B6").getFormula() == "sum <B2:B5>"
    assert not (res.get("warnings") or []), res

    doc.getText().setString("")
    top = insert_named_table(
        doc,
        "TopTotal",
        5,
        2,
        {"A2": "a", "B2": "10", "A3": "b", "B3": "20", "A4": "c", "B4": "30"},
    )
    top.getCellByName("A1").setFormula("sum <B2:B4>")
    res_top = ManageTableStructure().execute(
        tool_ctx, action="insert", axis="row", name="TopTotal", index=4
    )
    assert res_top["status"] == "ok", res_top
    warnings_top = " ".join(res_top.get("warnings") or [])
    assert "A1" in warnings_top, res_top

    doc.getText().setString("")
    row_total = insert_named_table(
        doc,
        "RowTotal",
        3,
        5,
        {"A3": "r", "B3": "10", "C3": "20", "D3": "30"},
    )
    row_total.getCellByName("E3").setFormula("sum <B3:D3>")
    res_row = ManageTableStructure().execute(
        tool_ctx, action="insert", axis="row", name="RowTotal", index=3
    )
    assert res_row["status"] == "ok", res_row
    assert not (res_row.get("warnings") or []), res_row

    doc.getText().setString("")
    running = insert_named_table(
        doc,
        "Running",
        5,
        3,
        {
            "A2": "a", "B2": "10",
            "A3": "b", "B3": "20",
            "A4": "c", "B4": "30",
            "A5": "d", "B5": "40",
        },
    )
    running.getCellByName("C3").setFormula("sum <B2:B3>")
    running.getCellByName("C4").setFormula("sum <B2:B4>")
    running.getCellByName("C5").setFormula("sum <B2:B5>")
    res_run = ManageTableStructure().execute(
        tool_ctx, action="insert", axis="row", name="Running", index=5
    )
    assert res_run["status"] == "ok", res_run
    assert running.getCellByName("C5").getFormula() == "sum <B2:B5>"
    assert not (res_run.get("warnings") or []), res_run


def _merge_cells(table, first: str, last: str) -> None:
    cursor = table.createCursorByCellName(first)
    assert cursor.gotoCellByName(last, True)
    assert cursor.mergeRange()


def _field_weight(cell) -> float:
    """CharWeight of the TableFormula field; mixed runs make a whole-cell read None."""
    for para in iter_elements(cell.createEnumeration()):
        if not hasattr(para, "createEnumeration"):
            continue
        for por in iter_elements(para.createEnumeration()):
            if por.TextPortionType == "TextField":
                return float(por.getPropertyValue("CharWeight"))
    raise AssertionError("no field in cell %r" % cell.getString())


def _word_formula_content(cell) -> str:
    """Content of the TableFormula field in *cell*."""
    for para in iter_elements(cell.createEnumeration()):
        if not hasattr(para, "createEnumeration"):
            continue
        for por in iter_elements(para.createEnumeration()):
            if por.TextPortionType == "TextField":
                return str(por.TextField.Content)
    raise AssertionError("no field in cell %r" % cell.getString())


@native_test
@with_native_doc("writer", reuse=False)
def test_table_column_delete_merged_header_repairs_body_cells_uno(ctx, doc):
    """Under a merged header, a column delete uses the band's real cell names, not the first-row index."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    sub = insert_named_table(
        doc, "SubHdr", 2, 6,
        {"A1": "Item", "C1": "Q1", "D1": "Q2", "E1": "Sub", "F1": "Note", "A2": "r2", "B2": "x", "C2": "10", "D2": "20", "F2": "n"},
    )
    _merge_cells(sub, "A1", "B1")
    sub.getCellByName("E2").setFormula("sum <C2:D2>")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="column", name="SubHdr", index=3)
    assert res["status"] == "ok", res
    assert sub.getCellByName("C2").getString() == "10"
    assert sub.getCellByName("D2").getString() == "20"
    assert sub.getCellByName("E2").getString() == "n"

    qty = insert_named_table(
        doc, "QtyHdr", 2, 6,
        {"A1": "Item", "C1": "Q1", "D1": "Q2", "E1": "Q3", "F1": "Total", "A2": "r2", "B2": "500", "C2": "10", "D2": "20", "E2": "30"},
    )
    _merge_cells(qty, "A1", "B1")
    qty.getCellByName("F2").setFormula("sum <C2:E2>")
    res_b = ManageTableStructure().execute(tool_ctx, action="delete", axis="column", name="QtyHdr", index=1)
    assert res_b["status"] == "ok", res_b
    assert qty.getCellByName("E2").getFormula() == "sum <C2:D2>"
    assert qty.getCellByName("E2").getString() == "50"

    lone = insert_named_table(
        doc, "LoneHdr", 2, 4,
        {"A1": "Item", "C1": "Q1", "D1": "Q2", "A2": "r2", "B2": "500", "C2": "10"},
    )
    _merge_cells(lone, "A1", "B1")
    lone.getCellByName("D2").setFormula("<C2>*2")
    res_c = ManageTableStructure().execute(tool_ctx, action="delete", axis="column", name="LoneHdr", index=1)
    assert res_c["status"] == "ok", res_c
    leftover = lone.getCellByName("C2")
    assert leftover.getFormula() == "<?>*2"
    warnings = " ".join(res_c.get("warnings") or [])
    assert "C2" in warnings and "LoneHdr" in warnings and "error" in warnings, res_c


@native_test
@with_native_doc("writer", reuse=False)
def test_table_row_delete_merged_neighbour_uses_horizontal_cell_uno(ctx, doc):
    """A row delete next to a merged row shrinks the range to the cell at the same horizontal position."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    amount = insert_named_table(
        doc, "AmtMerge", 5, 4,
        {
            "A1": "Item", "B1": "Qty", "C1": "Price", "D1": "Amount",
            "A2": "a", "B2": "1", "C2": "10", "D2": "10",
            "A3": "b", "C3": "20", "D3": "40",
            "A4": "c", "B4": "3", "C4": "30", "D4": "90",
            "A5": "Total",
        },
    )
    amount.getCellByName("D5").setFormula("sum <D2:D4>")
    _merge_cells(amount, "A3", "B3")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="AmtMerge", index=3)
    assert res["status"] == "ok", res
    assert amount.getCellByName("D4").getFormula() == "sum <D2:C3>"
    assert amount.getCellByName("D4").getString() == "50"

    price = insert_named_table(
        doc, "PriceMerge", 5, 4,
        {
            "A1": "Item", "B1": "Qty", "C1": "Price", "D1": "Amount",
            "A2": "a", "B2": "1", "C2": "10", "D2": "10",
            "A3": "b", "C3": "20", "D3": "40",
            "A4": "c", "B4": "3", "C4": "30", "D4": "90",
            "A5": "Total",
        },
    )
    price.getCellByName("C5").setFormula("sum <C2:C4>")
    _merge_cells(price, "A3", "B3")
    res_p = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="PriceMerge", index=3)
    assert res_p["status"] == "ok", res_p
    assert price.getCellByName("C4").getFormula() == "sum <C2:B3>"
    assert price.getCellByName("C4").getString() == "30"


@native_test
@with_native_doc("writer", reuse=False)
def test_table_column_delete_skips_formula_in_merged_total_row_uno(ctx, doc):
    """A total whose cell sits in the deleted band under a different letter is skipped, and the delete succeeds."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(
        doc, "Inv", 4, 4,
        {
            "A1": "Item", "B1": "Qty", "C1": "Price", "D1": "Amount",
            "A2": "a", "B2": "1", "C2": "10", "D2": "10",
            "A3": "b", "B3": "2", "C3": "20", "D3": "40",
            "A4": "Total",
        },
    )
    _merge_cells(tbl, "A4", "C4")
    tbl.getCellByName("B4").setFormula("sum <D2:D3>")
    um = doc.getUndoManager()
    um.clear()
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="column", name="Inv", index=3)
    assert res["status"] == "ok", res
    assert tbl.getCellByName("A4").getString() == "Total"
    um.undo()
    assert tbl.getCellByName("B4").getFormula() == "sum <D2:D3>"
    assert tbl.getCellByName("B4").getString() == "50"


@native_test
def test_table_row_delete_keeps_word_total_cell_contents_uno(ctx):
    """Repairing a Word total changes only field Content, so nearby text, a second field, bold, and a pending insertion stay."""
    bold = "<w:b/>"
    wdoc = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_run("EUR ") + word_field("=SUM(B2:B4)", "60", bold) + word_run(" net", bold)],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        tbl = wdoc.getTextTables().getByIndex(0)
        um = wdoc.getUndoManager()
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        total = tbl.getCellByName("B4")
        assert total.getString() == "EUR 50 net", total.getString()
        assert _field_weight(total) == 150.0
        um.undo()
        assert tbl.getCellByName("B5").getString() == "EUR 60 net"
        um.redo()
        assert tbl.getCellByName("B4").getString() == "EUR 50 net"
    finally:
        TestingFactory.close_doc(wdoc)

    two = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_field("=SUM(B2:B4)", "60") + word_run(" / ") + word_field("=COUNT(B2:B4)", "3")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=two, ctx=ctx, env="native")
        tbl = two.getTextTables().getByIndex(0)
        um = two.getUndoManager()
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B4").getString() == "50 / 2", tbl.getCellByName("B4").getString()
        um.undo()
        assert tbl.getCellByName("B5").getString() == "60 / 3"
        um.redo()
        assert tbl.getCellByName("B4").getString() == "50 / 2"
    finally:
        TestingFactory.close_doc(two)

    pending = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_field("=SUM(B2:B4)", "60")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=pending, ctx=ctx, env="native")
        tbl = pending.getTextTables().getByIndex(0)
        cell = tbl.getCellByName("B5")
        pending.RecordChanges = True
        cell.getText().insertString(cell.getEnd(), " net", False)
        pending.RecordChanges = False
        um = pending.getUndoManager()
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B4").getString() == "50 net", tbl.getCellByName("B4").getString()
        assert pending.getRedlines().getCount() == 1
        um.undo()
        assert tbl.getCellByName("B5").getString() == "60 net"
        assert pending.getRedlines().getCount() == 1
    finally:
        TestingFactory.close_doc(pending)


@native_test
def test_table_row_delete_keeps_word_formula_brackets_uno(ctx):
    """A Word total with arithmetic keeps its brackets when a row delete shrinks the SUM range."""
    wdoc = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_field("=SUM(B2:B4)-(B6+B7)", "45")],
            ["Discount", "5"],
            ["Retainer", "10"],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        tbl = wdoc.getTextTables().getByIndex(0)
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B4").getString() == "35", tbl.getCellByName("B4").getString()
    finally:
        TestingFactory.close_doc(wdoc)

    rate = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_field("=SUM(B2:B4)*(1+B6)", "120")],
            ["Rate", "1"],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=rate, ctx=ctx, env="native")
        tbl = rate.getTextTables().getByIndex(0)
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        shown = tbl.getCellByName("B4").getString()
        assert shown != "** Expression is faulty **", shown
        assert tbl.getCellByName("B4").getString() == "100", shown
    finally:
        TestingFactory.close_doc(rate)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_row_delete_undo_keeps_redo_when_track_changes_turns_on_uno(ctx, doc):
    """Undo of a repaired native total still leaves Redo when Track Changes is switched on first."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = _items_total_table(doc, "RedoNative")
    um = doc.getUndoManager()
    um.clear()
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="RedoNative", index=1)
    assert res["status"] == "ok", res
    assert tbl.getCellByName("B4").getString() == "50"
    doc.RecordChanges = True
    um.undo()
    assert tbl.getCellByName("B5").getFormula() == "sum <B2:B4>"
    assert tbl.getCellByName("B5").getString() == "60"
    # Restore runs with recording off, so Undo with Track Changes on still leaves Redo.
    assert um.isRedoPossible()
    um.redo()
    assert tbl.getCellByName("B4").getString() == "50"


@native_test
def test_table_row_delete_warns_when_word_total_becomes_zero_uno(ctx):
    """A Word total over amounts LibreOffice cannot read warns when the delete turns it into 0."""
    wdoc = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "USD 1,200.00"],
            ["b", "USD 300.50"],
            ["c", "USD 10.00"],
            ["Total", word_field('=SUM(B2:B4) \\# "$#,##0.00"', "$1,510.50")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        tbl = wdoc.getTextTables().getByIndex(0)
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B4").getString() == "0"
        warnings = " ".join(res.get("warnings") or [])
        assert "B4" in warnings and "$1,510.50" in warnings, res
    finally:
        TestingFactory.close_doc(wdoc)

    heading = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["note", "-"],
            ["a", "USD 1,200.00"],
            ["b", "USD 300.50"],
            ["Total", word_field('=SUM(B3:B4) \\# "$#,##0.00"', "$1,500.50")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=heading, ctx=ctx, env="native")
        tbl = heading.getTextTables().getByIndex(0)
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B4").getString() == "0"
        warnings = " ".join(res.get("warnings") or [])
        assert "B4" in warnings and "$1,500.50" in warnings, res
    finally:
        TestingFactory.close_doc(heading)

    labeled = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "USD 1,200.00"],
            ["b", "USD 300.50"],
            ["c", "USD 10.00"],
            ["Total", word_run("Total ") + word_field('=SUM(B2:B4) \\# "$#,##0.00"', "$1,510.50")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=labeled, ctx=ctx, env="native")
        tbl = labeled.getTextTables().getByIndex(0)
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B4").getString() == "Total 0", tbl.getCellByName("B4").getString()
        warnings = res.get("warnings") or []
        assert len(warnings) == 1, res
        assert "now 0" in warnings[0] and "$1,510.50" in warnings[0], res
    finally:
        TestingFactory.close_doc(labeled)

    mixed = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["Total", word_run("EUR ") + word_field("=SUM(B2:B2)", "10") + word_run(" net")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=mixed, ctx=ctx, env="native")
        tbl = mixed.getTextTables().getByIndex(0)
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B2").getString() == "EUR 0 net", tbl.getCellByName("B2").getString()
        warnings = res.get("warnings") or []
        assert len(warnings) == 1, res
        assert "now 0" in warnings[0] and "error" not in warnings[0], res
    finally:
        TestingFactory.close_doc(mixed)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_insert_column_merged_header_notes_excluded_range_uno(ctx, doc):
    """A column inserted before a total under a merged header is noted from the new band's real cells."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(
        doc, "InsHdr", 2, 6,
        {"A1": "Item", "C1": "Q1", "D1": "Q2", "E1": "Total", "F1": "Note", "A2": "r2", "B2": "500", "C2": "10", "D2": "20", "F2": "n"},
    )
    _merge_cells(tbl, "A1", "B1")
    tbl.getCellByName("E2").setFormula("sum <C2:D2>")
    res = ManageTableStructure().execute(
        tool_ctx, action="insert", axis="column", name="InsHdr", index=3
    )
    assert res["status"] == "ok", res
    warnings = " ".join(res.get("warnings") or [])
    assert "F2" in warnings and "first cell" in warnings, res


@native_test
@with_native_doc("writer", reuse=False)
def test_table_insert_column_notes_list_formula_cells_once_uno(ctx, doc):
    """Inserting a column before a per-row total column gives one note that lists the cells."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(
        doc, "RowTotals", 5, 4,
        {
            "A1": "Item", "B1": "Q1", "C1": "Q2", "D1": "Total",
            "A2": "a", "B2": "1", "C2": "2",
            "A3": "b", "B3": "3", "C3": "4",
            "A4": "c", "B4": "5", "C4": "6",
            "A5": "d", "B5": "7", "C5": "8",
        },
    )
    for row in range(2, 6):
        tbl.getCellByName("D%d" % row).setFormula("sum <B%d:C%d>" % (row, row))
    res = ManageTableStructure().execute(
        tool_ctx, action="insert", axis="column", name="RowTotals", index=3
    )
    assert res["status"] == "ok", res
    warnings = res.get("warnings") or []
    assert len(warnings) == 1, res
    note = warnings[0]
    assert "E2" in note and "E3" in note and "E4" in note and "E5" in note, res
    assert "sum <B2:C2>" in note, res


def _fill_tax_total_table(tbl) -> None:
    values = {
        "A1": "Item", "B1": "Cost",
        "A2": "a", "B2": "10",
        "A3": "b", "B3": "20",
        "A4": "c", "B4": "30",
        "A5": "Total",
        "A6": "Tax",
    }
    for name, value in values.items():
        tbl.getCellByName(name).setString(value)
    tbl.getCellByName("B5").setFormula("sum <B2:B4>")
    tbl.getCellByName("B6").setFormula("<B5>*0.5")


def _assert_undo_redo_rounds(um, check_undo, check_redo, rounds: int) -> None:
    """Read right after each call, with no idle wait: Undo and Redo recalculate totals themselves (_recalculate_after_band_change)."""
    for _idx in range(rounds):
        um.undo()
        check_undo()
        um.redo()
        check_redo()


@native_test
def test_table_row_delete_word_total_row_and_broken_undo_uno(ctx):
    """Deleting a Word total's own row succeeds; Undo restores a broken Word formula and a lone SUM."""
    wdoc = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_field("=SUM(B2:B4)", "60")],
            ["Note", "x"],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        tbl = wdoc.getTextTables().getByIndex(0)
        um = wdoc.getUndoManager()
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=4
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B5").getString() == "x"
        um.undo()
        assert tbl.getCellByName("B5").getString() == "60", tbl.getCellByName("B5").getString()
    finally:
        TestingFactory.close_doc(wdoc)

    lone = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_field("=B2*2", "20")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=lone, ctx=ctx, env="native")
        tbl = lone.getTextTables().getByIndex(0)
        um = lone.getUndoManager()
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B4").getString() == "** Expression is faulty **"

        def _lone_undo() -> None:
            assert tbl.getCellByName("B5").getString() == "20", tbl.getCellByName("B5").getString()

        def _lone_redo() -> None:
            assert tbl.getCellByName("B4").getString() == "** Expression is faulty **"

        _assert_undo_redo_rounds(um, _lone_undo, _lone_redo, 2)
    finally:
        TestingFactory.close_doc(lone)

    only = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["Total", word_field("=SUM(B2:B2)", "10")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=only, ctx=ctx, env="native")
        tbl = only.getTextTables().getByIndex(0)
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        assert tbl.getCellByName("B2").getString() == "0"
        warnings = res.get("warnings") or []
        assert len(warnings) == 1, res
        assert "now 0" in warnings[0] and "error" not in warnings[0], res
        only.getUndoManager().undo()
        assert tbl.getCellByName("B3").getString() == "10", tbl.getCellByName("B3").getString()
    finally:
        TestingFactory.close_doc(only)

    retyped = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_field("=B2*2", "20")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=retyped, ctx=ctx, env="native")
        tbl = retyped.getTextTables().getByIndex(0)
        um = retyped.getUndoManager()
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        tbl.getCellByName("B4").setString("20 + x")
        um.undo()
        um.undo()
        assert tbl.getCellByName("B5").getString() == "20", tbl.getCellByName("B5").getString()
        assert "<B2>*2" in _word_formula_content(tbl.getCellByName("B5"))
    finally:
        TestingFactory.close_doc(retyped)

    dropped = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "10"],
            ["b", "20"],
            ["c", "30"],
            ["Total", word_field("=B2*2", "20")],
            ["Note", "x"],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=dropped, ctx=ctx, env="native")
        tbl = dropped.getTextTables().getByIndex(0)
        um = dropped.getUndoManager()
        um.clear()
        res = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1
        )
        assert res["status"] == "ok", res
        gone = ManageTableStructure().execute(
            tool_ctx, action="delete", axis="row", name=tbl.getName(), index=3
        )
        assert gone["status"] == "ok", gone
        um.undo()
        um.undo()
        assert tbl.getCellByName("B5").getString() == "20", tbl.getCellByName("B5").getString()
        assert "<B2>*2" in _word_formula_content(tbl.getCellByName("B5"))
    finally:
        TestingFactory.close_doc(dropped)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_row_delete_undo_keeps_total_and_tax_uno(ctx, doc):
    """Undo of a repaired total keeps the total and a tax row that depends on it, including in a nested table."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    body = insert_named_table(doc, "TaxBody", 6, 2)
    _fill_tax_total_table(body)
    um = doc.getUndoManager()
    um.clear()
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="TaxBody", index=1)
    assert res["status"] == "ok", res
    assert body.getCellByName("B4").getString() == "50"
    assert body.getCellByName("B5").getString() == "25"

    def _body_undo() -> None:
        assert body.getCellByName("B5").getString() == "60", body.getCellByName("B5").getString()
        assert body.getCellByName("B6").getString() == "30", body.getCellByName("B6").getString()

    def _body_redo() -> None:
        assert body.getCellByName("B4").getString() == "50"
        assert body.getCellByName("B5").getString() == "25"

    _assert_undo_redo_rounds(um, _body_undo, _body_redo, 3)

    outer = insert_named_table(doc, "TaxOuter", 2, 2)
    host = outer.getCellByName("A2")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(6, 2)
    host.insertTextContent(host.getEnd(), nested, False)
    nested.setName("TaxNested")
    _fill_tax_total_table(nested)
    um.clear()
    nested_res = ManageTableStructure().execute(
        tool_ctx, action="delete", axis="row", name="TaxNested", index=1
    )
    assert nested_res["status"] == "ok", nested_res
    assert nested.getCellByName("B4").getString() == "50"
    assert nested.getCellByName("B5").getString() == "25"

    def _nested_undo() -> None:
        assert nested.getCellByName("B5").getString() == "60", nested.getCellByName("B5").getString()
        assert nested.getCellByName("B6").getString() == "30", nested.getCellByName("B6").getString()

    def _nested_redo() -> None:
        assert nested.getCellByName("B4").getString() == "50"
        assert nested.getCellByName("B5").getString() == "25"

    _assert_undo_redo_rounds(um, _nested_undo, _nested_redo, 3)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_row_delete_undo_restores_broken_formula_in_other_table_uno(ctx, doc):
    """Undo restores a formula in another table that named the deleted total cell."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tbl = insert_named_table(
        doc, "TotalHost", 6, 2,
        {
            "A1": "Item", "B1": "Cost",
            "A2": "a", "B2": "10",
            "A3": "b", "B3": "20",
            "A4": "c", "B4": "30",
            "A5": "Total",
            "A6": "Note", "B6": "x",
        },
    )
    tbl.getCellByName("B5").setFormula("sum <B2:B4>")
    other = insert_named_table(doc, "UsesTotal", 1, 1)
    other.getCellByName("A1").setFormula("<TotalHost.B5>*2")
    um = doc.getUndoManager()
    um.clear()
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="TotalHost", index=4)
    assert res["status"] == "ok", res
    assert other.getCellByName("A1").getString() == "** Expression is faulty **"

    def _undo() -> None:
        assert other.getCellByName("A1").getFormula() == "<TotalHost.B5>*2"
        assert other.getCellByName("A1").getString() == "120", other.getCellByName("A1").getString()
        assert tbl.getCellByName("B5").getString() == "60"

    def _redo() -> None:
        assert other.getCellByName("A1").getString() == "** Expression is faulty **"

    _assert_undo_redo_rounds(um, _undo, _redo, 2)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_delete_merged_range_edges_uno(ctx, doc):
    """A lost range end skips or reports a merged cell that reaches outside the original edges."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    n4 = insert_named_table(
        doc, "N4", 5, 4,
        {
            "A1": "Item", "B1": "Qty", "C1": "Price", "D1": "Amount",
            "A2": "a", "B2": "1", "C2": "10", "D2": "10",
            "A3": "Phase 2",
            "A4": "b", "B4": "2", "C4": "20", "D4": "40",
            "A5": "Total",
        },
    )
    _merge_cells(n4, "A3", "D3")
    n4.getCellByName("D5").setFormula("sum <D2:D4>")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="N4", index=3)
    assert res["status"] == "ok", res
    assert n4.getCellByName("D4").getFormula() == "sum <D2:D2>"
    assert n4.getCellByName("D4").getString() == "10"
    assert not res.get("warnings")

    n5 = insert_named_table(
        doc, "N5", 6, 4,
        {
            "A1": "Item", "B1": "Qty", "C1": "Price", "D1": "Amount",
            "A2": "a", "B2": "1", "C2": "10", "D2": "10",
            "A3": "Phase 2",
            "A4": "b", "B4": "2", "C4": "20", "D4": "40",
            "A5": "c", "B5": "3", "C5": "30", "D5": "90",
            "A6": "Total",
        },
    )
    _merge_cells(n5, "A3", "D3")
    n5.getCellByName("D6").setFormula("sum <D2:D5>")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="N5", index=1)
    assert res["status"] == "ok", res
    assert n5.getCellByName("D5").getFormula() == "sum <D3:D4>"
    assert n5.getCellByName("D5").getString() == "130"

    n6 = insert_named_table(
        doc, "N6", 6, 2,
        {"A1": "Item", "B1": "Cost", "A2": "a", "A3": "b", "A4": "c", "B4": "30", "A5": "d", "B5": "40", "A6": "Total"},
    )
    _merge_cells(n6, "B2", "B3")
    n6.getCellByName("B6").setFormula("sum <B2:B5>")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="N6", index=1)
    assert res["status"] == "ok", res
    assert n6.getCellByName("B5").getFormula() == "sum <B3:B4>"
    assert n6.getCellByName("B5").getString() == "70"
    assert not res.get("warnings")

    r1 = insert_named_table(
        doc, "R1", 5, 5,
        {
            "A1": "Item", "B1": "Q1", "C1": "Q2", "D1": "Q3", "E1": "Total",
            "A2": "a", "B2": "1", "C2": "2", "D2": "3",
            "A3": "b", "B3": "50",
            "A4": "c", "B4": "4", "C4": "5", "D4": "6",
            "A5": "t",
        },
    )
    _merge_cells(r1, "B3", "D3")
    r1.getCellByName("E5").setFormula("sum <B2:D4>")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="R1", index=3)
    assert res["status"] == "ok", res
    assert r1.getCellByName("E4").getFormula() == "sum <B2:B3>"
    assert r1.getCellByName("E4").getString() == "56"

    price = insert_named_table(
        doc, "PriceOut", 5, 4,
        {
            "A1": "Item", "B1": "Qty", "C1": "Price", "D1": "Amount",
            "A2": "a", "B2": "1", "C2": "10", "D2": "10",
            "A3": "b", "B3": "2", "C3": "20",
            "A4": "c", "B4": "3", "C4": "30", "D4": "90",
            "A5": "Total",
        },
    )
    _merge_cells(price, "C3", "D3")
    price.getCellByName("C5").setFormula("sum <C2:C4>")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="PriceOut", index=3)
    assert res["status"] == "ok", res
    assert price.getCellByName("C4").getFormula() == "sum <C2:?>"
    warnings = " ".join(res.get("warnings") or [])
    assert "C4" in warnings and "error" in warnings, res

    c2 = insert_named_table(
        doc, "C2", 4, 5,
        {
            "A1": "Item", "B1": "Q1", "C1": "Q2", "D1": "Q3", "E1": "Total",
            "A2": "1000", "B2": "1", "C2": "2", "D2": "3",
            "A3": "2000", "B3": "4", "C3": "5", "D3": "6",
            "A4": "500", "D4": "7",
        },
    )
    _merge_cells(c2, "A4", "C4")
    c2.getCellByName("E2").setFormula("sum <B2:B4>")
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="column", name="C2", index=3)
    assert res["status"] == "ok", res
    leftover = c2.getCellByName("D2")
    assert leftover.getFormula() == "sum <B2:?>", leftover.getFormula()
    warnings = " ".join(res.get("warnings") or [])
    assert "D2" in warnings and "error" in warnings, res


def _visible_cell_runs(cell):
    """Return ``(text, CharWeight)`` for each non-empty text portion in *cell*."""
    runs = []
    paras = cell.createEnumeration()
    while enum_has_more(paras):
        portions = paras.nextElement().createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            if portion.getPropertyValue("TextPortionType") == "Text" and portion.getString():
                runs.append((portion.getString(), float(portion.getPropertyValue("CharWeight"))))
    return runs


def _cell_paragraph_texts(cell):
    return [normalize_linebreaks(p.getString()) for p in iter_elements(cell.createEnumeration())]


def _fill_cell_shape(cell, shape):
    """Write *shape* into *cell*: ``|`` separates paragraphs and ``/`` is a line break."""
    cur = cell.createTextCursor()
    first_para = True
    for para in shape.split(" | "):
        if not first_para:
            cur.gotoEnd(False)
            cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        first_para = False
        first_line = True
        for line in para.split("/"):
            if not first_line:
                cur.gotoEnd(False)
                cell.insertControlCharacter(cur, LINE_BREAK, False)
            first_line = False
            if line:
                cur.gotoEnd(False)
                cell.insertString(cur, line, False)


@native_test
def test_table_set_cell_append_keeps_word_paragraph_mark_look_uno(ctx):
    """Appending in a Word cell does not take the paragraph mark's bold, and a lone last run stays unbold."""
    mark = "<w:pPr><w:rPr><w:b/></w:rPr></w:pPr>"
    wdoc = load_word_docx(
        ctx,
        [[
            mark + word_run("Plain words"),
            mark + word_run("Filled", "<w:b/>") + word_run("4"),
        ]],
    )
    try:
        wdoc.setPropertyValue("RecordChanges", False)
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        tbl = wdoc.getTextTables().getByIndex(0)
        name = tbl.getName()
        um = wdoc.getUndoManager()
        plain = tbl.getCellByName("A1")
        filled = tbl.getCellByName("B1")
        assert plain.getString() == "Plain words"
        assert filled.getString() == "Filled4"
        assert all(weight != 150.0 for _text, weight in _visible_cell_runs(plain)), _visible_cell_runs(plain)
        assert _visible_cell_runs(filled) == [("Filled", 150.0), ("4", 100.0)]

        res = TableSetCell().execute(tool_ctx, name=name, cell="A1", text="Plain words added")
        assert res["status"] == "ok", res
        assert plain.getString() == "Plain words added"
        assert all(weight != 150.0 for _text, weight in _visible_cell_runs(plain)), _visible_cell_runs(plain)
        um.undo()
        assert plain.getString() == "Plain words"

        res = TableSetCell().execute(tool_ctx, name=name, cell="B1", text="Filled4 added")
        assert res["status"] == "ok", res
        assert filled.getString() == "Filled4 added"
        bold = [text for text, weight in _visible_cell_runs(filled) if weight == 150.0]
        assert bold == ["Filled"], _visible_cell_runs(filled)
        um.undo()
        assert filled.getString() == "Filled4"
        assert _visible_cell_runs(filled) == [("Filled", 150.0), ("4", 100.0)]
    finally:
        TestingFactory.close_doc(wdoc)


@native_test
def test_table_set_cell_one_char_last_run_keeps_look_uno(ctx):
    """Replacing a one-character last run keeps that run's look; one Undo restores it; a later append still sees the paragraph-mark hint."""
    mark = "<w:pPr><w:rPr><w:b/></w:rPr></w:pPr>"
    wdoc = load_word_docx(
        ctx,
        [[
            mark + word_run("A"),
            mark + word_run("Filled", "<w:b/>") + word_run("4"),
            mark + word_run("Filled", "<w:b/>") + word_run("4"),
        ]],
    )
    try:
        wdoc.setPropertyValue("RecordChanges", False)
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        tbl = wdoc.getTextTables().getByIndex(0)
        name = tbl.getName()
        um = wdoc.getUndoManager()
        letter = tbl.getCellByName("A1")
        filled_x = tbl.getCellByName("B1")
        filled_5 = tbl.getCellByName("C1")
        assert letter.getString() == "A"
        assert _visible_cell_runs(letter) == [("A", 100.0)]
        assert _visible_cell_runs(filled_x) == [("Filled", 150.0), ("4", 100.0)]

        res = TableSetCell().execute(tool_ctx, name=name, cell="A1", text="Ax")
        assert res["status"] == "ok", res
        assert letter.getString() == "Ax"
        assert all(weight != 150.0 for _text, weight in _visible_cell_runs(letter)), _visible_cell_runs(letter)
        um.undo()
        assert letter.getString() == "A"
        assert _visible_cell_runs(letter) == [("A", 100.0)]

        res = TableSetCell().execute(tool_ctx, name=name, cell="A1", text="Ax")
        assert res["status"] == "ok", res
        end = letter.createTextCursor()
        end.gotoEnd(False)
        assert float(end.getPropertyValue("CharWeight")) == 150.0, end.getPropertyValue("CharWeight")
        res = TableSetCell().execute(tool_ctx, name=name, cell="A1", text="Ax more")
        assert res["status"] == "ok", res
        assert letter.getString() == "Ax more"
        assert all(weight != 150.0 for _text, weight in _visible_cell_runs(letter)), _visible_cell_runs(letter)

        res = TableSetCell().execute(tool_ctx, name=name, cell="B1", text="Filled4x")
        assert res["status"] == "ok", res
        assert filled_x.getString() == "Filled4x"
        bold = [text for text, weight in _visible_cell_runs(filled_x) if weight == 150.0]
        assert bold == ["Filled"], _visible_cell_runs(filled_x)

        res = TableSetCell().execute(tool_ctx, name=name, cell="C1", text="Filled5")
        assert res["status"] == "ok", res
        assert filled_5.getString() == "Filled5"
        bold = [text for text, weight in _visible_cell_runs(filled_5) if weight == 150.0]
        assert bold == ["Filled"], _visible_cell_runs(filled_5)
    finally:
        TestingFactory.close_doc(wdoc)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_keeps_paragraph_line_breaks_uno(ctx, doc):
    """table_set_cell keeps a paragraph's line breaks and one Undo restores the cell."""
    doc.getText().setString("")
    doc.setPropertyValue("RecordChanges", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    table = insert_named_table(doc, "LineBreaks", 1, 6)
    cases = (
        ("A1", "Cover Page/for the NDA", "Cover Page\nfor the NDA v2", ["Cover Page\nfor the NDA v2"]),
        (
            "B1",
            "Name://Title:/x | Date:",
            "Name: Ann\n\nTitle:\nx\nDate: May 1",
            ["Name: Ann\n\nTitle:\nx", "Date: May 1"],
        ),
        ("C1", "One/two", "One\ntwo\nthree", ["One\ntwo", "three"]),
        ("D1", "One/two | three", "One", ["One"]),
        ("E1", "One | two", "One\ntwo B", ["One", "two B"]),
        (
            "F1",
            "Cover Page/for the NDA | ",
            "Cover Page\nfor the NDA v2",
            ["Cover Page\nfor the NDA v2"],
        ),
    )
    um = doc.getUndoManager()
    for cell_name, before, new_text, after in cases:
        cell = table.getCellByName(cell_name)
        _fill_cell_shape(cell, before)
        original = _cell_paragraph_texts(cell)
        res = TableSetCell().execute(tool_ctx, name="LineBreaks", cell=cell_name, text=new_text)
        assert res["status"] == "ok", res
        assert _cell_paragraph_texts(cell) == after, (cell_name, _cell_paragraph_texts(cell))
        um.undo()
        assert _cell_paragraph_texts(cell) == original, (cell_name, _cell_paragraph_texts(cell))


def _cell_text_portions(cell):
    """Yield non-empty text portions in *cell*."""
    paras = cell.createEnumeration()
    while enum_has_more(paras):
        portions = paras.nextElement().createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            if portion.getPropertyValue("TextPortionType") == "Text" and portion.getString():
                yield portion


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_append_keeps_whole_cell_bold_uno(ctx, doc):
    """Appending to a cell whose whole text is bold keeps that look, and one Undo restores it."""
    table = insert_named_table(doc, "BoldCell", 1, 1)
    cell = table.getCellByName("A1")
    cell.setString("Total")
    cur = cell.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setPropertyValue("CharWeight", 150.0)
    cur.setPropertyValue("CharHeight", 18.0)
    doc.setPropertyValue("RecordChanges", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()
    res = TableSetCell().execute(tool_ctx, name="BoldCell", cell="A1", text="Total due")
    assert res["status"] == "ok", res
    assert cell.getString() == "Total due"
    looks = [
        (p.getString(), float(p.getPropertyValue("CharWeight")), float(p.getPropertyValue("CharHeight")))
        for p in _cell_text_portions(cell)
    ]
    assert looks and all(weight == 150.0 and height == 18.0 for _text, weight, height in looks), looks
    um.undo()
    assert cell.getString() == "Total"
    restored = [
        (p.getString(), float(p.getPropertyValue("CharWeight")), float(p.getPropertyValue("CharHeight")))
        for p in _cell_text_portions(cell)
    ]
    assert restored and all(weight == 150.0 and height == 18.0 for _text, weight, height in restored), restored


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_append_keeps_paragraph_level_look_uno(ctx, doc):
    """Appending keeps bold, Arial and 9 point that sit on the cell paragraph, not on its letters."""
    table = insert_named_table(doc, "ParaLook", 1, 1)
    cell = table.getCellByName("A1")
    cell.setString("Onyx12")
    para = next(iter_elements(cell.createEnumeration()))
    para.setPropertyValue("CharWeight", 150.0)
    para.setPropertyValue("CharFontName", "Arial")
    para.setPropertyValue("CharHeight", 9.0)
    doc.setPropertyValue("RecordChanges", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = TableSetCell().execute(tool_ctx, name="ParaLook", cell="A1", text="Onyx12 more")
    assert res["status"] == "ok", res
    assert cell.getString() == "Onyx12 more"
    looks = [
        (
            p.getString(),
            float(p.getPropertyValue("CharWeight")),
            p.getPropertyValue("CharFontName"),
            float(p.getPropertyValue("CharHeight")),
        )
        for p in _cell_text_portions(cell)
    ]
    assert looks and all(
        weight == 150.0 and font == "Arial" and height == 9.0
        for _text, weight, font, height in looks
    ), looks
    # Equal values stay on the paragraph: the letters keep DEFAULT_VALUE, so a
    # later reset of a redundant write cannot move the look onto the runs.
    portions = list(_cell_text_portions(cell))
    assert [p.getString() for p in portions] == ["Onyx12 more"], looks
    for name in ("CharWeight", "CharFontName", "CharHeight"):
        assert portions[0].getPropertyState(name).value == "DEFAULT_VALUE", name


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_append_keeps_heading_style_run_uno(ctx, doc):
    """Appending in a Heading 1 cell leaves one run and does not stamp the style as direct formatting."""
    table = insert_named_table(doc, "HeadingLook", 1, 1)
    cell = table.getCellByName("A1")
    cell.setString("Onyx12")
    para = next(iter_elements(cell.createEnumeration()))
    para.setPropertyValue("ParaStyleName", "Heading 1")
    doc.setPropertyValue("RecordChanges", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = TableSetCell().execute(tool_ctx, name="HeadingLook", cell="A1", text="Onyx12 more")
    assert res["status"] == "ok", res
    assert cell.getString() == "Onyx12 more"
    portions = list(_cell_text_portions(cell))
    assert len(portions) == 1, [p.getString() for p in portions]
    run = portions[0]
    assert run.getString() == "Onyx12 more"
    direct = [
        name
        for name in ("CharWeight", "CharFontName", "CharHeight")
        if run.getPropertyState(name).value == "DIRECT_VALUE"
    ]
    assert not direct, direct


@native_test
def test_table_set_cell_append_keeps_red_underline_uno(ctx):
    """Appending after a red underline keeps the underline colour on the new text."""
    underline = '<w:u w:val="single" w:color="FF0000"/>'
    wdoc = load_word_docx(
        ctx,
        [["<w:pPr><w:rPr>%s</w:rPr></w:pPr>" % underline + word_run("Plain words", underline)]],
    )
    try:
        wdoc.setPropertyValue("RecordChanges", False)
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        cell = wdoc.getTextTables().getByIndex(0).getCellByName("A1")
        res = TableSetCell().execute(
            tool_ctx, name=wdoc.getTextTables().getByIndex(0).getName(), cell="A1", text="Plain words added"
        )
        assert res["status"] == "ok", res
        added = [p for p in _cell_text_portions(cell) if "added" in p.getString()]
        assert added, list(p.getString() for p in _cell_text_portions(cell))
        for portion in added:
            assert int(portion.getPropertyValue("CharUnderline")) == 1, portion.getString()
            assert int(portion.getPropertyValue("CharUnderlineColor")) == 0xFF0000, (
                portion.getString(),
                portion.getPropertyValue("CharUnderlineColor"),
            )
            assert portion.getPropertyValue("CharUnderlineHasColor") is True
    finally:
        TestingFactory.close_doc(wdoc)


@native_test
def test_table_set_cell_append_keeps_theme_tint_uno(ctx):
    """Appending after tinted theme-coloured text keeps that tint on the new text."""
    mark = '<w:color w:val="4472C4" w:themeColor="accent1"/>'
    tinted = '<w:color w:val="8EAADB" w:themeColor="accent1" w:themeTint="99"/>'
    wdoc = load_word_docx(
        ctx,
        [["<w:pPr><w:rPr>%s</w:rPr></w:pPr>" % mark + word_run("Plain words", tinted)]],
    )
    try:
        wdoc.setPropertyValue("RecordChanges", False)
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        cell = wdoc.getTextTables().getByIndex(0).getCellByName("A1")
        plain = [p for p in _cell_text_portions(cell) if p.getString() == "Plain words"]
        assert plain, list(p.getString() for p in _cell_text_portions(cell))
        wanted = int(plain[0].getPropertyValue("CharColorTintOrShade"))
        assert wanted == 4000, wanted
        res = TableSetCell().execute(
            tool_ctx, name=wdoc.getTextTables().getByIndex(0).getName(), cell="A1", text="Plain words added"
        )
        assert res["status"] == "ok", res
        added = [p for p in _cell_text_portions(cell) if "added" in p.getString()]
        assert added, list(p.getString() for p in _cell_text_portions(cell))
        for portion in added:
            assert int(portion.getPropertyValue("CharColorTintOrShade")) == wanted, (
                portion.getString(),
                portion.getPropertyValue("CharColorTintOrShade"),
            )
    finally:
        TestingFactory.close_doc(wdoc)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_append_keeps_two_character_styles_uno(ctx, doc):
    """Appending after a run with two character styles keeps both styles on the new text."""
    table = insert_named_table(doc, "TwoStyles", 1, 1)
    cell = table.getCellByName("A1")
    cell.setString("aa bb")
    cur = cell.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(3, False)
    cur.goRight(2, True)
    uno.invoke(
        cur,
        "setPropertyValue",
        ("CharStyleNames", uno_any("[]string", ("Strong Emphasis", "Emphasis"))),
    )
    doc.setPropertyValue("RecordChanges", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = TableSetCell().execute(tool_ctx, name="TwoStyles", cell="A1", text="aa bb added")
    assert res["status"] == "ok", res
    styled = [
        p
        for p in _cell_text_portions(cell)
        if "bb" in p.getString() or "added" in p.getString()
    ]
    assert styled, list(p.getString() for p in _cell_text_portions(cell))
    for portion in styled:
        names = tuple(portion.getPropertyValue("CharStyleNames") or ())
        assert names == ("Strong Emphasis", "Emphasis"), (portion.getString(), names)
        assert float(portion.getPropertyValue("CharWeight")) == 150.0, portion.getString()


@native_test
def test_table_set_cell_append_keeps_cjk_paragraph_mark_look_uno(ctx):
    """Appending CJK text in a Word cell does not take the paragraph mark's bold."""
    mark = "<w:pPr><w:rPr><w:b/></w:rPr></w:pPr>"
    wdoc = load_word_docx(ctx, [[mark + word_run("甲方 公司")]])
    try:
        wdoc.setPropertyValue("RecordChanges", False)
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        table = wdoc.getTextTables().getByIndex(0)
        cell = table.getCellByName("A1")
        res = TableSetCell().execute(
            tool_ctx, name=table.getName(), cell="A1", text="甲方 公司 追加"
        )
        assert res["status"] == "ok", res
        added = [p for p in _cell_text_portions(cell) if "追加" in p.getString()]
        assert added, list(p.getString() for p in _cell_text_portions(cell))
        for portion in added:
            assert float(portion.getPropertyValue("CharWeightAsian")) != 150.0, (
                portion.getString(),
                portion.getPropertyValue("CharWeightAsian"),
            )
            assert float(portion.getPropertyValue("CharWeight")) != 150.0, portion.getString()
    finally:
        TestingFactory.close_doc(wdoc)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_struck_line_break_edits_second_paragraph_uno(ctx, doc):
    """A struck line break does not count as a line, so the second paragraph can still be edited."""
    table = insert_named_table(doc, "StruckBreak", 1, 2)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    for cell_name, recording in (("A1", False), ("B1", True)):
        cell = table.getCellByName(cell_name)
        _fill_cell_shape(cell, "One/two | three")
        strike_substring(doc, cell, "\ntwo", ctx=ctx, author="Alice")
        before = list_redlines(doc)
        doc.setPropertyValue("RecordChanges", recording)
        try:
            res = TableSetCell().execute(
                tool_ctx, name="StruckBreak", cell=cell_name, text="One\nthree B"
            )
            assert res["status"] == "ok", (cell_name, recording, res)
            visible = TableGetCells().execute(tool_ctx, name="StruckBreak")["cells"][cell_name]
            assert visible == "One\nthree B", (cell_name, recording, visible)
            paras = _cell_paragraph_texts(cell)
            assert paras == ["One\ntwo", "three B"], (cell_name, recording, paras)
            after = list_redlines(doc)
            if recording:
                assert ("Delete", "Alice") in [
                    (r["type"], r["RedlineAuthor"]) for r in after
                ], after
                new_deletes = [
                    r for r in after if r not in before and r["type"] == "Delete"
                ]
                assert not new_deletes, (before, after)
            else:
                assert after == before, (before, after)
        finally:
            doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_set_cell_keeps_later_paragraph_when_dropping_a_line_uno(ctx, doc):
    """Dropping a line in the first paragraph leaves the later bold paragraph in place."""
    table = insert_named_table(doc, "DropLine", 1, 1)
    cell = table.getCellByName("A1")
    _fill_cell_shape(cell, "One/two | three")
    paras = list(iter_elements(cell.createEnumeration()))
    bold = cell.createTextCursorByRange(paras[1].getStart())
    bold.gotoRange(paras[1].getEnd(), True)
    bold.setPropertyValue("CharWeight", 150.0)
    doc.setPropertyValue("RecordChanges", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = TableSetCell().execute(tool_ctx, name="DropLine", cell="A1", text="One\nthree")
    assert res["status"] == "ok", res
    assert _cell_paragraph_texts(cell) == ["One", "three"], _cell_paragraph_texts(cell)
    weights = [
        (p.getString(), float(p.getPropertyValue("CharWeight")))
        for p in _cell_text_portions(cell)
    ]
    assert ("three", 150.0) in weights, weights
    assert all(weight != 150.0 for text, weight in weights if text != "three"), weights
