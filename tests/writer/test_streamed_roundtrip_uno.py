# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Streamed-rewrite round-trip checks for whole-document blank-paragraph preservation."""

from typing import Any

from plugin.doc.text_helpers import normalize_linebreaks, visible_range_text
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from plugin.writer.streamed_edit import WriterStreamedRewriteSession
from tests.writer.doc_builders import reset_body
from tests.writer.roundtrip import snapshot
from tests.writer.test_roundtrip_uno import CASES, _case_doc

_BLANK_PARA_CASE_NAMES = (
    "math_formulas",
    "text_escapes_and_breaks",
    "empty_heading",
    "empty_list_item",
)
_CASES_BY_NAME = {case.name: case for case in CASES if case.name in _BLANK_PARA_CASE_NAMES}


def _para_summary(snap: dict[str, Any]) -> list[tuple[str, str, bool]]:
    return [
        (p["text"], p["ParaStyleName"], p["list"] is not None)
        for p in snap["body"]
    ]


def _run_streamed_roundtrip(doc: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    before = snapshot(doc)
    body = doc.getText()
    cursor = body.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    original_text = normalize_linebreaks(visible_range_text(doc, cursor))
    keep_blank_paragraphs = "" in original_text.split("\n")
    session = WriterStreamedRewriteSession(
        doc,
        cursor,
        original_text,
        track_reviewable=False,
        preserve_paragraph_breaks=True,
        keep_blank_paragraphs=keep_blank_paragraphs,
    )
    session.append_chunk(original_text)
    assert session.finish() is None
    return before, snapshot(doc)


# Theme: happy round-trip keeping blank paragraphs


@native_test
def test_streamed_rewrite_roundtrip_happy_uno(ctx: Any) -> None:
    scrolly = [
        "Title", "", "Para 1", "", "Para 2", "", "Para 3", "", "Para 4", "", "Para 5",
    ]
    with TestingFactory.native_doc(ctx, "writer") as doc:
        reset_body(doc, ctx, *scrolly)
        before, after = _run_streamed_roundtrip(doc)
    assert _para_summary(after) == _para_summary(before)


# Theme: blank-paragraph round-trip with known plain-text structural losses


@native_test
def test_streamed_rewrite_roundtrip_known_losses_uno(ctx: Any) -> None:
    # empty_heading and empty_list_item preserve all paragraph texts including blank
    # paragraphs, while losing per-paragraph styles / list membership on plain-text rewrite.
    with _case_doc(ctx, _CASES_BY_NAME["empty_heading"]) as doc:
        before, after = _run_streamed_roundtrip(doc)
    assert [p["text"] for p in after["body"]] == [p["text"] for p in before["body"]]
    assert [p["ParaStyleName"] for p in after["body"]] != [p["ParaStyleName"] for p in before["body"]]

    with _case_doc(ctx, _CASES_BY_NAME["empty_list_item"]) as doc:
        before, after = _run_streamed_roundtrip(doc)
    assert [p["text"] for p in after["body"]] == [p["text"] for p in before["body"]]

    # math_formulas contains embedded Math objects; plain-text rewrite drops them,
    # leaving the formula-only paragraph empty while keeping the paragraph count.
    with _case_doc(ctx, _CASES_BY_NAME["math_formulas"]) as doc:
        before, after = _run_streamed_roundtrip(doc)
    assert len(after["body"]) == len(before["body"])
    assert len(before["embedded"]) == 3 and len(after["embedded"]) == 0

    # text_escapes_and_breaks contains LINE_BREAKs inside paragraphs; visible_range_text
    # reads them as "\n", so plain-text rewrite turns them into extra PARAGRAPH_BREAKs.
    with _case_doc(ctx, _CASES_BY_NAME["text_escapes_and_breaks"]) as doc:
        before, after = _run_streamed_roundtrip(doc)
    assert len(after["body"]) > len(before["body"])
    assert after["body"][-2:] == before["body"][-2:]
