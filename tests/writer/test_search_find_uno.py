# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer UNO tests for whole-paragraph visible-text search and anchor fallback."""

from __future__ import annotations

from typing import Any

import uno
from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from plugin.doc.text_helpers import iter_annotations, iter_elements, normalize_linebreaks
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, native_writer_tool_context, with_native_doc
from plugin.writer.edit_locks import enclosing_index
from plugin.writer.page import PageInsertBreak
from plugin.writer.search import SearchInDocument
from plugin.writer.search_find import find_anchor_span, find_first_range, find_occurrence_range
from plugin.writer.specialized.comments import AddComment
from plugin.writer.specialized.embedded import EmbeddedInsert
from plugin.writer.specialized.fields import FieldsInsert
from plugin.writer.specialized.footnotes import FootnotesInsert
from plugin.writer.specialized.indexes import IndexesCreate, IndexesUpdateAll
from plugin.writer.specialized.textframes import FrameInsert
from tests.writer.doc_builders import body_elements, body_paragraphs, reset_body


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


@native_test
@with_native_doc("writer", reuse=False)
def test_tools_skip_table_of_contents_and_error_when_only_in_index_uno(ctx: Any, doc: Any) -> None:
    """Comments, footnotes, page breaks, frames, fields and embeds skip TOC entries and error when only in an index."""
    reset_body(doc, ctx, "Budget plan", "Budget plan details.", "Schedule", "Appendix")
    paras = body_paragraphs(doc.getText())
    for idx in (0, 2, 3):
        paras[idx].setPropertyValue("ParaStyleName", "Heading 1")
    heading_budget, body_detail = paras[0], paras[1]
    tctx = native_writer_tool_context(doc, ctx)
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"

    # Search occurrence numbering matches comment_add occurrence numbering (index rows are skipped).
    searched = SearchInDocument().execute(tctx, pattern="Budget plan", max_results=20, regex=False, return_offsets=False)
    assert searched["status"] == "ok", searched
    editable_occs = [m["edit_args"]["occurrence"] for m in searched["matches"] if m["edit_args"] is not None]
    assert editable_occs == [0, 1], searched

    # Comment on occurrence=0 lands on the heading (survives index_update_all) and reports skipped TOC match.
    c0 = AddComment().execute(tctx, content="Heading note", search="Budget plan", occurrence=0, author="WriterAgent")
    assert c0["status"] == "ok" and c0.get("skipped_index_matches") == 1, c0
    assert "table of contents / index" in c0["message"], c0

    # Comment on occurrence=1 lands on the second body match ("Budget plan details.").
    c1 = AddComment().execute(tctx, content="Detail note", search="Budget plan", occurrence=1, author="WriterAgent")
    assert c1["status"] == "ok" and c1.get("skipped_index_matches") == 1, c1

    # Footnote and page break land on the heading, outside the TOC.
    fn = FootnotesInsert().execute(tctx, note="footnote", text="Note text", insert_after="Budget plan", occurrence=0)
    assert fn["status"] == "ok" and fn.get("skipped_index_matches") == 1, fn
    assert enclosing_index(doc.getFootnotes().getByIndex(0).getAnchor()) is None

    brk = PageInsertBreak().execute(tctx, before_text="Budget plan", occurrence=0)
    assert brk["status"] == "ok" and brk.get("skipped_index_matches") == 1, brk
    assert heading_budget.getPropertyValue("BreakType") == PAGE_BEFORE
    toc_paras = [p for p in body_paragraphs(doc.getText()) if enclosing_index(p) is not None]
    assert all(p.getPropertyValue("BreakType") != PAGE_BEFORE for p in toc_paras)

    # Refreshing the TOC keeps both comments and the footnote intact.
    assert IndexesUpdateAll().execute(tctx)["status"] == "ok"
    annotations = list(iter_annotations(doc))
    assert len(annotations) == 2
    assert all(enclosing_index(a.getAnchor()) is None for a in annotations)
    assert body_detail.getString().startswith("Budget plan details.")
    assert doc.getFootnotes().getCount() == 1

    # Text existing only in the TOC errors with DOCUMENT_INDEX instead of landing in the TOC.
    c_toc = AddComment().execute(tctx, content="Bad", search="Table of Contents", occurrence=0, author="WriterAgent")
    assert c_toc["status"] == "error" and c_toc.get("code") == "DOCUMENT_INDEX", c_toc
    assert len(list(iter_annotations(doc))) == 2

    # target='search' insert tools skip the TOC match instead of failing with PROTECTED_SECTION.
    fr = FrameInsert().execute(
        tctx, target="search", old_content="Budget plan", text="Box", width_mm=80.0, height_mm=30.0, anchor_type=0
    )
    assert fr["status"] == "ok", fr
    fld = FieldsInsert().execute(tctx, field="PageNumber", target="search", old_content="Schedule")
    assert fld["status"] == "ok", fld
    emb = EmbeddedInsert().execute(tctx, object_type="spreadsheet", data=[], target="search", old_content="Appendix")
    assert emb["status"] == "ok", emb

    fr_toc = FrameInsert().execute(
        tctx, target="search", old_content="Table of Contents", text="No", width_mm=80.0, height_mm=30.0, anchor_type=0
    )
    assert fr_toc["status"] == "error" and fr_toc.get("code") == "DOCUMENT_INDEX", fr_toc


@native_test
@with_native_doc("writer", reuse=False)
def test_comment_on_field_heading_counts_skipped_toc_row_once_uno(ctx: Any, doc: Any) -> None:
    """A heading with a field resolved by the whole-paragraph pass counts its skipped TOC row once."""
    reset_body(doc, ctx, "Budget plan ", "Body text.")
    heading = body_paragraphs(doc.getText())[0]
    heading.setPropertyValue("ParaStyleName", "Heading 1")
    _insert_author_field(doc, doc.getText(), heading.getEnd(), "Ann Lee")

    tctx = native_writer_tool_context(doc, ctx)
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"

    added = AddComment().execute(tctx, content="Check", search="Budget plan Ann Lee", occurrence=0, author="WA")
    assert added["status"] == "ok", added
    assert added.get("skipped_index_matches") == 1, added
    assert "Skipped 1 match in a table of contents / index." in added["message"], added
    annotations = list(iter_annotations(doc))
    assert len(annotations) == 1 and enclosing_index(annotations[0].getAnchor()) is None

    oor = AddComment().execute(tctx, content="Nope", search="Budget plan Ann Lee", occurrence=5, author="WA")
    assert oor["status"] == "error" and oor.get("code") == "OCCURRENCE_OUT_OF_RANGE", oor
    assert "skipped 1 match in a table of contents / index" in oor["message"], oor


@native_test
@with_native_doc("writer", reuse=False)
def test_skipped_index_count_uses_first_pass_only_uno(ctx: Any, doc: Any) -> None:
    """Skipped index matches count only the first pass's rows, not extra rows from looser passes."""
    reset_body(doc, ctx, "Budget plan ", "BUDGET plan ", "Budget plan ", "Body text.")
    paras = body_paragraphs(doc.getText())
    for para in paras[:3]:
        para.setPropertyValue("ParaStyleName", "Heading 1")
        _insert_author_field(doc, doc.getText(), para.getEnd(), "Ann Lee")

    tctx = native_writer_tool_context(doc, ctx)
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"

    hit, mode = find_occurrence_range(doc, "Budget plan Ann Lee")
    assert hit is not None
    assert enclosing_index(hit) is None
    assert mode.skipped_index_matches == 2, mode


@native_test
@with_native_doc("writer", reuse=False)
def test_skipped_index_count_stops_on_single_hit_first_pass_uno(ctx: Any, doc: Any) -> None:
    """When only one index row matches the first pass, repeating that row stops before looser-pass rows."""
    reset_body(doc, ctx, "Budget plan ", "BUDGET plan ", "Body text.")
    paras = body_paragraphs(doc.getText())
    for para in paras[:2]:
        para.setPropertyValue("ParaStyleName", "Heading 1")
        _insert_author_field(doc, doc.getText(), para.getEnd(), "Ann Lee")

    tctx = native_writer_tool_context(doc, ctx)
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"

    hit, mode = find_occurrence_range(doc, "Budget plan Ann Lee")
    assert hit is not None
    assert enclosing_index(hit) is None
    assert mode.skipped_index_matches == 1, mode


def _insert_page_number_field(doc: Any, body: Any, cur: Any) -> None:
    field = doc.createInstance("com.sun.star.text.TextField.PageNumber")
    field.setPropertyValue("NumberingType", uno.getConstantByName("com.sun.star.style.NumberingType.ARABIC"))
    field.setPropertyValue("SubType", uno.Enum("com.sun.star.text.PageNumberType", "CURRENT"))
    body.insertTextContent(cur, field, False)


@native_test
@with_native_doc("writer")
def test_whole_paragraph_with_a_field_beats_other_case_elsewhere_uno(ctx: Any, doc: Any) -> None:
    body = doc.getText()
    cur = body.createTextCursor()
    body.insertString(cur, "PART ", False)
    _insert_page_number_field(doc, body, cur)
    body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    body.insertString(cur, "Part 10 of the Act sets the rules.", False)

    args = {"target": "search", "old_content": "PART 1", "content": "PART 2"}
    result = TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")

    assert result["code"] == "OBJECT_IN_REPLACE_RANGE", result
    assert body.getString().endswith("Part 10 of the Act sets the rules.")


@native_test
@with_native_doc("writer")
def test_end_anchor_with_a_field_beats_other_case_elsewhere_uno(ctx: Any, doc: Any) -> None:
    body = doc.getText()
    cur = body.createTextCursor()
    body.insertString(cur, "Intro.", False)
    body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    body.insertString(cur, "See Part 1 here.", False)
    body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    body.insertString(cur, "PART ", False)
    _insert_page_number_field(doc, body, cur)
    body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    body.insertString(cur, "Tail.", False)
    before = body.getString()

    args = {"target": "search", "start_anchor": "Intro.", "end_anchor": "PART 1", "content": "X"}
    result = TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")

    assert result["code"] == "OBJECT_IN_ANCHOR_RANGE", result
    assert body.getString() == before


@native_test
@with_native_doc("writer")
def test_whole_paragraph_with_a_field_beats_folded_other_case_uno(ctx: Any, doc: Any) -> None:
    body = doc.getText()
    cur = body.createTextCursor()
    body.insertString(cur, "PART ", False)
    _insert_page_number_field(doc, body, cur)
    body.insertString(cur, " \u2013 SCOPE", False)
    body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    body.insertString(cur, "See Part 1 \u2013 Scope for the rules.", False)
    before = body.getString()

    args = {"target": "search", "old_content": "PART 1 - SCOPE", "content": "PART 2 - SCOPE"}
    result = TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")

    assert result["code"] == "OBJECT_IN_REPLACE_RANGE", result
    assert body.getString() == before


@native_test
@with_native_doc("writer")
def test_edge_space_needle_skips_tighter_whole_paragraph_uno(ctx: Any, doc: Any) -> None:
    reset_body(doc, ctx, "The BUYER shall pay. The BUYER agrees.", "Buyer")

    args = {"target": "search", "old_content": "Buyer ", "content": "Purchaser ", "all_matches": True}
    result = TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")

    assert result["status"] == "ok", result
    assert result["replaced_count"] == 2, result
    assert normalize_linebreaks(doc.getText().getString()) == "The Purchaser shall pay. The Purchaser agrees.\nBuyer"


@native_test
@with_native_doc("writer")
def test_formula_needle_skips_tighter_whole_paragraph_uno(ctx: Any, doc: Any) -> None:
    reset_body(doc, ctx, "Total", "The total $x$ due.")

    args = {"target": "search", "old_content": "Total $x$", "content": "Sum $x$"}
    result = TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")

    assert result["status"] == "ok", result
    assert result["replaced_count"] == 1, result
    assert normalize_linebreaks(doc.getText().getString()) == "Total\nThe Sum  due."
