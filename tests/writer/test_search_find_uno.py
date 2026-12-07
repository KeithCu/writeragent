# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer UNO tests for whole-paragraph visible-text search and anchor fallback."""

from __future__ import annotations

from typing import Any

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from plugin.doc.text_helpers import iter_elements, normalize_linebreaks
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.search_find import find_anchor_span, find_first_range
from tests.writer.doc_builders import body_elements


def _seed_note_and_field_doc(doc: Any) -> None:
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Intro.", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

    text.insertString(cur, "Alpha", False)
    fn = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(cur, fn, False)
    fn.getText().setString("Note body.")
    text.insertString(cur, " beta ", False)
    field = doc.createInstance("com.sun.star.text.TextField.Author")
    field.setPropertyValue("IsFixed", True)
    field.setPropertyValue("Content", "Ann Lee")
    text.insertTextContent(cur, field, False)
    text.insertString(cur, " gamma.", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

    text.insertString(cur, "Tail.", False)


@native_test
@with_native_doc("writer")
def test_whole_paragraph_old_content_matches_across_note_and_field_uno(ctx: Any, doc: Any) -> None:
    """Whole-paragraph old_content matches across a footnote and fixed field while keeping both, and partial needles still miss."""
    _seed_note_and_field_doc(doc)

    res = TestingFactory.execute_tool(
        doc,
        ctx,
        "apply_content",
        {
            "target": "search",
            "old_content": "Alpha1 beta Ann Lee gamma.",
            "content": "Alpha1 delta Ann Lee gamma.",
        },
        doc_type="writer",
    )
    assert res["status"] == "ok", res

    para = body_elements(doc.getText())[1]
    assert para.getString() == "Alpha1 delta Ann Lee gamma."
    assert doc.getFootnotes().getCount() == 1
    portion_types = [p.TextPortionType for p in iter_elements(para.createEnumeration())]
    assert "TextField" in portion_types, portion_types

    partial = TestingFactory.execute_tool(
        doc,
        ctx,
        "apply_content",
        {
            "target": "search",
            "old_content": "delta Ann Lee",
            "content": "omega Ann Lee",
        },
        doc_type="writer",
    )
    assert partial["status"] == "error", partial
    assert partial["code"] == "OLD_CONTENT_NOT_FOUND", partial


@native_test
@with_native_doc("writer")
def test_end_anchor_matches_whole_paragraph_with_footnote_uno(ctx: Any, doc: Any) -> None:
    """find_anchor_span matches a whole body paragraph holding a footnote and field as end_anchor."""
    del ctx
    _seed_note_and_field_doc(doc)

    cursor, miss_kind, _mode = find_anchor_span(doc, "Intro.", "Alpha1 beta Ann Lee gamma.")
    assert miss_kind is None and cursor is not None
    assert normalize_linebreaks(cursor.getString()) == "Intro.\nAlpha1 beta Ann Lee gamma."


@native_test
@with_native_doc("writer")
def test_whole_paragraph_needle_ignores_formula_tex_uno(ctx: Any, doc: Any) -> None:
    """find_first_range matches a whole body paragraph whose read carries an inline TeX formula."""
    res = TestingFactory.execute_tool(
        doc,
        ctx,
        "apply_content",
        {"target": "end", "content": "<p>Area $x^{2}$ here.</p>"},
        doc_type="writer",
    )
    assert res["status"] == "ok", res
    assert doc.getEmbeddedObjects().getCount() == 1

    hit = find_first_range(doc, "Area $x^{2}$ here.")
    assert hit is not None
