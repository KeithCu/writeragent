# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for preserving unshown paragraph-anchored text frames across selection writes."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from com.sun.star.awt import Point, Size  # type: ignore
from com.sun.star.style.BreakType import PAGE_BEFORE  # type: ignore
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_PARAGRAPH  # type: ignore

from plugin.app import get_tools
from plugin.doc.temp_files import with_temp_buffer
from plugin.doc.text_helpers import iter_elements
from plugin.framework.uno_context import create_property_value, get_desktop, supports_service, uno_same
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, pinned_writer_tool_context, with_native_doc
from plugin.writer.html_export import FLAT_ODF_FILTER, FODT_EXTENSION, _read_filter_text
from plugin.writer.range_copy import shape_name
from tests.writer.doc_builders import (
    accept_all_changes,
    body_paragraphs,
    body_shape,
    body_texts,
    insert_named_table,
    reject_all_changes,
    reloaded_as,
    review_mode,
    seed_styled_body,
)

_FRAME_NAME = "Kept"
_FRAME_TEXT = "Frame body"


def _seed_list_with_frame(
    doc: Any,
    frame_slot: int,
    *,
    texts: Sequence[str] = ("One", "Two", "Three"),
) -> None:
    seed_styled_body(doc, [("Standard", text) for text in texts])
    paras = body_paragraphs(doc.getText())
    for para in paras:
        para.setPropertyValue("NumberingStyleName", "Numbering 123")
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(3000, 1000))
    doc.getText().insertTextContent(paras[frame_slot].getEnd(), frame, False)
    frame.setName(_FRAME_NAME)
    frame.getText().setString(_FRAME_TEXT)


def _select(doc: Any, start_para: int, start_offset: int, end_para: int, end_offset: int) -> None:
    text = doc.getText()
    paras = body_paragraphs(text)
    start_cur = text.createTextCursorByRange(paras[start_para].getStart())
    if start_offset:
        start_cur.goRight(start_offset, False)
    end_cur = text.createTextCursorByRange(paras[end_para].getStart())
    if end_offset:
        end_cur.goRight(end_offset, False)
    cursor = text.createTextCursorByRange(start_cur.getStart())
    cursor.gotoRange(end_cur.getStart(), True)
    doc.getCurrentController().select(cursor)


def _select_all_list_items(doc: Any, *, inset: int = 0) -> None:
    paras = body_paragraphs(doc.getText())
    _select(doc, 0, inset, len(paras) - 1, len(paras[-1].getString()) - inset)


def _assert_kept_frame(doc: Any, expected_para_text: str) -> None:
    frames = doc.getTextFrames()
    assert frames.getElementNames() == (_FRAME_NAME,), frames.getElementNames()
    frame = frames.getByName(_FRAME_NAME)
    anchor = frame.getAnchor()
    cur = anchor.getText().createTextCursorByRange(anchor.getStart())
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    assert cur.getString() == expected_para_text, repr(cur.getString())
    assert frame.getText().getString() == _FRAME_TEXT, repr(frame.getText().getString())


@native_test
@with_native_doc("writer")
def test_selection_write_keeps_frame_on_middle_list_item(ctx: Any, doc: Any) -> None:
    _seed_list_with_frame(doc, frame_slot=1)
    _select_all_list_items(doc, inset=0)
    tool_ctx = pinned_writer_tool_context(doc, ctx)
    read = get_tools().execute("get_content", tool_ctx, scope="selection")
    assert read.get("status") == "ok", read
    edited = read["content"].replace("Two", "Deux")
    assert edited != read["content"], read["content"]
    wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content=edited)
    assert wrote.get("status") == "ok", wrote

    _assert_kept_frame(doc, "Deux")

    # One Undo reverts both the edited list text and the frame restore.
    doc.getUndoManager().undo()
    assert body_texts(doc.getText()) == ["One", "Two", "Three"]
    _assert_kept_frame(doc, "Two")


@native_test
@with_native_doc("writer")
def test_partial_selection_keeps_last_paragraph_frame_in_place(ctx: Any, doc: Any) -> None:
    _seed_list_with_frame(doc, frame_slot=2)
    _select_all_list_items(doc, inset=1)
    tool_ctx = pinned_writer_tool_context(doc, ctx)
    read = get_tools().execute("get_content", tool_ctx, scope="selection")
    assert read.get("status") == "ok", read
    wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content=read["content"])
    assert wrote.get("status") == "ok", wrote

    _assert_kept_frame(doc, "Three")


@native_test
@with_native_doc("writer")
def test_selection_rewrite_to_fewer_paragraphs_keeps_frame_on_first(ctx: Any, doc: Any) -> None:
    _seed_list_with_frame(doc, frame_slot=1)
    _select_all_list_items(doc, inset=0)
    tool_ctx = pinned_writer_tool_context(doc, ctx)
    wrote = get_tools().execute(
        "apply_content",
        tool_ctx,
        target="selection",
        content="<p>Alpha</p><p>Beta</p>",
    )
    assert wrote.get("status") == "ok", wrote

    _assert_kept_frame(doc, "Alpha")


@native_test
@with_native_doc("writer")
def test_selection_write_with_edited_carried_frame_does_not_duplicate(ctx: Any, doc: Any) -> None:
    _seed_list_with_frame(doc, frame_slot=1)
    tool_ctx = pinned_writer_tool_context(doc, ctx)
    full_read = get_tools().execute("get_content", tool_ctx, scope="full")
    assert full_read.get("status") == "ok", full_read
    full_html = full_read["content"]
    assert f'id="{_FRAME_NAME}"' in full_html and _FRAME_TEXT in full_html, full_html
    edited_html = full_html.replace(_FRAME_TEXT, "Edited frame")

    _select_all_list_items(doc, inset=0)
    sel_ctx = pinned_writer_tool_context(doc, ctx)
    wrote = get_tools().execute("apply_content", sel_ctx, target="selection", content=edited_html)
    assert wrote.get("status") == "ok", wrote

    frames = doc.getTextFrames()
    names = frames.getElementNames()
    assert len(names) == 1, names
    assert frames.getByName(names[0]).getText().getString() == "Edited frame"


@native_test
@with_native_doc("writer")
def test_block_selection_from_previous_paragraph_end_keeps_frame_in_written_paragraph(ctx: Any, doc: Any) -> None:
    _seed_list_with_frame(doc, frame_slot=2, texts=("Zero", "One", "Two", "Three"))
    _select(doc, 0, 4, 3, 5)
    tool_ctx = pinned_writer_tool_context(doc, ctx)
    wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content="<p>Alpha</p>")
    assert wrote.get("status") == "ok", wrote

    _assert_kept_frame(doc, "Alpha")


@native_test
@with_native_doc("writer")
def test_block_selection_ending_at_next_paragraph_start_leaves_its_frame(ctx: Any, doc: Any) -> None:
    _seed_list_with_frame(doc, frame_slot=3, texts=("One", "Two", "Three", "Four"))
    _select(doc, 0, 1, 3, 0)
    tool_ctx = pinned_writer_tool_context(doc, ctx)
    wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content="<p>Alpha</p>")
    assert wrote.get("status") == "ok", wrote

    _assert_kept_frame(doc, "Four")


def _assert_single_frame_text(doc: Any, expected_para_text: str) -> str:
    frames = doc.getTextFrames()
    names = frames.getElementNames()
    assert len(names) == 1, names
    frame = frames.getByName(names[0])
    anchor = frame.getAnchor()
    cur = anchor.getText().createTextCursorByRange(anchor.getStart())
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    assert cur.getString() == expected_para_text, repr(cur.getString())
    assert frame.getText().getString() == _FRAME_TEXT, repr(frame.getText().getString())
    return str(names[0])


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_selection_and_range_writes_keep_at_para_frame_uno(ctx: Any, doc: Any) -> None:
    """Recorded selection, partial-span, and range rewrites preserve uncarried AT_PARAGRAPH frames on Accept and Reject."""
    # 1. Single-paragraph recorded selection write keeps the frame on Accept All.
    _seed_list_with_frame(doc, frame_slot=1)
    doc.setPropertyValue("RecordChanges", True)
    try:
        _select(doc, 1, 0, 1, len("Two"))
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="selection")
        assert read.get("status") == "ok", read
        edited = read["content"].replace("Two", "Deux")
        wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content=edited)
        assert wrote.get("status") == "ok", wrote
        accept_all_changes(doc, ctx)
        _assert_single_frame_text(doc, "Deux")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 2. Partial-span recorded selection write keeps the middle item's frame on Accept All,
    #    and Reject All restores the original frame without duplicating it.
    _seed_list_with_frame(doc, frame_slot=1)
    doc.setPropertyValue("RecordChanges", True)
    try:
        _select_all_list_items(doc, inset=1)
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="selection")
        assert read.get("status") == "ok", read
        wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content=read["content"])
        assert wrote.get("status") == "ok", wrote
        reject_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["One", "Two", "Three"]
        _assert_kept_frame(doc, "Two")

        _select_all_list_items(doc, inset=1)
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        wrote2 = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="selection",
            content=read["content"].replace("Two", "Deux"),
        )
        assert wrote2.get("status") == "ok", wrote2
        accept_all_changes(doc, ctx)
        _assert_single_frame_text(doc, "Deux")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 3. Recorded HTML search replace (scope="range" flow) keeps the frame on Accept All.
    _seed_list_with_frame(doc, frame_slot=1)
    doc.setPropertyValue("RecordChanges", True)
    try:
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        wrote = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="search",
            old_content="Two",
            content='<p data-lo-style="Standard">Deux</p>',
        )
        assert wrote.get("status") == "ok", wrote
        accept_all_changes(doc, ctx)
        _assert_single_frame_text(doc, "Deux")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 4. Recorded rewrite to fewer blocks clamps the carried frame to the last written block.
    _seed_list_with_frame(doc, frame_slot=2)
    doc.setPropertyValue("RecordChanges", True)
    try:
        _select_all_list_items(doc, inset=0)
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        wrote = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="selection",
            content="<p>Alpha</p><p>Beta</p>",
        )
        assert wrote.get("status") == "ok", wrote
        accept_all_changes(doc, ctx)
        _assert_single_frame_text(doc, "Beta")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 5. Recorded multi-paragraph plain-text selection carries the frame to the matching paragraph.
    _seed_list_with_frame(doc, frame_slot=1)
    doc.setPropertyValue("RecordChanges", True)
    try:
        _select_all_list_items(doc, inset=0)
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        wrote = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="selection",
            content="Un\n\nDeux\n\nTrois",
        )
        assert wrote.get("status") == "ok", wrote
        accept_all_changes(doc, ctx)
        _assert_single_frame_text(doc, "Deux")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_selection_with_leading_table_keeps_frame_on_same_paragraph_uno(ctx: Any, doc: Any) -> None:
    """A table before a framed paragraph in a recorded selection must not shift the carried frame onto the next paragraph."""
    seed_styled_body(
        doc,
        [("Standard", "Intro"), ("Standard", "Framed"), ("Standard", "Tail")],
    )
    text = doc.getText()
    paras = body_paragraphs(text)
    insert_named_table(doc, "MidTbl", 1, 1, {"A1": "Cell"}, at=paras[1].getStart())
    paras = body_paragraphs(text)
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(3000, 1000))
    text.insertTextContent(paras[1].getEnd(), frame, False)
    frame.setName(_FRAME_NAME)
    frame.getText().setString(_FRAME_TEXT)

    doc.setPropertyValue("RecordChanges", True)
    try:
        _select(doc, 0, 0, 2, len("Tail"))
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        wrote = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="selection",
            content="<p>Intro2</p><table><tr><td>Cell</td></tr></table><p>Framed2</p><p>Tail2</p>",
        )
        assert wrote.get("status") == "ok", wrote
        accept_all_changes(doc, ctx)
        _assert_single_frame_text(doc, "Framed2")
    finally:
        doc.setPropertyValue("RecordChanges", False)


def _apply_recorded_table_over_framed_para(ctx: Any, doc: Any) -> None:
    seed_styled_body(
        doc,
        [("Standard", "Pred"), ("Standard", "Framed"), ("Standard", "End")],
    )
    text = doc.getText()
    paras = body_paragraphs(text)
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(3000, 1000))
    text.insertTextContent(paras[1].getEnd(), frame, False)
    frame.setName(_FRAME_NAME)
    frame.getText().setString(_FRAME_TEXT)

    doc.setPropertyValue("RecordChanges", True)
    _select(doc, 1, 0, 1, len("Framed"))
    tool_ctx = pinned_writer_tool_context(doc, ctx)
    wrote = get_tools().execute(
        "apply_content",
        tool_ctx,
        target="selection",
        content="<table><tr><td><p>Cell</p></td><td><p>B</p></td></tr></table>",
    )
    assert wrote.get("status") == "ok", wrote


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_table_only_selection_keeps_frame_on_accept_uno(ctx: Any, doc: Any) -> None:
    """Table-only recorded rewrite keeps the paragraph's AT_PARAGRAPH frame in the first cell on Accept All."""
    try:
        _apply_recorded_table_over_framed_para(ctx, doc)
        accept_all_changes(doc, ctx)
        _assert_single_frame_text(doc, "Cell")
        tables = doc.getTextTables()
        assert tables.getCount() == 1, tables.getCount()
        cell_texts = body_texts(tables.getByIndex(0).getCellByName("A1"))
        assert cell_texts == ["Cell"], cell_texts
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_table_only_selection_restores_frame_on_reject_uno(ctx: Any, doc: Any) -> None:
    """Table-only recorded rewrite restores the original paragraph and frame with no table on Reject All."""
    try:
        _apply_recorded_table_over_framed_para(ctx, doc)
        reject_all_changes(doc, ctx)
        actual = body_texts(doc.getText())
        assert actual == ["Pred", "Framed", "End"], actual
        _assert_kept_frame(doc, "Framed")
        assert doc.getTextTables().getCount() == 0, doc.getTextTables().getCount()
    finally:
        doc.setPropertyValue("RecordChanges", False)


_FRAMED_MIDDLE = [
    ("Standard", "Pred"),
    ("Standard", "Framed"),
    ("Heading 2", "Middle"),
    ("Standard", "End"),
]
_FRAMED_LAST = [
    ("Standard", "Pred"),
    ("Standard", "Framed"),
    ("Heading 2", "Last"),
]


def _rewrite_after_carried_frame(
    ctx: Any, doc: Any, paragraphs: Sequence[tuple[str, str]], next_html: str,
) -> None:
    """Record a rewrite of the framed paragraph, then of the following one, with review Off."""
    seed_styled_body(doc, paragraphs)
    text = doc.getText()
    paras = body_paragraphs(text)
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(3000, 1000))
    text.insertTextContent(paras[1].getEnd(), frame, False)
    frame.setName(_FRAME_NAME)
    frame.getText().setString(_FRAME_TEXT)
    anchors = [(para.getStart(), para.getEnd()) for para in paras]
    doc.setPropertyValue("RecordChanges", True)
    with review_mode("off"):
        for idx, replacement in ((1, "<p>Framed new</p>"), (2, next_html)):
            cur = text.createTextCursorByRange(anchors[idx][0])
            cur.gotoRange(anchors[idx][1], True)
            doc.getCurrentController().select(cur)
            wrote = get_tools().execute(
                "apply_content",
                pinned_writer_tool_context(doc, ctx),
                target="selection",
                content=replacement,
            )
            assert wrote.get("status") == "ok", wrote


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_rewrite_after_carried_frame_keeps_paragraph_break_uno(ctx: Any, doc: Any) -> None:
    """Reject All restores the middle paragraph and its Heading 2 style after a carried-frame rewrite."""
    try:
        _rewrite_after_carried_frame(ctx, doc, _FRAMED_MIDDLE, "<p>Middle new</p>")
        reject_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == _FRAMED_MIDDLE, body_shape(doc.getText())
        _assert_kept_frame(doc, "Framed")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_rewrite_after_carried_frame_accepts_middle_uno(ctx: Any, doc: Any) -> None:
    """Accept All keeps the rewritten middle paragraphs and one frame on the new framed paragraph."""
    try:
        _rewrite_after_carried_frame(ctx, doc, _FRAMED_MIDDLE, "<p>Middle new</p>")
        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["Pred", "Framed new", "Middle new", "End"]
        _assert_single_frame_text(doc, "Framed new")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_rewrite_after_carried_frame_keeps_frame_on_odt_accept_uno(ctx: Any, doc: Any) -> None:
    """Accept All after an ODT reload keeps the carried frame on the new framed paragraph."""
    try:
        _rewrite_after_carried_frame(ctx, doc, _FRAMED_MIDDLE, "<p>Middle new</p>")
        with reloaded_as(ctx, doc, ".odt", "writer8") as reloaded:
            accept_all_changes(reloaded, ctx)
            assert body_texts(reloaded.getText()) == ["Pred", "Framed new", "Middle new", "End"]
            _assert_single_frame_text(reloaded, "Framed new")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_last_paragraph_after_carried_frame_keeps_break_uno(ctx: Any, doc: Any) -> None:
    """Reject All restores the last paragraph and its Heading 2 style after a carried-frame rewrite."""
    try:
        _rewrite_after_carried_frame(ctx, doc, _FRAMED_LAST, "<p>Last new</p>")
        reject_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == _FRAMED_LAST, body_shape(doc.getText())
        _assert_kept_frame(doc, "Framed")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_last_paragraph_after_carried_frame_accepts_uno(ctx: Any, doc: Any) -> None:
    """Accept All of a last-paragraph rewrite leaves no empty paragraph and one frame on the new text."""
    try:
        _rewrite_after_carried_frame(ctx, doc, _FRAMED_LAST, "<p>Last new</p>")
        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["Pred", "Framed new", "Last new"]
        _assert_single_frame_text(doc, "Framed new")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_last_paragraph_after_carried_frame_keeps_frame_on_odt_accept_uno(ctx: Any, doc: Any) -> None:
    """Accept All after an ODT reload keeps the carried frame when the rewritten paragraph is last."""
    try:
        _rewrite_after_carried_frame(ctx, doc, _FRAMED_LAST, "<p>Last new</p>")
        with reloaded_as(ctx, doc, ".odt", "writer8") as reloaded:
            accept_all_changes(reloaded, ctx)
            assert body_texts(reloaded.getText()) == ["Pred", "Framed new", "Last new"]
            _assert_single_frame_text(reloaded, "Framed new")
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_search_edit_with_no_image_picture_leaves_no_extra_frame_or_paragraph_uno(
    ctx: Any,
    doc: Any,
) -> None:
    """Editing a paragraph carrying a no-image picture keeps the picture with no empty TextFrame."""
    seed_styled_body(doc, [("Standard", "Hello world paragraph"), ("Standard", "Second paragraph")])
    paras = body_paragraphs(doc.getText())
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
    pic.setPropertyValue("GraphicURL", "file:///nonexistent/missing-logo.png")
    pic.setSize(Size(3000, 2000))
    doc.getText().insertTextContent(paras[0].getStart(), pic, False)
    pic.setName("Logo")

    tool_ctx = pinned_writer_tool_context(doc, ctx)
    read = get_tools().execute("get_content", tool_ctx, scope="full")
    assert read.get("status") == "ok", read
    assert 'id="Logo"><img style="height:0.7874in;width:1.1811in;" alt="" src=""/></div>' in read["content"], read["content"]

    first_para_html = read["content"].split("<p ", 1)[0]
    assert "Second paragraph" not in first_para_html, first_para_html
    edited = first_para_html.replace("world", "earth")
    assert edited != first_para_html, first_para_html

    wrote = get_tools().execute(
        "apply_content",
        tool_ctx,
        target="search",
        old_content="Hello world paragraph",
        content=edited,
    )
    assert wrote.get("status") == "ok", wrote
    assert doc.getTextFrames().getElementNames() == (), doc.getTextFrames().getElementNames()
    assert doc.getGraphicObjects().getElementNames() == ("Logo",), doc.getGraphicObjects().getElementNames()
    assert body_texts(doc.getText()) == ["Hello earth paragraph", "Second paragraph"], body_texts(doc.getText())


_BROKEN_LINK_FODT = """\
<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
  xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
  xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
  xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
  xmlns:xlink="http://www.w3.org/1999/xlink"
  office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.text">
  <office:body><office:text>
    <text:p><draw:frame draw:name="Logo" text:anchor-type="paragraph" svg:width="3cm" svg:height="2cm"><draw:image xlink:href="file:///nonexistent/missing-logo.png" xlink:type="simple" xlink:show="embed" xlink:actuate="onLoad"/></draw:frame>Hello world paragraph</text:p>
    <text:p>Second paragraph</text:p>
  </office:text></office:body>
</office:document>
"""


@native_test
def test_search_edit_with_missing_linked_picture_file_uno(ctx: Any) -> None:
    """Editing a paragraph carrying a broken linked picture keeps the picture and link with no extra frame."""
    doc = None
    with with_temp_buffer(_BROKEN_LINK_FODT, ext=FODT_EXTENSION) as (_path, url):
        doc = get_desktop(ctx).loadComponentFromURL(
            url, "_blank", 0, (create_property_value("Hidden", True),)
        )
    assert doc is not None
    try:
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="full")
        assert read.get("status") == "ok", read
        cut = read["content"].rfind("<p", 0, read["content"].index("Second paragraph"))
        first_para_html = read["content"][:cut]
        edited = first_para_html.replace("world", "earth")
        assert edited != first_para_html, first_para_html

        wrote = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="search",
            old_content="Hello world paragraph",
            content=edited,
        )
        assert wrote.get("status") == "ok", wrote
        assert doc.getTextFrames().getElementNames() == (), doc.getTextFrames().getElementNames()
        assert doc.getGraphicObjects().getElementNames() == ("Logo",), doc.getGraphicObjects().getElementNames()
        assert body_texts(doc.getText()) == ["Hello earth paragraph", "Second paragraph"], body_texts(doc.getText())
        saved_fodt = _read_filter_text(doc, FLAT_ODF_FILTER, ext=FODT_EXTENSION)
        assert saved_fodt.count("missing-logo.png") == 1, saved_fodt
    finally:
        TestingFactory.close_doc(doc)


@native_test
@with_native_doc("writer", reuse=False)
def test_header_edit_with_titled_no_image_picture_keeps_picture_uno(ctx: Any, doc: Any) -> None:
    """Editing a header carrying a titled picture with no image keeps the picture and drops no alt text into text."""
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    header_text = page_style.getPropertyValue("HeaderText")
    header_text.setString("Acme Inc header")
    cur = header_text.createTextCursor()
    cur.gotoStart(False)
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("AnchorType", AS_CHARACTER)
    pic.setSize(Size(2000, 1000))
    header_text.insertTextContent(cur, pic, False)
    pic.setName("Logo")
    pic.setPropertyValue("Title", "Acme logo")

    tool_ctx = pinned_writer_tool_context(doc, ctx)
    read = get_tools().execute("page_get_header_footer_text", tool_ctx, region="header")
    assert read.get("status") == "ok", read
    edited = read["content"].replace("header", "banner")
    assert edited != read["content"], read["content"]

    wrote = get_tools().execute("page_set_header_footer_text", tool_ctx, region="header", content=edited)
    assert wrote.get("status") == "ok", wrote
    assert doc.getTextFrames().getElementNames() == (), doc.getTextFrames().getElementNames()
    assert doc.getGraphicObjects().getElementNames() == ("Logo",), doc.getGraphicObjects().getElementNames()
    size = doc.getGraphicObjects().getByName("Logo").getSize()
    assert (size.Width, size.Height) == (2000, 1000), (size.Width, size.Height)
    assert header_text.getString() == "Acme Inc banner", repr(header_text.getString())


_TEXTBOX_LINKED_PIC_FODT = """\
<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
  xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
  xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
  xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
  xmlns:xlink="http://www.w3.org/1999/xlink"
  office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.text">
  <office:body><office:text>
    <text:p><draw:frame draw:name="Box" text:anchor-type="paragraph" svg:width="4cm" svg:height="3cm"><draw:text-box><text:p><draw:frame draw:name="Logo" text:anchor-type="as-char" svg:width="2cm" svg:height="1cm"><draw:image xlink:href="file:///nonexistent/missing-logo.png" xlink:type="simple" xlink:show="embed" xlink:actuate="onLoad"/></draw:frame>Caption</text:p></draw:text-box></draw:frame>Hello world paragraph</text:p>
    <text:p>Second paragraph</text:p>
  </office:text></office:body>
</office:document>
"""


@native_test
def test_search_edit_outside_textbox_with_linked_picture_and_include_images_uno(ctx: Any) -> None:
    """Editing outside an untouched text box holding a linked picture read with include_images=true does not duplicate the box."""
    with with_temp_buffer(_TEXTBOX_LINKED_PIC_FODT, ext=FODT_EXTENSION) as (_path, url):
        doc = get_desktop(ctx).loadComponentFromURL(
            url, "_blank", 0, (create_property_value("Hidden", True),)
        )
    assert doc is not None
    try:
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="full", include_images=True)
        assert read.get("status") == "ok", read
        cut = read["content"].rfind("<p", 0, read["content"].index("Second paragraph"))
        first_para_html = read["content"][:cut]
        edited = first_para_html.replace("world", "earth")
        assert edited != first_para_html, first_para_html

        wrote = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="search",
            old_content="Hello world paragraph",
            content=edited,
        )
        assert wrote.get("status") == "ok", wrote
        assert doc.getTextFrames().getElementNames() == ("Box",), doc.getTextFrames().getElementNames()
        assert doc.getGraphicObjects().getElementNames() == ("Logo",), doc.getGraphicObjects().getElementNames()
        assert body_texts(doc.getText()) == ["Hello earth paragraph", "Second paragraph"], body_texts(doc.getText())
    finally:
        TestingFactory.close_doc(doc)


@native_test
def test_search_edit_adding_linked_img_beside_default_read_textbox_uno(ctx: Any) -> None:
    """Adding a linked <img> outside a default-read text box does not duplicate the untouched box."""
    with with_temp_buffer(_TEXTBOX_LINKED_PIC_FODT, ext=FODT_EXTENSION) as (_path, url):
        doc = get_desktop(ctx).loadComponentFromURL(
            url, "_blank", 0, (create_property_value("Hidden", True),)
        )
    assert doc is not None
    try:
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="full")
        assert read.get("status") == "ok", read
        cut = read["content"].rfind("<p", 0, read["content"].index("Second paragraph"))
        first_para_html = read["content"][:cut]
        edited = first_para_html.replace(
            "world",
            '<img alt="x" src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="/> earth',
        )
        assert edited != first_para_html, first_para_html

        wrote = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="search",
            old_content="Hello world paragraph",
            content=edited,
        )
        assert wrote.get("status") == "ok", wrote
        assert doc.getTextFrames().getElementNames() == ("Box",), doc.getTextFrames().getElementNames()
        assert "Logo" in doc.getGraphicObjects().getElementNames(), doc.getGraphicObjects().getElementNames()
        texts = body_texts(doc.getText())
        assert len(texts) == 2 and "earth paragraph" in texts[0] and texts[1] == "Second paragraph", texts
    finally:
        TestingFactory.close_doc(doc)


_TEXTBOX_EMBEDDED_PIC_AND_CAPTION_FODT = """\
<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
  xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
  xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
  xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
  office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.text">
  <office:body><office:text>
    <text:p><draw:frame draw:name="Box" text:anchor-type="paragraph" svg:width="4cm" svg:height="3cm"><draw:text-box><text:p><draw:frame draw:name="Logo" text:anchor-type="as-char" svg:width="2cm" svg:height="1cm"><draw:image><office:binary-data>iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==</office:binary-data></draw:image></draw:frame></text:p><text:p>Our logo</text:p></draw:text-box></draw:frame>Hello world paragraph</text:p>
    <text:p>Second paragraph</text:p>
  </office:text></office:body>
</office:document>
"""


@native_test
def test_search_edit_outside_textbox_with_embedded_picture_and_caption_uno(ctx: Any) -> None:
    """Default-read search edit outside an untouched text box holding an embedded picture and caption does not duplicate the box."""
    with with_temp_buffer(_TEXTBOX_EMBEDDED_PIC_AND_CAPTION_FODT, ext=FODT_EXTENSION) as (_path, url):
        doc = get_desktop(ctx).loadComponentFromURL(
            url, "_blank", 0, (create_property_value("Hidden", True),)
        )
    assert doc is not None
    try:
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="full")
        assert read.get("status") == "ok", read
        cut = read["content"].rfind("<p", 0, read["content"].index("Second paragraph"))
        first_para_html = read["content"][:cut]
        edited = first_para_html.replace("world", "earth")
        assert edited != first_para_html, first_para_html

        wrote = get_tools().execute(
            "apply_content",
            tool_ctx,
            target="search",
            old_content="Hello world paragraph",
            content=edited,
        )
        assert wrote.get("status") == "ok", wrote
        assert doc.getTextFrames().getElementNames() == ("Box",), doc.getTextFrames().getElementNames()
        assert doc.getGraphicObjects().getElementNames() == ("Logo",), doc.getGraphicObjects().getElementNames()
        assert body_texts(doc.getText()) == ["Hello earth paragraph", "Second paragraph"], body_texts(doc.getText())
    finally:
        TestingFactory.close_doc(doc)


def _frame_pictures(frame: Any) -> list[Any]:
    """Return ``TextGraphicObject`` instances anchored inside *frame* (including tables) in reading order."""
    pics: list[Any] = []

    def _walk(container_text: Any) -> None:
        for el in iter_elements(container_text.createEnumeration()):
            if supports_service(el, "com.sun.star.text.TextTable"):
                for cell_name in el.getCellNames():
                    _walk(el.getCellByName(cell_name))
                continue
            for portion in iter_elements(el.createEnumeration()):
                if portion.getPropertyValue("TextPortionType") != "Frame":
                    continue
                for obj in iter_elements(portion.createContentEnumeration("com.sun.star.text.TextContent")):
                    if supports_service(obj, "com.sun.star.text.TextGraphicObject"):
                        pics.append(obj)

    _walk(frame.getText())
    return pics


_TEXTBOX_TWO_PICS_FODT = """\
<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
  xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
  xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
  xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
  office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.text">
  <office:body><office:text>
    <text:p><draw:frame draw:name="Box" text:anchor-type="paragraph" svg:width="6cm" svg:height="3cm"><draw:text-box><text:p><draw:frame draw:name="PicA" text:anchor-type="as-char" svg:width="1cm" svg:height="1cm"><draw:image><office:binary-data>iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==</office:binary-data></draw:image></draw:frame><draw:frame draw:name="PicB" text:anchor-type="as-char" svg:width="1cm" svg:height="1cm"><draw:image><office:binary-data>iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==</office:binary-data></draw:image></draw:frame></text:p><text:p>Two pictures</text:p></draw:text-box></draw:frame>Body paragraph</text:p>
  </office:text></office:body>
</office:document>
"""


@native_test
def test_swap_two_pictures_inside_textbox_full_document_uno(ctx: Any) -> None:
    """Swapping two default-read picture wrappers inside a text box reorders them and keeps one box."""
    with with_temp_buffer(_TEXTBOX_TWO_PICS_FODT, ext=FODT_EXTENSION) as (_path, url):
        doc = get_desktop(ctx).loadComponentFromURL(
            url, "_blank", 0, (create_property_value("Hidden", True),)
        )
    assert doc is not None
    try:
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="full")
        assert read.get("status") == "ok", read
        html = read["content"]
        m_a = re.search(r'<span\b[^>]*\bid="PicA"[^>]*>.*?</span>', html, re.DOTALL)
        m_b = re.search(r'<span\b[^>]*\bid="PicB"[^>]*>.*?</span>', html, re.DOTALL)
        assert m_a is not None and m_b is not None and m_a.end() <= m_b.start(), html
        edited = html[:m_a.start()] + m_b.group(0) + html[m_a.end():m_b.start()] + m_a.group(0) + html[m_b.end():]

        with review_mode("off"):
            wrote = get_tools().execute("apply_content", tool_ctx, target="full_document", content=edited)
        assert wrote.get("status") == "ok", wrote

        frame_names = doc.getTextFrames().getElementNames()
        assert len(frame_names) == 1, frame_names
        frame = doc.getTextFrames().getByName(frame_names[0])
        pics = _frame_pictures(frame)
        assert [p.getName() for p in pics] == ["PicB", "PicA"], [p.getName() for p in pics]
    finally:
        TestingFactory.close_doc(doc)


def _check_recorded_textbox_caption_edit(
    ctx: Any,
    fodt: str,
    old_caption: str,
    new_caption: str,
    *,
    expected_link: str | None = None,
) -> None:
    """Verify recorded caption edit in a picture text box across Accept All and Reject All."""
    for action in ("accept", "reject"):
        with with_temp_buffer(fodt, ext=FODT_EXTENSION) as (_path, url):
            doc = get_desktop(ctx).loadComponentFromURL(
                url, "_blank", 0, (create_property_value("Hidden", True),)
            )
        assert doc is not None
        try:
            tool_ctx = pinned_writer_tool_context(doc, ctx)
            read = get_tools().execute("get_content", tool_ctx, scope="full")
            assert read.get("status") == "ok", read
            edited = read["content"].replace(old_caption, new_caption)
            assert edited != read["content"], read["content"]

            with review_mode("record"):
                wrote = get_tools().execute("apply_content", tool_ctx, target="full_document", content=edited)
            assert wrote.get("status") == "ok", wrote
            assert doc.getRedlines().hasElements(), "expected tracked changes to be recorded"

            if action == "accept":
                accept_all_changes(doc, ctx)
                frame_names = doc.getTextFrames().getElementNames()
                assert len(frame_names) == 1, frame_names
                frame = doc.getTextFrames().getByName(frame_names[0])
                pics = _frame_pictures(frame)
                assert len(pics) == 1, pics
                assert new_caption in frame.getText().getString(), repr(frame.getText().getString())
                if expected_link is not None:
                    saved_fodt = _read_filter_text(doc, FLAT_ODF_FILTER, ext=FODT_EXTENSION)
                    assert saved_fodt.count(expected_link) == 1, saved_fodt
            else:
                reject_all_changes(doc, ctx)
                assert doc.getTextFrames().hasByName("Box"), doc.getTextFrames().getElementNames()
                orig_box = doc.getTextFrames().getByName("Box")
                orig_pics = _frame_pictures(orig_box)
                assert [p.getName() for p in orig_pics] == ["Logo"], [p.getName() for p in orig_pics]
                assert old_caption in orig_box.getText().getString(), repr(orig_box.getText().getString())
        finally:
            TestingFactory.close_doc(doc)


@native_test
def test_recorded_caption_edit_in_textbox_with_linked_picture_uno(ctx: Any) -> None:
    """Recorded caption edit in a box with a linked picture keeps the picture and link on Accept All, and keeps the original on Reject All."""
    _check_recorded_textbox_caption_edit(
        ctx, _TEXTBOX_LINKED_PIC_FODT, "Caption", "Updated caption", expected_link="missing-logo.png",
    )


@native_test
def test_recorded_caption_edit_in_textbox_with_embedded_picture_uno(ctx: Any) -> None:
    """Recorded caption edit in a box with an embedded picture keeps the picture on Accept All and keeps the original on Reject All."""
    _check_recorded_textbox_caption_edit(
        ctx, _TEXTBOX_EMBEDDED_PIC_AND_CAPTION_FODT, "Our logo", "New logo",
    )


_TEXTBOX_TABLE_LINKED_PIC_FODT = """\
<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
  xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
  xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
  xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
  xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
  xmlns:xlink="http://www.w3.org/1999/xlink"
  office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.text">
  <office:body><office:text>
    <text:p><draw:frame draw:name="Box" text:anchor-type="paragraph" svg:width="5cm" svg:height="3cm"><draw:text-box><table:table table:name="BoxTbl"><table:table-column/><table:table-row><table:table-cell><text:p><draw:frame draw:name="Logo" text:anchor-type="as-char" svg:width="2cm" svg:height="1cm"><draw:image xlink:href="file:///nonexistent/missing-logo.png" xlink:type="simple" xlink:show="embed" xlink:actuate="onLoad"/></draw:frame>Cell</text:p></table:table-cell></table:table-row></table:table><text:p>Caption</text:p></draw:text-box></draw:frame>Hello world paragraph</text:p>
    <text:p>Second paragraph</text:p>
  </office:text></office:body>
</office:document>
"""


@native_test
def test_recorded_caption_edit_in_textbox_with_table_linked_picture_uno(ctx: Any) -> None:
    """Recorded caption edit in a box holding a table with a linked picture keeps the picture and link on Accept All, and keeps the original on Reject All."""
    _check_recorded_textbox_caption_edit(
        ctx, _TEXTBOX_TABLE_LINKED_PIC_FODT, "Caption", "Updated caption", expected_link="missing-logo.png",
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_draw_shapes_by_id_lists_header_shape_once_on_multipage_doc_uno(ctx: Any, doc: Any) -> None:
    """A header drawing shape on a 3-page doc resolves once to its real master instead of becoming ambiguous."""
    from plugin.writer.image_placeholders import _draw_shapes_by_id, _resolve_unique_id

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    page_style.setPropertyValue("HeaderIsShared", True)
    header_text = page_style.getPropertyValue("HeaderText")

    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    size = Size()
    size.Width, size.Height = 3000, 1000
    rect.setSize(size)
    rect.setPropertyValue("AnchorType", AT_PARAGRAPH)
    rect.setName("HeaderLogo")
    header_text.insertTextContent(header_text.getStart(), rect, False)
    rect.setString("ACME")

    body = doc.getText()
    cursor = body.createTextCursor()
    body.insertString(cursor, "Page 1", False)
    for num in (2, 3):
        body.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.setPropertyValue("BreakType", PAGE_BEFORE)
        body.insertString(cursor, f"Page {num}", False)

    doc.getCurrentController().getViewCursor().jumpToLastPage()
    assert doc.getDrawPage().getCount() == 3

    by_id = _draw_shapes_by_id(doc)
    matches = by_id["HeaderLogo"]
    assert len(matches) == 1, matches
    assert matches[0][0] == "HeaderLogo"
    assert uno_same(matches[0][1], rect)
    assert matches[0][1].getString() == "ACME"

    resolved = _resolve_unique_id("HeaderLogo", by_id, target_range=header_text, kind_label="shape")
    assert resolved is not None
    assert uno_same(resolved[1], rect)


def _extract_div_by_id(html: str, element_id: str) -> str:
    match = re.search(rf'<div\b[^>]*\bid="{re.escape(element_id)}"[^>]*>', html)
    assert match is not None, f"Missing wrapper for {element_id!r} in {html[:500]!r}"
    depth = 0
    for tag in re.finditer(r"<(/?)div\b[^>]*>", html[match.start():]):
        if tag.group(0).rstrip().endswith("/>"):
            continue
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return html[match.start():match.start() + tag.end()]
    raise AssertionError(f"Unclosed div wrapper for {element_id!r}")


@native_test
@with_native_doc("writer", reuse=False)
def test_apply_content_repeated_heading_cell_keeps_shape_uno(ctx: Any, doc: Any) -> None:
    """Rewriting a repeated table heading cell with its drawing-shape wrapper keeps the shape instead of turning it into a text frame."""
    row_count = 60
    table = insert_named_table(doc, "RepeatTbl", row_count, 1)
    table.setPropertyValue("RepeatHeadline", True)
    table.setPropertyValue("HeaderRowCount", 1)
    for idx in range(row_count):
        table.getCellByName(f"A{idx + 1}").setString(f"row {idx}.")

    cell = table.getCellByName("A1")
    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    size = Size()
    size.Width, size.Height = 2500, 900
    rect.setSize(size)
    rect.setPropertyValue("AnchorType", AT_PARAGRAPH)
    rect.setName("CellBox")
    cell.getText().insertTextContent(cell.getStart(), rect, False)
    rect.setString("BoxText")

    vc = doc.getCurrentController().getViewCursor()
    vc.jumpToLastPage()
    assert int(vc.getPage()) >= 2

    page = doc.getDrawPage()
    cellbox_before = [
        page.getByIndex(i) for i in range(page.getCount()) if page.getByIndex(i).getName() == "CellBox"
    ]
    assert len(cellbox_before) >= 2

    doc.RecordChanges = False
    tctx = pinned_writer_tool_context(doc, ctx)
    read = get_tools().execute("get_content", tctx, scope="full")
    wrapper = _extract_div_by_id(read["content"], "CellBox")

    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        old_content="row 0.",
        content=wrapper + "Changed",
    )
    assert wrote.get("status") == "ok", wrote

    cellbox_after = [
        page.getByIndex(i) for i in range(page.getCount()) if page.getByIndex(i).getName() == "CellBox"
    ]
    assert cellbox_after
    assert all(shape.getShapeType() != "FrameShape" for shape in cellbox_after)
    assert table.getCellByName("A1").getString() == "Changed"


def _clear_draw_page(doc: Any) -> None:
    for _pass in range(5):
        dp = doc.getDrawPage()
        if dp.getCount() == 0:
            break
        for idx in range(dp.getCount() - 1, -1, -1):
            dp.getByIndex(idx).dispose()


def _add_at_para_object(doc: Any, para: Any, kind: str, name: str = "") -> Any:
    text = doc.getText()
    if kind == "frame":
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
        frame.setSize(Size(3000, 1000))
        text.insertTextContent(para.getEnd(), frame, False)
        if name:
            frame.setName(name)
        frame.getText().setString("Box body")
        return frame
    if kind == "custom_tb":
        shp = doc.createInstance("com.sun.star.drawing.CustomShape")
        shp.setPropertyValue("AnchorType", AT_PARAGRAPH)
        shp.setSize(Size(3000, 1000))
        text.insertTextContent(para.getStart(), shp, False)
        shp.setPosition(Point(1000, 500))
        if name:
            shp.setName(name)
        shp.setPropertyValue("TextBox", True)
        shp.getPropertyValue("TextBoxContent").getText().setString("TB body")
        return shp
    if kind == "custom_plain":
        shp = doc.createInstance("com.sun.star.drawing.CustomShape")
        shp.setPropertyValue("AnchorType", AT_PARAGRAPH)
        shp.setSize(Size(3000, 1000))
        text.insertTextContent(para.getStart(), shp, False)
        shp.setPosition(Point(1000, 500))
        if name:
            shp.setName(name)
        shp.setString("Callout body")
        return shp
    shp = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shp.setPropertyValue("AnchorType", AT_PARAGRAPH)
    shp.setSize(Size(2500, 800))
    text.insertTextContent(para.getStart(), shp, False)
    shp.setPosition(Point(1200, 600))
    return shp


def _anchor_para_text(obj: Any) -> str:
    anchor = obj.getAnchor()
    cur = anchor.getText().createTextCursorByRange(anchor.getStart())
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    return str(cur.getString())


@native_test
@with_native_doc("writer", reuse=False)
def test_partial_search_replace_keeps_unshown_frames_and_shapes_uno(ctx: Any, doc: Any) -> None:
    """Partial multi-paragraph HTML and anchor search replaces keep uncarried AT_PARAGRAPH frames and shapes."""
    five = [("Standard", s) for s in ("Intro", "Mid1", "Mid2", "Mid3", "Tail")]
    tctx = pinned_writer_tool_context(doc, ctx)
    undo_mgr = doc.getUndoManager()

    # 1. Same-count multi-paragraph HTML search replace keeps frame, CustomShape TextBox,
    #    plain CustomShape, and unnamed RectangleShape on the paired paragraph (plus position, Undo, Redo).
    for kind, name in (
        ("frame", "Box1"),
        ("custom_tb", "TB1"),
        ("custom_plain", "Callout1"),
        ("rect_unnamed", ""),
    ):
        _clear_draw_page(doc)
        seed_styled_body(doc, five)
        paras = body_paragraphs(doc.getText())
        seeded = _add_at_para_object(doc, paras[2], kind, name)
        orig_pos = None if kind == "frame" else (seeded.getPosition().X, seeded.getPosition().Y)

        wrote = get_tools().execute(
            "apply_content",
            tctx,
            target="search",
            old_content="Mid1\nMid2\nMid3",
            content="<p>New1</p><p>New2</p><p>New3</p>",
        )
        assert wrote.get("status") == "ok", (kind, wrote)
        assert body_texts(doc.getText()) == ["Intro", "New1", "New2", "New3", "Tail"]
        dp = doc.getDrawPage()
        assert dp.getCount() == 1, (kind, dp.getCount())
        kept = dp.getByIndex(0)
        assert _anchor_para_text(kept) == "New2", (kind, _anchor_para_text(kept))
        if orig_pos is not None:
            assert (kept.getPosition().X, kept.getPosition().Y) == orig_pos, (kind, kept.getPosition(), orig_pos)
        if kind == "frame":
            assert doc.getTextFrames().getByName("Box1").getText().getString() == "Box body"
        elif kind == "custom_tb":
            assert kept.getPropertyValue("TextBoxContent").getText().getString() == "TB body"
        elif kind == "custom_plain":
            assert kept.getString() == "Callout body"

        undo_mgr.undo()
        assert body_texts(doc.getText()) == ["Intro", "Mid1", "Mid2", "Mid3", "Tail"]
        assert doc.getDrawPage().getCount() == 1
        assert _anchor_para_text(doc.getDrawPage().getByIndex(0)) == "Mid2"

        undo_mgr.redo()
        assert body_texts(doc.getText()) == ["Intro", "New1", "New2", "New3", "Tail"]
        assert doc.getDrawPage().getCount() == 1
        assert _anchor_para_text(doc.getDrawPage().getByIndex(0)) == "New2"

    # 2. One-axis aligned shape (horizontally centred, manually offset vertically) keeps both HoriOrient and Y.
    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    centred = _add_at_para_object(doc, body_paragraphs(doc.getText())[2], "custom_plain", "CentredCallout")
    centred.setPropertyValue("HoriOrient", 2)
    orig_y = centred.getPosition().Y
    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        old_content="Mid1\nMid2\nMid3",
        content="<p>New1</p><p>New2</p><p>New3</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert doc.getDrawPage().getCount() == 1
    kept_centred = doc.getDrawPage().getByIndex(0)
    assert _anchor_para_text(kept_centred) == "New2"
    assert kept_centred.getPropertyValue("HoriOrient") == 2
    assert kept_centred.getPosition().Y == orig_y, (kept_centred.getPosition().Y, orig_y)


@native_test
@with_native_doc("writer", reuse=False)
def test_partial_search_replace_anchor_inline_drift_and_edited_wrapper_uno(ctx: Any, doc: Any) -> None:
    """Anchor, inline, partial-edge drift, and edited-wrapper partial search replaces keep frames and shapes cleanly."""
    five = [("Standard", s) for s in ("Intro", "Mid1", "Mid2", "Mid3", "Tail")]
    tctx = pinned_writer_tool_context(doc, ctx)
    undo_mgr = doc.getUndoManager()

    # 1. Anchor range replace to fewer blocks keeps CustomShape TextBox on the first written paragraph.
    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    _add_at_para_object(doc, body_paragraphs(doc.getText())[2], "custom_tb", "TBAnchor")
    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        start_anchor="Mid1",
        end_anchor="Mid3",
        content="<p>Only</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["Intro", "Only", "Tail"]
    assert doc.getDrawPage().getCount() == 1
    assert _anchor_para_text(doc.getDrawPage().getByIndex(0)) == "Only"

    # 3. Inline HTML search replace across multiple paragraphs keeps the frame on the merged paragraph.
    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    _add_at_para_object(doc, body_paragraphs(doc.getText())[2], "frame", "InlineBox")
    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        old_content="Mid1\nMid2\nMid3",
        content="<b>Combined</b>",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["Intro", "Combined", "Tail"]
    assert doc.getTextFrames().getElementNames() == ("InlineBox",)
    assert _anchor_para_text(doc.getTextFrames().getByName("InlineBox")) == "Combined"

    # 4. Partial-edge HTML search replace re-anchors a drifted AT_PARAGRAPH CustomShape (plain and
    #    TextBox) onto the last block, keeping its position and text across Undo, Redo, and Undo.
    for kind, name in (("custom_plain", "EdgeCallout"), ("custom_tb", "EdgeTB")):
        _clear_draw_page(doc)
        seed_styled_body(doc, five)
        seeded = _add_at_para_object(doc, body_paragraphs(doc.getText())[3], kind, name)
        orig_pos = (seeded.getPosition().X, seeded.getPosition().Y)
        wrote = get_tools().execute(
            "apply_content",
            tctx,
            target="search",
            old_content="id1\nMid2\nMi",
            content="<p>ID1</p><p>NEW2</p><p>MI</p>",
        )
        assert wrote.get("status") == "ok", (kind, wrote)
        assert body_texts(doc.getText()) == ["Intro", "MID1", "NEW2", "MId3", "Tail"]
        assert doc.getDrawPage().getCount() == 1
        kept = doc.getDrawPage().getByIndex(0)
        assert _anchor_para_text(kept) == "MId3", (kind, _anchor_para_text(kept))
        assert (kept.getPosition().X, kept.getPosition().Y) == orig_pos, (kind, kept.getPosition(), orig_pos)
        if kind == "custom_tb":
            assert kept.getPropertyValue("TextBoxContent").getText().getString() == "TB body"
        undo_mgr.undo()
        assert body_texts(doc.getText()) == ["Intro", "Mid1", "Mid2", "Mid3", "Tail"]
        assert doc.getDrawPage().getCount() == 1
        kept = doc.getDrawPage().getByIndex(0)
        assert _anchor_para_text(kept) == "Mid3", (kind, _anchor_para_text(kept))
        if kind == "custom_tb":
            assert kept.getPropertyValue("TextBoxContent").getText().getString() == "TB body"
        undo_mgr.redo()
        assert body_texts(doc.getText()) == ["Intro", "MID1", "NEW2", "MId3", "Tail"]
        assert doc.getDrawPage().getCount() == 1
        kept = doc.getDrawPage().getByIndex(0)
        assert _anchor_para_text(kept) == "MId3", (kind, _anchor_para_text(kept))
        assert (kept.getPosition().X, kept.getPosition().Y) == orig_pos, (kind, kept.getPosition(), orig_pos)
        if kind == "custom_tb":
            assert kept.getPropertyValue("TextBoxContent").getText().getString() == "TB body"
        undo_mgr.undo()
        assert body_texts(doc.getText()) == ["Intro", "Mid1", "Mid2", "Mid3", "Tail"]
        assert doc.getDrawPage().getCount() == 1
        kept = doc.getDrawPage().getByIndex(0)
        assert _anchor_para_text(kept) == "Mid3", (kind, _anchor_para_text(kept))
        if kind == "custom_tb":
            assert kept.getPropertyValue("TextBoxContent").getText().getString() == "TB body"

    # 5. Partial multi-paragraph HTML search replace carrying an edited frame wrapper leaves one updated frame.
    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    _add_at_para_object(doc, body_paragraphs(doc.getText())[2], "frame", "EditBox")
    full_read = get_tools().execute("get_content", tctx, scope="full")
    assert full_read.get("status") == "ok", full_read
    html = full_read["content"]
    start_cut = html.index("<p", html.index("Intro"))
    end_cut = html.index("Tail")
    end_cut = html.rfind("<p", 0, end_cut)
    mid_slice = html[start_cut:end_cut].replace("Box body", "Box EDITED").replace("Mid2", "New2")
    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        old_content="Mid1\nMid2\nMid3",
        content=mid_slice,
    )
    assert wrote.get("status") == "ok", wrote
    names = doc.getTextFrames().getElementNames()
    assert len(names) == 1, names
    assert doc.getTextFrames().getByName(names[0]).getText().getString() == "Box EDITED"


@native_test
@with_native_doc("writer", reuse=False)
def test_partial_search_replace_drifted_shape_keeps_connector_and_z_order_uno(ctx: Any, doc: Any) -> None:
    """Moving a drifted AT_PARAGRAPH shape via TextRange keeps glued connectors and draw-page z-order."""
    five = [("Standard", s) for s in ("Intro", "Mid1", "Mid2", "Mid3", "Tail")]
    tctx = pinned_writer_tool_context(doc, ctx)
    undo_mgr = doc.getUndoManager()

    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    paras = body_paragraphs(doc.getText())
    shape_a = _add_at_para_object(doc, paras[3], "custom_plain", "ShapeA")
    shape_b = _add_at_para_object(doc, paras[4], "custom_plain", "ShapeB")
    conn = doc.createInstance("com.sun.star.drawing.ConnectorShape")
    conn.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[0].getStart(), conn, False)
    conn.setPropertyValue("StartShape", shape_a)
    conn.setPropertyValue("EndShape", shape_b)

    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        old_content="id1\nMid2\nMi",
        content="<p>ID1</p><p>NEW2</p><p>MI</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["Intro", "MID1", "NEW2", "MId3", "Tail"]
    assert _anchor_para_text(shape_a) == "MId3"
    assert uno_same(conn.getPropertyValue("StartShape"), shape_a) is True
    assert uno_same(conn.getPropertyValue("EndShape"), shape_b) is True
    dp = doc.getDrawPage()
    assert dp.getCount() == 3
    idx_a = next(i for i in range(dp.getCount()) if uno_same(dp.getByIndex(i), shape_a) is True)
    idx_b = next(i for i in range(dp.getCount()) if uno_same(dp.getByIndex(i), shape_b) is True)
    assert idx_a < idx_b, (idx_a, idx_b)

    undo_mgr.undo()
    assert body_texts(doc.getText()) == ["Intro", "Mid1", "Mid2", "Mid3", "Tail"]
    assert _anchor_para_text(shape_a) == "Mid3"
    assert uno_same(conn.getPropertyValue("StartShape"), shape_a) is True


@native_test
@with_native_doc("writer", reuse=False)
def test_partial_plain_search_shrink_and_empty_keep_frames_and_shapes_uno(ctx: Any, doc: Any) -> None:
    """Partial plain-text search shrinks and empty deletes keep AT_PARAGRAPH frames and shapes without dragging untouched ones."""
    five = [("Standard", s) for s in ("Intro", "Mid1", "Mid2", "Mid3", "Tail")]
    tctx = pinned_writer_tool_context(doc, ctx)
    undo_mgr = doc.getUndoManager()

    # 1. Deleting middle paragraph keeps its frame on Mid1 while leaving Mid3's shape on Mid3.
    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    paras = body_paragraphs(doc.getText())
    _add_at_para_object(doc, paras[2], "frame", "MidBox")
    _add_at_para_object(doc, paras[3], "custom_plain", "StayShape")
    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        old_content="Mid1\nMid2\nMid3",
        content="Mid1\nMid3",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["Intro", "Mid1", "Mid3", "Tail"]
    dp = doc.getDrawPage()
    by_name = {shape_name(dp.getByIndex(i)): _anchor_para_text(dp.getByIndex(i)) for i in range(dp.getCount())}
    assert by_name == {"MidBox": "Mid1", "StayShape": "Mid3"}, by_name
    undo_mgr.undo()
    assert body_texts(doc.getText()) == ["Intro", "Mid1", "Mid2", "Mid3", "Tail"]
    dp = doc.getDrawPage()
    by_name = {shape_name(dp.getByIndex(i)): _anchor_para_text(dp.getByIndex(i)) for i in range(dp.getCount())}
    assert by_name == {"MidBox": "Mid2", "StayShape": "Mid3"}, by_name

    # 2. Deleting leading paragraph in the match keeps its shape on Mid2.
    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    _add_at_para_object(doc, body_paragraphs(doc.getText())[1], "custom_tb", "LeadTB")
    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        old_content="Mid1\nMid2\nMid3",
        content="Mid2\nMid3",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["Intro", "Mid2", "Mid3", "Tail"]
    assert doc.getDrawPage().getCount() == 1
    assert _anchor_para_text(doc.getDrawPage().getByIndex(0)) == "Mid2"

    # 3. Partial empty plain-text delete keeps the frame on the surviving paragraph.
    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    _add_at_para_object(doc, body_paragraphs(doc.getText())[2], "frame", "EmptyBox")
    wrote = get_tools().execute(
        "apply_content",
        tctx,
        target="search",
        old_content="Mid1\nMid2\nMid3",
        content="",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["Intro", "", "Tail"]
    assert doc.getTextFrames().getElementNames() == ("EmptyBox",)
    undo_mgr.undo()
    assert body_texts(doc.getText()) == ["Intro", "Mid1", "Mid2", "Mid3", "Tail"]
    assert doc.getTextFrames().getElementNames() == ("EmptyBox",)


@native_test
@with_native_doc("writer", reuse=False)
def test_selection_and_recorded_search_keep_at_para_custom_shape_uno(ctx: Any, doc: Any) -> None:
    """Selection writes and recorded search replaces keep AT_PARAGRAPH CustomShapes across Accept and Reject."""
    five = [("Standard", s) for s in ("Intro", "Mid1", "Mid2", "Mid3", "Tail")]

    # 1. Multi-paragraph selection write keeps CustomShape TextBox and its manual position.
    _clear_draw_page(doc)
    seed_styled_body(doc, five)
    seeded = _add_at_para_object(doc, body_paragraphs(doc.getText())[2], "custom_tb", "SelTB")
    orig_pos = (seeded.getPosition().X, seeded.getPosition().Y)
    _select(doc, 1, 0, 3, len("Mid3"))
    wrote = get_tools().execute(
        "apply_content",
        pinned_writer_tool_context(doc, ctx),
        target="selection",
        content="<p>New1</p><p>New2</p><p>New3</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert doc.getDrawPage().getCount() == 1
    kept = doc.getDrawPage().getByIndex(0)
    assert _anchor_para_text(kept) == "New2"
    assert (kept.getPosition().X, kept.getPosition().Y) == orig_pos
    # Capturing and pasting a drawing shape must leave text selection mode usable afterwards.
    post_sel = doc.getCurrentController().getSelection()
    assert post_sel.supportsService("com.sun.star.text.TextRanges"), post_sel.getImplementationName()
    _select(doc, 4, 0, 4, len("Tail"))
    tail_sel = doc.getCurrentController().getSelection()
    assert tail_sel.supportsService("com.sun.star.text.TextRanges"), tail_sel.getImplementationName()
    assert tail_sel.getByIndex(0).getString() == "Tail"

    # 2. Recorded search replace over an AT_PARAGRAPH CustomShape keeps it on Accept All and restores on Reject All.
    for action in ("accept", "reject"):
        _clear_draw_page(doc)
        doc.setPropertyValue("RecordChanges", False)
        seed_styled_body(doc, five)
        _add_at_para_object(doc, body_paragraphs(doc.getText())[2], "custom_tb", "RecTB")
        doc.setPropertyValue("RecordChanges", True)
        _select(doc, 4, 0, 4, len("Tail"))
        try:
            wrote = get_tools().execute(
                "apply_content",
                pinned_writer_tool_context(doc, ctx),
                target="search",
                old_content="Mid1\nMid2\nMid3",
                content="<p>New1</p><p>New2</p><p>New3</p>",
            )
            assert wrote.get("status") == "ok", (action, wrote)
            rec_sel = doc.getCurrentController().getSelection()
            assert rec_sel.supportsService("com.sun.star.text.TextRanges"), (action, rec_sel.getImplementationName())
            assert rec_sel.getByIndex(0).getString() == "Tail", action
            if action == "accept":
                accept_all_changes(doc, ctx)
                assert body_texts(doc.getText()) == ["Intro", "New1", "New2", "New3", "Tail"]
                assert doc.getDrawPage().getCount() == 1
                assert _anchor_para_text(doc.getDrawPage().getByIndex(0)) == "New2"
            else:
                reject_all_changes(doc, ctx)
                assert body_texts(doc.getText()) == ["Intro", "Mid1", "Mid2", "Mid3", "Tail"]
                assert doc.getDrawPage().getCount() == 1
                assert _anchor_para_text(doc.getDrawPage().getByIndex(0)) == "Mid2"
        finally:
            doc.setPropertyValue("RecordChanges", False)
