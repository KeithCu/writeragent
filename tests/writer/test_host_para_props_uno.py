# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for host-paragraph restore and the direct-break check."""

from typing import Any

from com.sun.star.style.BreakType import PAGE_BEFORE

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from tests.writer.doc_builders import body_paragraphs, body_texts, seed_styled_body


def _break_state(doc: Any) -> list[tuple[str, str]]:
    return [
        (p.getString(), p.getPropertyValue("BreakType").value)
        for p in body_paragraphs(doc.getText())
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_add_line_keeps_second_paragraph_break_uno(ctx: Any, doc: Any) -> None:
    """full_document may add a line when paragraph 2's text and page break both survive."""
    seed_styled_body(doc, [("Standard", "Alpha"), ("Standard", "Bravo")])
    body_paragraphs(doc.getText())[1].setPropertyValue("BreakType", PAGE_BEFORE)
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    html = GetDocumentContent().execute(tctx, scope="full")["content"]

    res = tool.execute(tctx, target="full_document", content=html + "<p>Added</p>")
    assert res.get("status") == "ok", res
    assert _break_state(doc) == [
        ("Alpha", "NONE"),
        ("Bravo", "PAGE_BEFORE"),
        ("Added", "NONE"),
    ]

    seed_styled_body(doc, [("Standard", "Alpha"), ("Standard", "Bravo")])
    body_paragraphs(doc.getText())[1].setPropertyValue("BreakType", PAGE_BEFORE)
    prepended = tool.execute(
        tctx,
        target="full_document",
        content=(
            '<p data-lo-style="Standard">Added</p>'
            '<p data-lo-style="Standard">Alpha</p>'
            '<p data-lo-style="Standard">Bravo</p>'
        ),
    )
    assert prepended.get("status") == "ok", prepended
    assert _break_state(doc) == [
        ("Added", "NONE"),
        ("Alpha", "NONE"),
        ("Bravo", "PAGE_BEFORE"),
    ]

    seed_styled_body(doc, [("Standard", "Alpha"), ("Standard", "Bravo")])
    body_paragraphs(doc.getText())[1].setPropertyValue("BreakType", PAGE_BEFORE)
    dropped = tool.execute(
        tctx,
        target="full_document",
        content='<p data-lo-style="Standard">Alpha</p><p>Added</p>',
    )
    assert dropped.get("status") == "error", dropped
    assert dropped.get("code") == "OBJECT_IN_REPLACE_RANGE", dropped
    assert body_texts(doc.getText()) == ["Alpha", "Bravo"]
    assert _break_state(doc)[1] == ("Bravo", "PAGE_BEFORE")
