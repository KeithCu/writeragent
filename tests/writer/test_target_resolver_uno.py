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
