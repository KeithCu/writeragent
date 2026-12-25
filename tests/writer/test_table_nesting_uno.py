# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live UNO: a table added next to another table stays a separate table in a saved .docx."""

from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc, writer_services_tool_context
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.page import REGION_PROPS, PageSetHeaderFooterText
from plugin.writer.specialized.tables import TableInsert
from tests.writer.doc_builders import body_structure, insert_named_table, reject_all_changes, reloaded_as_docx

_TWO_APART = ["TextTable", "Paragraph:", "TextTable", "Paragraph:"]


def _table(text: str) -> str:
    return f"<table><tr><td>{text}</td></tr></table>"


def _apply(ctx: Any, doc: Any, content: str, target: str) -> None:
    res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), content=[content], target=target)
    assert res.get("status") == "ok", res


def _assert_body_and_docx(ctx: Any, doc: Any, expected: list[str]) -> None:
    assert body_structure(doc.getText()) == expected
    with reloaded_as_docx(ctx, doc) as reloaded:
        assert body_structure(reloaded.getText()) == expected


@native_test
@with_native_doc("writer")
def test_adjacent_body_tables_stay_apart_in_docx_uno(ctx: Any, doc: Any) -> None:
    # Both tables in one import. The empty <p> is dropped by LibreOffice's HTML import.
    _apply(ctx, doc, _table("a") + "<p></p>" + _table("b"), "full_document")
    _assert_body_and_docx(ctx, doc, _TWO_APART)

    # The replacement tables take over the old names and still count as added.
    _apply(ctx, doc, _table("c") + _table("d"), "full_document")
    _assert_body_and_docx(ctx, doc, _TWO_APART)

    # Next to a table that is already there: after it, then before it.
    for target in ("end", "beginning"):
        _apply(ctx, doc, _table("a"), "full_document")
        _apply(ctx, doc, _table("b"), target)
        _assert_body_and_docx(ctx, doc, _TWO_APART)


@native_test
@with_native_doc("writer")
def test_table_insert_after_table_stays_apart_in_docx_uno(ctx: Any, doc: Any) -> None:
    host = insert_named_table(doc, "Host", 1, 1, {"A1": "a"})
    before = body_structure(doc.getText())
    assert before == ["TextTable", "Paragraph:"]
    caret = doc.getText().createTextCursor()
    caret.gotoEnd(False)
    doc.getCurrentController().getViewCursor().gotoRange(caret, False)
    tctx = native_writer_tool_context(doc, ctx)

    res = TableInsert().execute(tctx, rows=1, columns=1, data=[["b"]])
    assert res["status"] == "ok", res
    _assert_body_and_docx(ctx, doc, _TWO_APART)

    # The separating paragraph belongs to the same undo step as the table.
    doc.getUndoManager().undo()
    assert body_structure(doc.getText()) == before

    # A tracked insert is rejected together with its separating paragraph.
    doc.setPropertyValue("RecordChanges", True)
    res = TableInsert().execute(tctx, rows=1, columns=1)
    assert res["status"] == "ok", res
    assert body_structure(doc.getText()) == _TWO_APART
    reject_all_changes(doc, ctx)
    assert body_structure(doc.getText()) == before
    doc.setPropertyValue("RecordChanges", False)

    # Two tables nested in one cell.
    for _idx in range(2):
        res = TableInsert().execute(tctx, rows=1, columns=1, parent="Host", cell="A1")
        assert res["status"] == "ok", res
    assert body_structure(host.getCellByName("A1")) == ["Paragraph:a", *_TWO_APART]


@native_test
@with_native_doc("writer")
def test_users_touching_tables_are_left_alone_uno(ctx: Any, doc: Any) -> None:
    """Only a pair that includes an added table gets a separating paragraph."""
    insert_named_table(doc, "One", 1, 1)
    insert_named_table(doc, "Two", 1, 1)
    assert body_structure(doc.getText()) == ["TextTable", "TextTable", "Paragraph:"]
    _apply(ctx, doc, "<p>x</p>" + _table("new"), "end")
    assert body_structure(doc.getText()) == ["TextTable", "TextTable", "Paragraph:x", "TextTable", "Paragraph:"]


@native_test
@with_native_doc("writer", reuse=False)
def test_adjacent_header_footer_tables_stay_apart_in_docx_uno(ctx: Any, doc: Any) -> None:
    def region_text(document: Any, region: str) -> Any:
        style = document.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        return style.getPropertyValue(REGION_PROPS[region][1])

    for region in ("header", "footer"):
        res = PageSetHeaderFooterText().execute(
            writer_services_tool_context(doc, ctx), style="Standard", region=region, content=_table("a") + _table("b")
        )
        assert res.get("status") == "ok", res
        assert body_structure(region_text(doc, region)) == _TWO_APART
    with reloaded_as_docx(ctx, doc) as reloaded:
        for region in ("header", "footer"):
            assert body_structure(region_text(reloaded, region)) == _TWO_APART
