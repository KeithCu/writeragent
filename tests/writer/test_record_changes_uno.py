# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for ``plugin.writer.record_changes``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from plugin.doc.text_helpers import iter_annotations
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, native_writer_tool_context, pinned_writer_tool_context
from plugin.writer.apply_document_content import ApplyDocumentContent
from tests.writer.doc_builders import (
    accept_all_changes,
    add_comment,
    body_paragraphs,
    body_shape,
    body_texts,
    comment_paragraph,
    find_first,
    list_redline_texts,
    profile_name,
    recording_as,
    reject_all_changes,
    reloaded_as_docx,
    review_mode,
    seed_styled_body,
)

_ORIGINAL_PARAS = [
    "Point comment paragraph here.",
    "HOST commented target phrase and tail.",
    "Closing paragraph.",
]


def _seed(doc: Any) -> list[tuple[str, str, str]]:
    """Populate *doc* with one point comment (Alice) and one range comment (Bob), returning their snapshot."""
    seed_styled_body(doc, [("Standard", text) for text in _ORIGINAL_PARAS])
    point = find_first(doc, "Point")
    assert point is not None
    phrase = find_first(doc, "target phrase")
    assert phrase is not None
    add_comment(doc, point.getEnd(), "Alice", "Point note")
    add_comment(doc, phrase, "Bob", "Range note")
    return _comments(doc)


def _comments(doc: Any) -> list[tuple[str, str, str]]:
    """Sorted ``(Author, Content, anchored_text)`` for every comment in *doc*."""
    return sorted(
        (
            str(ann.getPropertyValue("Author")),
            str(ann.getPropertyValue("Content")),
            str(ann.getAnchor().getString()),
        )
        for ann in iter_annotations(doc)
    )


def _select_and_replace(doc: Any, ctx: Any) -> dict[str, Any]:
    found = find_first(doc, "target phrase and")
    assert found is not None
    doc.getCurrentController().select(found)
    return ApplyDocumentContent().execute(
        pinned_writer_tool_context(doc, ctx),
        target="selection",
        content="target phrase or",
    )


@native_test(nightly=True)
def test_recorded_writes_keep_comments_uno(ctx: Any) -> None:
    """Recorded writes keep comments across Accept All, Reject All (same session and after a DOCX reload) and Undo without collapsing ranges before Reject."""
    p2 = _ORIGINAL_PARAS[1]
    p2_revised = "HOST commented target phrase and tail, revised."
    p2_selection = "HOST commented target phrase or tail."

    cases: list[tuple[str, str, bool, Callable[[Any, Any], dict[str, Any]], list[str], str | None]] = [
        (
            "block_html_search",
            "off",
            True,
            lambda doc, c: ApplyDocumentContent().execute(
                native_writer_tool_context(doc, c),
                target="search",
                old_content=p2,
                content=f"<p>{p2_revised}</p>",
            ),
            [_ORIGINAL_PARAS[0], p2_revised, _ORIGINAL_PARAS[2]],
            p2_revised,
        ),
        (
            "inline_html_search",
            "off",
            True,
            lambda doc, c: ApplyDocumentContent().execute(
                native_writer_tool_context(doc, c),
                target="search",
                old_content="commented target phrase and",
                content="commented <b>target</b> phrase and",
            ),
            _ORIGINAL_PARAS,
            p2,
        ),
        (
            "plain_search",
            "off",
            True,
            lambda doc, c: ApplyDocumentContent().execute(
                native_writer_tool_context(doc, c),
                target="search",
                old_content=p2,
                content=p2_revised,
            ),
            [_ORIGINAL_PARAS[0], p2_revised, _ORIGINAL_PARAS[2]],
            p2_revised,
        ),
        (
            "full_document",
            "off",
            True,
            lambda doc, c: ApplyDocumentContent().execute(
                native_writer_tool_context(doc, c),
                target="full_document",
                content="<p>Point revised.</p><p>HOST revised.</p><p>Closing revised.</p>",
            ),
            ["Point revised.", "HOST revised.", "Closing revised."],
            None,
        ),
        (
            "selection_inline",
            "off",
            True,
            _select_and_replace,
            [_ORIGINAL_PARAS[0], p2_selection, _ORIGINAL_PARAS[2]],
            p2_selection,
        ),
        (
            "plain_search_review_record",
            "record",
            False,
            lambda doc, c: ApplyDocumentContent().execute(
                native_writer_tool_context(doc, c),
                target="search",
                old_content=p2,
                content=p2_revised,
            ),
            [_ORIGINAL_PARAS[0], p2_revised, _ORIGINAL_PARAS[2]],
            p2_revised,
        ),
    ]

    for label, mode, record_flag, run_write, expected_accept, expected_bob_para in cases:
        for outcome in ("accept", "reject"):
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                before = _seed(doc)
                assert before == [("Alice", "Point note", ""), ("Bob", "Range note", "target phrase")], before
                with review_mode(mode):
                    doc.setPropertyValue("RecordChanges", record_flag)
                    res = run_write(doc, ctx)
                assert res.get("status") == "ok", f"{label}/{outcome}: {res}"
                if outcome == "accept":
                    accept_all_changes(doc, ctx)
                    after = _comments(doc)
                    assert [(a, c) for a, c, _t in after] == [
                        ("Alice", "Point note"),
                        ("Bob", "Range note"),
                    ], f"{label}/accept: {after}"
                    if label in ("plain_search", "plain_search_review_record"):
                        assert after[1][2] == "target phrase", f"{label}/accept: Bob anchor {after[1][2]!r}"
                    non_empty = [t for t in body_texts(doc.getText()) if t]
                    assert non_empty == expected_accept, f"{label}/accept: {non_empty}"
                    if expected_bob_para is not None:
                        bob_para = comment_paragraph(doc, "Bob")
                        assert bob_para == expected_bob_para, f"{label}/accept: Bob in {bob_para!r}"
                else:
                    with reloaded_as_docx(ctx, doc) as reloaded:
                        reject_all_changes(reloaded, ctx)
                        docx_after = _comments(reloaded)
                        assert docx_after == before, f"{label}/docx reject: {docx_after} != {before}"
                        # Skip empty paragraphs: Reject All after a DOCX reload leaves one empty
                        # paragraph for a whole-paragraph write over a range comment (tracked in
                        # docs/post-1.0/writer.md).
                        docx_texts = [t for t in body_texts(reloaded.getText()) if t]
                        assert docx_texts == _ORIGINAL_PARAS, f"{label}/docx reject: {docx_texts}"
                    reject_all_changes(doc, ctx)
                    after = _comments(doc)
                    assert after == before, f"{label}/reject: {after} != {before}"
                    assert body_texts(doc.getText()) == _ORIGINAL_PARAS, f"{label}/reject: {body_texts(doc.getText())}"

    # One Undo of the recorded block write restores both comments and their range.
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        before = _seed(doc)
        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content=p2,
                content=f"<p>{p2_revised}</p>",
            )
        assert res.get("status") == "ok", res
        doc.getUndoManager().undo()
        assert _comments(doc) == before, _comments(doc)
        assert body_texts(doc.getText()) == _ORIGINAL_PARAS, body_texts(doc.getText())


@native_test
def test_recorded_pairing_over_counterparty_insertion_keeps_styles_uno(ctx: Any) -> None:
    """Under user recording with a named profile, foreign pending insertions pair while own insertions still fall back."""
    seed = [("Heading 1", "Section one title here"), ("Standard", "")]
    old_content = "Section one title here\nThe counterparty clause text."
    new_content = "Section One title here\nThe counterparty clause wording."

    with profile_name(ctx, "Alice", "Smith"), review_mode("off"):
        # Foreign insertion: pairs (word-level strike on paragraph 1), Accept All keeps Standard style, Reject restores.
        for resolve, expected in (
            (
                accept_all_changes,
                [("Heading 1", "Section One title here"), ("Standard", "The counterparty clause wording.")],
            ),
            (reject_all_changes, seed),
        ):
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                seed_styled_body(doc, seed)
                text = doc.getText()
                with recording_as(doc, ctx, "Counterparty"):
                    ins = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
                    text.insertString(ins, "The counterparty clause text.", False)
                doc.setPropertyValue("RecordChanges", True)
                try:
                    res = ApplyDocumentContent().execute(
                        native_writer_tool_context(doc, ctx),
                        target="search",
                        old_content=old_content,
                        content=new_content,
                    )
                finally:
                    doc.setPropertyValue("RecordChanges", False)
                assert res.get("status") == "ok", (resolve.__name__, res)
                assert ("Delete", "one") in list_redline_texts(doc), list_redline_texts(doc)
                resolve(doc, ctx)
                assert body_shape(text) == expected, (resolve.__name__, body_shape(text))

        # Own insertion (recorded directly as Alice Smith): falls back so Reject All keeps the empty paragraph.
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            seed_styled_body(doc, seed)
            text = doc.getText()
            doc.setPropertyValue("RecordChanges", True)
            try:
                ins = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
                text.insertString(ins, "The counterparty clause text.", False)
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content=old_content,
                    content=new_content,
                )
            finally:
                doc.setPropertyValue("RecordChanges", False)
            assert res.get("status") == "ok", res
            # Whole-range fallback strikes paragraph 1 whole rather than pairing a word edit on "one".
            assert ("Delete", "one") not in list_redline_texts(doc), list_redline_texts(doc)
            reject_all_changes(doc, ctx)
            assert body_texts(text) == ["Section one title here", ""], body_texts(text)
