# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live UNO tests for the grammar worker's document writes."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from plugin.writer import review_authors
from plugin.writer.locale import grammar_persistence as gp
from plugin.writer.locale.grammar_worker import apply_language_change
from tests.testing_utils import with_native_doc
from tests.writer.doc_builders import list_redlines, reject_all_changes


@native_test
@with_native_doc("writer")
def test_language_retag_while_recording_leaves_redlines_alone_uno(ctx: Any, doc: Any) -> None:
    """The detected-language write adds no Format redline, and Alice's pending insertion still rejects away."""
    text = doc.getText()
    text.setString("Intro. ")
    doc.setPropertyValue("RecordChanges", True)
    prior = review_authors.begin(ctx)
    try:
        assert review_authors.set_office_author(ctx, "Alice") is True
        text.insertString(text.getEnd(), "Bonjour le monde.", False)
    finally:
        review_authors.end(ctx, prior)
    doc_id = "test-retag-recording"
    try:
        gp.grammar_registry.clear_all()
        assert gp.get_persistence(doc_id, model=doc) is not None
        doc.getCurrentController().getViewCursor().gotoStart(False)
        assert apply_language_change(
            doc_id, "Bonjour le monde.", "fr-FR", start_pos=7, paragraph_text="Intro. Bonjour le monde."
        ) is True
        assert [rl["type"] for rl in list_redlines(doc)] == ["Insert"]
        assert doc.getPropertyValue("RecordChanges") is True
    finally:
        doc.setPropertyValue("RecordChanges", False)
        gp.grammar_registry.clear_all()
    reject_all_changes(doc, ctx)
    assert text.getString() == "Intro. "


@native_test
@with_native_doc("writer")
def test_apply_language_change_in_table_cell_and_findall_fallback_uno(ctx: Any, doc: Any) -> None:
    """Caret inside a table cell retags the cell sentence (including non-BMP text) and still falls through to findAll."""
    text = doc.getText()
    body_para = "Body intro. Bonjour le corps."
    text.setString(body_para)

    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(text.getEnd(), table, False)
    cell = table.getCellByName("A1")
    cell_prefix = "Intro 🎉. "
    cell_sentence = "Bonjour 🎉 monde."
    cell_para = cell_prefix + cell_sentence
    cell.setString(cell_para)

    doc_id = "test-retag-table-cell"
    try:
        gp.grammar_registry.clear_all()
        assert gp.get_persistence(doc_id, model=doc) is not None

        vc = doc.getCurrentController().getViewCursor()
        vc.gotoRange(cell.getStart(), False)

        assert apply_language_change(
            doc_id,
            cell_sentence,
            "fr-FR",
            start_pos=len(cell_prefix),
            paragraph_text=cell_para,
        ) is True

        cell_cur = cell.createTextCursorByRange(cell.getStart())
        cell_cur.goRight(len(cell_prefix), False)
        cell_cur.goRight(len(cell_sentence), True)
        assert cell_cur.getString() == cell_sentence
        cell_loc = cell_cur.getPropertyValue("CharLocale")
        assert cell_loc.Language == "fr" and cell_loc.Country == "FR"

        prefix_cur = cell.createTextCursorByRange(cell.getStart())
        prefix_cur.goRight(len(cell_prefix), True)
        prefix_loc = prefix_cur.getPropertyValue("CharLocale")
        assert not (prefix_loc.Language == "fr" and prefix_loc.Country == "FR")

        # Caret remains in the table cell; a body sentence must still retag via findAll.
        assert apply_language_change(
            doc_id,
            "Bonjour le corps.",
            "fr-FR",
            start_pos=len("Body intro. "),
            paragraph_text=body_para,
        ) is True

        body_cur = text.createTextCursorByRange(text.getStart())
        body_cur.goRight(len("Body intro. "), False)
        body_cur.goRight(len("Bonjour le corps."), True)
        assert body_cur.getString() == "Bonjour le corps."
        body_loc = body_cur.getPropertyValue("CharLocale")
        assert body_loc.Language == "fr" and body_loc.Country == "FR"
    finally:
        gp.grammar_registry.clear_all()
