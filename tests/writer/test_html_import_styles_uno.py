# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for plugin.writer.html_import_styles."""

from __future__ import annotations

from typing import Any

from com.sun.star.awt.FontWeight import BOLD

from plugin.doc.text_helpers import iter_elements
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer import html_export
from plugin.writer.apply_document_content import ApplyDocumentContent
from tests.writer.doc_builders import body_paragraphs


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_restyle_runs_keep_table_cells_and_run_formatting_uno(
    ctx: Any, doc: Any
) -> None:
    """Same-style runs restyle body paragraphs without touching table cells or direct char formatting."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    html = (
        '<p data-lo-style="Standard">One <b>bold</b> a</p>'
        '<p data-lo-style="Standard"><span style="color:#ff0000">Two</span></p>'
        "<table><tr><td><p>cell</p></td></tr></table>"
        '<p data-lo-style="Standard">Three <b>bold</b></p>'
        '<p data-lo-style="Standard">Four</p>'
        '<h1 data-lo-style="Heading1">Head</h1>'
        '<p data-lo-style="Standard">Five</p>'
    )
    res = tool.execute(tctx, target="full_document", content=html)
    assert res.get("status") == "ok", res

    text = doc.getText()
    paras = body_paragraphs(text)
    assert [p.getPropertyValue("ParaStyleName") for p in paras] == [
        "Standard",
        "Standard",
        "Standard",
        "Standard",
        "Heading 1",
        "Standard",
    ]

    tables = doc.getTextTables()
    assert tables.getCount() == 1
    cell_para = next(iter_elements(tables.getByIndex(0).getCellByName("A1").createEnumeration()))
    assert cell_para.getPropertyValue("ParaStyleName") == "Table Contents"

    bold_weights = [
        p_el.getPropertyValue("CharWeight")
        for para in (paras[0], paras[2])
        for p_el in iter_elements(para.createEnumeration())
        if p_el.getString() == "bold"
    ]
    assert bold_weights == [BOLD, BOLD]

    two_colors = [
        p_el.getPropertyValue("CharColor")
        for p_el in iter_elements(paras[1].createEnumeration())
        if p_el.getString() == "Two"
    ]
    assert two_colors == [0xFF0000]

    read_back = html_export.document_to_content(doc, ctx)
    assert '<p data-lo-style="Standard">One <span style="font-weight:bold">bold</span> a</p>' in read_back

    undo_mgr = doc.getUndoManager()
    assert len(undo_mgr.getAllUndoActionTitles()) == 1
