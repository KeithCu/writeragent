# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the edit-checks harness, starter Writer actions, and planted faults."""

from __future__ import annotations

import copy
import os
import random
import shutil
import tempfile
import unittest
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import PropertyValue
from com.sun.star.table import BorderLine2
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH
from com.sun.star.util import DateTime

from plugin.doc.compound_undo import UndoLock
from plugin.framework.i18n import _
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, logo_32_path
from plugin.writer.edit_locks import table_has_formatting
from plugin.writer.html_replace import _table_has_visible_border
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING
from tests.edit_checks import writer as writer_checks
from tests.edit_checks.blind_spots import WRITER_BLIND_SPOT_KINDS, format_report, probe_object
from tests.edit_checks.core import Action, Call, CheckName, Failure, check_edits, classify_known_failures, edit_rng, run_with_fault
from tests.edit_checks.faults import (
    FAULT_BOOKMARK_LOST,
    FAULT_HEADER_PICTURE_LOST,
    PLANTED_FAULTS,
    SNAPSHOT_PROPERTY_FAULTS,
    clean_writer_char_color_clears_theme,
    fault_writer_char_color_leaves_theme,
)
from tests.edit_checks.generic_faults import GENERIC_FAULTS, can_attempt_fault
from tests.edit_checks.recipes import RECIPES_BY_NAME, build
from tests.edit_checks.runner import (
    DEFAULT_SEED,
    registered_suites,
    run_clean_action,
    run_fault_step,
)
from tests.edit_checks.saved_files import check_saved_file
from tests.edit_checks.writer import (
    ADD_COMMENT,
    Allowed,
    AnchorBlocks,
    DocObjectSplit,
    EMPTY_DOC_OBJECTS,
    REPLACE_WORD,
    SET_HEADER_TEXT,
    SET_TABLE_CELL,
    WRITER_ACTIONS,
    WRITER_APP,
    basic_document,
    check_fresh_heading_styles,
    dedup_hf_shapes,
    heading_style_differences,
    heading_style_looks,
    normalise_raw_snapshot,
    writer_blind_spot_examples,
    writer_differences,
    writer_save_differences,
    writer_save_snapshots,
    writer_snapshot,
    writer_undo_cleared,
)
from tests.edit_checks.writer_actions import ACTIONS_BY_NAME, KNOWN_FAILURES
from tests.writer import roundtrip
from tests.writer.corpus_fixture import write_word_contract
from tests.writer.doc_builders import (
    add_comment,
    body_elements,
    body_paragraphs,
    insert_form_field,
    insert_named_table,
    reloaded_as_docx,
    seed_styled_body,
    wipe_writer_doc,
)
from tests.writer.roundtrip import (
    differences as roundtrip_differences,
    rank_shape_zorders,
    snapshot as raw_writer_snapshot,
    visible,
)

@dataclass(frozen=True)
class _BaselineResult:
    base_saved: dict[str, Any]
    by_action: dict[str, list[str]]
    ran_names: list[str]
    all_failures: list[Failure]
    needs_rebuild: bool


def _wipe_fixture_residue(doc: Any, default_left_margin: int | None) -> None:
    """Clear fixture objects, direct formatting, and page-margin drift before re-seeding *doc*."""
    wipe_writer_doc(doc)
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    if default_left_margin is not None and int(page_style.getPropertyValue("LeftMargin")) != default_left_margin:
        page_style.setPropertyValue("LeftMargin", default_left_margin)


def _build_fixture_doc(
    doc: Any,
    *,
    with_header: bool = True,
    default_left_margin: int | None = None,
) -> None:
    """Populate *doc* with a heading, styled paragraphs (one bold word), list, table, footnote, comment, and header."""
    _wipe_fixture_residue(doc, default_left_margin)
    seed_styled_body(
        doc,
        [
            ("Heading 1", "Service Agreement"),
            ("Text body", "The vendor delivers alpha hardware on schedule."),
            ("Text body", "Payment terms follow standard billing."),
            ("Text body", "Confidentiality survives termination of this contract."),
            ("Standard", "First milestone deliverable"),
            ("Standard", "Second milestone deliverable"),
            ("Text body", "Signed by both parties."),
        ],
    )
    paras = body_paragraphs(doc.getText())

    # Bold "alpha" in paragraph 1.
    bold_start = paras[1].getString().index("alpha")
    bold_cur = doc.getText().createTextCursorByRange(paras[1].getStart())
    bold_cur.goRight(bold_start, False)
    bold_cur.goRight(len("alpha"), True)
    bold_cur.setPropertyValue("CharWeight", 150.0)

    # Footnote on paragraph 2.
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    doc.getText().insertTextContent(paras[2].getEnd(), footnote, False)
    footnote.getText().setString("Net thirty days from invoice.")

    # Range comment on paragraph 3.
    phrase = "survives termination"
    comment_start = paras[3].getString().index(phrase)
    comment_cur = doc.getText().createTextCursorByRange(paras[3].getStart())
    comment_cur.goRight(comment_start, False)
    comment_cur.goRight(len(phrase), True)
    add_comment(doc, comment_cur, "Alice", "Check duration")

    # Numbered list on paragraphs 4 and 5.
    for list_para in (paras[4], paras[5]):
        list_para.setPropertyValue("NumberingStyleName", "Numbering 123")

    # Table before the closing paragraph.
    closing_el = body_elements(doc.getText())[6]
    insert_named_table(
        doc,
        "ScheduleTable",
        2,
        2,
        {"A1": "Phase", "B1": "Status", "A2": "Design", "B2": "Pending"},
        at=closing_el.getStart(),
    )

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    if with_header:
        page_style.setPropertyValue("HeaderIsOn", True)
        header_text = page_style.getPropertyValue("HeaderText")
        header_text.setString("Project Header — Page ")
        page_num = doc.createInstance("com.sun.star.text.textfield.PageNumber")
        header_text.insertTextContent(header_text.getEnd(), page_num, False)
    elif page_style.getPropertyValue("HeaderIsOn") is True:
        page_style.setPropertyValue("HeaderIsOn", False)

    doc.getUndoManager().clear()


def _make_fixture_preparer(doc: Any) -> Any:
    std_page = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    default_left = int(std_page.getPropertyValue("LeftMargin"))
    return lambda: _build_fixture_doc(doc, default_left_margin=default_left)


_BASELINE_CACHE: dict[int, tuple[dict[str, Any], dict[str, list[str]]]] = {}


def _ensure_baseline(ctx: Any, doc: Any, prepare: Any) -> _BaselineResult:
    """Run all six starter actions once per UNO context, caching ``base_saved`` and per-action clean results."""
    prepare()
    base_open = WRITER_APP.snapshot(doc)
    base_saved = WRITER_APP.save_snapshots(ctx, doc)
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    by_action: dict[str, list[str]] = {}
    needs_rebuild = False

    for action in WRITER_ACTIONS:
        assert action.make(base_open, edit_rng(DEFAULT_SEED, action.name)) is not None, (
            f"{action.name}.make() returned None on the fixture document"
        )
        ran_names.append(action.name)
        act_failures, needs_rebuild = run_clean_action(
            ctx,
            doc,
            WRITER_APP,
            action,
            seed=DEFAULT_SEED,
            initial_saved=base_saved,
            base_open=base_open,
            prepare=prepare,
            needs_rebuild=needs_rebuild,
        )
        all_failures.extend(act_failures)
        by_action[action.name] = classify_known_failures([action.name], act_failures, KNOWN_FAILURES)

    _BASELINE_CACHE[id(ctx)] = (base_saved, by_action)
    return _BaselineResult(
        base_saved=base_saved,
        by_action=by_action,
        ran_names=ran_names,
        all_failures=all_failures,
        needs_rebuild=needs_rebuild,
    )


@native_test(timeout=120)
def test_writer_six_actions_uno(ctx: Any) -> None:
    """All six starter Writer actions pass every check (modulo KNOWN_FAILURES) on the fixture document."""
    # writer_snapshot reads every built-in style (including Preformatted Text), which would pollute the shared Writer pool.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        prepare = _make_fixture_preparer(doc)
        baseline = _ensure_baseline(ctx, doc, prepare)

    action_problems = classify_known_failures(baseline.ran_names, baseline.all_failures, KNOWN_FAILURES)
    assert not action_problems, "edit-check action failures:\n" + "\n\n".join(action_problems)


@native_test(timeout=180)
def test_planted_faults_uno(ctx: Any) -> None:
    """Each planted fault is caught by its expected check, and its base action passes without the fault."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        prepare = _make_fixture_preparer(doc)
        cached = _BASELINE_CACHE.get(id(ctx))
        if cached is None:
            baseline = _ensure_baseline(ctx, doc, prepare)
            base_saved = baseline.base_saved
            clean_problems_by_action = baseline.by_action
            needs_rebuild = baseline.needs_rebuild
        else:
            base_saved, clean_problems_by_action = cached
            prepare()
            needs_rebuild = False

        fault_problems: list[str] = []
        for fault in PLANTED_FAULTS:
            base_problems = clean_problems_by_action[fault.action.name]
            if base_problems:
                fault_problems.append(f"{fault.name} failed without fault:\n" + "\n".join(base_problems))
                continue

            if needs_rebuild:
                prepare()
            else:
                doc.getUndoManager().clear()
            failures = run_with_fault(
                ctx,
                doc,
                WRITER_APP,
                fault,
                seed=DEFAULT_SEED,
                initial_saved=base_saved,
            )
            needs_rebuild = any(f.check in ("undo", "refused") for f in failures)
            caught = {f.check for f in failures}
            if not (caught & fault.caught_by):
                fault_problems.append(
                    f"{fault.name}: expected {sorted(fault.caught_by)}, got {sorted(caught)} ({failures!r})"
                )

    assert not fault_problems, "planted fault check failures:\n" + "\n".join(fault_problems)


def _build_snapshot_faults_doc(doc: Any) -> None:
    """Populate *doc* with one object from every expanded Writer snapshot property group."""
    seed_styled_body(
        doc,
        [
            ("Heading 1", "Snapshot Coverage"),
            ("Text body", "Alpha target paragraph for replacement checks."),
            ("Text body", "Section body text."),
            ("Text body", "Anchor paragraph for objects."),
        ],
    )
    paras = body_paragraphs(doc.getText())

    # Header enabled so FirstIsShared and HeaderBodyDistance are active.
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    page_style.getPropertyValue("HeaderText").setString("Header Text")

    # Table with 2 rows.
    insert_named_table(
        doc,
        "RichPropsTable",
        2,
        2,
        {"A1": "Key", "B1": "Val", "A2": "One", "B2": "Two"},
        at=paras[3].getStart(),
    )

    # Drawing shape.
    shp = doc.createInstance("com.sun.star.drawing.CustomShape")
    shp.setSize(Size(3000, 1200))
    shp.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[3].getEnd(), shp, False)
    shp.setPosition(Point(1000, 500))
    shp.setString("Shape label")

    # Embedded chart with title and data.
    ole = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
    ole.setPropertyValue("CLSID", "12DCAE26-281F-416F-a234-c3086127382e")
    ole.setSize(Size(6000, 4000))
    doc.getText().insertTextContent(paras[3].getEnd(), ole, False)
    chart_doc = ole.getEmbeddedObject()
    chart_doc.setPropertyValue("HasMainTitle", True)
    chart_doc.getTitle().String = "Baseline Chart"
    chart_data = chart_doc.getData()
    chart_data.setRowDescriptions(("Q1", "Q2"))
    chart_data.setColumnDescriptions(("Sales", "Costs"))
    chart_data.setData(((10.0, 5.0), (20.0, 8.0)))

    # Picture.
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
    pic.setSize(Size(1000, 1000))
    doc.getText().insertTextContent(paras[3].getEnd(), pic, False)
    pic.setPropertyValue("Description", "Baseline picture")

    # Frame.
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(3000, 1000))
    doc.getText().insertTextContent(paras[3].getEnd(), frame, False)
    frame.getText().setString("Frame content")

    # Section.
    sec_cur = doc.getText().createTextCursorByRange(paras[2].getStart())
    sec_cur.gotoRange(paras[2].getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("CoverageSection")
    doc.getText().insertTextContent(sec_cur, sec, True)

    # Two parent comments + a reply to parent 1.
    c1 = doc.createInstance("com.sun.star.text.textfield.Annotation")
    c1.setPropertyValue("Name", "Comment1")
    c1.setPropertyValue("Author", "Alice")
    c1.setPropertyValue("Content", "Parent one")
    doc.getText().insertTextContent(paras[0].getEnd(), c1, False)

    c2 = doc.createInstance("com.sun.star.text.textfield.Annotation")
    c2.setPropertyValue("Name", "Comment2")
    c2.setPropertyValue("Author", "Carol")
    c2.setPropertyValue("Content", "Parent two")
    doc.getText().insertTextContent(paras[0].getEnd(), c2, False)

    reply = doc.createInstance("com.sun.star.text.textfield.Annotation")
    reply.setPropertyValue("Name", "Reply1")
    reply.setPropertyValue("Author", "Bob")
    reply.setPropertyValue("Content", "Reply note")
    reply.setPropertyValue("ParentName", "Comment1")
    doc.getText().insertTextContent(paras[0].getEnd(), reply, False)

    # Unused paragraph style.
    pfam = doc.getStyleFamilies().getByName("ParagraphStyles")
    unused = doc.createInstance("com.sun.star.style.ParagraphStyle")
    pfam.insertByName("UnusedStyle", unused)

    # Document metadata + custom property.
    dp = doc.getDocumentProperties()
    dp.Title = "Baseline Title"
    dp.Subject = "Baseline Subject"
    dp.Keywords = ("alpha", "beta")
    dp.getUserDefinedProperties().addProperty("ClientCode", 0, "ACME-001")

    doc.getUndoManager().clear()


@native_test(timeout=120)
def test_planted_snapshot_property_faults_uno(ctx: Any) -> None:
    """Every expanded Writer snapshot property group catches its planted fault via ``neighbours``."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        _build_snapshot_faults_doc(doc)
        clean = check_edits(ctx, doc, WRITER_APP, [REPLACE_WORD], seed=DEFAULT_SEED, check_save=False)
        assert clean == [], f"clean edit failed on snapshot-coverage fixture: {clean!r}"

    problems: list[str] = []
    for fault in SNAPSHOT_PROPERTY_FAULTS:
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            _build_snapshot_faults_doc(doc)
            failures = run_with_fault(ctx, doc, WRITER_APP, fault, seed=DEFAULT_SEED)
            caught = {f.check for f in failures}
            if not (caught & fault.caught_by):
                problems.append(
                    f"{fault.name}: expected {sorted(fault.caught_by)}, got {sorted(caught)} ({failures!r})"
                )
                continue
            details = "\n".join(f.details for f in failures if f.check in fault.caught_by)
            missing = [path for path in fault.expected_paths if path not in details]
            if missing:
                problems.append(f"{fault.name}: missing expected paths {missing!r} in:\n{details}")

    assert not problems, "snapshot property fault failures:\n" + "\n".join(problems)


@native_test(timeout=900)
def test_blind_spots_report_uno(ctx: Any) -> None:
    """On-demand blind-spot report for Writer; skipped in CI unless ``WRITERAGENT_BLIND_SPOTS`` is set."""
    mode = os.environ.get("WRITERAGENT_BLIND_SPOTS")
    if not mode:
        raise unittest.SkipTest("set WRITERAGENT_BLIND_SPOTS=writer|raw|1 to run the blind-spot report")
    snap_fn = (lambda d: raw_writer_snapshot(d, styles=True)) if mode == "raw" else writer_snapshot
    only = {k.strip() for k in os.environ.get("WRITERAGENT_BLIND_SPOTS_KINDS", "").split(",") if k.strip()}
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        examples = writer_blind_spot_examples(doc)
        valid_kinds = [kind for kind, _obj in examples]
        assert tuple(valid_kinds) == WRITER_BLIND_SPOT_KINDS, (valid_kinds, WRITER_BLIND_SPOT_KINDS)
        unknown = sorted(only - set(valid_kinds))
        if unknown:
            raise AssertionError(f"Unknown blind-spot kind(s): {unknown}. Valid kinds: {valid_kinds}")
        if only:
            examples = [(kind, obj) for kind, obj in examples if kind in only]
        reports = []
        base_json: str | None = None
        with UndoLock(doc):
            for kind, obj in examples:
                report, base_json = probe_object(kind, obj, doc, snap_fn, base_json=base_json)
                reports.append(report)
                print(format_report([report]), flush=True)
    if len(reports) > 1:
        print(format_report(reports), flush=True)


@native_test(timeout=120)
def test_snapshot_undo_docx_lists_utc_and_page_style_uno(ctx: Any) -> None:
    """Snapshot leaves undo/redo intact; .docx lists, UTC custom dates, Landscape page style, and picture-only allowance pass."""
    # 1. Taking a snapshot must not materialize built-in numbering styles or alter undo/redo stacks.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        doc.getText().setString("Alpha")
        doc.getText().setString("Beta")
        um = doc.getUndoManager()
        um.undo()
        before_undo = list(um.getAllUndoActionTitles())
        before_redo = list(um.getAllRedoActionTitles())
        assert before_undo and before_redo
        raw_writer_snapshot(doc, styles=True)
        writer_snapshot(doc)
        assert list(um.getAllUndoActionTitles()) == before_undo
        assert list(um.getAllRedoActionTitles()) == before_redo

        # Materializing Numbering 123 must not trigger a false neighbours alarm on styles.NumberingStyles.
        s0 = writer_snapshot(doc)
        para = body_paragraphs(doc.getText())[0]
        para.setPropertyValue("NumberingStyleName", "Numbering 123")
        s1 = writer_snapshot(doc)
        assert writer_differences(s0, s1, Allowed(replaced=1)) == []

    # 2. Inserting a <ul> passes check_edits including .odt and .docx save (ListLabel / WWNum helpers ignored).
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        seed_styled_body(doc, [("Text body", "Alpha words"), ("Text body", "Beta words"), ("Text body", "Gamma words")])
        doc.getUndoManager().clear()
        insert_ul: Action[dict[str, Any], Allowed] = Action(
            "insert_ul",
            "apply_content",
            "text",
            lambda _v, _r: Call(
                args={"target": "end", "content": "<ul><li>First item</li><li>Second item</li></ul>"},
                allowed=Allowed(added=2),
                landed=lambda b, a: len(a["body"]) == len(b["body"]) + 2,
            ),
        )
        assert check_edits(ctx, doc, WRITER_APP, [insert_ul], seed=DEFAULT_SEED, check_save=True) == []

    # 3. Custom UTC DateTime property survives .odt and .docx save/reload cleanly.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        doc.getText().setString("Signed contract text.")
        utc_dt = DateTime(0, 0, 0, 0, 4, 5, 2026, True)
        doc.getDocumentProperties().getUserDefinedProperties().addProperty("SignedUtc", 0, utc_dt)
        doc.getUndoManager().clear()
        open_snap = writer_snapshot(doc)
        saved = writer_save_snapshots(ctx, doc)
        assert open_snap["parts"]["document"]["custom"]["SignedUtc"] == (2026, 5, 4, 0, 0, 0, 0, 0)
        assert saved[".odt"]["parts"]["document"]["custom"]["SignedUtc"] == (2026, 5, 4, 0, 0, 0, 0, 0)

    # 4. Switching a page to Landscape with page/header/footer allowed causes no styles.PageStyles false alarm,
    #    while deleting an unused page style IS caught.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        doc.getText().setString("Portrait page.")
        page_fams = doc.getStyleFamilies().getByName("PageStyles")
        custom_ps = doc.createInstance("com.sun.star.style.PageStyle")
        page_fams.insertByName("UnusedPageStyle", custom_ps)
        s_before = writer_snapshot(doc)
        body_paragraphs(doc.getText())[0].setPropertyValue("PageDescName", "Landscape")
        s_landscape = writer_snapshot(doc)
        assert (
            writer_differences(
                s_before, s_landscape, Allowed(replaced=1, parts=frozenset({"page", "header", "footer"}))
            )
            == []
        )
        page_fams.removeByName("UnusedPageStyle")
        s_deleted = writer_snapshot(doc)
        del_diffs = writer_differences(
            s_before, s_deleted, Allowed(replaced=1, parts=frozenset({"page", "header", "footer"}))
        )
        assert any("styles.PageStyles.UnusedPageStyle" in d for d in del_diffs), del_diffs

    # 5. Editing a picture with only graphics allowed produces no duplicate diff under shapes.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        doc.getText().setString("Picture paragraph.")
        pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
        pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
        pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
        pic.setSize(Size(1000, 1000))
        doc.getText().insertTextContent(body_paragraphs(doc.getText())[0].getEnd(), pic, False)
        pic.setPropertyValue("Description", "Before alt")
        s_pic_before = writer_snapshot(doc)
        pic.setPropertyValue("Description", "After alt")
        s_pic_after = writer_snapshot(doc)
        assert writer_differences(s_pic_before, s_pic_after, Allowed(parts=frozenset({"graphics"}))) == []

    # 6. A textless rotated header shape keeps its RotateAngle when pages are added (copies report 0).
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        text = doc.getText()
        text.setString("Page one body.")
        ps = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        ps.setPropertyValue("HeaderIsOn", True)
        hdr = ps.getPropertyValue("HeaderText")
        hdr.setString("Letterhead")
        rot_shp = doc.createInstance("com.sun.star.drawing.CustomShape")
        rot_shp.setName("RotatedLogo")
        rot_shp.setPropertyValue("AnchorType", AT_PARAGRAPH)
        rot_shp.setSize(Size(2000, 800))
        hdr.insertTextContent(hdr.getStart(), rot_shp, False)
        rot_shp.setPropertyValue("RotateAngle", 3000)
        doc.reformat()
        s_one_page = writer_snapshot(doc)
        for p_idx in range(3):
            cur = text.createTextCursorByRange(text.getEnd())
            text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
            next_p = body_paragraphs(text)[-1]
            next_p.setPropertyValue("BreakType", uno.Enum("com.sun.star.style.BreakType", "PAGE_BEFORE"))
            text.insertString(next_p.getEnd(), f"Added page {p_idx + 2}.", False)
        doc.reformat()
        s_multi_page = writer_snapshot(doc)
        assert writer_differences(s_one_page, s_multi_page, Allowed(added=3)) == []


@native_test(timeout=60)
def test_header_enable_resets_undo_baseline_uno(ctx: Any) -> None:
    """Switching a header on clears LibreOffice undo; the tool warns and undo checks resume after it."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        _build_fixture_doc(doc, with_header=False)
        failures = check_edits(
            ctx,
            doc,
            WRITER_APP,
            [REPLACE_WORD, SET_HEADER_TEXT, SET_TABLE_CELL],
            seed=DEFAULT_SEED,
        )
    assert failures == [], failures


@native_test(timeout=300)
def test_generic_faults_smoke_uno(ctx: Any) -> None:
    """CI smoke check: run one planted generic fault of each of the 8 kinds on one action per registered app."""
    problems: list[str] = []
    for suite in registered_suites():
        with TestingFactory.native_doc(ctx, doc_type=suite.doc_type, reuse=False if suite.doc_type == "writer" else None) as doc:
            prepare = suite.make_preparer(ctx, doc)
            prepare()
            base_open = suite.app.snapshot(doc)
            base_view = suite.app.prepare_view(ctx, doc, base_open) if suite.app.prepare_view is not None else base_open
            base_saved = suite.app.save_snapshots(ctx, doc)
            needs_rebuild = False
            baseline_failed_by_action: dict[str, frozenset[CheckName]] = {}
            baseline_checked_save: set[str] = set()

            for fault in GENERIC_FAULTS:
                fault_needs_save = "save" in fault.caught_by
                ran_applicable = False
                for action in suite.actions:
                    if not can_attempt_fault(action, base_view, fault, DEFAULT_SEED):
                        continue
                    need_clean = action.name not in baseline_failed_by_action or (
                        fault_needs_save and action.name not in baseline_checked_save
                    )
                    if need_clean:
                        clean_failures, needs_rebuild = run_clean_action(
                            ctx,
                            doc,
                            suite.app,
                            action,
                            seed=DEFAULT_SEED,
                            initial_saved=base_saved,
                            base_open=base_open,
                            prepare=prepare,
                            needs_rebuild=needs_rebuild,
                            check_save=fault_needs_save,
                        )
                        baseline_failed_by_action[action.name] = baseline_failed_by_action.get(
                            action.name, frozenset()
                        ) | frozenset(f.check for f in clean_failures)
                        if fault_needs_save:
                            baseline_checked_save.add(action.name)

                    outcome, needs_rebuild = run_fault_step(
                        ctx,
                        doc,
                        suite.app,
                        action,
                        fault,
                        seed=DEFAULT_SEED,
                        initial_saved=base_saved,
                        base_open=base_open,
                        prepare=prepare,
                        needs_rebuild=needs_rebuild,
                        baseline_failed=baseline_failed_by_action[action.name],
                    )
                    if outcome.status == "inapplicable":
                        continue
                    ran_applicable = True
                    if outcome.status != "caught":
                        problems.append(f"{suite.doc_type} / {action.name} / {fault.name}: {outcome.reason}")
                    break
                if not ran_applicable:
                    problems.append(f"{suite.doc_type} / {fault.name}: no applicable action found")

    assert not problems, "generic fault smoke failures:\n" + "\n".join(problems)


def _pure_para(
    text: str,
    style: str = "Standard",
    *,
    list_label: str = "",
    numbering_style: str = "",
    runs: list[tuple[Any, ...]] | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "ParaStyleName": style,
        "NumberingStyleName": numbering_style,
        "NumberingLevel": 0 if list_label else None,
        "ListLabelString": list_label,
        "PageDescName": None,
        "PageNumberOffset": None,
        "runs": ([("text", (), text)] if text else []) if runs is None else runs,
        "anchored": [],
    }


def _pure_table(name: str, cells: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {
        "table_name": name,
        "rows": 1,
        "cols": len(cells),
        "cell_names": tuple(cname for cname, _txt in cells),
        "Width": 10000,
        "HoriOrient": 6,
        "RepeatHeadline": False,
        "HeaderRowCount": 0,
        "TableColumnSeparators": (),
        "BreakType": "NONE",
        "PageDescName": None,
        "LeftMargin": 0,
        "RightMargin": 0,
        "TopMargin": 0,
        "BottomMargin": 0,
        "BackColor": -1,
        "BackTransparent": True,
        "KeepTogether": False,
        "Split": True,
        "row_props": [{"Height": 0, "IsAutoHeight": True, "SizeType": 0, "BackColor": -1, "BackTransparent": True, "IsSplitAllowed": True}],
        "cells": [(cname, {}, [_pure_para(txt)]) for cname, txt in cells],
    }


def _pure_snap(
    body: list[dict[str, Any]],
    *,
    anchor_blocks: AnchorBlocks | None = None,
    region_heights: dict[str, tuple[int, int]] | None = None,
    **part_overrides: Any,
) -> dict[str, Any]:
    parts: dict[str, Any] = {
        "header": {
            "on": {"Standard": True},
            "props": {"Standard": {}},
            "regions": {"Standard/HeaderText": [_pure_para("Hdr")]},
            "objects": {},
        },
        "footer": {"on": {"Standard": False}, "props": {"Standard": {}}, "regions": {}, "objects": {}},
        "page": {
            "first": ("Standard", None),
            "styles": {"Standard": {"LeftMargin": 2000, "TopMargin": 2000, "BottomMargin": 2000}},
        },
        "notes": [],
        "note_settings": {"footnote": {}, "endnote": {}},
        "comments": [],
        "bookmarks": {},
        "sections": [],
        "frames": [],
        "graphics": [],
        "embedded": [],
        "shapes": (),
        "indexes": 0,
        "styles": {"ParagraphStyles": {}, "CharacterStyles": {}, "FrameStyles": {}, "PageStyles": {}, "NumberingStyles": {}},
        "document": {"Title": "", "Subject": "", "Keywords": (), "Description": "", "custom": {}},
        "redlines": 0,
    }
    parts.update(part_overrides)
    if anchor_blocks is None:
        anchor_blocks = AnchorBlocks(
            bookmarks={name: None for name in parts["bookmarks"]},
            comments=[None] * len(parts["comments"]),
        )
    return {
        "body": body,
        "body_sections": (None,) * len(body),
        "header_table_kinds": {},
        "first_page_style": "Standard",
        "parts": parts,
        "anchor_blocks": anchor_blocks,
        "region_heights": {} if region_heights is None else region_heights,
    }


def _raw_para(
    text: str,
    runs: list[tuple[Any, ...]] | None = None,
    *,
    style: str = "Standard",
    label: str = "",
    numbering_style: str = "",
    pdesc: str = "",
    poffset: int = 0,
    bottom_margin: int = 0,
) -> dict[str, Any]:
    """Minimal raw ``roundtrip.snapshot`` paragraph dict accepted by ``visible()`` and ``normalise_raw_snapshot()``."""
    return {
        "text": text,
        "ParaStyleName": style,
        "NumberingStyleName": numbering_style,
        "NumberingLevel": 0 if label else None,
        "ListLabelString": label,
        "ParaLineSpacing": (0, 100),
        "ParaTopMargin": 0,
        "ParaBottomMargin": bottom_margin,
        "ParaBackColor": -1,
        "ParaAdjust": 0,
        "ParaLeftMargin": 0,
        "ParaRightMargin": 0,
        "ParaFirstLineIndent": 0,
        "ParaTabStops": (),
        "WritingMode": 4,
        "PageDescName": pdesc,
        "BreakType": "NONE",
        "PageNumberOffset": poffset,
        "runs": [] if runs is None else runs,
        "anchored": [],
    }


def _raw_table(name: str, cells: Sequence[tuple[str, str]]) -> dict[str, Any]:
    cprops = {
        "BackColor": -1,
        "VertOrient": 0,
        "TopBorder": None,
        "BottomBorder": None,
        "LeftBorder": None,
        "RightBorder": None,
    }
    return {
        "table": name,
        "rows": 1,
        "cols": len(cells),
        "cell_names": tuple(cname for cname, _txt in cells),
        "Width": 10000,
        "HoriOrient": 6,
        "RepeatHeadline": False,
        "HeaderRowCount": 0,
        "TableColumnSeparators": (),
        "BreakType": "NONE",
        "PageDescName": "",
        "LeftMargin": 0,
        "RightMargin": 0,
        "TopMargin": 0,
        "BottomMargin": 0,
        "BackColor": -1,
        "BackTransparent": True,
        "KeepTogether": False,
        "Split": True,
        "row_props": [{"Height": 0, "IsAutoHeight": True, "SizeType": 0, "BackColor": -1, "BackTransparent": True, "IsSplitAllowed": True}],
        "cells": [(cname, txt, dict(cprops), [_raw_para(txt)]) for cname, txt in cells],
    }


def _raw_shape(shp_type: str, anchor: str, text: str, *, zorder: int = 0) -> dict[str, Any]:
    return {"type": shp_type, "AnchorType": anchor, "text": text, "ZOrder": zorder}


def _raw_doc(
    blocks: list[dict[str, Any]],
    *,
    shapes: tuple[dict[str, Any], ...] = (),
    frames: list[tuple[str, str, dict[str, Any], list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    return {
        "body": blocks,
        "notes": [("Footnotes", "", [])],
        "note_settings": {"footnote": {}, "endnote": {}},
        "bookmarks": {},
        "sections": {},
        "frames": [] if frames is None else frames,
        "graphics": [],
        "embedded": [],
        "shapes": shapes,
        "indexes": (),
        "fields": [],
        "comments": [],
        "first_page_style": "Standard",
        "page_styles": {
            "Standard": {
                "Width": 21000,
                "Height": 29700,
                "IsLandscape": False,
                "LeftMargin": 2000,
                "RightMargin": 2000,
                "TopMargin": 2000,
                "BottomMargin": 2000,
                "HeaderIsOn": True,
                "FooterIsOn": False,
            }
        },
        "page_regions": {},
        "styles": {"ParagraphStyles": {}, "CharacterStyles": {}, "FrameStyles": {}, "PageStyles": {}, "NumberingStyles": {}},
        "document": {"Title": "", "Subject": "", "Keywords": (), "Description": "", "custom": {}},
        "redlines": 0,
    }


@native_test
def test_writer_normalisations_and_allowances_uno(ctx: Any) -> None:
    """Block edit allowances, false-alarm normalisations, save deltas, and tightened landed checks hold."""
    del ctx
    before = _pure_snap([_pure_para("One"), _pure_para("Two"), _pure_para("Three"), _pure_para("Four")])
    replaced_one = _pure_snap([_pure_para("One"), _pure_para("TwoEdited"), _pure_para("Three"), _pure_para("Four")])
    assert writer_differences(before, replaced_one, Allowed(replaced=1)) == []
    assert writer_differences(before, replaced_one, Allowed(replaced=0)) != []

    # Deleting block 0 and duplicating block 3 is 1 removed + 1 added, not 1 replaced.
    shifted = _pure_snap([_pure_para("Two"), _pure_para("Three"), _pure_para("Four"), _pure_para("Four")])
    assert writer_differences(before, shifted, Allowed(replaced=1)) != []
    assert writer_differences(before, shifted, Allowed(added=1, removed=1)) == []

    # Dynamic fields (including Chapter, count, and FileName), footnote shifts, duplicated header shapes, and hoisted first page style.
    b1 = _raw_para(
        "Page 1 ch Alpha words10 file /tmp/a.odt note1",
        [
            ("TextField", ("PageNumber",), "1", (("Offset", 0),)),
            ("TextField", ("Chapter",), "Alpha", ()),
            ("TextField", ("CharacterCount",), "10", ()),
            ("TextField", ("FileName",), "/tmp/a.odt", ()),
            ("Footnote", "1", "Body A"),
        ],
        style="Heading 1",
        label="1.",
        numbering_style="Numbering 123",
        pdesc="First Page",
        poffset=3,
    )
    b2_cover = _raw_para("Cover", pdesc="First Page", poffset=3)
    b2_shifted = _raw_para(
        "Page 2 ch AlphaEdited words42 file /tmp/b.odt note2",
        [
            ("TextField", ("PageNumber",), "2", (("Offset", 0),)),
            ("TextField", ("Chapter",), "AlphaEdited", ()),
            ("TextField", ("CharacterCount",), "42", ()),
            ("TextField", ("FileName",), "/tmp/b.odt", ()),
            ("Footnote", "2", "Body A"),
        ],
        style="Heading 1",
        label="2.",
        numbering_style="Numbering 123",
    )
    raw1 = _raw_doc([b1])
    raw2 = _raw_doc([b2_cover, b2_shifted])
    # Per-page copies of a header shape carry distinct raw ZOrders; dedup ignores ZOrder before ranking.
    hdr_copies_1 = list(rank_shape_zorders(dedup_hf_shapes([_raw_shape("CustomShape", "AT_PARAGRAPH", "Logo", zorder=0)])))
    hdr_copies_3 = list(
        rank_shape_zorders(
            dedup_hf_shapes([_raw_shape("CustomShape", "AT_PARAGRAPH", "Logo", zorder=z) for z in (0, 1, 2)])
        )
    )
    assert hdr_copies_1 == hdr_copies_3
    hdr_logo_split_1 = DocObjectSplit(hf_shapes={("header", "Standard/HeaderText"): hdr_copies_1})
    hdr_logo_split_3 = DocObjectSplit(hf_shapes={("header", "Standard/HeaderText"): hdr_copies_3})
    snap1 = normalise_raw_snapshot(raw1, visible(raw1), hdr_logo_split_1)
    snap2 = normalise_raw_snapshot(raw2, visible(raw2), hdr_logo_split_3)
    assert writer_differences(snap1, snap2, Allowed(added=1)) == []

    # Changing footnote text is still caught.
    b2_bad_fn = _raw_para(
        "Page 2 ch AlphaEdited words42 file /tmp/b.odt note2",
        [
            ("TextField", ("PageNumber",), "2", (("Offset", 0),)),
            ("TextField", ("Chapter",), "AlphaEdited", ()),
            ("TextField", ("CharacterCount",), "42", ()),
            ("TextField", ("FileName",), "/tmp/b.odt", ()),
            ("Footnote", "2", "Body CHANGED"),
        ],
        style="Heading 1",
        label="2.",
        numbering_style="Numbering 123",
    )
    raw_bad = _raw_doc([b2_cover, b2_bad_fn])
    assert writer_differences(snap1, normalise_raw_snapshot(raw_bad, visible(raw_bad), hdr_logo_split_3), Allowed(added=1)) != []

    # Fixed DateTime changes are caught while live DateTime changes are ignored.
    fixed1 = _raw_doc([_raw_para("1/5/26", [("TextField", ("DateTime",), "1/5/26", (("IsFixed", True), ("IsDate", True)))])])
    fixed2 = _raw_doc([_raw_para("12/25/26", [("TextField", ("DateTime",), "12/25/26", (("IsFixed", True), ("IsDate", True)))])])
    assert writer_differences(
        normalise_raw_snapshot(fixed1, visible(fixed1), EMPTY_DOC_OBJECTS),
        normalise_raw_snapshot(fixed2, visible(fixed2), EMPTY_DOC_OBJECTS),
    ) != []
    live1 = _raw_doc([_raw_para("1/5/26", [("TextField", ("DateTime",), "1/5/26", (("IsFixed", False), ("IsDate", True)))])])
    live2 = _raw_doc([_raw_para("12/25/26", [("TextField", ("DateTime",), "12/25/26", (("IsFixed", False), ("IsDate", True)))])])
    assert writer_differences(
        normalise_raw_snapshot(live1, visible(live1), EMPTY_DOC_OBJECTS),
        normalise_raw_snapshot(live2, visible(live2), EMPTY_DOC_OBJECTS),
    ) == []

    # Hidden field properties stay out of roundtrip.visible() while remaining visible to writer_differences().
    ref1 = _raw_doc([_raw_para("1", [("TextField", ("GetReference",), "1", (("SourceName", "_Ref1"),))])])
    ref2 = _raw_doc([_raw_para("1", [("TextField", ("GetReference",), "1", (("SourceName", "_Ref2"),))])])
    assert roundtrip_differences(visible(ref1), visible(ref2)) == []
    assert writer_differences(
        normalise_raw_snapshot(ref1, visible(ref1), EMPTY_DOC_OBJECTS),
        normalise_raw_snapshot(ref2, visible(ref2), EMPTY_DOC_OBJECTS),
    ) != []

    # AT_PAGE shapes preserve multiplicity; deleting one of two identical AT_PAGE shapes is caught.
    at_page = _raw_shape("RectangleShape", "AT_PAGE", "")
    sh2 = _raw_doc([_raw_para("")])
    sh1 = _raw_doc([_raw_para("")])
    assert writer_differences(
        normalise_raw_snapshot(sh2, visible(sh2), DocObjectSplit(body_shapes=(at_page, at_page))),
        normalise_raw_snapshot(sh1, visible(sh1), DocObjectSplit(body_shapes=(at_page,))),
    ) != []

    # List label shape: decimal renumbering passes, switching decimal -> alpha fails.
    list_1 = _raw_doc([_raw_para("Item", label="1.", numbering_style="Numbering 123")])
    list_2 = _raw_doc([_raw_para("Item", label="2.", numbering_style="Numbering 123")])
    list_a = _raw_doc([_raw_para("Item", label="A.", numbering_style="Numbering ABC")])
    assert writer_differences(
        normalise_raw_snapshot(list_1, visible(list_1), EMPTY_DOC_OBJECTS),
        normalise_raw_snapshot(list_2, visible(list_2), EMPTY_DOC_OBJECTS),
    ) == []
    assert writer_differences(
        normalise_raw_snapshot(list_1, visible(list_1), EMPTY_DOC_OBJECTS),
        normalise_raw_snapshot(list_a, visible(list_a), EMPTY_DOC_OBJECTS),
    ) != []

    # Frames whose name order and content order differ pair correctly (including tables and multi-para formatting).
    f_before = _raw_doc(
        [_raw_para("")],
        frames=[
            ("Frame1", "AT_PARAGRAPH", {}, [_raw_para("Zulu")]),
            (
                "Frame2",
                "AT_PARAGRAPH",
                {},
                [_raw_para("Able first"), _raw_para("Able second"), _raw_para("Able third", bottom_margin=0)],
            ),
        ],
    )
    f_damaged = _raw_doc(
        [_raw_para("")],
        frames=[
            ("Frame1", "AT_PARAGRAPH", {}, [_raw_para("Zulu")]),
            (
                "Frame2",
                "AT_PARAGRAPH",
                {},
                [_raw_para("Able first"), _raw_para("Able second"), _raw_para("Able third", bottom_margin=900)],
            ),
        ],
    )
    assert writer_differences(
        normalise_raw_snapshot(f_before, visible(f_before), EMPTY_DOC_OBJECTS),
        normalise_raw_snapshot(f_damaged, visible(f_damaged), EMPTY_DOC_OBJECTS),
    ) != []
    f_with_table = _raw_doc(
        [_raw_para("")],
        frames=[
            ("Frame1", "AT_PARAGRAPH", {}, [_raw_para("Zulu")]),
            ("Frame2", "AT_PARAGRAPH", {}, [_raw_table("TableInFrame", [("A1", "Cell")])]),
        ],
    )
    norm_ft = normalise_raw_snapshot(f_with_table, visible(f_with_table), EMPTY_DOC_OBJECTS)
    assert len(norm_ft["parts"]["frames"]) == 2

    # Save check: forgives export losses shared with initial_saved (added block look, merged tables, renamed page styles, multiline comments).
    open_0 = _pure_snap([_pure_para("Keep", style="Text body"), _pure_para("Tail", style="Text body")])
    open_1 = _pure_snap([
        _pure_para("Keep", style="Text body"),
        _pure_para("Added item", style="Standard", list_label="1.", numbering_style="Numbering 123"),
        _pure_para("Tail", style="Text body"),
    ])
    init_docx = _pure_snap([_pure_para("Keep", style="Body Text"), _pure_para("Tail", style="Body Text")])
    final_docx = _pure_snap([
        _pure_para("Keep", style="Body Text"),
        _pure_para("Added item", style="List Paragraph"),
        _pure_para("Tail", style="Body Text"),
    ])
    assert writer_save_differences([open_0, open_1], init_docx, final_docx) == []

    bad_added = copy.deepcopy(final_docx)
    bad_added["body"][1]["text"] = "Corrupted text"
    assert writer_save_differences([open_0, open_1], init_docx, bad_added) != []

    # Save (a): two adjacent tables merged in .docx — both untouched edit elsewhere and editing cell B1 -> B2.
    t1 = _pure_table("T1", [("A1", ""), ("B1", "")])
    t2 = _pure_table("T2", [("A1", ""), ("B1", "")])
    t2_ed = _pure_table("T2", [("A1", ""), ("B1", "CellVal 141")])
    t1_ed = _pure_table("T1", [("A1", "CellVal 252"), ("B1", "")])
    t12 = _pure_table("T1", [("A1", ""), ("B1", ""), ("A2", ""), ("B2", "")])
    t12_ed_b2 = _pure_table("T1", [("A1", ""), ("B1", ""), ("A2", ""), ("B2", "CellVal 141")])
    t12_ed_both = _pure_table("T1", [("A1", "CellVal 252"), ("B1", ""), ("A2", ""), ("B2", "CellVal 141")])
    assert writer_save_differences(
        [_pure_snap([_pure_para("Bravo"), t1, t2]), _pure_snap([_pure_para("BravoX"), t1, t2])],
        _pure_snap([_pure_para("Bravo"), t12]),
        _pure_snap([_pure_para("BravoX"), t12]),
    ) == []
    assert writer_save_differences(
        [_pure_snap([_pure_para("Bravo"), t1, t2]), _pure_snap([_pure_para("Bravo"), t1, t2_ed])],
        _pure_snap([_pure_para("Bravo"), t12]),
        _pure_snap([_pure_para("Bravo"), t12_ed_b2]),
    ) == []
    # Save (b): both adjacent tables edited in one chain (two blocks changed in open, one merged table in .docx).
    assert writer_save_differences(
        [_pure_snap([_pure_para("Bravo"), t1, t2]), _pure_snap([_pure_para("Bravo"), t1_ed, t2_ed])],
        _pure_snap([_pure_para("Bravo"), t12]),
        _pure_snap([_pure_para("Bravo"), t12_ed_both]),
    ) == []
    assert writer_save_differences(
        [_pure_snap([_pure_para("Bravo"), t1, t2]), _pure_snap([_pure_para("Bravo"), t1_ed, t2_ed])],
        _pure_snap([_pure_para("Bravo"), t12]),
        _pure_snap([_pure_para("Bravo"), t12_ed_b2]),
    ) != []

    # Save (c): header holds a Chapter/TableCount field altered by .docx export, and First Page renamed to Standard.
    ch_hdr_open_0 = _pure_snap(
        [_pure_para("Body")],
        header={"on": {"Standard": True}, "regions": {"Standard/HeaderText": [_pure_para("Head \x00field:Chapter\x00")]}, "objects": {}},
    )
    ch_hdr_open_1 = _pure_snap(
        [_pure_para("Body")],
        header={"on": {"Standard": True}, "regions": {"Standard/HeaderText": [_pure_para("Updated header 1234")]}, "objects": {}},
    )
    ch_hdr_docx_0 = _pure_snap(
        [_pure_para("Body")],
        header={
            "on": {"Standard": True},
            "regions": {"Standard/HeaderText": [_pure_para("Head \x00field:GetReference,GetReference\x00")]},
            "objects": {},
        },
    )
    assert writer_save_differences([ch_hdr_open_0, ch_hdr_open_1], ch_hdr_docx_0, ch_hdr_open_1) == []
    assert writer_save_differences([ch_hdr_open_0, ch_hdr_open_1], ch_hdr_docx_0, ch_hdr_docx_0) != []

    # Save (d): replace_word in a paragraph holding a Chapter field that .docx reloads as GetReference.
    ch_body_o0 = _pure_snap([_pure_para("Bravo two \x00field:Chapter\x00")])
    ch_body_o1 = _pure_snap([_pure_para("BravoEdited876 two \x00field:Chapter\x00")])
    ch_body_s0 = _pure_snap([_pure_para("Bravo two \x00field:GetReference,GetReference\x00")])
    ch_body_s1 = _pure_snap([_pure_para("BravoEdited876 two \x00field:GetReference,GetReference\x00")])
    ch_body_wrong = _pure_snap([_pure_para("WrongWord two \x00field:GetReference,GetReference\x00")])
    assert writer_save_differences([ch_body_o0, ch_body_o1], ch_body_s0, ch_body_s1) == []
    assert writer_save_differences([ch_body_o0, ch_body_o1], ch_body_s0, ch_body_s0) != []
    assert writer_save_differences([ch_body_o0, ch_body_o1], ch_body_s0, ch_body_wrong) != []

    # Save (position): an added block saved at the wrong position fails save.
    pos_diffs = writer_save_differences(
        [
            _pure_snap([_pure_para("One"), _pure_para("Two"), _pure_para("Three")]),
            _pure_snap([_pure_para("One"), _pure_para("New"), _pure_para("Two"), _pure_para("Three")]),
        ],
        _pure_snap([_pure_para("One"), _pure_para("Two"), _pure_para("Three")]),
        _pure_snap([_pure_para("One"), _pure_para("Two"), _pure_para("Three"), _pure_para("New")]),
    )
    assert pos_diffs == ["body position 'One' -> 'Three'"], pos_diffs

    # Save (b): .docx renames First Page header to Standard/HeaderTextFirst.
    hdr_open_0 = _pure_snap(
        [_pure_para("Body")],
        header={
            "on": {"First Page": True},
            "regions": {
                "First Page/HeaderText": [_pure_para("")],
                "First Page/HeaderTextFirst": [_pure_para("")],
                "First Page/HeaderTextLeft": [_pure_para("")],
            },
            "objects": {},
        },
    )
    hdr_open_1 = _pure_snap(
        [_pure_para("Body")],
        header={
            "on": {"First Page": True},
            "regions": {
                "First Page/HeaderText": [_pure_para("HeadX")],
                "First Page/HeaderTextFirst": [_pure_para("HeadX")],
                "First Page/HeaderTextLeft": [_pure_para("HeadX")],
            },
            "objects": {},
        },
    )
    hdr_docx_0 = _pure_snap(
        [_pure_para("Body")],
        header={
            "on": {"Standard": True},
            "regions": {
                "Standard/HeaderText": [_pure_para("")],
                "Standard/HeaderTextFirst": [_pure_para("")],
                "Standard/HeaderTextLeft": [_pure_para("")],
            },
            "objects": {},
        },
    )
    hdr_docx_1 = _pure_snap(
        [_pure_para("Body")],
        header={
            "on": {"Standard": True},
            "regions": {
                "Standard/HeaderText": [_pure_para("")],
                "Standard/HeaderTextFirst": [_pure_para("HeadX")],
                "Standard/HeaderTextLeft": [_pure_para("")],
            },
            "objects": {},
        },
    )
    assert writer_save_differences([hdr_open_0, hdr_open_1], hdr_docx_0, hdr_docx_1) == []
    assert writer_save_differences([hdr_open_0, hdr_open_1], hdr_docx_0, hdr_docx_0) != []

    # Save (e): .docx drops line break in a multiline comment when another comment is added or the comment is removed.
    c_old = ("Ann", "para one\npara two", None, False, "Alpha", True)
    c_old_docx = ("Ann", "para onepara two", None, False, "Alpha", True)
    c_new = ("Bob", "new note", None, False, "Bravo", True)
    assert writer_save_differences(
        [_pure_snap([_pure_para("Alpha")], comments=[c_old]), _pure_snap([_pure_para("Alpha")], comments=[c_old, c_new])],
        _pure_snap([_pure_para("Alpha")], comments=[c_old_docx]),
        _pure_snap([_pure_para("Alpha")], comments=[c_old_docx, c_new]),
    ) == []
    assert writer_save_differences(
        [_pure_snap([_pure_para("Alpha")], comments=[c_old]), _pure_snap([_pure_para("Alpha")], comments=[c_old, c_new])],
        _pure_snap([_pure_para("Alpha")], comments=[c_old_docx]),
        _pure_snap([_pure_para("Alpha")], comments=[c_old_docx]),
    ) != []
    assert writer_save_differences(
        [_pure_snap([_pure_para("Alpha")], comments=[c_old]), _pure_snap([_pure_para("Alpha")], comments=[])],
        _pure_snap([_pure_para("Alpha")], comments=[c_old_docx]),
        _pure_snap([_pure_para("Alpha")], comments=[]),
    ) == []
    assert writer_save_differences(
        [_pure_snap([_pure_para("Alpha")], comments=[c_old]), _pure_snap([_pure_para("Alpha")], comments=[])],
        _pure_snap([_pure_para("Alpha")], comments=[c_old_docx]),
        _pure_snap([_pure_para("Alpha")], comments=[c_old_docx]),
    ) != []

    # Save (other parts): losing a change to any non-body/header/footer/comments/notes part fails save.
    for part_name, new_val in (
        ("page", {"first": ("Standard", None), "styles": {"Standard": {"LeftMargin": 3000, "TopMargin": 2000, "BottomMargin": 2000}}}),
        ("note_settings", {"footnote": {"Prefix": "["}, "endnote": {}}),
        ("bookmarks", {"bm1": (True, "One")}),
        ("sections", [{"IsVisible": True, "TextColumns": {"count": 2}}]),
        ("frames", [("AT_PARAGRAPH", {}, [_pure_para("InFrame")])]),
        ("graphics", [("AT_PARAGRAPH", 1000, 1000, {})]),
        ("embedded", [("AS_CHARACTER", "clsid", (1000, 1000), {}, None)]),
        ("shapes", (_raw_shape("RectangleShape", "AT_PAGE", ""),)),
        ("indexes", 1),
        ("styles", {"ParagraphStyles": {"Unused": {"CharHeight": 14.0}}, "CharacterStyles": {}, "FrameStyles": {}, "PageStyles": {}, "NumberingStyles": {}}),
        ("document", {"Title": "New", "Subject": "", "Keywords": (), "Description": "", "custom": {}}),
        ("redlines", 1),
    ):
        s_a = _pure_snap([_pure_para("One")])
        s_b = _pure_snap([_pure_para("One")], **{part_name: new_val})
        assert writer_save_differences([s_a, s_b], s_a, s_a) != [], f"missed lost {part_name}"
        assert writer_save_differences([s_a, s_b], s_a, s_b) == []

    # Save (WWNum / ListLabel / Bullets): editing a WWNum style in open and saved passes save, while neighbours catches it.
    ww_base = _pure_snap(
        [_pure_para("Item")],
        styles={
            "ParagraphStyles": {},
            "CharacterStyles": {},
            "FrameStyles": {},
            "PageStyles": {},
            "NumberingStyles": {"WWNum1": ({"Prefix": "", "Suffix": "."},)},
        },
    )
    ww_edited = _pure_snap(
        [_pure_para("Item")],
        styles={
            "ParagraphStyles": {},
            "CharacterStyles": {},
            "FrameStyles": {},
            "PageStyles": {},
            "NumberingStyles": {"WWNum1": ({"Prefix": "(", "Suffix": ")"},)},
        },
    )
    ww_saved_only = _pure_snap(
        [_pure_para("Item")],
        styles={
            "ParagraphStyles": {},
            "CharacterStyles": {"ListLabel 1": {"CharHeight": 12.0}, "Bullets": {"CharFontName": "OpenSymbol"}},
            "FrameStyles": {},
            "PageStyles": {},
            "NumberingStyles": {"WWNum2": ({"Prefix": "", "Suffix": "."},)},
        },
    )
    assert writer_differences(ww_base, ww_edited) != []
    assert writer_save_differences([ww_base, ww_edited], ww_base, ww_edited) == []
    assert writer_save_differences([_pure_snap([_pure_para("Item")]), _pure_snap([_pure_para("Item")])], _pure_snap([_pure_para("Item")]), ww_saved_only) == []

    # Tightened landed predicates catch damage inside the allowed block/part.
    tbl_before = _pure_snap([_pure_table("T1", [("A1", "keep"), ("B1", "other")])])
    cell_call = SET_TABLE_CELL.make(tbl_before, random.Random(0))
    assert cell_call is not None
    wiped_after = copy.deepcopy(tbl_before)
    target_cell = cell_call.args["cell"]
    for cname, _cp, els in wiped_after["body"][0]["cells"]:
        els[0]["text"] = cell_call.args["text"] if cname == target_cell else ""
        els[0]["runs"] = [("text", (), els[0]["text"])] if els[0]["text"] else []
    assert not cell_call.landed(tbl_before, wiped_after)

    hdg_before = _pure_snap([_pure_para("Service Agreement", style="Heading 1")])
    word_call = REPLACE_WORD.make(hdg_before, random.Random(0))
    assert word_call is not None
    expected_word_text = hdg_before["body"][0]["text"].replace(
        word_call.args["old_content"], word_call.args["content"], 1
    )
    lost_style = _pure_snap([_pure_para(expected_word_text, style="Standard")])
    assert not word_call.landed(hdg_before, lost_style)
    lost_run_look = _pure_snap([
        _pure_para(expected_word_text, style="Heading 1", runs=[("text", (("CharWeight", 150.0),), expected_word_text)])
    ])
    assert not word_call.landed(hdg_before, lost_run_look)

    two_hdr_before = _pure_snap(
        [_pure_para("Body")],
        header={
            "on": {"Standard": True, "Landscape": True},
            "regions": {
                "Standard/HeaderText": [_pure_para("Old")],
                "Landscape/HeaderText": [_pure_para("Keep")],
            },
            "objects": {},
        },
    )
    hdr_call = SET_HEADER_TEXT.make(two_hdr_before, random.Random(0))
    assert hdr_call is not None
    new_hdr_txt = hdr_call.args["content"].removeprefix("<p>").removesuffix("</p>")
    clobbered_other_style = copy.deepcopy(two_hdr_before)
    clobbered_other_style["parts"]["header"]["regions"]["Standard/HeaderText"] = [_pure_para(new_hdr_txt)]
    clobbered_other_style["parts"]["header"]["regions"]["Landscape/HeaderText"] = [_pure_para("Clobbered")]
    assert not hdr_call.landed(two_hdr_before, clobbered_other_style)

    # Word candidates skip words inside or touching TextField runs (e.g. docinfo.Title).
    title_only = _pure_snap([
        _pure_para("xx"),
        _pure_para("ab Title", runs=[("text", (), "ab "), ("TextField", ("docinfo.Title",), "Title", ())]),
    ])
    assert REPLACE_WORD.make(title_only, random.Random(0)) is None
    assert ADD_COMMENT.make(title_only, random.Random(0)) is None
    with_plain_word = _pure_snap([
        _pure_para(
            "Hello Title",
            runs=[("text", (), "Hello "), ("TextField", ("docinfo.Title",), "Title", ())],
        ),
    ])
    picked_word = REPLACE_WORD.make(with_plain_word, random.Random(0))
    assert picked_word is not None and picked_word.args["old_content"] == "Hello"
    picked_comment = ADD_COMMENT.make(with_plain_word, random.Random(0))
    assert picked_comment is not None and picked_comment.args["search"] == "Hello"

    assert writer_undo_cleared({"status": "ok", "warning": _(PAGE_STYLE_UNDO_CLEARED_WARNING)})
    assert not writer_undo_cleared({"status": "ok", "warning": "unrelated"})


def _add_range_bookmark(doc: Any, para: Any, phrase: str, name: str) -> None:
    text = doc.getText()
    start = para.getString().index(phrase)
    cur = text.createTextCursorByRange(para.getStart())
    if start:
        cur.goRight(start, False)
    cur.goRight(len(phrase), True)
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName(name)
    text.insertTextContent(cur, bm, True)


def _add_range_comment(doc: Any, para: Any, phrase: str, author: str, content: str) -> None:
    text = doc.getText()
    start = para.getString().index(phrase)
    cur = text.createTextCursorByRange(para.getStart())
    if start:
        cur.goRight(start, False)
    cur.goRight(len(phrase), True)
    add_comment(doc, cur, author, content)


@native_test(timeout=60)
def test_bookmark_and_comment_around_edited_text_uno(ctx: Any) -> None:
    """Bookmarks/comments overlapping an edited block pass neighbours and save; untouched drift or loss is caught."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        seed_styled_body(
            doc,
            [
                ("Text body", "By Typed Name  "),
                ("Text body", "Keep Alpha here."),
                ("Text body", "By Review Bravo  "),
            ],
        )
        paras = body_paragraphs(doc.getText())
        # Bookmark covering edited text (with trailing spaces) plus a multi-paragraph bookmark spanning paras 0..1.
        _add_range_bookmark(doc, paras[0], "Typed Name  ", "BM_Typed")
        span_cur = doc.getText().createTextCursorByRange(paras[0].getStart())
        span_cur.gotoRange(paras[1].getEnd(), True)
        bm_span = doc.createInstance("com.sun.star.text.Bookmark")
        bm_span.setName("BM_Span")
        doc.getText().insertTextContent(span_cur, bm_span, True)

        # Bookmark and comment on untouched paragraph 1, and a comment around paragraph 2's edited text.
        _add_range_bookmark(doc, paras[1], "Alpha", "BM_Keep")
        _add_range_comment(doc, paras[1], "Alpha", "Alice", "Untouched note")
        _add_range_comment(doc, paras[2], "Review Bravo  ", "Bob", "Edited note")
        doc.getUndoManager().clear()

        # 1. Replacing "Typed" inside BM_Typed and BM_Span passes every check (neighbours, save, undo).
        replace_typed: Action[dict[str, Any], Allowed] = Action(
            "replace_typed",
            "apply_content",
            "text",
            lambda _v, _r: Call(
                args={"target": "search", "old_content": "Typed", "content": "TypedEdited123"},
                allowed=Allowed(replaced=1),
                landed=lambda _b, a: "TypedEdited123" in a["body"][0]["text"],
            ),
        )
        assert check_edits(ctx, doc, WRITER_APP, [replace_typed], seed=DEFAULT_SEED) == []

        # 2. Replacing "Bravo" inside Bob's comment passes neighbours and save (including trailing whitespace).
        replace_bravo: Action[dict[str, Any], Allowed] = Action(
            "replace_bravo",
            "apply_content",
            "text",
            lambda _v, _r: Call(
                args={"target": "search", "old_content": "Bravo", "content": "BravoEdited456"},
                allowed=Allowed(replaced=1),
                landed=lambda _b, a: "BravoEdited456" in a["body"][2]["text"],
            ),
        )
        assert check_edits(ctx, doc, WRITER_APP, [replace_bravo], seed=DEFAULT_SEED) == []

        # 3. Save check tolerates .docx stripping spaces/tabs at line ends of marked text.
        snap_base = writer_snapshot(doc)
        snap_edited = copy.deepcopy(snap_base)
        snap_edited["body"][0]["text"] = "By TypedEdited123 Name"
        snap_edited["parts"]["bookmarks"]["BM_Typed"] = (True, "TypedEdited123 Name \t\nLine two  ")
        snap_edited["parts"]["comments"] = [
            ("Alice", "Untouched note", None, False, "Alpha", True),
            ("Bob", "Edited note", None, False, "Review BravoEdited123 \t", True),
        ]
        saved_init = copy.deepcopy(snap_base)
        saved_init["parts"]["bookmarks"]["BM_Typed"] = (True, "Typed Name")
        saved_init["parts"]["comments"] = [
            ("Alice", "Untouched note", None, False, "Alpha", True),
            ("Bob", "Edited note", None, False, "Review Bravo", True),
        ]
        saved_final = copy.deepcopy(snap_edited)
        saved_final["parts"]["bookmarks"]["BM_Typed"] = (True, "TypedEdited123 Name\nLine two")
        saved_final["parts"]["comments"] = [
            ("Alice", "Untouched note", None, False, "Alpha", True),
            ("Bob", "Edited note", None, False, "Review BravoEdited123", True),
        ]
        assert writer_save_differences([snap_base, snap_edited], saved_init, saved_final) == []

        # 4. Changing marked text on an untouched paragraph's bookmark or comment is still caught.
        clean_edited = copy.deepcopy(snap_base)
        clean_edited["body"][0]["text"] = "By TypedEdited123 Name"
        clean_edited["parts"]["bookmarks"]["BM_Typed"] = (True, "TypedEdited123 Name  ")
        clean_edited["parts"]["bookmarks"]["BM_Span"] = (True, "By TypedEdited123 Name  \nKeep Alpha here.")
        assert writer_differences(snap_base, clean_edited, Allowed(replaced=1)) == []

        untouched_bm_drift = copy.deepcopy(clean_edited)
        untouched_bm_drift["parts"]["bookmarks"]["BM_Keep"] = (True, "Alpha DRIFT")
        bm_drift_diffs = writer_differences(snap_base, untouched_bm_drift, Allowed(replaced=1))
        assert any("BM_Keep" in d for d in bm_drift_diffs), bm_drift_diffs

        untouched_cm_drift = copy.deepcopy(clean_edited)
        untouched_cm_drift["parts"]["comments"] = [
            ("Alice", "Untouched note", None, False, "Alpha DRIFT", True),
            snap_base["parts"]["comments"][1],
        ]
        cm_drift_diffs = writer_differences(snap_base, untouched_cm_drift, Allowed(replaced=1))
        assert any("Alpha DRIFT" in d for d in cm_drift_diffs), cm_drift_diffs

        # 5. Clean REPLACE_WORD passes, and planted fault losing a bookmark is caught under bookmarks.
        doc.getUndoManager().clear()
        clean_word_failures = check_edits(ctx, doc, WRITER_APP, [REPLACE_WORD], seed=DEFAULT_SEED)
        assert clean_word_failures == [], clean_word_failures

        doc.getUndoManager().clear()
        fault_failures = run_with_fault(ctx, doc, WRITER_APP, FAULT_BOOKMARK_LOST, seed=DEFAULT_SEED)
        assert any(f.check == "neighbours" and "bookmarks" in f.details for f in fault_failures), fault_failures

    # 6. Comment covering paragraphs 1-2 when paragraph 2 is removed passes neighbours, save, and undo.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as rdoc:
        seed_styled_body(rdoc, [("Text body", "Alpha first line."), ("Text body", "Bravo second line.")])
        rparas = body_paragraphs(rdoc.getText())
        rcur = rdoc.getText().createTextCursorByRange(rparas[0].getStart())
        rcur.gotoRange(rparas[1].getEnd(), True)
        add_comment(rdoc, rcur, "Ann", "covers both")
        rdoc.getUndoManager().clear()
        delete_second: Action[dict[str, Any], Allowed] = Action(
            "delete_para",
            "apply_content",
            "text",
            lambda _v, _r: Call(
                args={
                    "target": "search",
                    "old_content": "Alpha first line.\nBravo second line.",
                    "content": "Alpha first line.",
                },
                allowed=Allowed(removed=1),
                landed=lambda _b, a: len(a["body"]) == 1 and a["body"][0]["text"] == "Alpha first line.",
            ),
        )
        del_failures = check_edits(ctx, rdoc, WRITER_APP, [delete_second], seed=DEFAULT_SEED)
        assert del_failures == [], del_failures

    # 7. Unified overlap rule: mark growing over an added block passes; jump from removed block to untouched fails.
    grow_b = _pure_snap(
        [_pure_para("One"), _pure_para("Two")],
        bookmarks={"BM": (True, "One\nTwo")},
        comments=[("Ann", "note", None, False, "One\nTwo", True)],
        anchor_blocks=AnchorBlocks(bookmarks={"BM": (0, 1)}, comments=[(0, 1)]),
    )
    grow_a = _pure_snap(
        [_pure_para("One"), _pure_para("Inserted"), _pure_para("Two")],
        bookmarks={"BM": (True, "One\nInserted\nTwo")},
        comments=[("Ann", "note", None, False, "One\nInserted\nTwo", True)],
        anchor_blocks=AnchorBlocks(bookmarks={"BM": (0, 2)}, comments=[(0, 2)]),
    )
    assert writer_differences(grow_b, grow_a, Allowed(added=1)) == []

    jump_bm_b = _pure_snap(
        [_pure_para("One"), _pure_para("Two"), _pure_para("Three")],
        bookmarks={"BM": (True, "Two")},
        anchor_blocks=AnchorBlocks(bookmarks={"BM": (1, 1)}),
    )
    jump_bm_a = _pure_snap(
        [_pure_para("One"), _pure_para("Three")],
        bookmarks={"BM": (True, "Three")},
        anchor_blocks=AnchorBlocks(bookmarks={"BM": (1, 1)}),
    )
    jump_bm_diffs = writer_differences(jump_bm_b, jump_bm_a, Allowed(removed=1))
    assert any("BM" in d for d in jump_bm_diffs), jump_bm_diffs

    jump_cm_b = _pure_snap(
        [_pure_para("One"), _pure_para("Two"), _pure_para("Three")],
        comments=[("Ann", "note", None, False, "Two", True)],
        anchor_blocks=AnchorBlocks(comments=[(1, 1)]),
    )
    jump_cm_a = _pure_snap(
        [_pure_para("One"), _pure_para("Three")],
        comments=[("Ann", "note", None, False, "Three", True)],
        anchor_blocks=AnchorBlocks(comments=[(1, 1)]),
    )
    jump_cm_diffs = writer_differences(jump_cm_b, jump_cm_a, Allowed(removed=1))
    assert any("Three" in d for d in jump_cm_diffs), jump_cm_diffs

    # Two identical comments on paragraphs 0 and 2; editing paragraph 0 must cancel paragraph 2's untouched comment first.
    same_comm_b = _pure_snap(
        [_pure_para("Supplier delivers goods."), _pure_para("Middle text."), _pure_para("Supplier pays fees.")],
        comments=[
            ("Ann", "Check", None, False, "Supplier", True),
            ("Ann", "Check", None, False, "Supplier", True),
        ],
        anchor_blocks=AnchorBlocks(comments=[(0, 0), (2, 2)]),
    )
    same_comm_a = _pure_snap(
        [_pure_para("Vendor delivers goods."), _pure_para("Middle text."), _pure_para("Supplier pays fees.")],
        comments=[
            ("Ann", "Check", None, False, "Supplier", True),
            ("Ann", "Check", None, False, "Vendor", True),
        ],
        anchor_blocks=AnchorBlocks(comments=[(2, 2), (0, 0)]),
    )
    assert writer_differences(same_comm_b, same_comm_a, Allowed(replaced=1)) == []


@native_test(timeout=120)
def test_header_objects_move_to_header_part_uno(ctx: Any) -> None:
    """Header graphics, shapes, and frames belong to the header part (as a set per header) and loss by a body edit is caught."""
    img_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "images", "numpy-dog-photo.png"))
    gp = ctx.getServiceManager().createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
    graphic = gp.queryGraphic((PropertyValue(Name="URL", Value=uno.systemPathToFileUrl(img_path)),))

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        text = doc.getText()
        cur = text.createTextCursor()
        text.insertString(cur, "First page alpha text.", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        p2 = body_paragraphs(text)[-1]
        p2.setPropertyValue("BreakType", uno.Enum("com.sun.star.style.BreakType", "PAGE_BEFORE"))
        text.insertString(p2.getEnd(), "Second page body text.", False)

        # Body graphic stays in top-level graphics.
        body_pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
        body_pic.setName("BodyPic")
        body_pic.setPropertyValue("Graphic", graphic)
        body_pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
        body_pic.setPropertyValue("Width", 1200)
        body_pic.setPropertyValue("Height", 1200)
        text.insertTextContent(p2.getStart(), body_pic, False)

        # Header holds a logo graphic, a DRAFT custom shape, and a text frame, repeated across two pages.
        ps = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        ps.setPropertyValue("HeaderIsOn", True)
        hdr = ps.getPropertyValue("HeaderText")
        hdr.setString("Draft Header")

        hfly = doc.createInstance("com.sun.star.text.TextGraphicObject")
        hfly.setName("HeaderLogo")
        hfly.setPropertyValue("Graphic", graphic)
        hfly.setPropertyValue("AnchorType", AT_PARAGRAPH)
        hfly.setPropertyValue("Width", 1000)
        hfly.setPropertyValue("Height", 1000)
        hdr.insertTextContent(hdr.getStart(), hfly, False)

        hshp = doc.createInstance("com.sun.star.drawing.CustomShape")
        hshp.setName("DraftStamp")
        hshp.setPropertyValue("AnchorType", AT_PARAGRAPH)
        hshp.setSize(Size(3000, 1500))
        hdr.insertTextContent(hdr.getStart(), hshp, False)
        hshp.setString("DRAFT")

        hfrm = doc.createInstance("com.sun.star.text.TextFrame")
        hfrm.setName("HeaderBox")
        hfrm.setPropertyValue("AnchorType", AT_PARAGRAPH)
        hfrm.setSize(Size(2000, 1000))
        hdr.insertTextContent(hdr.getStart(), hfrm, False)
        hfrm.getText().setString("BoxInHdr")

        doc.reformat()
        snap = writer_snapshot(doc)
        base_saved = WRITER_APP.save_snapshots(ctx, doc)
        doc.getUndoManager().clear()
        hdr_objs = snap["parts"]["header"]["objects"].get("Standard/HeaderText", ())
        assert len(snap["parts"]["graphics"]) == 1, snap["parts"]["graphics"]
        assert snap["parts"]["frames"] == [], snap["parts"]["frames"]
        assert any(kind == "graphic" for kind, _item in hdr_objs), hdr_objs
        assert any(kind == "frame" for kind, _item in hdr_objs), hdr_objs
        assert any(
            kind == "shape"
            and item["type"] == "com.sun.star.drawing.CustomShape"
            and item["AnchorType"] == "AT_PARAGRAPH"
            and item["text"] == "DRAFT"
            for kind, item in hdr_objs
        ), hdr_objs
        # Repeated 2-page SwDrawVirtObj empty-text copy and duplicate FrameShape entries must not appear in header objects.
        assert not any(
            kind == "shape"
            and item["type"] == "com.sun.star.drawing.CustomShape"
            and item["AnchorType"] == "AT_PARAGRAPH"
            and item["text"] == ""
            for kind, item in hdr_objs
        ), hdr_objs
        assert not any(kind == "shape" and item["type"] == "FrameShape" for kind, item in hdr_objs), hdr_objs

        # 1. Writing the header drops its logo and keeps the DRAFT stamp and frame without tripping neighbours or save.
        hdr_failures = check_edits(ctx, doc, WRITER_APP, [SET_HEADER_TEXT], seed=DEFAULT_SEED, initial_saved=base_saved)
        assert hdr_failures == [], hdr_failures

        # 2. A body edit passes with header objects repeated across pages.
        doc.getUndoManager().clear()
        body_failures = check_edits(ctx, doc, WRITER_APP, [REPLACE_WORD], seed=DEFAULT_SEED, initial_saved=base_saved)
        assert body_failures == [], body_failures

        # 3. Planted fault: a body edit that loses the header picture is caught under header.objects.
        doc.getUndoManager().clear()
        fault_failures = run_with_fault(
            ctx, doc, WRITER_APP, FAULT_HEADER_PICTURE_LOST, seed=DEFAULT_SEED, initial_saved=base_saved
        )
        assert any(f.check == "neighbours" and "header.objects" in f.details for f in fault_failures), fault_failures

        # 4. Two same-size header logos keep multiplicity; losing one is caught by neighbours.
        hfly2 = doc.createInstance("com.sun.star.text.TextGraphicObject")
        hfly2.setName("HeaderLogo2")
        hfly2.setPropertyValue("Graphic", graphic)
        hfly2.setPropertyValue("AnchorType", AT_PARAGRAPH)
        hfly2.setPropertyValue("Width", 1000)
        hfly2.setPropertyValue("Height", 1000)
        hdr.insertTextContent(hdr.getStart(), hfly2, False)
        snap_two_logos = writer_snapshot(doc)
        hfly2.getAnchor().getText().removeTextContent(hfly2)
        snap_one_logo = writer_snapshot(doc)
        logo_loss_diffs = writer_differences(snap_two_logos, snap_one_logo, Allowed(replaced=1))
        assert any("header.objects" in d for d in logo_loss_diffs), logo_loss_diffs

        # 5. Save check catches header object mismatches in both directions even when header text changed.
        o0 = writer_snapshot(doc)
        s0 = writer_save_snapshots(ctx, doc)
        TestingFactory.execute_tool(
            doc,
            ctx,
            "page_set_header_footer_text",
            {"style": "Standard", "region": "header", "content": "<p>Replaced header</p>"},
            doc_type="writer",
        )
        o1 = writer_snapshot(doc)
        s1 = writer_save_snapshots(ctx, doc)
        for fmt in (".odt", ".docx"):
            # Direction A: open header objects were removed, but saved file still retains them.
            stale_objs = copy.deepcopy(s1[fmt])
            stale_objs["parts"]["header"]["objects"] = copy.deepcopy(s0[fmt]["parts"]["header"]["objects"])
            dir_a_diffs = writer_save_differences([o0, o1], s0[fmt], stale_objs)
            assert any("header.objects" in d for d in dir_a_diffs), (fmt, dir_a_diffs)

            # Direction B: another section's header logo unchanged in open, but lost in saved file.
            sec2_obj = ("graphic", ("AT_PARAGRAPH", 900, 900))
            o0_sec2 = copy.deepcopy(o0)
            o1_sec2 = copy.deepcopy(o1)
            s0_sec2 = copy.deepcopy(s0[fmt])
            s1_sec2_lost = copy.deepcopy(s1[fmt])
            o0_sec2["parts"]["header"]["objects"]["Sec2/HeaderText"] = (sec2_obj,)
            o1_sec2["parts"]["header"]["objects"]["Sec2/HeaderText"] = (sec2_obj,)
            s0_sec2["parts"]["header"]["objects"]["Converted1/HeaderText"] = (sec2_obj,)
            # Keep Standard's objects removed in s1_sec2_lost, but drop Converted1's logo too (open kept Sec2's).
            o0_same_objs = copy.deepcopy(o0_sec2)
            o1_same_objs = copy.deepcopy(o1_sec2)
            o0_same_objs["parts"]["header"]["objects"].pop("Standard/HeaderText", None)
            o1_same_objs["parts"]["header"]["objects"].pop("Standard/HeaderText", None)
            s0_same_objs = copy.deepcopy(s0_sec2)
            s0_same_objs["parts"]["header"]["objects"].pop("Standard/HeaderText", None)
            dir_b_diffs = writer_save_differences([o0_same_objs, o1_same_objs], s0_same_objs, s1_sec2_lost)
            assert any("header.objects" in d for d in dir_b_diffs), (fmt, dir_b_diffs)

    # 6. One-page doc with FirstIsShared=False and a logo in the unrendered default header:
    #    (a) pushing onto page 2 renders that header for the first time without a FrameShape neighbours false alarm;
    #    (b) SET_HEADER_TEXT on the unrendered default header does not crash on None draw entries.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc1p:
        t1 = doc1p.getText()
        t1.setString("Dear reader.")
        ps1 = doc1p.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        ps1.setPropertyValue("HeaderIsOn", True)
        ps1.setPropertyValue("FirstIsShared", False)
        hdr1 = ps1.getPropertyValue("HeaderText")
        hdr1.setString("Default header")
        logo1 = doc1p.createInstance("com.sun.star.text.TextGraphicObject")
        logo1.setName("UnrenderedLogo")
        logo1.setPropertyValue("Graphic", graphic)
        logo1.setPropertyValue("AnchorType", AT_PARAGRAPH)
        logo1.setPropertyValue("Width", 1000)
        logo1.setPropertyValue("Height", 1000)
        hdr1.insertTextContent(hdr1.getStart(), logo1, False)
        ctrl1 = doc1p.getCurrentController()
        doc1p.reformat()
        while ctrl1.PageCount < 2:
            cur1 = t1.createTextCursorByRange(t1.getEnd())
            t1.insertControlCharacter(cur1, PARAGRAPH_BREAK, False)
            t1.insertString(t1.getEnd(), "Line.", False)
            doc1p.reformat()
        body_paragraphs(t1)[-1].dispose()
        doc1p.reformat()
        assert ctrl1.PageCount == 1
        # Snapshot before saving so built-in styles materialized by writer_snapshot are present in both saves.
        base_open_1p = WRITER_APP.snapshot(doc1p)
        base_saved_1p = WRITER_APP.save_snapshots(ctx, doc1p)
        doc1p.getUndoManager().clear()

        push_page2: Action[dict[str, Any], Allowed] = Action(
            "push_to_page_2",
            "apply_content",
            "text",
            lambda _v, _r: Call(
                args={
                    "target": "search",
                    "position": "after",
                    "old_content": "Dear reader.",
                    "content": "<p>Inserted paragraph 1234.</p>",
                },
                allowed=Allowed(added=1),
                landed=lambda _b, a: a["body"][1]["text"] == "Inserted paragraph 1234.",
            ),
        )
        grow_failures = check_edits(
            ctx,
            doc1p,
            WRITER_APP,
            [push_page2],
            seed=DEFAULT_SEED,
            initial_snapshot=base_open_1p,
            initial_saved=base_saved_1p,
        )
        assert grow_failures == [], grow_failures

        doc1p.getUndoManager().clear()
        one_page_failures = check_edits(
            ctx,
            doc1p,
            WRITER_APP,
            [SET_HEADER_TEXT],
            seed=DEFAULT_SEED,
            initial_snapshot=base_open_1p,
            initial_saved=base_saved_1p,
        )
        assert one_page_failures == [], one_page_failures

    # 7. Replacing a header containing a chart dropped by .docx export passes save (both alone and with a section 2 logo).
    chart_clsid = "12dcae26-281f-416f-a234-c3086127382e"
    for with_sec2_logo in (False, True):
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as cdoc:
            ctext = cdoc.getText()
            ctext.setString("Section one body.")
            ps_c1 = cdoc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
            ps_c1.setPropertyValue("HeaderIsOn", True)
            chdr1 = ps_c1.getPropertyValue("HeaderText")
            chdr1.setString("Old header")
            chart = cdoc.createInstance("com.sun.star.text.TextEmbeddedObject")
            chart.setPropertyValue("CLSID", chart_clsid)
            chart.setPropertyValue("AnchorType", AT_PARAGRAPH)
            chdr1.insertTextContent(chdr1.getStart(), chart, False)

            if with_sec2_logo:
                styles_c = cdoc.getStyleFamilies().getByName("PageStyles")
                ps_c2 = cdoc.createInstance("com.sun.star.style.PageStyle")
                styles_c.insertByName("Sec2ChartStyle", ps_c2)
                ps_c2.setPropertyValue("HeaderIsOn", True)
                chdr2 = ps_c2.getPropertyValue("HeaderText")
                chdr2.setString("Section two header")
                sec2_logo = cdoc.createInstance("com.sun.star.text.TextGraphicObject")
                sec2_logo.setName("Sec2Logo")
                sec2_logo.setPropertyValue("Graphic", graphic)
                sec2_logo.setPropertyValue("AnchorType", AT_PARAGRAPH)
                sec2_logo.setPropertyValue("Width", 1000)
                sec2_logo.setPropertyValue("Height", 1000)
                chdr2.insertTextContent(chdr2.getStart(), sec2_logo, False)
                ccur = ctext.createTextCursorByRange(ctext.getEnd())
                ctext.insertControlCharacter(ccur, PARAGRAPH_BREAK, False)
                cp2 = body_paragraphs(ctext)[-1]
                cp2.setPropertyValue("PageDescName", "Sec2ChartStyle")
                ctext.insertString(cp2.getEnd(), "Section two body.", False)

            cdoc.reformat()
            c_base_open = WRITER_APP.snapshot(cdoc)
            c_base_saved = WRITER_APP.save_snapshots(ctx, cdoc)
            cdoc.getUndoManager().clear()
            chart_failures = check_edits(
                ctx,
                cdoc,
                WRITER_APP,
                [SET_HEADER_TEXT],
                seed=DEFAULT_SEED,
                initial_snapshot=c_base_open,
                initial_saved=c_base_saved,
            )
            assert chart_failures == [], (with_sec2_logo, chart_failures)


@native_test(timeout=60)
def test_empty_header_after_docx_save_uno(ctx: Any) -> None:
    """Three sections with no headers: setting the first header passes .docx save despite empty headers on later sections."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        styles = doc.getStyleFamilies().getByName("PageStyles")
        for sname in ("Sec2Style", "Sec3Style"):
            if not styles.hasByName(sname):
                styles.insertByName(sname, doc.createInstance("com.sun.star.style.PageStyle"))
        text = doc.getText()
        cur = text.createTextCursor()
        text.insertString(cur, "Section one text.", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        p2 = body_paragraphs(text)[-1]
        p2.setPropertyValue("PageDescName", "Sec2Style")
        text.insertString(p2.getEnd(), "Section two text.", False)
        cur = text.createTextCursorByRange(p2.getEnd())
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        p3 = body_paragraphs(text)[-1]
        p3.setPropertyValue("PageDescName", "Sec3Style")
        text.insertString(p3.getEnd(), "Section three text.", False)

        with reloaded_as_docx(ctx, doc) as wdoc:
            wdoc.getUndoManager().clear()
            base_open = writer_snapshot(wdoc)
            assert all(not is_on for is_on in base_open["parts"]["header"]["on"].values()), base_open["parts"]["header"]
            assert len(base_open["parts"]["header"]["on"]) == 3, base_open["parts"]["header"]

            # Setting the first section's header passes check_edits across both .odt and .docx save checks.
            assert check_edits(ctx, wdoc, WRITER_APP, [SET_HEADER_TEXT], seed=DEFAULT_SEED) == []

            # Pin the underlying LibreOffice .docx behavior: later sections reload with HeaderIsOn=True and empty paras.
            after_saved = writer_save_snapshots(ctx, wdoc)
            docx_hdr = after_saved[".docx"]["parts"]["header"]
            assert any(
                sname != "Standard" and is_on for sname, is_on in docx_hdr["on"].items()
            ), docx_hdr["on"]

            # Negative checks: a non-empty header on another section or an actual margin drift is still caught.
            non_empty_saved = copy.deepcopy(after_saved[".docx"])
            non_empty_saved["parts"]["header"]["regions"]["Converted1/HeaderText"][0]["text"] = "Stray header"
            assert writer_save_differences([base_open, base_open], after_saved[".docx"], non_empty_saved) != []

            margin_drift = copy.deepcopy(after_saved[".docx"])
            margin_drift["parts"]["page"]["styles"]["Converted1"]["TopMargin"] += 500
            assert writer_save_differences([base_open, base_open], after_saved[".docx"], margin_drift) != []

    # Filling a header that was already on and empty must still catch page width/margin drift on save.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as edoc:
        edoc.getText().setString("Body text.")
        ps_e = edoc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        ps_e.setPropertyValue("HeaderIsOn", True)
        o0 = writer_snapshot(edoc)
        s0 = writer_save_snapshots(ctx, edoc)
        TestingFactory.execute_tool(
            edoc,
            ctx,
            "page_set_header_footer_text",
            {"style": "Standard", "region": "header", "content": "<p>New header</p>"},
            doc_type="writer",
        )
        o1 = writer_snapshot(edoc)
        s1 = writer_save_snapshots(ctx, edoc)
        for fmt in (".odt", ".docx"):
            assert writer_save_differences([o0, o1], s0[fmt], s1[fmt]) == [], fmt
            bad_page = copy.deepcopy(s1[fmt])
            for st in bad_page["parts"]["page"]["styles"].values():
                st["LeftMargin"] += 700
                st["Width"] -= 3000
            page_diffs = writer_save_differences([o0, o1], s0[fmt], bad_page)
            assert any("Width" in d for d in page_diffs) and any("LeftMargin" in d for d in page_diffs), (
                fmt,
                page_diffs,
            )


@native_test(timeout=60)
def test_comment_skips_form_field_words_uno(ctx: Any) -> None:
    """ADD_COMMENT skips words inside TextFieldStart..TextFieldEnd form fields so .docx export does not lose marked text."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        text = doc.getText()
        cur = text.createTextCursor()
        text.insertString(cur, "To ", False)
        insert_form_field(doc, cur, "formtext")
        text.insertString(text.getEnd(), " now.", False)
        doc.getUndoManager().clear()

        snap_only_form = writer_snapshot(doc)
        assert ADD_COMMENT.make(snap_only_form, random.Random(DEFAULT_SEED)) is None
        word_call = REPLACE_WORD.make(snap_only_form, random.Random(DEFAULT_SEED))
        assert word_call is not None and word_call.args["old_content"] == "Goods"

        # Add a plain unique word outside the form field; ADD_COMMENT picks it and passes save (.odt and .docx).
        text.insertString(text.getStart(), "Deliver ", False)
        doc.getUndoManager().clear()
        snap_with_plain = writer_snapshot(doc)
        comment_call = ADD_COMMENT.make(snap_with_plain, random.Random(DEFAULT_SEED))
        assert comment_call is not None and comment_call.args["search"] == "Deliver"

        failures = check_edits(ctx, doc, WRITER_APP, [ADD_COMMENT], seed=DEFAULT_SEED)
        assert classify_known_failures([ADD_COMMENT.name], failures, KNOWN_FAILURES) == [], failures


@native_test(timeout=120)
def test_theme_color_left_behind_fault_and_saved_reader_uno(ctx: Any) -> None:
    """Writing CharColor on themed Writer text without clearing CharColorTheme is caught open and in saved .docx."""
    action = ACTIONS_BY_NAME["format a themed word directly"]
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        basic_document(doc)
        base_open = WRITER_APP.snapshot(doc)
        base_saved = WRITER_APP.save_snapshots(ctx, doc)
        assert base_saved[".docx"].get("file_problems") == []

        call = action.make(base_open, edit_rng(DEFAULT_SEED, action.name))
        assert call is not None
        word = str(call.args["old_content"])
        rgb = 0xC00000

        # 1. A clean color change clears CharColorTheme and passes all checks (landed, neighbours, save, undo).
        def _clean_exec(target_doc: Any, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            clean_writer_char_color_clears_theme(target_doc, word, rgb)
            return {"status": "ok"}

        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=_clean_exec):
            clean_failures = check_edits(
                ctx, doc, WRITER_APP, [action], seed=DEFAULT_SEED, initial_snapshot=base_open, initial_saved=base_saved
            )
        assert clean_failures == [], clean_failures

        # 2. The planted fault writes CharColor and leaves CharColorTheme in place: caught by landed and save.
        basic_document(doc)

        def _fault_exec(target_doc: Any, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            fault_writer_char_color_leaves_theme(target_doc, word, rgb)
            return {"status": "ok"}

        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=_fault_exec):
            fault_failures = check_edits(
                ctx, doc, WRITER_APP, [action], seed=DEFAULT_SEED, initial_snapshot=base_open, initial_saved=base_saved
            )
        caught = {f.check for f in fault_failures}
        assert "landed" in caught and "save" in caught, fault_failures
        save_details = "\n".join(f.details for f in fault_failures if f.check == "save")
        assert "saved_file: theme color disagrees" in save_details, save_details

        # 3. Direct check of saved_files.py: setting CharColor on themed text leaving theme link yields 1 problem.
        basic_document(doc)
        fault_writer_char_color_leaves_theme(doc, word, rgb)
        loader = reloaded_as_docx(ctx, doc)
        with loader:
            problems = check_saved_file(loader.path)
        assert len(problems) == 1, problems
        assert "accent1" in problems[0] and "#C00000" in problems[0], problems


@native_test(timeout=120)
def test_fresh_heading_styles_blank_doc_uno(ctx: Any) -> None:
    """Adding a heading in a fresh blank doc whose styles were never read must not alter Heading 1..6."""

    @contextmanager
    def _open_blank() -> Iterator[Any]:
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            doc.getText().setString("Intro paragraph.")
            yield doc

    # Clean path: adding a plain paragraph does not change Heading 1..6.
    assert check_fresh_heading_styles(
        ctx, _open_blank, "add plain paragraph in fresh blank doc", {"target": "end", "content": "<p>Body.</p>"}
    ) == []

    # Planted fault: changing an unmaterialized heading style is caught by heading_style_differences.
    with _open_blank() as baseline_doc:
        fresh_looks = heading_style_looks(baseline_doc)
    with _open_blank() as mutated_doc:
        mutated_doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 3").setPropertyValue(
            "CharHeight", 22.0
        )
        mutated_looks = heading_style_looks(mutated_doc)
    assert any("Heading 3.CharHeight" in d for d in heading_style_differences(fresh_looks, mutated_looks))

    # Real apply_content adding a heading without reading styles first.
    assert check_fresh_heading_styles(
        ctx,
        _open_blank,
        "add heading in fresh blank doc",
        {"target": "end", "content": "<h2>New Section</h2><p>Body text.</p>"},
    ) == []


@native_test(timeout=120)
def test_fresh_heading_styles_word_file_uno(ctx: Any) -> None:
    """Adding a heading in a fresh Word .docx whose styles were never read must not alter Heading 1..6."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="writeragent-fresh-heading-word-")).resolve()
    try:
        docx_path = tmp_dir / "contract.docx"
        write_word_contract(docx_path)
        desktop = get_desktop(ctx)
        load_props = (create_property_value("Hidden", True),)

        @contextmanager
        def _open_word() -> Iterator[Any]:
            doc = desktop.loadComponentFromURL(uno.systemPathToFileUrl(str(docx_path)), "_blank", 0, load_props)
            assert doc is not None
            try:
                doc.setPropertyValue("RecordChanges", False)
                yield doc
            finally:
                TestingFactory.close_doc(doc)

        # Clean path: adding a plain paragraph does not change Heading 1..6.
        assert check_fresh_heading_styles(
            ctx, _open_word, "add plain paragraph in fresh word file", {"target": "end", "content": "<p>Body.</p>"}
        ) == []

        # Real apply_content adding a heading without reading styles first.
        assert check_fresh_heading_styles(
            ctx,
            _open_word,
            "add heading in fresh word file",
            {"target": "end", "content": ["<h2>Added Heading</h2>", "<p>Body text.</p>"]},
        ) == []
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@native_test(timeout=180)
def test_header_table_kind_matches_production_refusal_uno(ctx: Any) -> None:
    """The snapshot's header-table kind agrees with production's formatting rule, and the header edit passes."""

    def _bare(table: Any) -> None:
        # TextTable.initialize draws thin borders; clear them so only the case's own formatting remains.
        for name in table.getCellNames():
            cell = table.getCellByName(name)
            for prop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
                cell.setPropertyValue(prop, BorderLine2())

    def _right_aligned(table: Any) -> None:
        cursor = table.getCellByName("B1").createTextCursor()
        cursor.setPropertyValue("ParaAdjust", 1)

    def _header_style(table: Any) -> None:
        table.getCellByName("A1").createTextCursor().setPropertyValue("ParaStyleName", "Header")

    def _template(table: Any) -> None:
        table.setPropertyValue("TableTemplateName", "Default Style")

    def _shaded_row(table: Any) -> None:
        table.getRows().getByIndex(0).setPropertyValue("BackColor", 0xEEEEEE)

    def _value_cell(table: Any) -> None:
        table.getCellByName("B1").setValue(42.0)

    cases: tuple[tuple[str, Callable[[Any], None] | None, bool, str], ...] = (
        ("plain", None, True, "plain"),
        ("bordered", None, False, "formatted"),
        ("right-aligned", _right_aligned, True, "formatted"),
        ("Header style", _header_style, True, "formatted"),
        ("table template", _template, True, "formatted"),
        ("shaded row", _shaded_row, True, "plain"),
        ("value cell", _value_cell, True, "unpreservable"),
    )
    for label, decorate, bare, want in cases:
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            doc.getText().setString("Body paragraph.")
            style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
            style.setPropertyValue("HeaderIsOn", True)
            header = style.getPropertyValue("HeaderText")
            table = doc.createInstance("com.sun.star.text.TextTable")
            table.initialize(1, 2)
            header.insertTextContent(header.createTextCursor(), table, False)
            table.getCellByName("A1").setString("Left")
            table.getCellByName("B1").setString("Right")
            if bare:
                _bare(table)
            if decorate is not None:
                decorate(table)

            kinds = writer_snapshot(doc)["header_table_kinds"]["Standard/HeaderText"]
            production = table_has_formatting(table) or _table_has_visible_border(table, table.getCellNames())
            assert kinds == (want,), (label, kinds)
            assert (want != "plain") is production, (label, production)
            failures = check_edits(ctx, doc, WRITER_APP, [SET_HEADER_TEXT], check_save=False)
            assert failures == [], (label, failures)


def _one_run_at_a_time(obj: Any, names: tuple[str, ...], _include_direct: bool) -> list[Any]:
    return [value for value, _direct in roundtrip._batch_tolerant(obj, names)]


def _one_paragraph_at_a_time(para: Any, _include_direct: bool) -> tuple[list[Any], Any]:
    return _one_run_at_a_time(para, roundtrip._PARA_BATCH, False), para.getPropertyValue("TextSection")


def _old_writer_snapshot(doc: Any) -> Any:
    """``writer_snapshot`` with tolerant property reads and the whole content of every table cell."""

    def with_cell_content(target: Any, **kwargs: Any) -> dict[str, Any]:
        return roundtrip.snapshot(target, **{**kwargs, "cell_content": True})

    with (
        patch.object(roundtrip, "_read_look", _one_run_at_a_time),
        patch.object(roundtrip, "_read_paragraph", _one_paragraph_at_a_time),
        patch.object(writer_checks, "snapshot", with_cell_content),
    ):
        return writer_snapshot(doc)


@native_test(timeout=180)
def test_writer_snapshot_holds_row_heights_and_header_shapes_uno(ctx: Any) -> None:
    """Checked against the document itself, which the comparison of two snapshots cannot do."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        basic_document(doc)
        rows = doc.getTextTables().getByName("ScheduleTable").getRows()
        second = rows.getByIndex(1)
        second.IsAutoHeight = False
        second.Height = 2345
        table = next(item for item in raw_writer_snapshot(doc)["body"] if item.get("table") == "ScheduleTable")
        heights = [rows.getByIndex(i).Height for i in range(rows.getCount())]
        assert len(set(heights)) > 1
        assert [row["Height"] for row in table["row_props"]] == heights

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        build(doc, RECIPES_BY_NAME["first_page_header_watermark"])
        objects = writer_snapshot(doc)["parts"]["header"]["objects"]["Standard/HeaderText"]
        assert [(kind, entry["type"]) for kind, entry in objects] == [("shape", "com.sun.star.drawing.CustomShape")]


@native_test(timeout=180)
def test_writer_snapshot_matches_one_read_at_a_time_uno(ctx: Any) -> None:
    """Batched and skipped reads give the same snapshot, on tables, headers, comments and shapes."""
    recipe = RECIPES_BY_NAME["first_page_header_watermark"]
    for make in (basic_document, lambda doc: build(doc, recipe)):
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            make(doc)
            # The first snapshot builds the built-in styles, so compare the two after it.
            writer_snapshot(doc)
            new = writer_snapshot(doc)
            assert WRITER_APP.differences(_old_writer_snapshot(doc), new, None) == []
            assert _old_writer_snapshot(doc) == new

            # shape_entry asks for the property list once; it must name what asking per property finds.
            page = doc.getDrawPage()
            for idx in range(page.getCount()):
                info = page.getByIndex(idx).getPropertySetInfo()
                listed = {prop.Name for prop in info.getProperties()}
                for name in (*roundtrip._SHAPE_PROPS, "LineComplexColor"):
                    assert (name in listed) == info.hasPropertyByName(name), name
