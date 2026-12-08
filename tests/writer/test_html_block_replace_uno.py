# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for ``plugin.writer.html_block_replace``."""

from __future__ import annotations

from typing import Any

import uno
from com.sun.star.awt import Size  # type: ignore
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH  # type: ignore

from plugin.doc.text_helpers import iter_annotations, iter_elements
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, logo_32_path, native_writer_tool_context
from plugin.writer.apply_document_content import ApplyDocumentContent
from tests.writer.doc_builders import (
    accept_all_changes,
    add_comment,
    body_paragraphs,
    body_shape,
    comment_paragraph,
    find_first,
    reject_all_changes,
    reloaded_as,
    review_mode,
    seed_styled_body,
)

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


@native_test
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
