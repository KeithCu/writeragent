# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for Writer table grid and parent-nesting helpers."""
import os
import tempfile
import zipfile

import uno
from plugin.doc.text_helpers import normalize_linebreaks
from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.specialized.tables import ManageTableStructure, TableInsert, TableMergeCells
from plugin.writer.table_grid import _column_band_cells, _table_parent, nesting_for, not_nested
from tests.harness.vcl_main import run_on_vcl_main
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


def _load_word_formula_docx(ctx):
    bold = "<w:b/>"

    def _run(text: str, rpr: str = "") -> str:
        return '<w:r>%s<w:t xml:space="preserve">%s</w:t></w:r>' % (
            "<w:rPr>%s</w:rPr>" % rpr if rpr else "",
            text,
        )

    props = "<w:rPr>%s</w:rPr>" % bold
    field = (
        '<w:r>%s<w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r>%s<w:instrText xml:space="preserve"> =SUM(B2:B4) </w:instrText></w:r>'
        '<w:r>%s<w:fldChar w:fldCharType="separate"/></w:r>'
        "%s"
        '<w:r>%s<w:fldChar w:fldCharType="end"/></w:r>'
    ) % (props, props, props, _run("60", bold), props)
    rows = [
        ["Item", "Cost"],
        ["a", "10"],
        ["b", "20"],
        ["c", "30"],
        ["Total", _run("EUR ") + field + _run(" net", bold)],
    ]
    body = "<w:p>%s</w:p><w:tbl><w:tblPr/><w:tblGrid>%s</w:tblGrid>" % (
        _run("Contract"),
        '<w:gridCol w:w="2000"/>' * 2,
    )
    for row in rows:
        body += "<w:tr>%s</w:tr>" % "".join(
            '<w:tc><w:tcPr><w:tcW w:w="2000" w:type="dxa"/></w:tcPr><w:p>%s</w:p></w:tc>'
            % (cell if cell.startswith("<") else _run(cell))
            for cell in row
        )
    body += "</w:tbl>"
    ct = "http://schemas.openxmlformats.org/package/2006/"
    fd, path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="%scontent-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>" % ct,
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0"?><Relationships xmlns="%srelationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>" % ct,
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>%s</w:body></w:document>'
            % body,
        )
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    wdoc = desktop.loadComponentFromURL(
        uno.systemPathToFileUrl(path),
        "_blank",
        0,
        (create_property_value("Hidden", True),),
    )
    os.unlink(path)
    return wdoc


@native_test
@with_native_doc("writer", reuse=False)
def test_table_row_delete_undo_updates_nested_totals_on_main_thread_uno(ctx, doc):
    """Reading nested native totals right after Undo on the VCL main thread returns recalculated values."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    outer = insert_named_table(doc, "TaxOuter", 2, 2)
    host = outer.getCellByName("A2")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(6, 2)
    host.insertTextContent(host.getEnd(), nested, False)
    nested.setName("TaxNested")
    for name, value in {
        "A1": "Item", "B1": "Cost",
        "A2": "a", "B2": "10",
        "A3": "b", "B3": "20",
        "A4": "c", "B4": "30",
        "A5": "Total", "A6": "Tax",
    }.items():
        nested.getCellByName(name).setString(value)
    nested.getCellByName("B5").setFormula("sum <B2:B4>")
    nested.getCellByName("B6").setFormula("<B5>*0.5")
    um = doc.getUndoManager()
    um.clear()
    res = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="TaxNested", index=1)
    assert res["status"] == "ok", res

    def _undo_and_read() -> tuple[str, str]:
        um.undo()
        return nested.getCellByName("B5").getString(), nested.getCellByName("B6").getString()

    def _redo_and_read() -> tuple[str, str]:
        um.redo()
        return nested.getCellByName("B4").getString(), nested.getCellByName("B5").getString()

    for _idx in range(3):
        assert run_on_vcl_main(ctx, _undo_and_read) == ("60", "30")
        assert run_on_vcl_main(ctx, _redo_and_read) == ("50", "25")


@native_test
def test_table_row_delete_undo_redo_updates_word_total_on_main_thread_uno(ctx):
    """Reading a Word TableFormula total right after delete, Undo, or Redo on the VCL main thread is current."""
    wdoc = _load_word_formula_docx(ctx)
    try:
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        tbl = wdoc.getTextTables().getByIndex(0)
        um = wdoc.getUndoManager()
        um.clear()

        def _delete_and_read() -> tuple[dict, str]:
            out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name=tbl.getName(), index=1)
            return out, tbl.getCellByName("B4").getString()

        def _undo_and_read() -> str:
            um.undo()
            return tbl.getCellByName("B5").getString()

        def _redo_and_read() -> str:
            um.redo()
            return tbl.getCellByName("B4").getString()

        res, after_delete = run_on_vcl_main(ctx, _delete_and_read)
        assert res["status"] == "ok", res
        assert after_delete == "EUR 50 net", after_delete
        for _idx in range(3):
            assert run_on_vcl_main(ctx, _undo_and_read) == "EUR 60 net"
            assert run_on_vcl_main(ctx, _redo_and_read) == "EUR 50 net"
    finally:
        TestingFactory.close_doc(wdoc)
