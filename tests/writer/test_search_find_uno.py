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


def _insert_author_field(doc: Any, text: Any, cur: Any, content: str = "Ann Lee") -> None:
    field = doc.createInstance("com.sun.star.text.TextField.Author")
    field.setPropertyValue("IsFixed", True)
    field.setPropertyValue("Content", content)
    text.insertTextContent(cur, field, False)


def _seed_note_and_field_doc(doc: Any, *, prefix: str = "", suffix: str = "") -> None:
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Intro.", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

    text.insertString(cur, f"{prefix}Alpha", False)
    fn = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(cur, fn, False)
    fn.getText().setString("Note body.")
    text.insertString(cur, " beta ", False)
    _insert_author_field(doc, text, cur)
    text.insertString(cur, f" gamma.{suffix}", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

    text.insertString(cur, "Tail.", False)


def _strike_between(doc: Any, start_para: Any, start_steps: int, end_para: Any, end_steps: int) -> None:
    text = doc.getText()
    cur = text.createTextCursorByRange(start_para.getStart())
    cur.goRight(start_steps, False)
    end_cur = text.createTextCursorByRange(end_para.getStart())
    end_cur.goRight(end_steps, False)
    cur.gotoRange(end_cur, True)
    doc.RecordChanges = True
    try:
        cur.setString("")
    finally:
        doc.RecordChanges = False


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
    para_text = normalize_linebreaks(body_elements(doc.getText())[0].getString())
    assert para_text.startswith("Area") and para_text.endswith("here."), repr(para_text)
    assert normalize_linebreaks(hit.getString()) == para_text


@native_test
@with_native_doc("writer")
def test_whole_paragraph_range_with_deletion_ending_in_paragraph_uno(ctx: Any, doc: Any) -> None:
    """Whole-paragraph match excludes a tracked deletion that enters and ends inside the paragraph."""
    del ctx
    _seed_note_and_field_doc(doc, prefix="Old ")
    paras = body_elements(doc.getText())
    _strike_between(doc, paras[0], 2, paras[1], 4)

    hit = find_first_range(doc, "Alpha1 beta Ann Lee gamma.")
    assert hit is not None
    assert normalize_linebreaks(hit.getString()) == "Alpha1 beta Ann Lee gamma."


@native_test
@with_native_doc("writer")
def test_whole_paragraph_range_with_deletion_starting_in_paragraph_uno(ctx: Any, doc: Any) -> None:
    """Whole-paragraph match covers visible text when a tracked deletion starts inside the paragraph."""
    del ctx
    _seed_note_and_field_doc(doc, suffix=" Old")
    paras = body_elements(doc.getText())
    # "Alpha" (5) + footnote (1) + " beta " (6) + field (1) + " gamma." (7) = 20 steps.
    _strike_between(doc, paras[1], 20, paras[2], 2)

    hit = find_first_range(doc, "Alpha1 beta Ann Lee gamma.")
    assert hit is not None
    assert normalize_linebreaks(hit.getString()) == "Alpha1 beta Ann Lee gamma."


@native_test
@with_native_doc("writer")
def test_end_anchor_whole_paragraph_advances_mode_past_start_span_uno(ctx: Any, doc: Any) -> None:
    """Whole-paragraph end_anchor continues to case-insensitive mode when exact mode hits only start."""
    del ctx
    text = doc.getText()
    cur = text.createTextCursor()
    for label in ("Name: ", "name: "):
        text.insertString(cur, label, False)
        _insert_author_field(doc, text, cur)
        text.insertString(cur, ".", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Tail.", False)

    cursor, miss_kind, _mode = find_anchor_span(doc, "Name: Ann Lee.", "Name: Ann Lee.")
    assert miss_kind is None and cursor is not None
    assert normalize_linebreaks(cursor.getString()) == "Name: Ann Lee.\nname: Ann Lee."
