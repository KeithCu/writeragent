"""UNO tests for target_resolver.insert_at_target guards."""
from __future__ import annotations

import uno  # noqa: F401

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.specialized.fields import FieldsInsert
from plugin.writer.specialized.indexes import IndexesCreate
from tests.writer.doc_builders import (
    accept_all_changes,
    body_texts,
    find_first,
    list_redlines,
    reset_body,
    review_mode,
)


@native_test
@with_native_doc("writer")
def test_recorded_search_insert_over_note_refuses_and_keeps_note_uno(ctx, doc):
    """A recorded insert_at_target search replace spanning a footnote refuses OBJECT_IN_REPLACE_RANGE and keeps the note."""
    reset_body(doc, ctx, "Plain clause.", "Noted clause here.", "Ended clause.")
    note_anchor = find_first(doc, "Noted").getEnd()
    note = doc.createInstance("com.sun.star.text.Footnote")
    doc.getText().insertTextContent(note_anchor, note, False)
    note.setString("Note body.")
    assert doc.getFootnotes().getCount() == 1

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with review_mode("record"):
        refused = FieldsInsert().execute(
            tool_ctx,
            field="PageCount",
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
        )
        assert refused["status"] == "error", refused
        assert refused["code"] == "OBJECT_IN_REPLACE_RANGE", refused
        assert "footnote_delete" in refused["message"], refused
        assert list_redlines(doc) == []

        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["Plain clause.", "Noted1 clause here.", "Ended clause."]
        assert doc.getFootnotes().getCount() == 1

        idx_refused = IndexesCreate().execute(
            tool_ctx,
            kind="toc",
            create_from_outline=True,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
        )
        assert idx_refused["status"] == "error", idx_refused
        assert idx_refused["code"] == "OBJECT_IN_REPLACE_RANGE", idx_refused
        assert "footnote_delete" in idx_refused["message"], idx_refused
        assert list_redlines(doc) == []

        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["Plain clause.", "Noted1 clause here.", "Ended clause."]
        assert doc.getFootnotes().getCount() == 1

        allowed = FieldsInsert().execute(
            tool_ctx,
            field="PageCount",
            target="search",
            old_content="Plain clause.",
        )
        assert allowed["status"] == "ok", allowed
        accept_all_changes(doc, ctx)
        assert doc.getFootnotes().getCount() == 1
