# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for preserving unshown paragraph-anchored text frames across selection writes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from com.sun.star.awt import Size  # type: ignore
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_PARAGRAPH  # type: ignore

from plugin.app import get_tools
from plugin.doc.temp_files import with_temp_buffer
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, pinned_writer_tool_context, with_native_doc
from plugin.writer.html_export import FLAT_ODF_FILTER, FODT_EXTENSION, _read_filter_text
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


@native_test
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
