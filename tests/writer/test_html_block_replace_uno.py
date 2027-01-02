# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for ``plugin.writer.html_block_replace``."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import uno
from com.sun.star.awt import Size  # type: ignore
from com.sun.star.style.BreakType import PAGE_BEFORE  # type: ignore
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH  # type: ignore

from plugin.doc.text_helpers import iter_annotations, iter_elements, iter_portions
from plugin.framework.uno_context import enum_has_more, execute_dispatch
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, logo_32_path, native_writer_tool_context, with_native_doc
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from tests.writer import corpus_fixture
from tests.writer.doc_builders import (
    accept_all_changes,
    add_comment,
    add_range_bookmark,
    body_paragraphs,
    body_shape,
    body_texts,
    comment_paragraph,
    find_first,
    insert_form_field,
    insert_named_table,
    list_redline_types,
    reject_all_changes,
    reloaded_as,
    reset_body,
    review_mode,
    seed_styled_body,
)
from tests.writer.test_corpus_uno import _opened

_HOST_TEXT = "HOST commented target phrase and tail."
_EXPECTED_COMMENTS = [("Alice", "Point note", ""), ("Bob", "Range note", "target phrase")]


def _add_host_comments(doc: Any) -> None:
    point = find_first(doc, "commented")
    assert point is not None
    phrase = find_first(doc, "target phrase")
    assert phrase is not None
    add_comment(doc, point.getEnd(), "Alice", "Point note")
    add_comment(doc, phrase, "Bob", "Range note")


def _comment_snapshot(doc: Any) -> list[tuple[str, str, str]]:
    return sorted(
        (
            str(ann.getPropertyValue("Author")),
            str(ann.getPropertyValue("Content")),
            str(ann.getAnchor().getString()),
        )
        for ann in iter_annotations(doc)
    )


@native_test
def test_recorded_whole_paragraph_write_keeps_comments_on_last_new_paragraph_uno(ctx: Any) -> None:
    """Whole-paragraph recorded writes over comments land kept anchors on the last new paragraph and keep host layout."""
    heading_seed = [
        ("Standard", "Before paragraph."),
        ("Heading 2", _HOST_TEXT),
        ("Text body", "Closing paragraph."),
    ]
    for outcome in ("accept", "reject"):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            seed_styled_body(doc, heading_seed)
            _add_host_comments(doc)
            with review_mode("off"):
                doc.setPropertyValue("RecordChanges", True)
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content=_HOST_TEXT,
                    content="<p>New one.</p><p>New two.</p>",
                )
            assert res.get("status") == "ok", f"heading/{outcome}: {res}"
            if outcome == "accept":
                accept_all_changes(doc, ctx)
                assert body_shape(doc.getText()) == [
                    ("Standard", "Before paragraph."),
                    ("Text body", "New one."),
                    ("Text body", "New two."),
                    ("Text body", "Closing paragraph."),
                ]
                for author in ("Alice", "Bob"):
                    assert comment_paragraph(doc, author) == "New two.", author
            else:
                reject_all_changes(doc, ctx)
                assert body_shape(doc.getText()) == heading_seed
                assert _comment_snapshot(doc) == _EXPECTED_COMMENTS

    # keep_layout host: splitting at the predecessor's end copies its style/alignment, so
    # restore_paragraph_format puts the struck paragraph's style and direct ParaAdjust back.
    keep_layout_seed = [
        ("Heading 1", "Before heading."),
        ("Text body", _HOST_TEXT),
        ("Text body", "Closing paragraph."),
    ]
    revised = "HOST commented target phrase, revised."
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        seed_styled_body(doc, keep_layout_seed)
        body_paragraphs(doc.getText())[1].setPropertyValue("ParaAdjust", 3)  # CENTER
        saved_adjust = int(body_paragraphs(doc.getText())[1].getPropertyValue("ParaAdjust"))
        assert saved_adjust == 3
        _add_host_comments(doc)
        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content=_HOST_TEXT,
                content=f"<p>{revised}</p>",
            )
        assert res.get("status") == "ok", f"keep_layout: {res}"
        accept_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == [
            ("Heading 1", "Before heading."),
            ("Text body", revised),
            ("Text body", "Closing paragraph."),
        ]
        assert int(body_paragraphs(doc.getText())[1].getPropertyValue("ParaAdjust")) == saved_adjust
        for author in ("Alice", "Bob"):
            assert comment_paragraph(doc, author) == revised, author


def _anchored_object_paragraphs(doc: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for para in body_paragraphs(doc.getText()):
        text = para.getString()
        for obj in iter_elements(para.createContentEnumeration("com.sun.star.text.TextContent")):
            out.append((str(obj.getName()), text))
    return sorted(out)


def _attach_paragraph_objects(doc: Any, para: Any) -> None:
    where = para.getEnd()
    text_obj = where.getText()

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(3000, 1000))
    text_obj.insertTextContent(where, frame, False)
    frame.setName("PredBox")
    frame.getText().setString("Frame body")

    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
    pic.setSize(Size(1000, 1000))
    text_obj.insertTextContent(where, pic, False)
    pic.setName("PredPic")

    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    shape.setSize(Size(1500, 1000))
    text_obj.insertTextContent(where, shape, False)
    shape.setName("PredShape")


@native_test(nightly=True)
def test_recorded_replace_keeps_objects_on_previous_paragraph_uno(ctx: Any) -> None:
    """Recorded block replace skips 'previous' when the preceding paragraph anchors AT_PARAGRAPH objects."""
    expected_objects = [("PredBox", "Pred"), ("PredPic", "Pred"), ("PredShape", "Pred")]
    cases = (
        (
            "following",
            [("Standard", "Pred"), ("Standard", "Target"), ("Standard", "End")],
            ["Pred", "Replaced", "End"],
            ["Pred", "Target", "End"],
        ),
        (
            "text",
            [("Standard", "Pred"), ("Standard", "Target")],
            ["Pred", "Replaced", ""],
            ["Pred", "Target"],
        ),
    )
    for label, seed, accept_texts, reject_texts in cases:
        for outcome in ("accept", "reject"):
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                seed_styled_body(doc, seed)
                paras = body_paragraphs(doc.getText())
                _attach_paragraph_objects(doc, paras[0])
                vc = doc.getCurrentController().getViewCursor()
                vc.gotoRange(paras[1].getStart(), False)
                vc.gotoRange(paras[1].getEnd(), True)
                with review_mode("off"):
                    doc.setPropertyValue("RecordChanges", True)
                    res = ApplyDocumentContent().execute(
                        native_writer_tool_context(doc, ctx),
                        target="selection",
                        content="<p>Replaced</p>",
                    )
                assert res.get("status") == "ok", f"{label}/{outcome}: {res}"

                with reloaded_as(ctx, doc, ".odt", "writer8") as reloaded:
                    if outcome == "accept":
                        accept_all_changes(reloaded, ctx)
                        expected_texts = accept_texts
                    else:
                        reject_all_changes(reloaded, ctx)
                        expected_texts = reject_texts
                    assert [p.getString() for p in body_paragraphs(reloaded.getText())] == expected_texts, (
                        label,
                        outcome,
                    )
                    assert _anchored_object_paragraphs(reloaded) == expected_objects, (label, outcome)


@native_test
def test_recorded_commented_replace_keeps_previous_shape_and_objects_uno(ctx: Any) -> None:
    """Recorded whole-paragraph write over comments keeps 'previous' shape, follower style, and predecessor objects."""
    seed = [
        ("Standard", "Before paragraph."),
        ("Heading 2", _HOST_TEXT),
        ("Text body", "Closing paragraph."),
    ]
    expected_objects = [
        ("PredBox", "Before paragraph."),
        ("PredPic", "Before paragraph."),
        ("PredShape", "Before paragraph."),
    ]
    for outcome in ("accept", "reject"):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            seed_styled_body(doc, seed)
            _attach_paragraph_objects(doc, body_paragraphs(doc.getText())[0])
            _add_host_comments(doc)
            with review_mode("off"):
                doc.setPropertyValue("RecordChanges", True)
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content=_HOST_TEXT,
                    content="<p>New one.</p><p>New two.</p>",
                )
            assert res.get("status") == "ok", f"{outcome}: {res}"

            with reloaded_as(ctx, doc, ".odt", "writer8") as reloaded:
                if outcome == "accept":
                    accept_all_changes(reloaded, ctx)
                    assert body_shape(reloaded.getText()) == [
                        ("Standard", "Before paragraph."),
                        ("Text body", "New one."),
                        ("Text body", "New two."),
                        ("Text body", "Closing paragraph."),
                    ], outcome
                    for author in ("Alice", "Bob"):
                        assert comment_paragraph(reloaded, author) == "New two.", author
                else:
                    reject_all_changes(reloaded, ctx)
                    assert body_shape(reloaded.getText()) == seed, outcome
                    assert _comment_snapshot(reloaded) == _EXPECTED_COMMENTS, outcome
                assert _anchored_object_paragraphs(reloaded) == expected_objects, outcome


@native_test(nightly=True)
def test_recorded_whole_paragraph_write_over_form_field_survives_odf_export_uno(ctx: Any) -> None:
    """Recorded whole-paragraph writes over FORMTEXT and checkbox fieldmarks survive ODF export and Accept/Reject."""
    cases = (
        ("formtext", "search"),
        ("checkbox", "selection"),
    )
    for kind, target in cases:
        for outcome in ("reject_all", "accept_all", "reject_one"):
            label = f"{kind}/{outcome}"
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                text = doc.getText()
                reset_body(doc, ctx, "Opening plain paragraph.", "Deliver the ", "Plain closing paragraph.")
                insert_form_field(doc, body_paragraphs(text)[1].getEnd(), kind)
                text.insertString(body_paragraphs(text)[1].getEnd(), " now.", False)

                before = body_texts(text)
                seeded_kinds = [
                    pkind for _portion, pkind in iter_portions(body_paragraphs(text)[1].createEnumeration())
                ]
                kwargs: dict[str, Any] = {"target": target, "content": "<p>New text.</p>"}
                if target == "search":
                    kwargs["old_content"] = "Deliver the Goods now."
                else:
                    mid = body_paragraphs(text)[1]
                    vc = doc.getCurrentController().getViewCursor()
                    vc.gotoRange(mid.getStart(), False)
                    vc.gotoRange(mid.getEnd(), True)

                with review_mode("off"):
                    doc.setPropertyValue("RecordChanges", True)
                    res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), **kwargs)
                assert res.get("status") == "ok", f"{label}: {res}"

                # Export the live document as ODT so SwXMLWriter::Write_ hides and re-shows redlines;
                # the reloaded copy is unused.
                with reloaded_as(ctx, doc, ".odt", "writer8"):
                    pass

                if outcome == "reject_all":
                    reject_all_changes(doc, ctx)
                    assert body_texts(text) == before, label
                    restored_kinds = [
                        pkind for _portion, pkind in iter_portions(body_paragraphs(text)[1].createEnumeration())
                    ]
                    assert restored_kinds == seeded_kinds, label
                elif outcome == "accept_all":
                    accept_all_changes(doc, ctx)
                    assert body_texts(text) == [before[0], "New text.", before[2]], label
                else:
                    controller = doc.getCurrentController()
                    vc = controller.getViewCursor()
                    new_para = next(p for p in body_paragraphs(text) if p.getString() == "New text.")
                    vc.gotoRange(new_para.getStart(), False)
                    vc.goRight(2, False)
                    execute_dispatch(ctx, controller, ".uno:RejectTrackedChange")
                    remaining = list_redline_types(doc)
                    assert set(remaining) == {"Delete"}, (label, remaining)
                    assert body_texts(text) == before, label


@native_test(nightly=True)
def test_recorded_commented_write_keeps_follower_style_uno(ctx: Any) -> None:
    """Recorded whole-paragraph writes over comments avoid 'following' so the next paragraph keeps its style and formatting."""
    host = ("Heading 2", _HOST_TEXT)
    follower = ("Standard", "Closing paragraph.")
    before_para = ("Standard", "Before paragraph.")
    cases = (
        (
            "first",
            [host, follower],
            "<p>New one.</p>",
            [("Text body", "New one."), ("Heading 2", ""), follower],
            "",
            False,
        ),
        (
            "table",
            [before_para, host, follower],
            "<p>New one.</p><table><tr><td>Cell</td></tr></table>",
            [before_para, ("Text body", "New one."), ("TABLE", ""), ("Heading 2", ""), follower],
            "",
            False,
        ),
        (
            "bookmark",
            [before_para, host, follower],
            "<p>New one.</p>",
            [before_para, ("Text body", "New one."), follower],
            "New one.",
            True,
        ),
    )

    def _follower_fmt(text: Any) -> tuple[str, int]:
        last = body_paragraphs(text)[-1]
        assert last.getString() == follower[1]
        return str(last.getPropertyValue("ParaStyleName")), int(last.getPropertyValue("ParaAdjust"))

    for label, seed, content, accept_shape, comment_text, with_bookmark in cases:
        for outcome in ("accept", "reject"):
            tag = f"{label}/{outcome}"
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                text = doc.getText()
                seed_styled_body(doc, seed)
                paras = body_paragraphs(text)
                paras[-1].setPropertyValue("ParaAdjust", 3)  # CENTER
                assert _follower_fmt(text) == ("Standard", 3), tag
                _add_host_comments(doc)
                if with_bookmark:
                    host_para = paras[-2]
                    add_range_bookmark(doc, text, host_para.getStart(), host_para.getEnd(), "Clause")

                with review_mode("off"):
                    doc.setPropertyValue("RecordChanges", True)
                    res = ApplyDocumentContent().execute(
                        native_writer_tool_context(doc, ctx),
                        target="search",
                        old_content=_HOST_TEXT,
                        content=content,
                    )
                assert res.get("status") == "ok", f"{tag}: {res}"
                assert _follower_fmt(text) == ("Standard", 3), f"{tag}/pending"

                if outcome == "accept":
                    accept_all_changes(doc, ctx)
                    assert body_shape(text) == accept_shape, tag
                    assert _follower_fmt(text) == ("Standard", 3), tag
                    for author in ("Alice", "Bob"):
                        assert comment_paragraph(doc, author) == comment_text, (tag, author)
                    if with_bookmark:
                        assert str(doc.getBookmarks().getByName("Clause").getAnchor().getString()) == "New one.", tag
                else:
                    reject_all_changes(doc, ctx)
                    assert body_shape(text) == seed, tag
                    assert _follower_fmt(text) == ("Standard", 3), tag
                    assert _comment_snapshot(doc) == _EXPECTED_COMMENTS, tag


# Pred is not the document's first paragraph, so its rewrite takes plain "previous" and the
# inserted paragraph is what Target follows. Target's range bookmark then blocks plain "previous".
_OWN_INSERTION_BOOKMARK_SEED = [
    ("Standard", "Lead"),
    ("Standard", "Pred"),
    ("Heading 1", "Target"),
    ("Standard", "See: "),
]
_OWN_INSERTION_BOOKMARK = "_RefTarget"
# com.sun.star.text.ReferenceFieldSource.BOOKMARK / ReferenceFieldPart.TEXT
_REF_SOURCE_BOOKMARK = 2
_REF_PART_TEXT = 2


def _add_bookmark_ref(doc: Any, target_text: Any, pos: Any, name: str) -> None:
    """Insert a GetReference field for bookmark *name* at *pos*."""
    field = doc.createInstance("com.sun.star.text.TextField.GetReference")
    field.setPropertyValue("ReferenceFieldSource", _REF_SOURCE_BOOKMARK)
    field.setPropertyValue("ReferenceFieldPart", _REF_PART_TEXT)
    field.setPropertyValue("SourceName", name)
    target_text.insertTextContent(pos, field, False)


def _record_bookmarked_rewrite_after_own_insertion(ctx: Any, doc: Any) -> None:
    """Record a review-Off rewrite of Pred, then of the bookmarked Target heading."""
    text = doc.getText()
    seed_styled_body(doc, _OWN_INSERTION_BOOKMARK_SEED)
    paras = body_paragraphs(text)
    add_range_bookmark(doc, text, paras[2].getStart(), paras[2].getEnd(), _OWN_INSERTION_BOOKMARK)
    _add_bookmark_ref(doc, text, text.createTextCursorByRange(paras[3].getEnd()), _OWN_INSERTION_BOOKMARK)
    doc.getTextFields().refresh()
    anchors = [(para.getStart(), para.getEnd()) for para in paras]
    doc.setPropertyValue("RecordChanges", True)
    with review_mode("off"):
        for idx, replacement in ((1, "<p>Pred new</p>"), (2, "<h1>Target new</h1>")):
            cur = text.createTextCursorByRange(anchors[idx][0])
            cur.gotoRange(anchors[idx][1], True)
            doc.getCurrentController().select(cur)
            wrote = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx),
                target="selection",
                content=replacement,
            )
            assert wrote.get("status") == "ok", wrote


def _assert_rejected_paragraphs_stay_separate(doc: Any, label: str) -> None:
    """Reject All restored Lead, Pred, and Target as separate paragraphs."""
    shape = body_shape(doc.getText())
    assert [style for style, _text in shape] == ["Standard", "Standard", "Heading 1", "Standard"], (label, shape)
    assert [text for _style, text in shape][:3] == ["Lead", "Pred", "Target"], (label, shape)
    assert shape[3][1].startswith("See:"), (label, shape)


def _assert_bookmark_on_new_heading(doc: Any, label: str) -> None:
    """Accept All left the bookmark on the new heading and the reference shows that heading."""
    doc.getTextFields().refresh()
    text = doc.getText()
    texts = body_texts(text)
    assert texts == ["Lead", "Pred new", "Target new", "See: Target new"], (label, texts)
    target = body_paragraphs(text)[2]
    anchor = doc.getBookmarks().getByName(_OWN_INSERTION_BOOKMARK).getAnchor()
    assert anchor.getString() == "Target new", (label, anchor.getString())
    assert text.compareRegionStarts(anchor.getStart(), target.getStart()) == 0, (label, anchor.getString())
    assert text.compareRegionEnds(anchor.getEnd(), target.getEnd()) == 0, (label, anchor.getString())


def _resolve_bookmarked_rewrite(ctx: Any, doc: Any, label: str) -> None:
    if label.startswith("accept"):
        accept_all_changes(doc, ctx)
        _assert_bookmark_on_new_heading(doc, label)
    else:
        reject_all_changes(doc, ctx)
        _assert_rejected_paragraphs_stay_separate(doc, label)


@native_test(nightly=True)
def test_recorded_rewrite_after_own_insertion_keeps_range_bookmark_uno(ctx: Any) -> None:
    """A heading rewritten after an own insertion keeps its break, bookmark, and reference.

    Reject All restores the original paragraphs with no join. Accept All, including after an
    ODT reload, leaves the range bookmark on the new heading so the GetReference field resolves.
    """
    for label, reload in (("reject", False), ("accept", False), ("reject-odt", True), ("accept-odt", True)):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            _record_bookmarked_rewrite_after_own_insertion(ctx, doc)
            if reload:
                with reloaded_as(ctx, doc, ".odt", "writer8") as reloaded:
                    _resolve_bookmarked_rewrite(ctx, reloaded, label)
            else:
                _resolve_bookmarked_rewrite(ctx, doc, label)


@native_test(nightly=True)
def test_unstyled_blocks_keep_the_old_paragraph_style_uno(ctx: Any) -> None:
    """A ``<p>`` that names no style keeps the replaced paragraph's style; ``get_content`` names none in a cell."""
    old = "Old words here"
    cases = (
        ("cell", "Caption", "<p>New one.</p>", ["Caption"]),
        ("cell", "Standard", "<p>New <b>one</b>.</p><p>New two.</p>", ["Standard", "Standard"]),
        ("cell", "Standard", "<p>New one.</p><h2>New two</h2>", ["Standard", "Heading 2"]),
        ("body", "Caption", "<p>New one.</p>", ["Caption"]),
        ("body", "Caption", "<div>New <b>one</b>.</div><p>New two.</p>", ["Caption", "Caption"]),
        ("body", "Caption", '<div>New one.<p data-lo-style="Quotations">New two.</p>New three.</div>', ["Caption", "Quotations", "Caption"]),
        ("body", "Caption", '<p>New one.</p><p data-lo-style="Quotations">New two.</p>', ["Caption", "Quotations"]),
        # A heading is read as <h2>, so <p> in its place asks for body text.
        ("body", "Heading 2", "<p>New one.</p>", ["Text body"]),
        # A bullet on a paragraph that had none keeps the import's list look.
        ("body", "Caption", "<ul><li>New one.</li><li>New two.</li></ul>", ["Text body", "Text body"]),
    )
    for recording in (False, True):
        for place, style, content, styles in cases:
            label = (place, style, content, recording)
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                if place == "cell":
                    text = insert_named_table(doc, "T", 1, 2, {"A1": old, "B1": "Other"}).getCellByName("A1")
                    body_paragraphs(text)[0].setPropertyValue("ParaStyleName", style)
                else:
                    text = doc.getText()
                    seed_styled_body(doc, [("Standard", "Before"), (style, old), ("Standard", "After")])
                with review_mode("off"):
                    doc.setPropertyValue("RecordChanges", recording)
                    res = TestingFactory.execute_tool(
                        doc, ctx, "apply_content", {"target": "search", "old_content": old, "content": content}, doc_type="writer"
                    )
                    assert res.get("status") == "ok", (label, res)
                    if recording:
                        accept_all_changes(doc, ctx)
                new = [shape for shape in body_shape(text) if shape[1].startswith("New")]
                assert [name for name, _text in new] == styles, (label, new)


@native_test
def test_unstyled_blocks_pair_with_old_paragraphs_around_a_table_uno(ctx: Any) -> None:
    """Each ``<p>`` over a selection takes the style of the old paragraph at its place; a table takes no place."""
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        text = doc.getText()
        seed_styled_body(doc, [("Caption", "One"), ("Standard", "Two"), ("Quotations", "Three"), ("Standard", "After")])
        table = doc.createInstance("com.sun.star.text.TextTable")
        table.initialize(1, 1)
        text.insertTextContent(body_paragraphs(text)[1].getStart(), table, False)
        old = body_paragraphs(text)
        selection = text.createTextCursorByRange(old[0].getStart())
        selection.gotoRange(old[2].getEnd(), True)
        doc.getCurrentController().select(selection)
        with review_mode("off"):
            res = TestingFactory.execute_tool(
                doc, ctx, "apply_content", {"target": "selection", "content": "<p>1</p><p>2</p><p>3</p>"}, doc_type="writer"
            )
        assert res.get("status") == "ok", res
        assert body_shape(text) == [("Caption", "1"), ("Standard", "2"), ("Quotations", "3"), ("Standard", "After")]


@native_test
def test_indent_measured_in_characters_survives_a_block_write_uno(ctx: Any) -> None:
    """Chinese and Japanese Word files indent the first line by two characters, which reads as no plain length."""
    body = corpus_fixture.para(corpus_fixture.run("Old words"), props='<w:ind w:firstLineChars="200" w:firstLine="480"/>')
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "indent.docx"
        corpus_fixture.write_docx(path, body)
        with _opened(ctx, path) as doc:
            old = body_paragraphs(doc.getText())[0]
            assert old.getPropertyValue("ParaFirstLineIndent") is None
            indent = old.getPropertyValue("ParaFirstLineIndentUnit")
            res = TestingFactory.execute_tool(
                doc, ctx, "apply_content", {"target": "search", "old_content": "Old words", "content": "<p>New words</p>"}, doc_type="writer"
            )
            assert res.get("status") == "ok", res
            new = body_paragraphs(doc.getText())[0]
            assert new.getString() == "New words"
            assert new.getPropertyValue("ParaFirstLineIndentUnit") == indent


@native_test
@with_native_doc("writer")
def test_rewriting_several_list_items_keeps_the_layout_of_the_first_uno(ctx: Any, doc: Any) -> None:
    """Rewriting several list items keeps the first item's spacing and keeps all items in the same list."""
    text = doc.getText()
    names = ("ParaStyleName", "ParaTopMargin", "ParaBottomMargin", "ListLabelString", "NumberingStyleName", "ListId")

    def look() -> list[tuple[Any, ...]]:
        return [(para.getString(), *(para.getPropertyValue(name) for name in names)) for para in body_paragraphs(text)]

    for recording in (False, True):
        for content in (
            "<ul><li>Read the draft</li><li>Send the notes</li></ul>",
            "<ul><li><p>Read the draft</p></li><li><p>Send the notes</p></li></ul>",
        ):
            reset_body(doc, ctx, "Before", "Read the draft", "Send the notes", "After")
            for para in body_paragraphs(text)[1:3]:
                para.setPropertyValue("ParaStyleName", "Text body")
                para.setPropertyValue("NumberingStyleName", "List 1")
                para.setPropertyValue("ParaBottomMargin", 0)
                para.setPropertyValue("ParaTopMargin", 300)
            before = look()
            with review_mode("off"):
                doc.setPropertyValue("RecordChanges", recording)
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content="Read the draft\nSend the notes",
                    content=content,
                )
            assert res["status"] == "ok", (recording, content, res)
            if recording:
                accept_all_changes(doc, ctx)
            assert look() == before, (recording, content)


_LIST_SNAPSHOT_PROPS = (
    "ParaStyleName",
    "ParaTopMargin",
    "ParaBottomMargin",
    "ListLabelString",
    "NumberingStyleName",
    "ListId",
    "NumberingLevel",
)


def _list_para_snapshot(doc: Any) -> list[tuple[Any, ...]]:
    return [
        (para.getString(), *(para.getPropertyValue(name) for name in _LIST_SNAPSHOT_PROPS))
        for para in body_paragraphs(doc.getText())
    ]


@native_test
def test_rewriting_word_lists_keeps_rule_and_list_id_uno(ctx: Any) -> None:
    """Rewriting roman and nested Word-origin lists keeps the original numbering rule, ListId, and spacing."""
    word_cases = (
        (
            "roman",
            "Roman one\nRoman two",
            "<ol><li>Roman 1</li><li>Roman 2</li></ol>",
            slice(4, 6),
            ("Roman 1", "Roman 2"),
        ),
        (
            "nested",
            "First\nSub a\nSecond",
            "<ol><li>First new<ol><li>Sub new</li></ol></li><li>Second new</li></ol>",
            slice(1, 4),
            ("First new", "Sub new", "Second new"),
        ),
    )

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "word_lists.docx"
        corpus_fixture.write_word_lists(path)
        url = uno.systemPathToFileUrl(str(path))
        for recording in (False, True):
            for label, old_content, content, sl, new_texts in word_cases:
                with TestingFactory.native_doc(ctx, doc_type=url, reuse=False) as doc:
                    before = _list_para_snapshot(doc)
                    expected = list(before)
                    expected[sl] = [(text_str, *row[1:]) for text_str, row in zip(new_texts, before[sl])]
                    with review_mode("off"):
                        doc.setPropertyValue("RecordChanges", recording)
                        res = ApplyDocumentContent().execute(
                            native_writer_tool_context(doc, ctx),
                            target="search",
                            old_content=old_content,
                            content=content,
                        )
                    assert res["status"] == "ok", (label, recording, res)
                    if recording:
                        accept_all_changes(doc, ctx)
                    assert _list_para_snapshot(doc) == expected, (label, recording)


@native_test
def test_body_list_item_count_change_keeps_top_level_item_uno(ctx: Any) -> None:
    """Adding a body sub-item keeps a later top-level item at level 0 when the first written item states its level."""
    level_li = '<li data-lo-list-level="1">'
    cases = (
        (
            "flat",
            "<ol>" + level_li + "Sub a</li>" + level_li + "Sub b</li><li>Second</li></ol>",
            (("Sub b", 1, "b."), ("Second", 0, "2.")),
        ),
        (
            "newnested+top",
            "<ol>" + level_li + "Sub a<ol><li>Deep</li></ol></li><li>Second</li></ol>",
            (("Deep", 2, "1."), ("Second", 0, "2.")),
        ),
    )
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "word_lists.docx"
        corpus_fixture.write_word_lists(path)
        url = uno.systemPathToFileUrl(str(path))
        for label, content, expected in cases:
            with TestingFactory.native_doc(ctx, doc_type=url, reuse=False) as doc:
                with review_mode("off"):
                    doc.setPropertyValue("RecordChanges", False)
                    res = ApplyDocumentContent().execute(
                        native_writer_tool_context(doc, ctx),
                        target="search",
                        old_content="Sub a\nSecond",
                        content=content,
                    )
                assert res["status"] == "ok", (label, res)
                rows = {
                    para.getString(): (
                        int(para.getPropertyValue("NumberingLevel") or 0),
                        str(para.getPropertyValue("ListLabelString") or ""),
                    )
                    for para in body_paragraphs(doc.getText())
                }
                for text, level, marker in expected:
                    assert rows[text] == (level, marker), (label, text, rows)


@native_test
def test_merging_list_items_keeps_rule_list_id_and_spacing_uno(ctx: Any) -> None:
    """Merging N list items into 1 keeps the original list, numbering, and spacing."""
    for recording in (False, True):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            text = doc.getText()
            reset_body(doc, ctx, "Before", "Alpha one", "Bravo two", "Charlie three", "Delta four", "After")
            for para in body_paragraphs(text)[1:5]:
                para.setPropertyValue("ParaStyleName", "Text body")
                para.setPropertyValue("NumberingStyleName", "Numbering 123")
                para.setPropertyValue("ParaBottomMargin", 0)
                para.setPropertyValue("ParaTopMargin", 300)
            before = _list_para_snapshot(doc)
            expected = [
                before[0],
                before[1],
                ("Bravo and Charlie", *before[2][1:]),
                ("Delta four", *before[3][1:]),
                before[5],
            ]
            with review_mode("off"):
                doc.setPropertyValue("RecordChanges", recording)
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content="Bravo two\nCharlie three",
                    content="<ol><li>Bravo and Charlie</li></ol>",
                )
            assert res["status"] == "ok", (recording, res)
            if recording:
                accept_all_changes(doc, ctx)
            assert _list_para_snapshot(doc) == expected, recording


@native_test(nightly=True)
def test_rewriting_lists_keeps_separate_lists_explicit_list_id_and_nested_kind_uno(ctx: Any) -> None:
    """Rewriting a list does not merge separate lists, override data-lo-list-id, or renumber nested bullets."""
    cases = (
        (
            "ol_then_ul",
            None,
            ("One", "Two"),
            "<ol><li>A</li></ol><ul><li>B</li></ul>",
            ("1.", ""),
            None,
            (),
        ),
        (
            "two_ols",
            None,
            ("One", "Two"),
            "<ol><li>A</li></ol><ol><li>B</li></ol>",
            ("1.", "1."),
            None,
            (),
        ),
        (
            "two_ols_styled",
            "Text body",
            ("One", "Two"),
            '<ol><li data-lo-style="Text body">A</li></ol><ol><li data-lo-style="Text body">B</li></ol>',
            ("1.", "1."),
            None,
            (),
        ),
        (
            "three_items_styled",
            "Text body",
            ("One", "Two"),
            '<ol><li data-lo-style="Text body">A</li><li data-lo-style="Text body">B</li><li data-lo-style="Text body">C</li></ol>',
            ("1.", "2.", "3."),
            None,
            (0, 1, 2),
        ),
        (
            "fresh_list_id",
            None,
            ("One", "Two"),
            '<ol><li>A</li><li data-lo-list-id="freshAuto">B</li></ol>',
            ("1.", "1."),
            (1, "freshAuto"),
            (0,),
        ),
        (
            "nested_ul_in_ol",
            None,
            ("One", "Two", "Three"),
            "<ol><li>A<ul><li>B</li></ul></li><li>C</li></ol>",
            ("1.", "", "2."),
            None,
            (0, 2),
        ),
    )
    for recording in (False, True):
        for label, para_style, old_items, content, expected_labels, expected_list_id, host_rule_idxs in cases:
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                text = doc.getText()
                reset_body(doc, ctx, "Before", *old_items, "After")
                for para in body_paragraphs(text)[1 : 1 + len(old_items)]:
                    if para_style is not None:
                        para.setPropertyValue("ParaStyleName", para_style)
                    para.setPropertyValue("NumberingStyleName", "Numbering 123")
                with review_mode("off"):
                    doc.setPropertyValue("RecordChanges", recording)
                    res = ApplyDocumentContent().execute(
                        native_writer_tool_context(doc, ctx),
                        target="search",
                        old_content="\n".join(old_items),
                        content=content,
                    )
                assert res["status"] == "ok", (label, recording, res)
                if recording:
                    accept_all_changes(doc, ctx)
                new_paras = body_paragraphs(text)[1:-1]
                labels = tuple(para.getPropertyValue("ListLabelString") for para in new_paras)
                assert labels == expected_labels, (label, recording, labels)
                if expected_list_id is not None:
                    item_idx, list_id = expected_list_id
                    assert new_paras[item_idx].getPropertyValue("ListId") == list_id, (label, recording)
                for idx in host_rule_idxs:
                    assert new_paras[idx].getPropertyValue("NumberingStyleName") == "Numbering 123", (
                        label,
                        recording,
                        idx,
                    )

        # An item naming an existing automatic list stays in that list without breaking rejoin for items after it.
        known_id_cases = (
            (
                "known_auto_id_mid",
                ("One", "Two", "Three", "Four"),
                '<ol><li>A</li><li>B</li><li data-lo-list-id="{lid}">C</li><li>D</li></ol>',
                ("1.", "2.", "1.", "3."),
                2,
                (0, 1, 3),
            ),
            (
                "known_auto_id_second",
                ("One", "Two", "Three"),
                '<ol><li>A</li><li data-lo-list-id="{lid}">B</li><li>C</li></ol>',
                ("1.", "1.", "2."),
                1,
                (0, 2),
            ),
        )
        for label, old_items, template, expected_labels, asked_idx, host_rule_idxs in known_id_cases:
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                text = doc.getText()
                reset_body(doc, ctx, "Before", *old_items, "After")
                for para in body_paragraphs(text)[1 : 1 + len(old_items)]:
                    para.setPropertyValue("NumberingStyleName", "Numbering 123")
                with review_mode("off"):
                    seed_res = ApplyDocumentContent().execute(
                        native_writer_tool_context(doc, ctx),
                        target="end",
                        content="<ol><li>X</li><li>Y</li></ol>",
                    )
                    assert seed_res["status"] == "ok", (label, recording, seed_res)
                    known_id = body_paragraphs(text)[-2].getPropertyValue("ListId")
                    doc.setPropertyValue("RecordChanges", recording)
                    res = ApplyDocumentContent().execute(
                        native_writer_tool_context(doc, ctx),
                        target="search",
                        old_content="\n".join(old_items),
                        content=template.format(lid=known_id),
                    )
                assert res["status"] == "ok", (label, recording, res)
                if recording:
                    accept_all_changes(doc, ctx)
                new_paras = body_paragraphs(text)[1 : 1 + len(expected_labels)]
                labels = tuple(para.getPropertyValue("ListLabelString") for para in new_paras)
                assert labels == expected_labels, (label, recording, labels)
                assert new_paras[asked_idx].getPropertyValue("ListId") == known_id, (label, recording)
                for idx in host_rule_idxs:
                    assert new_paras[idx].getPropertyValue("NumberingStyleName") == "Numbering 123", (
                        label,
                        recording,
                        idx,
                    )


def _cell_list_rows(doc: Any) -> list[tuple[str, int, str]]:
    cell_text = doc.getTextTables().getByIndex(0).getCellByName("A1").getText()
    rows: list[tuple[str, int, str]] = []
    enum = cell_text.createEnumeration()
    while enum_has_more(enum):
        para = enum.nextElement()
        rows.append((
            str(para.getString() or ""),
            int(para.getPropertyValue("NumberingLevel") or 0),
            str(para.getPropertyValue("ListLabelString") or ""),
        ))
    return rows


def _seed_cell_clause_list(ctx: Any, doc: Any) -> Any:
    text = doc.getText()
    text.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(text.createTextCursor(), table, False)
    cell_text = table.getCellByName("A1").getText()
    cursor = cell_text.createTextCursor()
    cursor.gotoEnd(True)
    doc.getCurrentController().select(cursor)
    tool_ctx = native_writer_tool_context(doc, ctx)
    seeded = ApplyDocumentContent().execute(
        tool_ctx,
        target="selection",
        content="<ol><li>xZero<ol><li>One<ol><li>Two</li><li>Three</li></ol></li><li>Four</li></ol></li></ol>",
    )
    assert seeded.get("status") == "ok", seeded
    return tool_ctx


def _one_with_subitems_html(html: str) -> str:
    start = html.find(">One")
    assert start >= 0, html
    li = html.rfind("<li", 0, start)
    close = html.find("</ol>", li)
    end = html.find("</li>", close)
    return "<ol>" + html[li : end + 5] + "</ol>"


@native_test
@with_native_doc("writer")
def test_cell_list_subitems_keep_level_on_write_back_uno(ctx: Any, doc: Any) -> None:
    """Writing a table-cell list, One with its sub-items, that list nested deeper, an empty outer item, or a doubled wrapper keeps levels."""
    expected = [("xZero", 0, "1."), ("One", 1, "1."), ("Two", 2, "1."), ("Three", 2, "2."), ("Four", 1, "2.")]
    tool_ctx = _seed_cell_clause_list(ctx, doc)
    assert _cell_list_rows(doc) == expected
    html = GetDocumentContent().execute(tool_ctx, scope="full").get("content") or ""
    assert "data-lo-list-level" not in html, html
    one_html = _one_with_subitems_html(html)
    wrote = ApplyDocumentContent().execute(tool_ctx, target="search", old_content=one_html, content=one_html)
    assert wrote.get("status") == "ok", wrote
    assert _cell_list_rows(doc) == expected, _cell_list_rows(doc)
    doc.getUndoManager().undo()
    assert _cell_list_rows(doc) == expected

    nested = "<ol>" + one_html + "</ol>"
    wrote = ApplyDocumentContent().execute(tool_ctx, target="search", old_content=one_html, content=nested)
    assert wrote.get("status") == "ok", wrote
    assert _cell_list_rows(doc) == expected, _cell_list_rows(doc)
    doc.getUndoManager().undo()
    assert _cell_list_rows(doc) == expected

    html = GetDocumentContent().execute(tool_ctx, scope="full").get("content") or ""
    whole = html[html.find("<ol>") : html.rfind("</ol>") + 5]
    wrote = ApplyDocumentContent().execute(tool_ctx, target="search", old_content=whole, content=whole)
    assert wrote.get("status") == "ok", wrote
    assert _cell_list_rows(doc) == expected, _cell_list_rows(doc)
    doc.getUndoManager().undo()
    assert _cell_list_rows(doc) == expected

    empty_outer = "<ol><li><ol><li>One<ol><li>Two</li></ol></li></ol></li></ol>"
    wrote = ApplyDocumentContent().execute(tool_ctx, target="search", old_content=one_html, content=empty_outer)
    assert wrote.get("status") == "ok", wrote
    assert _cell_list_rows(doc) == [
        ("xZero", 0, "1."),
        ("One", 1, "1."),
        ("Two", 2, "1."),
        ("Four", 1, "2."),
    ], _cell_list_rows(doc)
    doc.getUndoManager().undo()
    assert _cell_list_rows(doc) == expected

    cell_text = doc.getTextTables().getByIndex(0).getCellByName("A1").getText()
    cursor = cell_text.createTextCursor()
    cursor.gotoEnd(True)
    doc.getCurrentController().select(cursor)
    seeded = ApplyDocumentContent().execute(
        tool_ctx, target="selection", content="<ol><li>A</li><li>B</li></ol>"
    )
    assert seeded.get("status") == "ok", seeded
    html = GetDocumentContent().execute(tool_ctx, scope="full").get("content") or ""
    whole = html[html.find("<ol>") : html.rfind("</ol>") + 5]
    wrote = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=whole,
        content="<ol><ol><li>A</li></ol><li>B</li></ol>",
    )
    assert wrote.get("status") == "ok", wrote
    assert _cell_list_rows(doc) == [("A", 0, "1."), ("B", 0, "2.")], _cell_list_rows(doc)


@native_test
@with_native_doc("writer")
def test_list_item_spacing_kept_when_item_count_changes_uno(ctx: Any, doc: Any) -> None:
    """Rewriting a spaced list with a different length keeps top and end bottom margins when untracked."""
    tool_ctx = native_writer_tool_context(doc, ctx)

    def _seed(items: tuple[str, ...], *, tc: bool = False) -> tuple[str, list[int]]:
        reset_body(doc, ctx)
        ApplyDocumentContent().execute(
            tool_ctx,
            target="full_document",
            content="<ol>" + "".join(f"<li>{item}</li>" for item in items) + "</ol>",
        )
        paras = body_paragraphs(doc.getText())
        for para in paras:
            para.setPropertyValue("ParaTopMargin", 300)
        bottoms = [para.getPropertyValue("ParaBottomMargin") for para in paras]
        doc.setPropertyValue("RecordChanges", tc)
        html = GetDocumentContent().execute(tool_ctx, scope="full").get("content") or ""
        return html[html.find("<ol>") : html.rfind("</ol>") + 5], bottoms

    def _margins() -> list[tuple[str, int, int]]:
        return [
            (
                p.getString(),
                p.getPropertyValue("ParaTopMargin"),
                p.getPropertyValue("ParaBottomMargin"),
            )
            for p in body_paragraphs(doc.getText())
        ]

    old_ol, bottoms = _seed(("First", "Second", "Third"))
    interior_bot, last_bot = bottoms[0], bottoms[-1]
    assert last_bot > interior_bot, bottoms

    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=old_ol,
        content="<ol><li>First</li><li>Second</li><li>Third</li><li>Fourth</li></ol>",
    )
    assert res["status"] == "ok", res
    assert _margins() == [
        ("First", 300, interior_bot),
        ("Second", 300, interior_bot),
        ("Third", 300, interior_bot),
        ("Fourth", 300, last_bot),
    ]
    doc.getUndoManager().undo()
    assert len(body_paragraphs(doc.getText())) == 3

    # Deleting the last item keeps the list's end bottom margin on the new last item.
    res_del = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=old_ol,
        content="<ol><li>First</li><li>Second</li></ol>",
    )
    assert res_del["status"] == "ok", res_del
    assert _margins() == [
        ("First", 300, interior_bot),
        ("Second", 300, last_bot),
    ]
    doc.getUndoManager().undo()
    assert len(body_paragraphs(doc.getText())) == 3

    # Trailing non-list paragraph does not inherit the list's spacing.
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=old_ol,
        content="<ol><li>First</li><li>Second</li><li>Third</li><li>Fourth</li></ol><p>Plain</p>",
    )
    assert res["status"] == "ok", res
    assert _margins()[:4] == [
        ("First", 300, interior_bot),
        ("Second", 300, interior_bot),
        ("Third", 300, interior_bot),
        ("Fourth", 300, last_bot),
    ]
    assert _margins()[4][:2] == ("Plain", 0)

    # Track Changes on keeps existing behavior (only item 0 restores its margin on count change).
    old_ol_tc, _tc_bottoms = _seed(("First", "Second", "Third"), tc=True)
    res_tc = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=old_ol_tc,
        content="<ol><li>First</li><li>Second</li><li>Third</li><li>Fourth</li></ol>",
    )
    assert res_tc["status"] == "ok", res_tc
    assert [
        (p.getString(), p.getPropertyValue("ParaTopMargin"))
        for p in body_paragraphs(doc.getText())[:4]
    ] == [("First", 300), ("Second", 0), ("Third", 0), ("Fourth", 0)]

    # A page break on the first item stays on item 0 and is not copied onto the added item.
    old_one, _one_bottoms = _seed(("Only",))
    body_paragraphs(doc.getText())[0].setPropertyValue("BreakType", PAGE_BEFORE)
    res_brk = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=old_one,
        content="<ol><li>Only</li><li>Extra</li></ol>",
    )
    assert res_brk["status"] == "ok", res_brk
    assert [
        (p.getString(), p.getPropertyValue("ParaTopMargin"), p.getPropertyValue("BreakType").value)
        for p in body_paragraphs(doc.getText())
    ] == [("Only", 300, "PAGE_BEFORE"), ("Extra", 300, "NONE")]


@native_test
@with_native_doc("writer")
def test_cell_list_subitems_keep_level_when_item_count_changes_uno(ctx: Any, doc: Any) -> None:
    """Adding or removing an item in a table-cell sub-list keeps the host sub-list level."""
    expected = [("xZero", 0, "1."), ("One", 1, "1."), ("Two", 2, "1."), ("Three", 2, "2."), ("Four", 1, "2.")]
    tool_ctx = _seed_cell_clause_list(ctx, doc)
    assert _cell_list_rows(doc) == expected
    html = GetDocumentContent().execute(tool_ctx, scope="full").get("content") or ""
    one_html = _one_with_subitems_html(html)

    wrote = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=one_html,
        content="<ol><li>One<ol><li>Two</li><li>Three</li><li>Five</li></ol></li></ol>",
    )
    assert wrote.get("status") == "ok", wrote
    assert _cell_list_rows(doc) == [
        ("xZero", 0, "1."),
        ("One", 1, "1."),
        ("Two", 2, "1."),
        ("Three", 2, "2."),
        ("Five", 2, "3."),
        ("Four", 1, "2."),
    ], _cell_list_rows(doc)
    doc.getUndoManager().undo()
    assert _cell_list_rows(doc) == expected

    wrote = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=one_html,
        content="<ol><li>One<ol><li>Two</li></ol></li></ol>",
    )
    assert wrote.get("status") == "ok", wrote
    assert _cell_list_rows(doc) == [
        ("xZero", 0, "1."),
        ("One", 1, "1."),
        ("Two", 2, "1."),
        ("Four", 1, "2."),
    ], _cell_list_rows(doc)
    doc.getUndoManager().undo()
    assert _cell_list_rows(doc) == expected


def _checkbox_para_text(doc: Any) -> tuple[str, list[tuple[str, str]]]:
    para = next(iter_elements(doc.getText().createEnumeration()))
    portions: list[tuple[str, str]] = []
    enum = para.createEnumeration()
    while enum_has_more(enum):
        portion = enum.nextElement()
        portions.append((str(portion.getPropertyValue("TextPortionType")), str(portion.getString() or "")))
    return str(para.getString() or ""), portions


def _seed_checkbox_paragraph(ctx: Any, doc: Any, text_value: str, box_at: int) -> None:
    text = doc.getText()
    text.setString("")
    text.insertString(text.createTextCursor(), text_value, False)
    para = next(iter_elements(text.createEnumeration()))
    para.setPropertyValue("ParaStyleName", "Text body")
    start = text.createTextCursor()
    start.gotoStart(False)
    if box_at:
        start.goRight(box_at, False)
    doc.getCurrentController().select(start)
    execute_dispatch(ctx, doc.getCurrentController(), ".uno:CheckBoxFormField")


def _write_checkbox_block(tool_ctx: Any, doc: Any, *, replace_yes: str | None = None) -> tuple[str, list[tuple[str, str]]]:
    html = GetDocumentContent().execute(tool_ctx, scope="full").get("content") or ""
    block = html[html.find("<p") : html.find("</p>") + 4]
    content = block.replace("Yes", replace_yes) if replace_yes is not None else block
    wrote = ApplyDocumentContent().execute(tool_ctx, target="search", old_content=block, content=content)
    assert wrote.get("status") == "ok", wrote
    return _checkbox_para_text(doc)


@native_test
@with_native_doc("writer")
def test_checkbox_blank_write_back_keeps_one_space_uno(ctx: Any, doc: Any) -> None:
    """Writing a checkbox paragraph back keeps the field and one blank."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    for new_word, expected in (("Yes", " Yes"), ("Yes, please", " Yes, please")):
        _seed_checkbox_paragraph(ctx, doc, " Yes", 0)
        before_text, before_portions = _checkbox_para_text(doc)
        assert before_text == " Yes", before_text
        assert before_portions[0][0] == "TextFieldStartEnd", before_portions
        after_text, after_portions = _write_checkbox_block(tool_ctx, doc, replace_yes=new_word)
        assert after_text == expected, (after_text, after_portions)
        assert after_portions[0][0] == "TextFieldStartEnd", after_portions
        assert after_portions[1] == ("Text", expected), after_portions
        doc.getUndoManager().undo()
        undone_text, undone_portions = _checkbox_para_text(doc)
        assert undone_text == " Yes", undone_text
        assert undone_portions[0][0] == "TextFieldStartEnd", undone_portions

    _seed_checkbox_paragraph(ctx, doc, "     Yes", 4)
    before_text, before_portions = _checkbox_para_text(doc)
    assert before_text == "     Yes", before_text
    assert any(kind == "TextFieldStartEnd" for kind, _text in before_portions), before_portions
    after_text, after_portions = _write_checkbox_block(tool_ctx, doc)
    assert after_text == "     Yes", (after_text, after_portions)
    assert any(kind == "TextFieldStartEnd" for kind, _text in after_portions), after_portions
    text_bits = [text for kind, text in after_portions if kind == "Text"]
    assert text_bits[0] == "    ", after_portions
    assert text_bits[-1] == " Yes", after_portions

    _seed_checkbox_paragraph(ctx, doc, " Yes and more", 0)
    para = next(iter_elements(doc.getText().createEnumeration()))
    text_portion = next(
        portion
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "Text" and str(portion.getString() or "").startswith(" ")
    )
    bold = doc.getText().createTextCursorByRange(text_portion.getStart())
    bold.goRight(4, True)
    bold.setPropertyValue("CharWeight", 150.0)
    html = GetDocumentContent().execute(tool_ctx, scope="full").get("content") or ""
    block = html[html.find("<p") : html.find("</p>") + 4]
    wrote = ApplyDocumentContent().execute(tool_ctx, target="search", old_content=block, content=block)
    assert wrote.get("status") == "ok", wrote
    after_text, after_portions = _checkbox_para_text(doc)
    assert after_text == " Yes and more", (after_text, after_portions)
    assert after_portions[0][0] == "TextFieldStartEnd", after_portions
    para = next(iter_elements(doc.getText().createEnumeration()))
    text_portions = [
        portion
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "Text"
    ]
    assert text_portions, after_portions
    # A bold blank left before the match spreads its weight over the written text.
    blanks = [text for kind, text in after_portions if kind == "Text" and text[:1] in (" ", "\xa0")]
    assert len(blanks) == 1 and blanks[0].startswith((" ", "\xa0")), after_portions
    assert "\xa0Yes" not in after_text and "  Yes" not in after_text, after_text

    _seed_checkbox_paragraph(ctx, doc, " Yes and bold end", 0)
    para = next(iter_elements(doc.getText().createEnumeration()))
    text_portion = next(
        portion
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "Text" and "bold" in str(portion.getString() or "")
    )
    chunk = str(text_portion.getString() or "")
    bold_at = chunk.find("bold")
    bold = doc.getText().createTextCursorByRange(text_portion.getStart())
    bold.goRight(bold_at, False)
    bold.goRight(4, True)
    bold.setPropertyValue("CharWeight", 150.0)
    html = GetDocumentContent().execute(tool_ctx, scope="full").get("content") or ""
    block = html[html.find("<p") : html.find("</p>") + 4]
    wrote = ApplyDocumentContent().execute(tool_ctx, target="search", old_content=block, content=block)
    assert wrote.get("status") == "ok", wrote
    after_text, after_portions = _checkbox_para_text(doc)
    assert after_text == " Yes and bold end", (after_text, after_portions)
    para = next(iter_elements(doc.getText().createEnumeration()))
    text_portions = [
        portion
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "Text"
    ]
    bold_portion = next(p for p in text_portions if "bold" in str(p.getString() or ""))
    assert float(bold_portion.getPropertyValue("CharWeight")) == 150.0, after_portions
    for portion in text_portions:
        chunk = str(portion.getString() or "")
        if "bold" in chunk:
            continue
        assert float(portion.getPropertyValue("CharWeight")) != 150.0, (chunk, after_portions)

    _seed_checkbox_paragraph(ctx, doc, "Approved: ", len("Approved: "))
    wrote = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="Approved: ", content="<b>Approved:</b> "
    )
    assert wrote.get("status") == "ok", wrote
    after_text, after_portions = _checkbox_para_text(doc)
    assert after_text == "Approved: ", (after_text, after_portions)
    assert any(kind == "TextFieldStartEnd" for kind, _text in after_portions), after_portions
