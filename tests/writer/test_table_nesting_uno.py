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
from tests.writer.doc_builders import (
    accept_all_changes,
    body_elements,
    body_paragraphs,
    body_structure,
    insert_named_table,
    list_redlines,
    recording_as,
    reject_all_changes,
    reloaded_as_docx,
    review_mode,
)
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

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


def _rows(table: Any) -> list[tuple[str, bool]]:
    """Text and ``HasTextChangesOnly`` (False for a row that is itself a tracked change) of each one-cell row."""
    rows = table.getRows()
    return [
        (table.getCellByPosition(0, idx).getString(), rows.getByIndex(idx).getPropertyValue("HasTextChangesOnly"))
        for idx in range(rows.getCount())
    ]


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_insert_after_older_table_undoes_and_rejects_cleanly_uno(ctx: Any, doc: Any) -> None:
    """The older table's empty last row, another author's change, and the body all stay as they were."""
    text = doc.getText()
    text.setString("Intro")
    # The first author in the document is not the one recording the table.
    with recording_as(doc, ctx, "Alice"):
        text.insertString(text.getEnd(), " edit", False)
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    host = insert_named_table(doc, "Host", 2, 1, {"A1": "a"})
    text.insertString(text.getEnd(), "Tail", False)
    cell = host.getCellByName("A1")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(2, 1)
    cell.insertTextContent(cell.getEnd(), nested, False)
    tctx = native_writer_tool_context(doc, ctx)

    def state() -> Any:
        return body_structure(text), body_structure(cell), _rows(host), _rows(nested), list_redlines(doc)

    before = state()
    assert before[0] == ["Paragraph:Intro edit", "TextTable", "Paragraph:Tail"]
    assert [row[1] for row in before[2] + before[3]] == [True] * 4

    def insert_in_body() -> None:
        caret = text.createTextCursor()
        caret.gotoEnd(False)
        caret.gotoStartOfParagraph(False)
        doc.getCurrentController().getViewCursor().gotoRange(caret, False)
        assert TableInsert().execute(tctx, rows=1, columns=1, data=[["b"]])["status"] == "ok"

    def insert_in_cell() -> None:
        assert TableInsert().execute(tctx, rows=1, columns=1, parent="Host", cell="A1")["status"] == "ok"

    def apply_before(content: str) -> None:
        res = ApplyDocumentContent().execute(
            tctx, content=[content], target="search", old_content="Tail", position="before"
        )
        assert res.get("status") == "ok", res

    head, tail = before[0][:2], before[0][2:]
    added = ["Paragraph:", "TextTable"]
    writes = [
        ("table_insert", insert_in_body, added),
        ("table_insert nested", insert_in_cell, None),
        ("one table", lambda: apply_before(_table("b")), added),
        ("two tables", lambda: apply_before(_table("b") + _table("c")), added * 2),
        ("table and text", lambda: apply_before(_table("b") + "<p>c</p>"), [*added, "Paragraph:c"]),
    ]
    for mode in ("off", "record"):
        for name, write, inserted in writes:
            with review_mode(mode):
                doc.setPropertyValue("RecordChanges", mode == "off")
                write()
                doc.setPropertyValue("RecordChanges", False)
            if inserted is None:
                assert body_structure(cell) == ["Paragraph:a", *_TWO_APART], (mode, name)
            else:
                assert body_structure(text) == [*head, *inserted, *tail], (mode, name)
            new = list_redlines(doc)[len(before[4]):]
            assert new and all(rl["type"] == "Insert" and rl["RedlineAuthor"] != "Alice" for rl in new), (mode, name, new)
            assert (_rows(host)[1:], _rows(nested)) == (before[2][1:], before[3]), (mode, name)
            doc.getUndoManager().undo()
            assert state() == before, (mode, name)

    accept_all_changes(doc, ctx)
    before = state()
    for mode in ("off", "record"):
        for name, write, _inserted in writes:
            with review_mode(mode):
                doc.setPropertyValue("RecordChanges", mode == "off")
                write()
                write()
                doc.setPropertyValue("RecordChanges", False)
            reject_all_changes(doc, ctx)
            assert state() == before, (mode, name)

    # Reject must not take the row whose only text is itself a pending insertion.
    doc.setPropertyValue("RecordChanges", True)
    last = host.getCellByName("A2")
    last.insertString(last.createTextCursor(), "typed", False)
    insert_in_body()
    doc.setPropertyValue("RecordChanges", False)
    reject_all_changes(doc, ctx)
    assert body_structure(text) == before[0]
    assert [row[0] for row in _rows(host)] == [row[0] for row in before[2]]


@native_test
@with_native_doc("writer")
def test_insert_after_another_authors_pending_table_keeps_their_insertion_whole_uno(ctx: Any, doc: Any) -> None:
    text = doc.getText()
    text.setString("Tail")

    def to_tail() -> None:
        caret = text.createTextCursor()
        caret.gotoEnd(False)
        caret.gotoStartOfParagraph(False)
        doc.getCurrentController().getViewCursor().gotoRange(caret, False)

    for recording in (True, False):
        with recording_as(doc, ctx, "Alice"):
            theirs = doc.createInstance("com.sun.star.text.TextTable")
            theirs.initialize(2, 1)
            text.insertTextContent(text.getStart(), theirs, False)
            theirs.getCellByName("A1").setString("q")
        before = body_structure(text), _rows(theirs), list_redlines(doc)
        assert before[0] == ["TextTable", "Paragraph:Tail"]
        to_tail()
        doc.setPropertyValue("RecordChanges", recording)
        res = TableInsert().execute(native_writer_tool_context(doc, ctx), rows=1, columns=1, data=[["b"]])
        doc.setPropertyValue("RecordChanges", False)
        assert res["status"] == "ok", res
        assert _rows(theirs) == before[1], recording
        assert [rl for rl in list_redlines(doc) if rl["RedlineAuthor"] == "Alice"] == before[2], recording
        doc.getUndoManager().undo()
        assert (body_structure(text), _rows(theirs), list_redlines(doc)) == before, recording
        reject_all_changes(doc, ctx)
        assert body_structure(text) == ["Paragraph:Tail"], recording


@native_test
@with_native_doc("writer")
def test_recorded_replace_of_leading_table_leaves_no_paragraph_uno(ctx: Any, doc: Any) -> None:
    text = doc.getText()
    text.setString("Out")
    old = doc.createInstance("com.sun.star.text.TextTable")
    old.initialize(1, 1)
    text.insertTextContent(text.getStart(), old, False)
    old.getCellByName("A1").setString("old")
    doc.setPropertyValue("RecordChanges", True)
    _apply(ctx, doc, _table("n") + "<p>new</p>", "full_document")
    doc.setPropertyValue("RecordChanges", False)
    accept_all_changes(doc, ctx)
    assert body_structure(text) == ["TextTable", "Paragraph:new", "Paragraph:"]


@native_test
@with_native_doc("writer", reuse=False)
def test_insert_after_struck_table_keeps_the_deletion_whole_uno(ctx: Any, doc: Any) -> None:
    """The deletion covers "A" and the table; in the second round it also covers "Mid"."""
    text = doc.getText()
    text.setString("A")
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    insert_named_table(doc, "Struck", 1, 1, {"A1": "e"})
    text.insertString(text.getEnd(), "Mid", False)
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "Out", False)
    original = ["Paragraph:A", "TextTable", "Paragraph:Mid", "Paragraph:Out"]
    assert body_structure(text) == original
    tctx = native_writer_tool_context(doc, ctx)

    def state() -> Any:
        return body_structure(text), _rows(doc.getTextTables().getByName("Struck")), list_redlines(doc)

    def insert_before_mid() -> dict[str, Any]:
        return ApplyDocumentContent().execute(
            tctx, content=[_table("n")], target="search", old_content="Mid", position="before"
        )

    def insert_at_struck_mid() -> dict[str, Any]:
        controller = doc.getCurrentController()
        controller.getViewCursor().gotoRange(body_paragraphs(text)[1].getStart(), False)
        return TableInsert().execute(tctx, rows=1, columns=1, data=[["n"]])

    for write, to_mid_end in ((insert_before_mid, False), (insert_at_struck_mid, True)):
        for recording in (True, False):
            for undo in (True, False):
                case = (write.__name__, recording, undo)
                with recording_as(doc, ctx, "Alice"):
                    first, mid = body_paragraphs(text)[:2]
                    struck = text.createTextCursorByRange(first.getStart())
                    struck.gotoRange(mid.getEnd() if to_mid_end else mid.getStart(), True)
                    struck.setString("")
                before = state()
                assert [rl["type"] for rl in before[2]] == ["Delete"], case
                doc.setPropertyValue("RecordChanges", recording)
                res = write()
                doc.setPropertyValue("RecordChanges", False)
                assert res.get("status") == "ok", (case, res)
                if undo:
                    doc.getUndoManager().undo()
                    # Any insert inside a deletion splits it, and LibreOffice's Undo keeps the two halves.
                    compared = 2 if to_mid_end else 3
                    assert state()[:compared] == before[:compared], case
                reject_all_changes(doc, ctx)
                if undo or recording:
                    assert body_structure(text) == original, case
                else:
                    assert body_structure(text) == [*original[:2], "TextTable", *original[2:]], case
                    text.removeTextContent(body_elements(text)[2])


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
