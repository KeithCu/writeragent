"""UNO tests for target_resolver.insert_at_target guards."""
from __future__ import annotations

import uno  # noqa: F401

from plugin.doc.text_helpers import iter_elements
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.edit_locks import sections_at
from plugin.writer.specialized.fields import FieldsInsert
from plugin.writer.specialized.indexes import IndexesCreate
from tests.writer.doc_builders import (
    accept_all_changes,
    body_texts,
    find_first,
    list_redline_types,
    reject_all_changes,
    reset_body,
    review_mode,
)


@native_test
@with_native_doc("writer")
def test_recorded_search_insert_over_note_strikes_note_uno(ctx, doc):
    """A recorded insert_at_target or index_create search replace over a footnote strikes it cleanly."""
    reset_body(doc, ctx, "Plain clause.", "Noted clause here.", "Ended clause.")
    note_anchor = find_first(doc, "Noted").getEnd()
    note = doc.createInstance("com.sun.star.text.Footnote")
    doc.getText().insertTextContent(note_anchor, note, False)
    note.setString("Note body.")
    assert doc.getFootnotes().getCount() == 1

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with review_mode("record"):
        fld = FieldsInsert().execute(
            tool_ctx,
            field="PageCount",
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
        )
        assert fld["status"] == "ok", fld
        assert "Delete" in list_redline_types(doc), list_redline_types(doc)
        fn_list = TestingFactory.execute_tool(doc, ctx, "footnote_list", {"note": "footnote"}, doc_type="writer")
        assert fn_list.get("status") == "ok" and fn_list["notes"][0].get("pending_deletion") is True, fn_list

        reject_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["Plain clause.", "Noted1 clause here.", "Ended clause."]
        assert doc.getFootnotes().getCount() == 1
        assert doc.getFootnotes().getByIndex(0).getString() == "Note body."

        idx = IndexesCreate().execute(
            tool_ctx,
            kind="toc",
            create_from_outline=True,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
        )
        assert idx["status"] == "ok", idx
        assert "Delete" in list_redline_types(doc), list_redline_types(doc)

        accept_all_changes(doc, ctx)
        assert doc.getFootnotes().getCount() == 0


def _body_outline(doc):
    """(text, outermost section name) for every body paragraph."""
    rows = []
    for para in iter_elements(doc.getText().createEnumeration()):
        sections = sections_at(para)
        rows.append((para.getString(), sections[-1].getName() if sections else ""))
    return rows


def _assert_edge_inserts(ctx, doc, target, kind):
    """apply_content then index_create at *target* land outside the index there, each as one undo step."""
    undo = doc.getUndoManager()
    reset_body(doc, ctx, "Intro.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    made = IndexesCreate().execute(tool_ctx, kind=kind, create_from_outline=True, target=target)
    assert made["status"] == "ok", made
    before = _body_outline(doc)
    size = len(before)
    index_name = before[-1 if target == "end" else 0][1]
    assert index_name, before

    added = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"content": "<p>After</p>", "target": target}, doc_type="writer"
    )
    assert added["status"] == "ok", added
    new_row = [("After", "")]
    assert _body_outline(doc) == (before + new_row if target == "end" else new_row + before)
    undo.undo()
    assert _body_outline(doc) == before, kind

    second = IndexesCreate().execute(tool_ctx, kind="illustration", create_from_outline=True, target=target)
    assert second["status"] == "ok", second
    after = _body_outline(doc)
    kept, new_rows = (after[:size], after[size:]) if target == "end" else (after[-size:], after[:-size])
    assert kept == before, after
    # Only the new index's own rows: no empty paragraph stays between the two.
    assert new_rows and all(name and name != index_name for _text, name in new_rows), after
    undo.undo()
    assert _body_outline(doc) == before, kind


@native_test
@with_native_doc("writer")
def test_insert_at_end_after_trailing_index_uno(ctx, doc):
    """A body ending with an index takes new content and a second index after it."""
    for kind in ("toc", "alphabetical", "bibliography"):
        _assert_edge_inserts(ctx, doc, "end", kind)


@native_test
@with_native_doc("writer")
def test_insert_at_beginning_before_leading_index_uno(ctx, doc):
    """A body starting with a contents list takes new content and a second index before it."""
    _assert_edge_inserts(ctx, doc, "beginning", "toc")


@native_test
@with_native_doc("writer")
def test_insert_at_end_adds_no_paragraph_without_index_uno(ctx, doc):
    """A body that ends with plain text gets only the new content."""
    reset_body(doc, ctx, "Intro.")
    added = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"content": "<p>After</p>", "target": "end"}, doc_type="writer"
    )
    assert added["status"] == "ok", added
    assert body_texts(doc.getText()) == ["Intro.", "After"]
