# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for Writer table cell protection guards."""
from plugin.framework.errors import ToolExecutionError
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from plugin.writer.table_protection import raise_if_protected_cells
from tests.writer.doc_builders import insert_named_table


@native_test
@with_native_doc("writer", reuse=False)
def test_raise_if_protected_cells_skips_header_table_uno(ctx, doc):
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    header_text = page_style.getPropertyValue("HeaderText")

    hdr_tbl = doc.createInstance("com.sun.star.text.TextTable")
    hdr_tbl.setName("HdrProtected")
    hdr_tbl.initialize(1, 1)
    header_text.insertTextContent(header_text.getEnd(), hdr_tbl, False)
    hdr_tbl.getCellByName("A1").setPropertyValue("IsProtected", True)

    body_tbl = insert_named_table(doc, "BodyProtected", 1, 1, {"A1": "body"})
    try:
        # Header table alone with a protected cell must not be refused.
        raise_if_protected_cells(doc)

        # Body table with a protected cell must still be refused.
        body_tbl.getCellByName("A1").setPropertyValue("IsProtected", True)
        try:
            raise_if_protected_cells(doc)
        except ToolExecutionError as exc:
            assert exc.code == "CELLS_PROTECTED"
            assert "BodyProtected" in str(exc)
            assert "HdrProtected" not in str(exc)
        else:
            raise AssertionError("expected ToolExecutionError for protected body table")
    finally:
        hdr_tbl.getCellByName("A1").setPropertyValue("IsProtected", False)
        body_tbl.getCellByName("A1").setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_merge_cells_refuses_expanded_protected_cell_uno(ctx, doc):
    """Merging A1:A2 across merged A1:B1 refuses with CELLS_PROTECTED when B2 is protected."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.specialized.tables import TableMergeCells

    table = insert_named_table(
        doc, "MergeExp", 2, 3, {"A1": "A1", "B1": "B1", "C1": "C1", "A2": "A2", "B2": "B2", "C2": "C2"}
    )
    cur = table.createCursorByCellName("A1")
    assert cur.gotoCellByName("B1", True) and cur.mergeRange()
    table.getCellByName("B2").setPropertyValue("IsProtected", True)
    try:
        names_before = list(table.getCellNames())
        tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
        res = TableMergeCells().execute(tctx, name="MergeExp", cell_range="A1:A2")
        assert res["status"] == "error" and res["code"] == "CELLS_PROTECTED", res
        assert "B2" in res["message"], res
        assert list(table.getCellNames()) == names_before
        assert table.getCellByName("B2").getPropertyValue("IsProtected") is True
        assert table.getCellByName("B2").getString() == "B2"
    finally:
        table.getCellByName("B2").setPropertyValue("IsProtected", False)
