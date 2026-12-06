# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for Writer table grid and parent-nesting helpers."""
from plugin.doc.text_helpers import normalize_linebreaks
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.specialized.tables import TableInsert, TableMergeCells
from plugin.writer.table_grid import _column_band_cells, _table_parent, nesting_for, not_nested
from tests.writer.doc_builders import insert_named_table


@native_test
@with_native_doc("writer", reuse=False)
def test_column_band_cells_matches_libreoffice_delete_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t_name = TableInsert().execute(tool_ctx, rows=2, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"]])["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=t_name, cell_range="A1:B1")
    table = doc.getTextTables().getByName(t_name)
    predicted_texts = {normalize_linebreaks(table.getCellByName(n).getString()) for n in _column_band_cells(table, 0)}
    assert predicted_texts == {"a1\nb1", "a2", "b2"}

    before_texts = {normalize_linebreaks(table.getCellByName(n).getString()) for n in table.getCellNames()}
    table.getColumns().removeByIndex(0, 1)
    after_texts = {normalize_linebreaks(table.getCellByName(n).getString()) for n in table.getCellNames()}
    assert before_texts - after_texts == predicted_texts


@native_test
@with_native_doc("writer", reuse=False)
def test_table_parent_reads_parent_text_uno(ctx, doc):
    """_table_parent returns not_nested() for body, frame, and header tables, and None for nested."""
    body = doc.getText()
    body.setString("")
    outer = insert_named_table(doc, "Outer", 2, 2, {"A1": "a1", "B2": ""})
    assert _table_parent(outer) == not_nested()

    b2 = outer.getCellByName("B2")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.setName("Inner")
    inner.initialize(1, 1)
    b2.insertTextContent(b2.createTextCursor(), inner, False)
    assert _table_parent(inner) is None
    assert nesting_for(doc, inner, "Inner") == {
        "is_nested": True,
        "parent_table": "Outer",
        "parent_cell": "B2",
    }

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    body.insertTextContent(body.getEnd(), frame, False)
    in_frame = doc.createInstance("com.sun.star.text.TextTable")
    in_frame.setName("InFrame")
    in_frame.initialize(1, 1)
    frame.getText().insertTextContent(frame.getText().createTextCursor(), in_frame, False)
    assert _table_parent(in_frame) == not_nested()

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    hdr_text = page_style.getPropertyValue("HeaderText")
    in_header = doc.createInstance("com.sun.star.text.TextTable")
    in_header.setName("InHeader")
    in_header.initialize(1, 1)
    hdr_text.insertTextContent(hdr_text.createTextCursor(), in_header, False)
    assert _table_parent(in_header) == not_nested()
