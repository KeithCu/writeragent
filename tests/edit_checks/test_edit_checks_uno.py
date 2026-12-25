# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the edit-checks harness, starter Writer actions, and planted faults."""

from __future__ import annotations

import copy
import os
import random
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH

from plugin.doc.compound_undo import UndoLock
from plugin.framework.i18n import _
from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, logo_32_path
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING
from tests.edit_checks.blind_spots import format_report, probe_examples
from tests.edit_checks.core import CheckName, Failure, check_edits
from tests.edit_checks.faults import PLANTED_FAULTS, SNAPSHOT_PROPERTY_FAULTS, run_with_fault
from tests.edit_checks.writer import (
    ADD_COMMENT,
    Allowed,
    REPLACE_WORD,
    SET_HEADER_TEXT,
    SET_TABLE_CELL,
    WRITER_ACTIONS,
    WRITER_APP,
    normalise_raw_snapshot,
    writer_blind_spot_examples,
    writer_differences,
    writer_save_differences,
    writer_snapshot,
    writer_undo_cleared,
)
from tests.writer.doc_builders import (
    add_comment,
    body_elements,
    body_paragraphs,
    insert_named_table,
    seed_styled_body,
)
from tests.writer.roundtrip import differences as roundtrip_differences, snapshot as raw_writer_snapshot, visible

# Known product failures keyed by (action, check) -> one-line reason.
# Any listed entry that starts passing fails the suite until removed.
KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("add_comment", "undo"): "comment_add inserts a range annotation without an undo group, leaving two undo steps",
}

_SEED = 7


@dataclass(frozen=True)
class _BaselineResult:
    base_saved: dict[str, Any]
    by_action: dict[str, list[str]]
    ran_names: list[str]
    all_failures: list[Failure]
    needs_rebuild: bool


def classify_known_failures(
    ran_actions: Sequence[str],
    failures: Sequence[Failure],
    known: Mapping[tuple[str, CheckName], str],
) -> list[str]:
    """Compare observed *failures* for *ran_actions* against *known*, flagging unexpected passes and failures."""
    problems: list[str] = []
    seen_keys: set[tuple[str, CheckName]] = set()
    for failure in failures:
        key = (failure.action, failure.check)
        seen_keys.add(key)
        if key not in known:
            problems.append(f"{failure.action} [{failure.check}]: {failure.details}")

    ran_set = set(ran_actions)
    for key, why in known.items():
        action_name, check_name = key
        if action_name in ran_set and key not in seen_keys:
            problems.append(f"{action_name} [{check_name}]: XPASS (remove known failure: {why})")
    return problems


def _wipe_fixture_residue(doc: Any, default_left_margin: int | None) -> None:
    """Clear comments, footnotes, direct formatting, and page-margin drift before re-seeding *doc*."""
    annotations: list[Any] = []
    fenum = doc.getTextFields().createEnumeration()
    while enum_has_more(fenum):
        fld = fenum.nextElement()
        if fld.supportsService("com.sun.star.text.textfield.Annotation"):
            annotations.append(fld)
    for fld in annotations:
        fld.getAnchor().getText().removeTextContent(fld)

    notes = doc.getFootnotes()
    while notes.getCount() > 0:
        notes.getByIndex(0).dispose()

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    cur.setPropertyValue("NumberingStyleName", "")
    cur.setPropertyToDefault("ParaBottomMargin")
    cur.setPropertyToDefault("CharWeight")
    cur.setPropertyToDefault("CharHeight")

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


_BASELINE_CACHE: dict[int, tuple[dict[str, Any], dict[str, list[str]]]] = {}


def _ensure_baseline(ctx: Any, doc: Any, default_left: int) -> _BaselineResult:
    """Run all six starter actions once per UNO context, caching ``base_saved`` and per-action clean results."""
    _build_fixture_doc(doc, default_left_margin=default_left)
    base_open = WRITER_APP.snapshot(doc)
    base_saved = WRITER_APP.save_snapshots(ctx, doc)
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    by_action: dict[str, list[str]] = {}
    needs_rebuild = False

    for action in WRITER_ACTIONS:
        if needs_rebuild:
            _build_fixture_doc(doc, default_left_margin=default_left)
        else:
            doc.getUndoManager().clear()
        assert action.make(base_open, random.Random(_SEED)) is not None, (
            f"{action.name}.make() returned None on the fixture document"
        )
        ran_names.append(action.name)
        act_failures = check_edits(ctx, doc, WRITER_APP, [action], seed=_SEED, initial_saved=base_saved)
        all_failures.extend(act_failures)
        by_action[action.name] = classify_known_failures([action.name], act_failures, KNOWN_FAILURES)
        needs_rebuild = any(f.check in ("undo", "refused") for f in act_failures)

    _BASELINE_CACHE[id(ctx)] = (base_saved, by_action)
    return _BaselineResult(
        base_saved=base_saved,
        by_action=by_action,
        ran_names=ran_names,
        all_failures=all_failures,
        needs_rebuild=needs_rebuild,
    )


@native_test(timeout=60)
def test_writer_six_actions_uno(ctx: Any) -> None:
    """All six starter Writer actions pass every check (modulo KNOWN_FAILURES) on the fixture document."""
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        std_page = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        default_left = int(std_page.getPropertyValue("LeftMargin"))
        baseline = _ensure_baseline(ctx, doc, default_left)

    action_problems = classify_known_failures(baseline.ran_names, baseline.all_failures, KNOWN_FAILURES)
    assert not action_problems, "edit-check action failures:\n" + "\n\n".join(action_problems)


@native_test(timeout=60)
def test_planted_faults_uno(ctx: Any) -> None:
    """Each planted fault is caught by its expected check, and its base action passes without the fault."""
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        std_page = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        default_left = int(std_page.getPropertyValue("LeftMargin"))
        cached = _BASELINE_CACHE.get(id(ctx))
        if cached is None:
            baseline = _ensure_baseline(ctx, doc, default_left)
            base_saved = baseline.base_saved
            clean_problems_by_action = baseline.by_action
            needs_rebuild = baseline.needs_rebuild
        else:
            base_saved, clean_problems_by_action = cached
            _build_fixture_doc(doc, default_left_margin=default_left)
            needs_rebuild = False

        fault_problems: list[str] = []
        for fault in PLANTED_FAULTS:
            base_problems = clean_problems_by_action[fault.action.name]
            if base_problems:
                fault_problems.append(f"{fault.name} failed without fault:\n" + "\n".join(base_problems))
                continue

            if needs_rebuild:
                _build_fixture_doc(doc, default_left_margin=default_left)
            else:
                doc.getUndoManager().clear()
            failures = run_with_fault(
                ctx,
                doc,
                WRITER_APP,
                fault,
                seed=_SEED,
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
        clean = check_edits(ctx, doc, WRITER_APP, [REPLACE_WORD], seed=_SEED, check_save=False)
        assert clean == [], f"clean edit failed on snapshot-coverage fixture: {clean!r}"

    problems: list[str] = []
    for fault in SNAPSHOT_PROPERTY_FAULTS:
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            _build_snapshot_faults_doc(doc)
            failures = run_with_fault(ctx, doc, WRITER_APP, fault, seed=_SEED)
            caught = {f.check for f in failures}
            if not (caught & fault.caught_by):
                problems.append(
                    f"{fault.name}: expected {sorted(fault.caught_by)}, got {sorted(caught)} ({failures!r})"
                )

    assert not problems, "snapshot property fault failures:\n" + "\n".join(problems)


@native_test(timeout=900)
def test_blind_spots_report_uno(ctx: Any) -> None:
    """On-demand blind-spot report for Writer; skipped in CI unless ``WRITERAGENT_BLIND_SPOTS`` is set."""
    mode = os.environ.get("WRITERAGENT_BLIND_SPOTS")
    if not mode:
        raise unittest.SkipTest("set WRITERAGENT_BLIND_SPOTS=writer|raw|1 to run the blind-spot report")
    snap_fn = raw_writer_snapshot if mode == "raw" else writer_snapshot
    only = {k.strip() for k in os.environ.get("WRITERAGENT_BLIND_SPOTS_KINDS", "").split(",") if k.strip()}
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        examples = writer_blind_spot_examples(doc)
        if only:
            examples = [(kind, obj) for kind, obj in examples if kind in only]
        with UndoLock(doc):
            reports = probe_examples(doc, snap_fn, examples)
    print(format_report(reports), flush=True)


@native_test(timeout=60)
def test_header_enable_resets_undo_baseline_uno(ctx: Any) -> None:
    """Switching a header on clears LibreOffice undo; the tool warns and undo checks resume after it."""
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        _build_fixture_doc(doc, with_header=False)
        failures = check_edits(
            ctx,
            doc,
            WRITER_APP,
            [REPLACE_WORD, SET_HEADER_TEXT, SET_TABLE_CELL],
            seed=_SEED,
        )
    assert failures == [], failures


@native_test
def test_known_failures_table_rejects_unexpected_pass_uno(ctx: Any) -> None:
    """An entry in KNOWN_FAILURES that starts passing fails classification until removed."""
    del ctx
    known: dict[tuple[str, CheckName], str] = {("replace_word", "save"): "demo export gap"}
    assert classify_known_failures(
        ["replace_word"],
        [Failure("save", "replace_word", "[.docx] body[0].text")],
        known,
    ) == []
    xpass = classify_known_failures(["replace_word"], [], known)
    assert len(xpass) == 1 and "XPASS" in xpass[0] and "demo export gap" in xpass[0]
    unexpected = classify_known_failures(
        ["replace_word"],
        [Failure("undo", "replace_word", "undo list is empty after edit")],
        {},
    )
    assert len(unexpected) == 1 and "replace_word [undo]" in unexpected[0]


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


def _pure_snap(body: list[dict[str, Any]], **part_overrides: Any) -> dict[str, Any]:
    parts: dict[str, Any] = {
        "header": {"on": {"Standard": True}, "props": {"Standard": {}}, "regions": {"Standard/HeaderText": [_pure_para("Hdr")]}},
        "footer": {"on": {"Standard": False}, "props": {"Standard": {}}, "regions": {}},
        "page": {"first": ("Standard", None), "styles": {"Standard": {"LeftMargin": 2000}}},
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
    return {"body": body, "first_page_style": "Standard", "parts": parts}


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


def _raw_shape(shp_type: str, anchor: str, text: str) -> dict[str, Any]:
    return {"type": shp_type, "AnchorType": anchor, "text": text}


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
    raw1 = _raw_doc([b1], shapes=(_raw_shape("CustomShape", "AT_PARAGRAPH", "Logo"),))
    raw2 = _raw_doc([b2_cover, b2_shifted], shapes=(_raw_shape("CustomShape", "AT_PARAGRAPH", "Logo"),) * 3)
    snap1 = normalise_raw_snapshot(raw1, visible(raw1))
    snap2 = normalise_raw_snapshot(raw2, visible(raw2))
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
    raw_bad = _raw_doc([b2_cover, b2_bad_fn], shapes=(_raw_shape("CustomShape", "AT_PARAGRAPH", "Logo"),) * 3)
    assert writer_differences(snap1, normalise_raw_snapshot(raw_bad, visible(raw_bad)), Allowed(added=1)) != []

    # Fixed DateTime changes are caught while live DateTime changes are ignored.
    fixed1 = _raw_doc([_raw_para("1/5/26", [("TextField", ("DateTime",), "1/5/26", (("IsFixed", True), ("IsDate", True)))])])
    fixed2 = _raw_doc([_raw_para("12/25/26", [("TextField", ("DateTime",), "12/25/26", (("IsFixed", True), ("IsDate", True)))])])
    assert writer_differences(
        normalise_raw_snapshot(fixed1, visible(fixed1)), normalise_raw_snapshot(fixed2, visible(fixed2))
    ) != []
    live1 = _raw_doc([_raw_para("1/5/26", [("TextField", ("DateTime",), "1/5/26", (("IsFixed", False), ("IsDate", True)))])])
    live2 = _raw_doc([_raw_para("12/25/26", [("TextField", ("DateTime",), "12/25/26", (("IsFixed", False), ("IsDate", True)))])])
    assert writer_differences(
        normalise_raw_snapshot(live1, visible(live1)), normalise_raw_snapshot(live2, visible(live2))
    ) == []

    # Hidden field properties stay out of roundtrip.visible() while remaining visible to writer_differences().
    ref1 = _raw_doc([_raw_para("1", [("TextField", ("GetReference",), "1", (("SourceName", "_Ref1"),))])])
    ref2 = _raw_doc([_raw_para("1", [("TextField", ("GetReference",), "1", (("SourceName", "_Ref2"),))])])
    assert roundtrip_differences(visible(ref1), visible(ref2)) == []
    assert writer_differences(
        normalise_raw_snapshot(ref1, visible(ref1)), normalise_raw_snapshot(ref2, visible(ref2))
    ) != []

    # AT_PAGE shapes preserve multiplicity; deleting one of two identical AT_PAGE shapes is caught.
    at_page = _raw_shape("RectangleShape", "AT_PAGE", "")
    sh2 = _raw_doc([], shapes=(at_page, at_page))
    sh1 = _raw_doc([], shapes=(at_page,))
    assert writer_differences(
        normalise_raw_snapshot(sh2, visible(sh2)), normalise_raw_snapshot(sh1, visible(sh1))
    ) != []

    # List label shape: decimal renumbering passes, switching decimal -> alpha fails.
    list_1 = _raw_doc([_raw_para("Item", label="1.", numbering_style="Numbering 123")])
    list_2 = _raw_doc([_raw_para("Item", label="2.", numbering_style="Numbering 123")])
    list_a = _raw_doc([_raw_para("Item", label="A.", numbering_style="Numbering ABC")])
    assert writer_differences(
        normalise_raw_snapshot(list_1, visible(list_1)), normalise_raw_snapshot(list_2, visible(list_2))
    ) == []
    assert writer_differences(
        normalise_raw_snapshot(list_1, visible(list_1)), normalise_raw_snapshot(list_a, visible(list_a))
    ) != []

    # Frames whose name order and content order differ pair correctly (including tables and multi-para formatting).
    f_before = _raw_doc(
        [],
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
        [],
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
        normalise_raw_snapshot(f_before, visible(f_before)), normalise_raw_snapshot(f_damaged, visible(f_damaged))
    ) != []
    f_with_table = _raw_doc(
        [],
        frames=[
            ("Frame1", "AT_PARAGRAPH", {}, [_raw_para("Zulu")]),
            ("Frame2", "AT_PARAGRAPH", {}, [_raw_table("TableInFrame", [("A1", "Cell")])]),
        ],
    )
    norm_ft = normalise_raw_snapshot(f_with_table, visible(f_with_table))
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
        header={"on": {"Standard": True}, "regions": {"Standard/HeaderText": [_pure_para("Head \x00field:Chapter\x00")]}},
    )
    ch_hdr_open_1 = _pure_snap(
        [_pure_para("Body")],
        header={"on": {"Standard": True}, "regions": {"Standard/HeaderText": [_pure_para("Updated header 1234")]}},
    )
    ch_hdr_docx_0 = _pure_snap(
        [_pure_para("Body")],
        header={
            "on": {"Standard": True},
            "regions": {"Standard/HeaderText": [_pure_para("Head \x00field:GetReference,GetReference\x00")]},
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
        ("page", {"first": ("Standard", None), "styles": {"Standard": {"LeftMargin": 3000}}}),
        ("note_settings", {"footnote": {"Prefix": "["}, "endnote": {}}),
        ("bookmarks", {"bm1": (True, "One")}),
        ("sections", [{"IsVisible": True, "TextColumns": {"count": 2}}]),
        ("frames", [("AT_PARAGRAPH", {}, [_pure_para("InFrame")])]),
        ("graphics", [("AT_PARAGRAPH", 1000, 1000, {})]),
        ("embedded", [("AS_CHARACTER", "clsid", (1000, 1000), None)]),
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
