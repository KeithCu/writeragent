# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for bookmark_restore."""

from __future__ import annotations

from typing import Any

import uno  # noqa: F401
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from plugin.doc.text_helpers import normalize_linebreaks
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer import (
    bookmark_restore,
    html_replace,
    record_changes as record_changes_mod,
    review_authors,
)
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.record_changes import record_changes
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    body_paragraphs,
    body_texts,
    clear_bookmarks,
    insert_named_table,
    reject_all_changes,
    reset_body,
    review_mode,
    seed_styled_body,
)


@native_test
@with_native_doc("writer", reuse=False)
def test_cell_bookmark_spanning_paragraphs_snapshotted_uno(ctx: Any, doc: Any) -> None:
    """A bookmark spanning multiple paragraphs inside a table cell is captured by bookmarks_in_range."""
    body = doc.getText()
    body.setString("Intro")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    body.insertTextContent(body.getEnd(), table, False)

    cell_text = table.getCellByName("A1").getText()
    cell_text.setString("X")
    cell_text.insertControlCharacter(cell_text.getEnd(), PARAGRAPH_BREAK, False)
    cell_text.insertString(cell_text.getEnd(), "Y", False)

    cell_cur = cell_text.createTextCursor()
    cell_cur.gotoStart(False)
    cell_cur.gotoEnd(True)
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("CellSpan")
    cell_text.insertTextContent(cell_cur, bm, True)

    cursor = body.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    assert "CellSpan" in [b.name for b in bookmark_restore.bookmarks_in_range(cursor)]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_range_bookmarks_reads_redlines_once_per_scan_uno(ctx: Any, doc: Any) -> None:
    """Scanning several later-paragraph bookmarks reads the document's redlines once."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    reset_body(doc, ctx, "Intro.", "Old A", "Old B", "Tail.")
    clear_bookmarks(doc)
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Old A\nOld B", content="<p>New A</p><p>New B</p><p>New C</p>"
        )
        assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    pa = next(p for p in paras if p.getString() == "New A")
    pb = next(p for p in paras if p.getString() == "New B")
    pc = next(p for p in paras if p.getString() == "New C")
    add_range_bookmark(doc, text, pb.getStart(), pb.getEnd(), "_RefB")
    add_range_bookmark(doc, text, pc.getStart(), pc.getEnd(), "_RefC")
    rng = text.createTextCursorByRange(pa.getStart())
    rng.gotoRange(pc.getEnd(), True)

    orig_held = record_changes_mod.held_redlines
    calls = 0

    def _counting_held(*args: Any, **kwargs: Any) -> list[Any]:
        nonlocal calls
        calls += 1
        return orig_held(*args, **kwargs)

    record_changes_mod.held_redlines = _counting_held
    try:
        found = bookmark_restore.recorded_range_bookmarks(doc, rng)
    finally:
        record_changes_mod.held_redlines = orig_held

    by_name = {bm.name: bm for bm in found}
    assert set(by_name) == {"_RefB", "_RefC"}, by_name
    assert by_name["_RefB"].in_agent_insertion is True
    assert by_name["_RefC"].in_agent_insertion is True
    assert calls == 1, calls


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_keeps_cross_reference_target_uno(ctx: Any, doc: Any) -> None:
    """A recorded plain or inline replace flush with a range bookmark keeps GetReference targets alive."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _seed() -> None:
        reset_body(doc, ctx, "Intro clause.", "Definitions", "The Supplier shall deliver.", "See: ")
        bookmarks = doc.getBookmarks()
        for name in list(bookmarks.getElementNames()):
            bookmarks.getByName(name).dispose()
        paras = body_paragraphs(text)
        paras[1].setPropertyValue("ParaStyleName", "Heading 1")
        for para, bm_name in ((paras[1], "_Ref100"), (paras[2], "_Ref200")):
            cur = text.createTextCursorByRange(para.getStart())
            cur.gotoRange(para.getEnd(), True)
            mark = doc.createInstance("com.sun.star.text.Bookmark")
            mark.setName(bm_name)
            text.insertTextContent(cur, mark, True)
        end = text.createTextCursorByRange(paras[3].getEnd())
        for bm_name in ("_Ref100", "_Ref200"):
            field = doc.createInstance("com.sun.star.text.TextField.GetReference")
            field.setPropertyValue("ReferenceFieldSource", 2)  # BOOKMARK
            field.setPropertyValue("ReferenceFieldPart", 2)  # TEXT
            field.setPropertyValue("SourceName", bm_name)
            text.insertTextContent(end, field, False)
            text.insertString(end, "|", False)
        doc.getTextFields().refresh()

    cases: list[tuple[str, Any, str, list[str], str, list[str], str]] = [
        (
            "Definitions",
            "Defined terms",
            "_Ref100",
            ["Intro clause.", "Defined terms", "The Supplier shall deliver.", "See: Defined terms|The Supplier shall deliver.|"],
            "Defined terms",
            ["Intro clause.", "Definitions", "The Supplier shall deliver.", "See: Definitions|The Supplier shall deliver.|"],
            "Definitions",
        ),
        (
            "Definitions",
            ["<b>Defined</b> terms"],
            "_Ref100",
            ["Intro clause.", "Defined terms", "The Supplier shall deliver.", "See: Defined terms|The Supplier shall deliver.|"],
            "Defined terms",
            ["Intro clause.", "Definitions", "The Supplier shall deliver.", "See: Definitions|The Supplier shall deliver.|"],
            "Definitions",
        ),
        (
            "deliver.",
            "ship.",
            "_Ref200",
            ["Intro clause.", "Definitions", "The Supplier shall ship.", "See: Definitions|The Supplier shall ship.|"],
            "The Supplier shall ship.",
            ["Intro clause.", "Definitions", "The Supplier shall deliver.", "See: Definitions|The Supplier shall deliver.|"],
            "The Supplier shall deliver.",
        ),
    ]

    with review_mode("record"):
        for old_content, content, bm_name, accepted_body, accepted_bm, rejected_body, rejected_bm in cases:
            for resolve, exp_body, exp_bm in (
                (accept_all_changes, accepted_body, accepted_bm),
                (reject_all_changes, rejected_body, rejected_bm),
            ):
                _seed()
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content=old_content, content=content
                )
                assert res.get("status") == "ok", res
                resolve(doc, ctx)
                doc.getTextFields().refresh()
                assert body_texts(text) == exp_body, (old_content, content, resolve.__name__, body_texts(text))
                assert doc.getBookmarks().hasByName(bm_name), (old_content, content, resolve.__name__, bm_name)
                got_bm = doc.getBookmarks().getByName(bm_name).getAnchor().getString()
                assert got_bm == exp_bm, (old_content, content, resolve.__name__, got_bm)


def _add_bookmark_ref(doc: Any, target_text: Any, pos: Any, name: str) -> None:
    field = doc.createInstance("com.sun.star.text.TextField.GetReference")
    field.setPropertyValue("ReferenceFieldSource", 2)  # BOOKMARK
    field.setPropertyValue("ReferenceFieldPart", 2)  # TEXT
    field.setPropertyValue("SourceName", name)
    target_text.insertTextContent(pos, field, False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_block_replace_keeps_cross_reference_target_uno(ctx: Any, doc: Any) -> None:
    """Recorded block, full-document, header, partial-block, and selection replaces keep GetReference on Accept All.

    A bookmark the extension ends on the new paragraph only is removed on Reject All, so the
    reference reports a missing target. A bookmark that still spans the struck text restores it.
    A bookmark whose end has visible text before it in its paragraph (whitespace included)
    keeps that end.
    """

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    # 1. W2 <h1> write-back: middle ("following" shape), last ("text" shape), and follower in another section ("text" fallback).
    with review_mode("record"):
        for kind in ("middle", "last", "section_follower"):
            for resolve, exp_ref, bookmark_kept in (
                (accept_all_changes, "Defined terms", True),
                (reject_all_changes, "Error: Reference source not found", False),
            ):
                if kind == "middle":
                    reset_body(doc, ctx, "Intro.", "Definitions", "See: ")
                    clear_bookmarks(doc)
                    paras = body_paragraphs(text)
                    paras[1].setPropertyValue("ParaStyleName", "Heading 1")
                    add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref100")
                    _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[2].getEnd()), "_Ref100")
                    ref_idx = 2
                elif kind == "last":
                    reset_body(doc, ctx, "See: ", "Definitions")
                    clear_bookmarks(doc)
                    paras = body_paragraphs(text)
                    paras[1].setPropertyValue("ParaStyleName", "Heading 1")
                    add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref100")
                    _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[0].getEnd()), "_Ref100")
                    ref_idx = 0
                else:
                    reset_body(doc, ctx, "See: ", "Definitions", "In section.")
                    clear_bookmarks(doc)
                    paras = body_paragraphs(text)
                    paras[1].setPropertyValue("ParaStyleName", "Heading 1")
                    add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref100")
                    _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[0].getEnd()), "_Ref100")
                    sec_cur = text.createTextCursorByRange(paras[2].getStart())
                    sec_cur.gotoRange(paras[2].getEnd(), True)
                    sec = doc.createInstance("com.sun.star.text.TextSection")
                    sec.setName("FollowerSec")
                    text.insertTextContent(sec_cur, sec, True)
                    ref_idx = 0
                doc.getTextFields().refresh()
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content="Definitions", content="<h1>Defined terms</h1>"
                )
                assert res.get("status") == "ok", res
                resolve(doc, ctx)
                doc.getTextFields().refresh()
                assert doc.getBookmarks().hasByName("_Ref100") is bookmark_kept, (kind, resolve.__name__)
                assert body_texts(text)[ref_idx] == f"See: {exp_ref}", (kind, resolve.__name__, body_texts(text))
                if kind == "middle" and bookmark_kept:
                    _bookmark_ends_at_its_paragraph(
                        text, doc.getBookmarks().getByName("_Ref100").getAnchor()
                    )
                if kind == "section_follower" and resolve is accept_all_changes:
                    # "text" fallback leaves an empty paragraph rather than crossing the section boundary.
                    assert body_texts(text) == ["See: Defined terms", "Defined terms", "", "In section."], body_texts(text)

        # Bookmark from the heading through the next paragraph. Only the heading is replaced,
        # and the end is live text, so the mark keeps that end on Accept and Reject.
        for resolve, heading, ref in (
            (accept_all_changes, "Defined terms", "See: Defined terms"),
            (reject_all_changes, "Definitions", "See: Definitions"),
        ):
            reset_body(doc, ctx, "Intro.", "Definitions", "Body one.", "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            paras[1].setPropertyValue("ParaStyleName", "Heading 1")
            add_range_bookmark(doc, text, paras[1].getStart(), paras[2].getEnd(), "_Ref100")
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[3].getEnd()), "_Ref100")
            doc.getTextFields().refresh()
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="Definitions", content="<h1>Defined terms</h1>"
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert doc.getBookmarks().hasByName("_Ref100"), resolve.__name__
            paras = body_paragraphs(text)
            head = next(para for para in paras if para.getString() == heading)
            body = next(para for para in paras if para.getString() == "Body one.")
            anchor = doc.getBookmarks().getByName("_Ref100").getAnchor()
            assert text.compareRegionStarts(anchor.getStart(), head.getStart()) == 0, resolve.__name__
            assert text.compareRegionEnds(anchor.getEnd(), body.getEnd()) == 0, (
                resolve.__name__,
                anchor.getString(),
            )
            assert any(para.getString() == ref for para in paras), (resolve.__name__, body_texts(text))

        # A tab stays visible after an unrelated deletion of "Old", so the mark keeps its end.
        # Accept All leaves the heading and the tab; Reject All restores the heading and "Old".
        for resolve, exp_anchor in (
            (accept_all_changes, "Defined terms\n\t"),
            (reject_all_changes, "Definitions\nOld\t"),
        ):
            reset_body(doc, ctx, "Intro.", "Definitions", "Old\t", "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            paras[1].setPropertyValue("ParaStyleName", "Heading 1")
            add_range_bookmark(doc, text, paras[1].getStart(), paras[2].getEnd(), "_Ref100")
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[3].getEnd()), "_Ref100")
            doc.setPropertyValue("RecordChanges", True)
            gone = text.createTextCursorByRange(paras[2].getStart())
            gone.goRight(3, True)
            gone.setString("")
            doc.setPropertyValue("RecordChanges", False)
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="Definitions", content="<h1>Defined terms</h1>"
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            assert doc.getBookmarks().hasByName("_Ref100"), resolve.__name__
            got = normalize_linebreaks(doc.getBookmarks().getByName("_Ref100").getAnchor().getString())
            assert got == exp_anchor, (resolve.__name__, repr(got))

    # 2. replace_full_document: the paragraph 0 bookmark stops at the outline-matched new paragraph.
    # The paragraph 1 bookmark moves onto the new paragraph 1. Reject All loses both.
    ps = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    ps.setPropertyValue("HeaderIsOn", True)
    hdr = ps.getPropertyValue("HeaderText")
    for resolve, exp_hdr, exp_ref200 in (
        (accept_all_changes, "Hdr: Defined terms|Updated Two", True),
        (reject_all_changes, "Hdr: Error: Reference source not found|Error: Reference source not found", False),
    ):
        reset_body(doc, ctx, "Definitions", "Clause Two", "Closing.")
        clear_bookmarks(doc)
        hdr.setString("Hdr: ")
        paras = body_paragraphs(text)
        paras[0].setPropertyValue("ParaStyleName", "Heading 1")
        add_range_bookmark(doc, text, paras[0].getStart(), paras[0].getEnd(), "_Ref100")
        add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref200")
        _add_bookmark_ref(doc, hdr, hdr.getEnd(), "_Ref100")
        hdr.insertString(hdr.getEnd(), "|", False)
        _add_bookmark_ref(doc, hdr, hdr.getEnd(), "_Ref200")
        doc.getTextFields().refresh()
        doc.setPropertyValue("RecordChanges", True)
        try:
            html_replace.replace_full_document(doc, ctx, "<h1>Defined terms</h1><p>Updated Two</p><p>End.</p>")
        finally:
            doc.setPropertyValue("RecordChanges", False)
        resolve(doc, ctx)
        doc.getTextFields().refresh()
        assert doc.getBookmarks().hasByName("_Ref100") is (resolve is accept_all_changes)
        assert doc.getBookmarks().hasByName("_Ref200") is exp_ref200
        assert hdr.getString() == exp_hdr, (resolve.__name__, hdr.getString())
        if resolve is accept_all_changes:
            anchor = doc.getBookmarks().getByName("_Ref100").getAnchor()
            assert anchor.getString() == "Defined terms", anchor.getString()
            _bookmark_ends_at_its_paragraph(text, anchor)
            assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == "Updated Two"

    # The first new paragraph is not the heading, so the mark follows the outline match.
    for resolve, exp_hdr, kept in (
        (accept_all_changes, "Hdr: Defined terms", True),
        (reject_all_changes, "Hdr: Error: Reference source not found", False),
    ):
        reset_body(doc, ctx, "Definitions", "Closing.")
        clear_bookmarks(doc)
        hdr.setString("Hdr: ")
        paras = body_paragraphs(text)
        paras[0].setPropertyValue("ParaStyleName", "Heading 1")
        add_range_bookmark(doc, text, paras[0].getStart(), paras[0].getEnd(), "_Ref100")
        _add_bookmark_ref(doc, hdr, hdr.getEnd(), "_Ref100")
        doc.getTextFields().refresh()
        doc.setPropertyValue("RecordChanges", True)
        try:
            html_replace.replace_full_document(
                doc, ctx, "<p>Preamble</p><h1>Defined terms</h1><p>Rest.</p>"
            )
        finally:
            doc.setPropertyValue("RecordChanges", False)
        resolve(doc, ctx)
        doc.getTextFields().refresh()
        assert doc.getBookmarks().hasByName("_Ref100") is kept, resolve.__name__
        assert hdr.getString() == exp_hdr, (resolve.__name__, hdr.getString())
        if kept:
            anchor = doc.getBookmarks().getByName("_Ref100").getAnchor()
            assert anchor.getString() == "Defined terms", anchor.getString()
            _bookmark_ends_at_its_paragraph(text, anchor)

    # 3. replace_xtext_with_html on a header holding a range bookmark referenced from the body.
    for resolve, exp_body in (
        (accept_all_changes, ["Body sees: Updated Header"]),
        (reject_all_changes, ["Body sees: Error: Reference source not found"]),
    ):
        reset_body(doc, ctx, "Body sees: ")
        clear_bookmarks(doc)
        hdr.setString("Header Title")
        add_range_bookmark(doc, hdr, hdr.getStart(), hdr.getEnd(), "_RefHdr")
        paras = body_paragraphs(text)
        _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[0].getEnd()), "_RefHdr")
        doc.getTextFields().refresh()
        doc.setPropertyValue("RecordChanges", True)
        try:
            html_replace.replace_xtext_with_html(hdr, "<p>Updated Header</p>", model=doc)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        resolve(doc, ctx)
        doc.getTextFields().refresh()
        assert doc.getBookmarks().hasByName("_RefHdr") is (resolve is accept_all_changes)
        assert body_texts(text) == exp_body, (resolve.__name__, body_texts(text))
    ps.setPropertyValue("HeaderIsOn", False)

    # 4. Partial block replace (flush at end via search, and 3-para selection checking both Accept and Reject).
    with review_mode("record"):
        for resolve, exp_body in (
            (accept_all_changes, ["Intro.", "Definitions section", "extra", "See: Definitions section"]),
            (reject_all_changes, ["Intro.", "Definitions clause", "See: Definitions clause"]),
        ):
            reset_body(doc, ctx, "Intro.", "Definitions clause", "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref100")
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[2].getEnd()), "_Ref100")
            doc.getTextFields().refresh()
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="clause", content="<p>section</p><p>extra</p>"
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert body_texts(text) == exp_body, (resolve.__name__, body_texts(text))

        for resolve, exp_body in (
            (
                accept_all_changes,
                ["Alpha new0", "Updated P1", "new2 Omega", "See: Alpha new0|Updated P1"],
            ),
            (
                reject_all_changes,
                ["Alpha old0", "Target P1", "old2 Omega", "See: Alpha old0|Error: Reference source not found"],
            ),
        ):
            reset_body(doc, ctx, "Alpha old0", "Target P1", "old2 Omega", "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            add_range_bookmark(doc, text, paras[0].getStart(), paras[0].getEnd(), "_Ref100")
            add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref200")
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[3].getEnd()), "_Ref100")
            text.insertString(paras[3].getEnd(), "|", False)
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[3].getEnd()), "_Ref200")
            doc.getTextFields().refresh()
            sel = text.createTextCursorByRange(paras[0].getStart())
            sel.goRight(6, False)
            end_c = text.createTextCursorByRange(paras[2].getStart())
            end_c.goRight(4, False)
            sel.gotoRange(end_c.getStart(), True)
            doc.getCurrentController().select(sel)
            res = ApplyDocumentContent().execute(
                tctx, target="selection", content="<p>new0</p><p>Updated P1</p><p>new2</p>"
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert body_texts(text) == exp_body, (resolve.__name__, body_texts(text))

        # 5. Selection inline replace (plain and inline HTML).
        for content in ("Defined terms", ["<b>Defined</b> terms"]):
            for resolve, exp_ref in (
                (accept_all_changes, "Defined terms"),
                (reject_all_changes, "Definitions"),
            ):
                reset_body(doc, ctx, "Intro.", "Definitions", "See: ")
                clear_bookmarks(doc)
                paras = body_paragraphs(text)
                paras[1].setPropertyValue("ParaStyleName", "Heading 1")
                add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref100")
                _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[2].getEnd()), "_Ref100")
                doc.getTextFields().refresh()
                sel = text.createTextCursorByRange(paras[1].getStart())
                sel.gotoRange(paras[1].getEnd(), True)
                doc.getCurrentController().select(sel)
                res = ApplyDocumentContent().execute(tctx, target="selection", content=content)
                assert res.get("status") == "ok", res
                resolve(doc, ctx)
                doc.getTextFields().refresh()
                assert body_texts(text)[2] == f"See: {exp_ref}", (content, resolve.__name__, body_texts(text))


def _bookmark_ends_at_its_paragraph(text: Any, anchor: Any) -> None:
    """The mark ends where its paragraph ends, so it does not hold the following paragraph break."""
    para_end = text.createTextCursorByRange(anchor.getStart())
    para_end.gotoEndOfParagraph(False)
    assert text.compareRegionEnds(anchor.getEnd(), para_end) == 0, anchor.getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_keeps_inner_and_overlapping_bookmarks_uno(ctx: Any, doc: Any) -> None:
    """Range bookmarks wholly inside or partly overlapping a recorded replace survive Accept All.

    A same-paragraph replace still has the bookmark on Reject All. A block replace that leaves
    the bookmark only on the new paragraph removes it on Reject All. Adjacent bookmarks stay put.
    """
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    with review_mode("record"):
        # 1. Inner range bookmark wholly inside the replaced clause (plain, inline HTML, block HTML).
        # A same-paragraph replace keeps it on Reject All. A block replace leaves it only on the
        # new paragraph, so Reject All removes it.
        inner_cases: list[tuple[Any, str, str | None]] = [
            ("The Vendor shall ship.", "The Supplier", "The Supplier"),
            (["<b>The Vendor</b> shall ship."], "Supplier shall deliver.", "Supplier shall deliver."),
            ("<p>The Vendor shall ship.</p>", "Error: Reference source not found", None),
        ]
        for content, exp_reject_ref, exp_reject_bm in inner_cases:
            for resolve, is_accept in ((accept_all_changes, True), (reject_all_changes, False)):
                reset_body(doc, ctx, "Intro.", "The Supplier shall deliver.", "See: ")
                clear_bookmarks(doc)
                paras = body_paragraphs(text)
                cur = text.createTextCursorByRange(paras[1].getStart())
                cur.goRight(4, False)
                cur.goRight(8, True)  # "Supplier"
                mark = doc.createInstance("com.sun.star.text.Bookmark")
                mark.setName("_RefInner")
                text.insertTextContent(cur, mark, True)
                _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[2].getEnd()), "_RefInner")
                doc.getTextFields().refresh()
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content="The Supplier shall deliver.", content=content
                )
                assert res.get("status") == "ok", res
                resolve(doc, ctx)
                doc.getTextFields().refresh()
                assert body_texts(text)[2] == (
                    "See: The Vendor shall ship." if is_accept else f"See: {exp_reject_ref}"
                ), (content, body_texts(text))
                if exp_reject_bm is None and not is_accept:
                    assert not doc.getBookmarks().hasByName("_RefInner"), (content, resolve.__name__)
                else:
                    assert doc.getBookmarks().hasByName("_RefInner"), (content, resolve.__name__)
                    got_bm = doc.getBookmarks().getByName("_RefInner").getAnchor().getString()
                    assert got_bm == ("The Vendor shall ship." if is_accept else exp_reject_bm), (content, got_bm)

        # 2. Partly overlapping bookmark extends over the replacement; adjacent bookmark is untouched.
        for resolve, exp_body in (
            (accept_all_changes, ["Alpha Delta", "See: Alpha Delta|Alpha "]),
            (reject_all_changes, ["Alpha Beta Gamma", "See: Alpha Beta|Alpha "]),
        ):
            reset_body(doc, ctx, "Alpha Beta Gamma", "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            c1 = text.createTextCursorByRange(paras[0].getStart())
            c1.goRight(10, True)  # "Alpha Beta"
            m1 = doc.createInstance("com.sun.star.text.Bookmark")
            m1.setName("_RefOverlap")
            text.insertTextContent(c1, m1, True)
            c2 = text.createTextCursorByRange(paras[0].getStart())
            c2.goRight(6, True)  # "Alpha " (adjacent to "Beta Gamma")
            m2 = doc.createInstance("com.sun.star.text.Bookmark")
            m2.setName("_RefAdj")
            text.insertTextContent(c2, m2, True)
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[1].getEnd()), "_RefOverlap")
            text.insertString(paras[1].getEnd(), "|", False)
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[1].getEnd()), "_RefAdj")
            doc.getTextFields().refresh()
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="Beta Gamma", content="Delta"
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert body_texts(text) == exp_body, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().getByName("_RefAdj").getAnchor().getString() == "Alpha "

        # 3. Multi-paragraph inline writes that merge paragraphs do not move a later-paragraph
        # bookmark onto paragraph 0: Reject All keeps it exact on paragraph 1 (never an empty
        # bookmark in paragraph 0), and Accept All drops it with the struck text. A plain
        # multi-paragraph merge pairs the replacement with the best-matching paragraph, so when
        # that paragraph holds the bookmark Accept All keeps it there while Reject All still
        # restores it exact on paragraph 1.
        for mode, replacement, accept_ref, accept_bm in (
            ("selection", "merged inline", "Error: Reference source not found", None),
            ("search", "merged plain", "merged plain", "merged plain"),
        ):
            for resolve, exp_body, exp_bm in (
                (accept_all_changes, [f"Alpha {replacement} Omega", f"See: {accept_ref}"], accept_bm),
                (reject_all_changes, ["Alpha old0", "Target P1", "old2 Omega", "See: Target P1"], "Target P1"),
            ):
                reset_body(doc, ctx, "Alpha old0", "Target P1", "old2 Omega", "See: ")
                clear_bookmarks(doc)
                paras = body_paragraphs(text)
                add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref200")
                _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[3].getEnd()), "_Ref200")
                doc.getTextFields().refresh()
                if mode == "selection":
                    sel = text.createTextCursorByRange(paras[0].getStart())
                    sel.goRight(6, False)
                    end_c = text.createTextCursorByRange(paras[2].getStart())
                    end_c.goRight(4, False)
                    sel.gotoRange(end_c.getStart(), True)
                    doc.getCurrentController().select(sel)
                    res = ApplyDocumentContent().execute(tctx, target="selection", content=replacement)
                else:
                    res = ApplyDocumentContent().execute(
                        tctx, target="search", old_content="old0\nTarget P1\nold2", content=replacement
                    )
                assert res.get("status") == "ok", (mode, res)
                resolve(doc, ctx)
                doc.getTextFields().refresh()
                assert body_texts(text) == exp_body, (mode, resolve.__name__, body_texts(text))
                if exp_bm is None:
                    assert not doc.getBookmarks().hasByName("_Ref200"), (mode, resolve.__name__)
                else:
                    assert doc.getBookmarks().hasByName("_Ref200"), (mode, resolve.__name__)
                    got_bm = doc.getBookmarks().getByName("_Ref200").getAnchor().getString()
                    assert got_bm == exp_bm, (mode, resolve.__name__, got_bm)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_write_moves_later_paragraph_cross_reference_target_uno(ctx: Any, doc: Any) -> None:
    """A later-paragraph range bookmark moves onto the matching new paragraph, and a second recorded write over that pending text puts it back."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _see() -> str:
        return next(para for para in body_texts(text) if para.startswith("See:"))

    def _select_old_abc() -> None:
        reset_body(doc, ctx, "Old A", "Old B", "Old C", "See: ")
        clear_bookmarks(doc)
        paras = body_paragraphs(text)
        add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref200")
        _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[3].getEnd()), "_Ref200")
        doc.getTextFields().refresh()
        sel = text.createTextCursorByRange(paras[0].getStart())
        sel.gotoRange(paras[2].getEnd(), True)
        doc.getCurrentController().select(sel)

    def _select_body_paragraph(needle: str) -> None:
        # findFirst misses text covered by a hidden bookmark, so match the paragraph string.
        para = next(p for p in body_paragraphs(text) if p.getString() == needle)
        sel = text.createTextCursorByRange(para.getStart())
        sel.gotoRange(para.getEnd(), True)
        doc.getCurrentController().select(sel)

    with review_mode("record"):
        # (a) Equal counts, "previous" shape: the bookmark moves onto the new paragraph at the same position.
        for resolve, exp_body, exp_present, exp_anchor in (
            (accept_all_changes, ["Intro.", "New A", "New B", "Tail.", "See: New B"], True, "New B"),
            (
                reject_all_changes,
                ["Intro.", "Old A", "Old B", "Tail.", "See: Error: Reference source not found"],
                False,
                None,
            ),
        ):
            reset_body(doc, ctx, "Intro.", "Old A", "Old B", "Tail.", "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            add_range_bookmark(doc, text, paras[2].getStart(), paras[2].getEnd(), "_Ref200")
            doc.getBookmarks().getByName("_Ref200").setPropertyValue("BookmarkHidden", True)
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[4].getEnd()), "_Ref200")
            doc.getTextFields().refresh()
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="Old A\nOld B", content="<p>New A</p><p>New B</p>"
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert body_texts(text) == exp_body, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().hasByName("_Ref200") is exp_present, resolve.__name__
            if exp_present:
                mark = doc.getBookmarks().getByName("_Ref200")
                assert mark.getAnchor().getString() == exp_anchor, resolve.__name__
                assert mark.getPropertyValue("BookmarkHidden") is True

        # (b) Three old paragraphs become one: the bookmark moves onto that only new paragraph.
        _select_old_abc()
        res = ApplyDocumentContent().execute(tctx, target="selection", content="<p>New all</p>")
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        doc.getTextFields().refresh()
        assert _see() == "See: New all", body_texts(text)

        # (c) Counts differ (3 → 2): the bookmark stays on the struck paragraph.
        for resolve, exp_ref, exp_anchor in (
            (accept_all_changes, "See: Error: Reference source not found", None),
            (reject_all_changes, "See: Old B", "Old B"),
        ):
            _select_old_abc()
            res = ApplyDocumentContent().execute(
                tctx, target="selection", content="<p>New A</p><p>New B</p>"
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert _see() == exp_ref, (resolve.__name__, body_texts(text))
            if exp_anchor is not None:
                assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == exp_anchor

        # (d) Second recorded selection write over the moved bookmark's pending "New B".
        # Reject All of the block write still drops the bookmark; Accept All keeps hidden and condition.
        for resolve, exp_body, exp_anchor in (
            (
                accept_all_changes,
                ["Intro.", "New A", "Newer B", "Tail.", "See: Newer B"],
                "Newer B",
            ),
            (
                reject_all_changes,
                ["Intro.", "Old A", "Old B", "Tail.", "See: Error: Reference source not found"],
                None,
            ),
        ):
            reset_body(doc, ctx, "Intro.", "Old A", "Old B", "Tail.", "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            add_range_bookmark(doc, text, paras[2].getStart(), paras[2].getEnd(), "_Ref200")
            mark = doc.getBookmarks().getByName("_Ref200")
            mark.setPropertyValue("BookmarkHidden", True)
            mark.setPropertyValue("BookmarkCondition", "1")
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[4].getEnd()), "_Ref200")
            doc.getTextFields().refresh()
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="Old A\nOld B", content="<p>New A</p><p>New B</p>"
            )
            assert res.get("status") == "ok", res
            _select_body_paragraph("New B")
            res = ApplyDocumentContent().execute(tctx, target="selection", content="Newer <b>B</b>")
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert body_texts(text) == exp_body, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().hasByName("_Ref200") is (exp_anchor is not None), resolve.__name__
            if exp_anchor is not None:
                mark = doc.getBookmarks().getByName("_Ref200")
                assert mark.getAnchor().getString() == exp_anchor, resolve.__name__
                assert mark.getPropertyValue("BookmarkHidden") is True
                assert mark.getPropertyValue("BookmarkCondition") == "1"

        # (e) 3→1 selection merge, then a plain selection write over the merged paragraph.
        # Reject All leaves an empty reference, the documented outcome of that plain write.
        for resolve, exp_body, exp_anchor in (
            (accept_all_changes, ["Newer all", "See: Newer all"], "Newer all"),
            (reject_all_changes, ["Old A", "Old B", "Old C", "See: "], ""),
        ):
            _select_old_abc()
            res = ApplyDocumentContent().execute(tctx, target="selection", content="<p>New all</p>")
            assert res.get("status") == "ok", res
            _select_body_paragraph("New all")
            res = ApplyDocumentContent().execute(tctx, target="selection", content="Newer all")
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert body_texts(text) == exp_body, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == exp_anchor

        # (f) Block move, then a multi-paragraph plain selection write over the moved bookmark's
        # pending paragraphs.
        for resolve, exp_body, exp_anchor in (
            (
                accept_all_changes,
                ["Intro.", "Newer", "Tail.", "See: Newer"],
                "Newer",
            ),
            (
                reject_all_changes,
                ["Intro.", "Old A", "Old B", "Tail.", "See: Error: Reference source not found"],
                None,
            ),
        ):
            reset_body(doc, ctx, "Intro.", "Old A", "Old B", "Tail.", "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            add_range_bookmark(doc, text, paras[2].getStart(), paras[2].getEnd(), "_Ref200")
            mark = doc.getBookmarks().getByName("_Ref200")
            mark.setPropertyValue("BookmarkHidden", True)
            mark.setPropertyValue("BookmarkCondition", "1")
            _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[4].getEnd()), "_Ref200")
            doc.getTextFields().refresh()
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="Old A\nOld B", content="<p>New A</p><p>New B</p>"
            )
            assert res.get("status") == "ok", res
            pa = next(p for p in body_paragraphs(text) if p.getString() == "New A")
            pb = next(p for p in body_paragraphs(text) if p.getString() == "New B")
            sel = text.createTextCursorByRange(pa.getStart())
            sel.gotoRange(pb.getEnd(), True)
            doc.getCurrentController().select(sel)
            res = ApplyDocumentContent().execute(tctx, target="selection", content="Newer")
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert body_texts(text) == exp_body, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().hasByName("_Ref200") is (exp_anchor is not None), resolve.__name__
            if exp_anchor is not None:
                mark = doc.getBookmarks().getByName("_Ref200")
                assert mark.getAnchor().getString() == exp_anchor, resolve.__name__
                assert mark.getPropertyValue("BookmarkHidden") is True
                assert mark.getPropertyValue("BookmarkCondition") == "1"


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_search_followup_over_own_insertion_keeps_later_bookmark_uno(ctx: Any, doc: Any) -> None:
    """A recorded search follow-up over the agent's own pending paragraphs keeps a later-paragraph bookmark."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    # BookmarkHidden is left off here because findFirst misses text under a hidden bookmark.
    with review_mode("record"):
        for old_content, new_content, outcomes in (
            (
                "New A\nNew B",
                "Newer",
                (
                    (accept_all_changes, ["Intro.", "Newer", "Tail.", "See: Newer"], "Newer"),
                    (
                        reject_all_changes,
                        ["Intro.", "Old A", "Old B", "Tail.", "See: Error: Reference source not found"],
                        None,
                    ),
                ),
            ),
            (
                "New A\nNew B",
                "<b>Newer</b>",
                (
                    (accept_all_changes, ["Intro.", "Newer", "Tail.", "See: Newer"], "Newer"),
                    (
                        reject_all_changes,
                        ["Intro.", "Old A", "Old B", "Tail.", "See: Error: Reference source not found"],
                        None,
                    ),
                ),
            ),
            (
                "A\nNew B",
                "X",
                (
                    (accept_all_changes, ["Intro.", "New X", "Tail.", "See: X"], "X"),
                    (reject_all_changes, ["Intro.", "Old A", "Old B", "Tail.", "See: "], ""),
                ),
            ),
            (
                "A\nNe",
                "X",
                (
                    (accept_all_changes, ["Intro.", "New Xw B", "Tail.", "See: Xw B"], "Xw B"),
                    (
                        reject_all_changes,
                        ["Intro.", "Old A", "Old B", "Tail.", "See: Error: Reference source not found"],
                        None,
                    ),
                ),
            ),
        ):
            for resolve, exp_body, exp_anchor in outcomes:
                reset_body(doc, ctx, "Intro.", "Old A", "Old B", "Tail.", "See: ")
                clear_bookmarks(doc)
                paras = body_paragraphs(text)
                add_range_bookmark(doc, text, paras[2].getStart(), paras[2].getEnd(), "_Ref200")
                _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[4].getEnd()), "_Ref200")
                doc.getTextFields().refresh()
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content="Old A\nOld B", content="<p>New A</p><p>New B</p>"
                )
                assert res.get("status") == "ok", res
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content=old_content, content=new_content
                )
                assert res.get("status") == "ok", res
                resolve(doc, ctx)
                doc.getTextFields().refresh()
                label = (old_content, new_content, resolve.__name__)
                assert body_texts(text) == exp_body, (label, body_texts(text))
                assert doc.getBookmarks().hasByName("_Ref200") is (exp_anchor is not None), label
                if exp_anchor is not None:
                    assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == exp_anchor, label

        # A plain multi-paragraph write over another author's pending insertion pairs the
        # bookmark's paragraph with "Newer", so the bookmark spans both and survives Accept All.
        reset_body(doc, ctx, "Intro.", "Tail.", "See: ")
        clear_bookmarks(doc)
        prior = review_authors.begin(ctx)
        try:
            assert review_authors.set_office_author(ctx, "Alice") is True
            with record_changes(doc, True):
                cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
                text.insertString(cur, "Alice A\rAlice B\r", False)
        finally:
            review_authors.end(ctx, prior)
        paras = body_paragraphs(text)
        assert [p.getString() for p in paras] == ["Intro.", "Alice A", "Alice B", "Tail.", "See: "]
        add_range_bookmark(doc, text, paras[2].getStart(), paras[2].getEnd(), "_Ref200")
        _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[4].getEnd()), "_Ref200")
        doc.getTextFields().refresh()
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Alice A\nAlice B", content="Newer"
        )
        assert res.get("status") == "ok", res
        assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == "Alice BNewer"
        accept_all_changes(doc, ctx)
        doc.getTextFields().refresh()
        assert body_texts(text) == ["Intro.", "Newer", "Tail.", "See: Newer"]
        assert doc.getBookmarks().hasByName("_Ref200") is True


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_write_honours_bookmark_markers_uno(ctx: Any, doc: Any) -> None:
    """Recorded HTML writes place struck range bookmarks on the write's marker pair."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _see() -> str:
        return next(para for para in body_texts(text) if para.startswith("See:"))

    def _seed_block(bm_para_idx: int = 2, *, hidden: bool = False) -> None:
        reset_body(doc, ctx, "Intro.", "Old A", "Old B", "Old C", "Tail.", "See: ")
        clear_bookmarks(doc)
        paras = body_paragraphs(text)
        add_range_bookmark(doc, text, paras[bm_para_idx].getStart(), paras[bm_para_idx].getEnd(), "_Ref200")
        if hidden:
            doc.getBookmarks().getByName("_Ref200").setPropertyValue("BookmarkHidden", True)
        _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[5].getEnd()), "_Ref200")
        doc.getTextFields().refresh()

    with review_mode("record"):
        # (a) Same count, one clause inserted and one dropped; marker on "New B", hidden preserved.
        for resolve, exp_ref, exp_anchor in (
            (accept_all_changes, "See: New B", "New B"),
            (reject_all_changes, "See: Error: Reference source not found", None),
        ):
            _seed_block(bm_para_idx=2, hidden=True)
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="Old A\nOld B\nOld C",
                content='<p><a id="_Ref200"/>New B<span data-lo-bookmark-end="_Ref200"/></p><p>New X</p><p>New C</p>',
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert _see() == exp_ref, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().hasByName("_Ref200") is (exp_anchor is not None), resolve.__name__
            if exp_anchor is not None:
                mark = doc.getBookmarks().getByName("_Ref200")
                assert mark.getAnchor().getString() == exp_anchor, resolve.__name__
                assert mark.getPropertyValue("BookmarkHidden") is True

        # (b) Count differs (3 → 2), marker on "New B".
        for resolve, exp_ref, exp_anchor in (
            (accept_all_changes, "See: New B", "New B"),
            (reject_all_changes, "See: Error: Reference source not found", None),
        ):
            _seed_block(bm_para_idx=2)
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="Old A\nOld B\nOld C",
                content='<p>New X</p><p><a id="_Ref200"/>New B<span data-lo-bookmark-end="_Ref200"/></p>',
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert _see() == exp_ref, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().hasByName("_Ref200") is (exp_anchor is not None), resolve.__name__
            if exp_anchor is not None:
                assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == exp_anchor

        # (c) Bookmark on first replaced paragraph ("Old A"), marker on 2nd new paragraph.
        # The marker precedes the struck bookmark end, so the clip ends the mark on "New A":
        # Accept All keeps the exact anchor (no paragraph break); Reject All drops it (option a).
        for resolve, exp_ref, exp_anchor in (
            (accept_all_changes, "See: New A", "New A"),
            (reject_all_changes, "See: Error: Reference source not found", None),
        ):
            _seed_block(bm_para_idx=1)
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="Old A\nOld B\nOld C",
                content='<p>New X</p><p><a id="_Ref200"/>New A<span data-lo-bookmark-end="_Ref200"/></p><p>New C</p>',
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert _see() == exp_ref, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().hasByName("_Ref200") is (exp_anchor is not None), resolve.__name__
            if exp_anchor is not None:
                assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == exp_anchor

        # (d) Duplicate marker: first is honoured, second emits BOOKMARK_DUPLICATE_IGNORED.
        _seed_block(bm_para_idx=2)
        res = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Old A\nOld B\nOld C",
            content=(
                '<p><a id="_Ref200"/>New B<span data-lo-bookmark-end="_Ref200"/></p>'
                '<p><a id="_Ref200"/>New X<span data-lo-bookmark-end="_Ref200"/></p>'
                "<p>New C</p>"
            ),
        )
        assert res.get("status") == "ok", res
        assert any(
            w.get("code") == "BOOKMARK_DUPLICATE_IGNORED" and "_Ref200" in w.get("message", "")
            for w in res.get("warnings", [])
        ), res.get("warnings")
        accept_all_changes(doc, ctx)
        doc.getTextFields().refresh()
        assert _see() == "See: New B", body_texts(text)
        assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == "New B"

        # (e) Inline selection over Old A…Old C (html_insert path).
        reset_body(doc, ctx, "Old A", "Old B", "Old C", "See: ")
        clear_bookmarks(doc)
        paras = body_paragraphs(text)
        add_range_bookmark(doc, text, paras[1].getStart(), paras[1].getEnd(), "_Ref200")
        _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[3].getEnd()), "_Ref200")
        doc.getTextFields().refresh()
        sel = text.createTextCursorByRange(paras[0].getStart())
        sel.gotoRange(paras[2].getEnd(), True)
        doc.getCurrentController().select(sel)
        res = ApplyDocumentContent().execute(
            tctx,
            target="selection",
            content='All new <a id="_Ref200"/>B clause<span data-lo-bookmark-end="_Ref200"/> here',
        )
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        doc.getTextFields().refresh()
        assert _see() == "See: B clause", body_texts(text)
        assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == "B clause"

        # (f) Inline search in one paragraph (replace_single_range_with_content).
        for resolve, exp_ref, exp_anchor in (
            (accept_all_changes, "See: New", "New"),
            (reject_all_changes, "See: Old B", "Old B"),
        ):
            _seed_block(bm_para_idx=2)
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="Old B",
                content='<a id="_Ref200"/>New<span data-lo-bookmark-end="_Ref200"/> B',
            )
            assert res.get("status") == "ok", res
            resolve(doc, ctx)
            doc.getTextFields().refresh()
            assert _see() == exp_ref, (resolve.__name__, body_texts(text))
            assert doc.getBookmarks().getByName("_Ref200").getAnchor().getString() == exp_anchor

    # (g) Header with 2 paragraphs → 3 via replace_xtext_with_html while recording.
    ps = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    ps.setPropertyValue("HeaderIsOn", True)
    try:
        hdr = ps.getPropertyValue("HeaderText")
        reset_body(doc, ctx, "Body sees: ")
        clear_bookmarks(doc)
        hdr.setString("Header A\rHeader B")
        hdr_paras = body_paragraphs(hdr)
        add_range_bookmark(doc, hdr, hdr_paras[1].getStart(), hdr_paras[1].getEnd(), "_RefHdr")
        paras = body_paragraphs(text)
        _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[0].getEnd()), "_RefHdr")
        doc.getTextFields().refresh()
        doc.setPropertyValue("RecordChanges", True)
        try:
            html_replace.replace_xtext_with_html(
                hdr,
                '<p>New X</p><p><a id="_RefHdr"/>New B<span data-lo-bookmark-end="_RefHdr"/></p><p>New C</p>',
                model=doc,
            )
        finally:
            doc.setPropertyValue("RecordChanges", False)
        accept_all_changes(doc, ctx)
        doc.getTextFields().refresh()
        assert body_texts(text) == ["Body sees: New B"], body_texts(text)
        assert doc.getBookmarks().getByName("_RefHdr").getAnchor().getString() == "New B"
    finally:
        ps.setPropertyValue("HeaderIsOn", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_reimports_bookmark_on_cleared_agent_insertion_uno(ctx: Any, doc: Any) -> None:
    """Replacing an agent's own pending insertion re-imports an incoming bookmark with the same name."""
    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("record"):
        reset_body(doc, ctx, "Base.")
        clear_bookmarks(doc)
        res_add = ApplyDocumentContent().execute(
            tctx,
            target="end",
            content=['<p>Agent <a id="Mine"/>own text<span data-lo-bookmark-end="Mine"/> here.</p>'],
        )
        assert res_add.get("status") == "ok", res_add
        sd = doc.createSearchDescriptor()
        sd.setSearchString("Agent own text here.")
        found = doc.findFirst(sd)
        assert found is not None
        doc.getCurrentController().select(found)
        res_rep = ApplyDocumentContent().execute(
            tctx,
            target="selection",
            content=['Agent <a id="Mine"/>new words<span data-lo-bookmark-end="Mine"/> here.'],
        )
        assert res_rep.get("status") == "ok", res_rep
        assert doc.getBookmarks().hasByName("Mine")
        assert doc.getBookmarks().getByName("Mine").getAnchor().getString() == "new words"


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_all_matches_touching_in_one_bookmark_uno(ctx: Any, doc: Any) -> None:
    """all_matches over two touching matches inside one range bookmark keeps the bookmark across Accept/Reject."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _seed() -> None:
        reset_body(doc, ctx, "Intro clause.", "AlphaAlpha", "See: ")
        bookmarks = doc.getBookmarks()
        for name in list(bookmarks.getElementNames()):
            bookmarks.getByName(name).dispose()
        paras = body_paragraphs(text)
        cur = text.createTextCursorByRange(paras[1].getStart())
        cur.gotoRange(paras[1].getEnd(), True)
        mark = doc.createInstance("com.sun.star.text.Bookmark")
        mark.setName("_Ref300")
        text.insertTextContent(cur, mark, True)
        end = text.createTextCursorByRange(paras[2].getEnd())
        field = doc.createInstance("com.sun.star.text.TextField.GetReference")
        field.setPropertyValue("ReferenceFieldSource", 2)  # BOOKMARK
        field.setPropertyValue("ReferenceFieldPart", 2)  # TEXT
        field.setPropertyValue("SourceName", "_Ref300")
        text.insertTextContent(end, field, False)
        doc.getTextFields().refresh()

    with review_mode("record"):
        for content in ("Beta", ["<b>Beta</b>"]):
            for resolve, exp_val in (
                (accept_all_changes, "BetaBeta"),
                (reject_all_changes, "AlphaAlpha"),
            ):
                _seed()
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content="Alpha", content=content, all_matches=True
                )
                assert res.get("status") == "ok", res
                resolve(doc, ctx)
                doc.getTextFields().refresh()
                assert doc.getBookmarks().hasByName("_Ref300"), (content, resolve.__name__)
                got_body = body_texts(text)
                got_bm = doc.getBookmarks().getByName("_Ref300").getAnchor().getString()
                if content == "Beta" and resolve is accept_all_changes:
                    # XFAIL [3711]: plain recorded all_matches over two touching matches in one bookmark drops one "Beta".
                    if got_body == ["Intro clause.", exp_val, f"See: {exp_val}"] and got_bm == exp_val:
                        raise AssertionError("XPASS [3711]: plain touching all_matches in one bookmark now keeps both matches")
                    assert got_body == ["Intro clause.", "Beta", "See: Beta"], got_body
                    assert got_bm == "Beta", got_bm
                else:
                    assert got_body == ["Intro clause.", exp_val, f"See: {exp_val}"], (
                        content,
                        resolve.__name__,
                        got_body,
                    )
                    assert got_bm == exp_val, (content, resolve.__name__, got_bm)


@native_test
@with_native_doc("writer", reuse=False)
def test_untracked_cell_search_write_keeps_bookmarks_elsewhere_in_table_uno(ctx: Any, doc: Any) -> None:
    """Untracked HTML writes on a cell hit snapshot only that cell's text, not the whole table."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _seed() -> Any:
        seed_styled_body(doc, [("Standard", "Intro."), ("Standard", "See: ")])
        clear_bookmarks(doc)
        table = insert_named_table(doc, "T1", 1, 2)
        a1 = table.getCellByName("A1")
        a1_text = a1.getText()
        a1_text.setString("Schedule 1 Payment Terms")
        a1_text.insertControlCharacter(a1_text.getEnd(), PARAGRAPH_BREAK, False)
        a1_text.insertString(a1_text.getEnd(), "Clause 7", False)
        a1_paras = body_paragraphs(a1_text)
        add_range_bookmark(doc, a1_text, a1_paras[1].getStart(), a1_paras[1].getEnd(), "_RefSame")

        b1 = table.getCellByName("B1")
        b1_text = b1.getText()
        b1_text.setString("See Annex A")
        b1_cur = b1_text.createTextCursor()
        b1_cur.gotoEnd(False)
        b1_cur.goLeft(len("Annex A"), True)
        add_range_bookmark(doc, b1_text, b1_cur.getStart(), b1_cur.getEnd(), "_RefOther")

        see_para = body_paragraphs(text)[1]
        _add_bookmark_ref(doc, text, text.createTextCursorByRange(see_para.getEnd()), "_RefSame")
        text.insertString(see_para.getEnd(), "|", False)
        _add_bookmark_ref(doc, text, text.createTextCursorByRange(see_para.getEnd()), "_RefOther")
        doc.getTextFields().refresh()
        return table

    cases = (
        ("Schedule 1 Payment Terms", "<p>Schedule 2 Payment Terms</p>", False),
        ("Schedule 1", '<a id="_RefOther"></a><b>Schedule 2</b>', True),
    )
    with review_mode("off"):
        for old_content, content, expect_dup_warning in cases:
            table = _seed()
            doc.setPropertyValue("RecordChanges", False)
            res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_content, content=content)
            assert res.get("status") == "ok", (old_content, res)
            warnings = res.get("warnings") or []
            dup_warnings = [w for w in warnings if w.get("code") == "BOOKMARK_DUPLICATE_IGNORED"]
            if expect_dup_warning:
                assert dup_warnings and "_RefOther" in (dup_warnings[0].get("message") or ""), (old_content, warnings)
            else:
                assert not dup_warnings, (old_content, warnings)

            assert normalize_linebreaks(table.getCellByName("A1").getString()) == "Schedule 2 Payment Terms\nClause 7"
            bookmarks = doc.getBookmarks()
            assert bookmarks.hasByName("_RefSame"), old_content
            same_anchor = bookmarks.getByName("_RefSame").getAnchor()
            assert (same_anchor.getText().CellName, same_anchor.getString()) == ("A1", "Clause 7")
            assert bookmarks.hasByName("_RefOther"), old_content
            other_anchor = bookmarks.getByName("_RefOther").getAnchor()
            assert (other_anchor.getText().CellName, other_anchor.getString()) == ("B1", "Annex A")
            doc.getTextFields().refresh()
            assert body_texts(text)[1] == "See: Clause 7|Annex A"
