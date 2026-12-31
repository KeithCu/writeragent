# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""CI native UNO test: run CI Writer edit actions once on basic_document under all checks."""

from __future__ import annotations

from contextlib import nullcontext
import random
from typing import Any

import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.PageNumberType import CURRENT
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH

from plugin.doc.text_helpers import iter_elements
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Failure, check_edits, classify_known_failures
from tests.edit_checks.recipes import Part, Recipe, build
from tests.edit_checks.writer import (
    WRITER_APP,
    basic_document,
    prepare_writer_document,
    writer_differences,
    writer_prepare_view,
    writer_snapshot,
)
from tests.edit_checks.writer_catalog import (
    ACTIONS_BY_NAME,
    CI_ACTIONS,
    CI_FRESH_DOC,
    CI_SAVE_SKIP,
    FIXTURE_KEYS,
    KNOWN_FAILURES,
    PART_CI_ACTIONS,
)
from tests.testing_utils import logo_32_path
from tests.writer.doc_builders import (
    body_paragraphs,
    insert_named_table,
    reloaded_as_docx,
    seed_styled_body,
    select_phrase,
)

_SEED = 7


def _run_ci_action(
    ctx: Any,
    doc: Any,
    action: Any,
    *,
    initial_snapshot: Any,
    initial_saved: Any,
    check_save: bool,
) -> tuple[list[Failure], list[str]]:
    skipped: list[str] = []
    failures = check_edits(
        ctx,
        doc,
        WRITER_APP,
        [action],
        seed=_SEED,
        skipped=skipped,
        initial_snapshot=initial_snapshot,
        initial_saved=initial_saved,
        check_save=check_save,
    )
    return failures, skipped


def _classify_ci_run(ran_names: list[str], skipped_actions: list[str], all_failures: list[Failure]) -> None:
    assert not skipped_actions, f"actions returned None on basic_document: {skipped_actions!r}"
    problems = classify_known_failures(ran_names, all_failures, KNOWN_FAILURES)
    assert not problems, "writer action edit-check failures:\n" + "\n\n".join(problems)


# Shared CI actions use one document, rebuilt between actions, with one open snapshot and
# one saved baseline. About half of the first-job actions keep the save check.
@native_test(timeout=300)
def test_writer_actions_on_basic_document_uno(ctx: Any) -> None:
    """Every shared CI Writer action runs once on its fixture and passes all checks (modulo KNOWN_FAILURES)."""
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    shared = [action for action in CI_ACTIONS if action.name not in CI_FRESH_DOC]

    # writer_snapshot reads every built-in style (building Preformatted Text), so stay off the shared Writer pool.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        basic_document(doc)
        # writer_snapshot reads every style and materializes it; take that snapshot once and reuse it.
        base_open = WRITER_APP.snapshot(doc)
        base_saved = WRITER_APP.save_snapshots(ctx, doc)
        for idx, action in enumerate(shared):
            if idx > 0:
                basic_document(doc)
            act_failures, step_skipped = _run_ci_action(
                ctx,
                doc,
                action,
                initial_snapshot=base_open,
                initial_saved=base_saved,
                check_save=action.name not in CI_SAVE_SKIP,
            )
            if step_skipped:
                skipped_actions.extend(step_skipped)
            else:
                ran_names.append(action.name)
            all_failures.extend(act_failures)

    _classify_ci_run(ran_names, skipped_actions, all_failures)


# Style create/clone/update/import each open a fresh document so user styles cannot leak.
@native_test(timeout=300)
def test_writer_fresh_doc_style_actions_uno(ctx: Any) -> None:
    """The four CI_FRESH_DOC style actions each run on a fresh basic_document with the save check off."""
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    fresh = [action for action in CI_ACTIONS if action.name in CI_FRESH_DOC]
    for action in fresh:
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            basic_document(doc)
            act_failures, step_skipped = _run_ci_action(
                ctx,
                doc,
                action,
                initial_snapshot=None,
                initial_saved=None,
                check_save=False,
            )
            if step_skipped:
                skipped_actions.extend(step_skipped)
            else:
                ran_names.append(action.name)
            all_failures.extend(act_failures)

    _classify_ci_run(ran_names, skipped_actions, all_failures)


# One page, note, section or comment action per tool, without the save check; the other
# actions and every save check are left to the runner.
@native_test(timeout=300)
def test_writer_part_actions_uno(ctx: Any) -> None:
    """One action for each page, note, section and comment tool passes the checks or stands in KNOWN_FAILURES."""
    known = {key: why for key, why in KNOWN_FAILURES.items() if not key[1].startswith("save")}
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as shared:
        basic_document(shared)
        base_open = WRITER_APP.snapshot(shared)
        for action in PART_CI_ACTIONS:
            # Rebuilding a document leaves page style and note settings as the last edit set
            # them, so the edits that change those get a document of their own.
            own_doc = action.tool.startswith("page_") or action.tool == "footnote_update_settings"
            with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) if own_doc else nullcontext(shared) as doc:
                prepare_writer_document(doc, action.name)
                act_failures, step_skipped = _run_ci_action(
                    ctx,
                    doc,
                    action,
                    initial_snapshot=None if own_doc or action.name in FIXTURE_KEYS else base_open,
                    initial_saved=None,
                    check_save=False,
                )
            if step_skipped:
                skipped_actions.extend(step_skipped)
            else:
                ran_names.append(action.name)
            all_failures.extend(act_failures)

    assert not skipped_actions, f"actions returned None on their fixture: {skipped_actions!r}"
    problems = classify_known_failures(ran_names, all_failures, known)
    assert not problems, "writer action edit-check failures:\n" + "\n\n".join(problems)


@native_test(timeout=60)
def test_basic_document_keeps_heading_bold_and_emphasis_italic_uno(ctx: Any) -> None:
    """basic_document leaves Heading 1 bold and Emphasis italic, matching a fresh Writer document."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        basic_document(doc)
        heading = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
        emphasis = doc.getStyleFamilies().getByName("CharacterStyles").getByName("Emphasis")
        assert heading.getPropertyValue("CharWeight") >= 150.0
        assert emphasis.getPropertyValue("CharPosture").value == "ITALIC"


def _anchor_everything(doc: Any, text: Any, at: Any, tag: str) -> None:
    """Put a comment, a bookmark and a footnote at *at* in *text*."""
    note = doc.createInstance("com.sun.star.text.textfield.Annotation")
    note.Author, note.Content = "Ada", f"comment {tag}"
    text.insertTextContent(at, note, False)
    mark = doc.createInstance("com.sun.star.text.Bookmark")
    mark.setName(f"mark_{tag}")
    text.insertTextContent(at, mark, False)
    text.insertTextContent(at, doc.createInstance("com.sun.star.text.Footnote"), False)


def _table_with_anchors(doc: Any) -> None:
    text = doc.getText()
    text.setString("Intro.")
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    table = insert_named_table(doc, "Anchors", 2, 2, {"A1": "a", "B1": "b", "A2": "c", "B2": "d"}, at=text.getEnd())
    for name in table.getCellNames():
        cell = table.getCellByName(name)
        _anchor_everything(doc, cell, cell.getEnd(), name)
    note = doc.getFootnotes().getByIndex(0)
    inner = doc.createInstance("com.sun.star.text.Bookmark")
    inner.setName("mark_in_note")
    note.insertTextContent(note.getEnd(), inner, False)
    cell = table.getCellByName("A1")
    picture = doc.createInstance("com.sun.star.text.TextGraphicObject")
    picture.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    picture.setPropertyValue("AnchorType", AT_PARAGRAPH)
    picture.setPropertyValue("Width", 1000)
    picture.setPropertyValue("Height", 1000)
    cell.insertTextContent(cell.getStart(), picture, False)
    _anchor_everything(doc, text, body_paragraphs(text)[0].getEnd(), "outside")
    doc.getUndoManager().clear()


@native_test(timeout=180)
def test_deleting_cells_allows_only_what_was_anchored_in_them_uno(ctx: Any) -> None:
    for name in ("delete the table", "delete a row", "delete a column"):
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            _table_with_anchors(doc)
            before = WRITER_APP.snapshot(doc)
            view = writer_prepare_view(ctx, doc, before)
            call = ACTIONS_BY_NAME[name].make(view, random.Random(_SEED))
            assert call is not None
            result = TestingFactory.execute_tool(doc, ctx, ACTIONS_BY_NAME[name].tool, call.args, doc_type="writer")
            assert result["status"] == "ok", result
            after = WRITER_APP.snapshot(doc)
            assert call.landed(before, after), name
            assert writer_differences(before, after, call.allowed) == [], name

            # A comment and a bookmark outside the table that are gone still fail.
            doc.getBookmarks().getByName("mark_outside").dispose()
            for field in list(iter_elements(doc.getTextFields().createEnumeration())):
                if field.supportsService("com.sun.star.text.textfield.Annotation") and field.Content == "comment outside":
                    field.dispose()
            diffs = writer_differences(before, WRITER_APP.snapshot(doc), call.allowed)
            assert any("comments" in d for d in diffs) and any("bookmarks" in d for d in diffs), diffs


@native_test(timeout=120)
def test_header_table_allows_the_bookmark_on_the_replaced_text_uno(ctx: Any) -> None:
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        text = doc.getText()
        text.setString("Body text.")
        style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        style.setPropertyValue("HeaderIsOn", True)
        header = style.getPropertyValue("HeaderText")
        header.setString("Old header")
        for story, name in ((header, "in_header"), (text, "in_body")):
            cursor = story.createTextCursor()
            cursor.gotoEnd(True)
            mark = doc.createInstance("com.sun.star.text.Bookmark")
            mark.setName(name)
            story.insertTextContent(cursor, mark, True)
        before = WRITER_APP.snapshot(doc)
        view = writer_prepare_view(ctx, doc, before)
        call = ACTIONS_BY_NAME["put a table in the header"].make(view, random.Random(_SEED))
        assert call is not None
        result = TestingFactory.execute_tool(doc, ctx, "page_set_header_footer_text", call.args, doc_type="writer")
        assert result["status"] == "ok", result
        after = WRITER_APP.snapshot(doc)
        assert call.landed(before, after)
        assert writer_differences(before, after, call.allowed) == []
        doc.getBookmarks().getByName("in_body").dispose()
        assert writer_differences(before, WRITER_APP.snapshot(doc), call.allowed)


@native_test(timeout=180)
def test_snapshot_marks_a_docx_contents_title_uno(ctx: Any) -> None:
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        parts = (Part("heading", "body", {"text": "Alder"}), Part("toc", "body"), Part("section", "body"), Part("paragraph", "body"))
        build(doc, Recipe("toc", parts))
        with reloaded_as_docx(ctx, doc) as reloaded:
            snap = writer_snapshot(reloaded)
            index_texts = [b["text"] for b, section in zip(snap["body"], snap["body_sections"]) if section == "<index>"]
            assert len(index_texts) == 2, list(zip(snap["body_sections"], snap["body"]))
            # A section outside the index keeps its own name.
            assert [s for s in snap["body_sections"] if s not in (None, "<index>")], snap["body_sections"]


@native_test(timeout=120)
def test_snapshot_ignores_a_page_number_in_marked_text_uno(ctx: Any) -> None:
    """A page number in letters follows the layout inside bookmarks and comments, as in the body."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        text = doc.getText()
        text.insertString(text.createTextCursor(), "\r".join(["line %d" % i for i in range(45)] + ["last on "]), False)
        field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
        field.NumberingType = 0  # CHARS_UPPER_LETTER
        field.SubType = CURRENT
        text.insertTextContent(text.getEnd(), field, False)
        cursor = text.createTextCursorByRange(body_paragraphs(text)[-1].getStart())
        cursor.gotoEndOfParagraph(True)
        mark = doc.createInstance("com.sun.star.text.Bookmark")
        mark.setName("B1")
        text.insertTextContent(cursor, mark, True)
        before = writer_snapshot(doc)
        style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        style.setPropertyValue("TopMargin", 15000)
        assert writer_snapshot(doc)["parts"]["bookmarks"] == before["parts"]["bookmarks"]
        cursor.setString("changed")
        assert writer_snapshot(doc)["parts"]["bookmarks"] != before["parts"]["bookmarks"]


@native_test(timeout=120)
def test_own_color_chars_uno(ctx: Any) -> None:
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        seed_styled_body(doc, [("Heading 1", "plain"), ("Heading 1", "whole paragraph"), ("Heading 1", "one word")])
        paras = body_paragraphs(doc.getText())
        paras[1].setPropertyValue("CharColor", 0x123456)
        word = select_phrase(doc.getText(), paras[2], "one")
        word.setPropertyValue("CharColor", 0x123456)
        view = writer_prepare_view(ctx, doc, writer_snapshot(doc))
        assert view["own_color_chars"]() == {1: frozenset(range(len("whole paragraph"))), 2: frozenset(range(3))}
