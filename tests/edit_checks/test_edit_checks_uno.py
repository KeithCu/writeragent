# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the edit-checks harness, starter Writer actions, and planted faults."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING
from tests.edit_checks.core import CheckName, Failure, check_edits
from tests.edit_checks.faults import PLANTED_FAULTS, run_with_fault
from tests.edit_checks.writer import (
    Allowed,
    REPLACE_WORD,
    SET_HEADER_TEXT,
    SET_TABLE_CELL,
    WRITER_ACTIONS,
    WRITER_APP,
    normalise_raw_snapshot,
    writer_differences,
    writer_save_differences,
    writer_undo_cleared,
)
from tests.writer.doc_builders import (
    add_comment,
    body_elements,
    body_paragraphs,
    insert_named_table,
    seed_styled_body,
)

# Known product failures keyed by (action, check) -> one-line reason.
# Any listed entry that starts passing fails the suite until removed.
KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("add_comment", "undo"): "comment_add inserts a range annotation without an undo group, leaving two undo steps",
}

_SEED = 7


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


def _ensure_baseline(
    ctx: Any, doc: Any, default_left: int
) -> tuple[dict[str, Any], dict[str, list[str]], list[str], list[Failure], bool]:
    """Run all six starter actions once per UNO context, caching ``base_saved`` and per-action clean results."""
    _build_fixture_doc(doc, default_left_margin=default_left)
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
        ran_names.append(action.name)
        act_failures = check_edits(ctx, doc, WRITER_APP, [action], seed=_SEED, initial_saved=base_saved)
        all_failures.extend(act_failures)
        by_action[action.name] = classify_known_failures([action.name], act_failures, KNOWN_FAILURES)
        needs_rebuild = any(f.check in ("undo", "refused") for f in act_failures)

    _BASELINE_CACHE[id(ctx)] = (base_saved, by_action)
    return base_saved, by_action, ran_names, all_failures, needs_rebuild


@native_test(timeout=60)
def test_writer_six_actions_uno(ctx: Any) -> None:
    """All six starter Writer actions pass every check (modulo KNOWN_FAILURES) on the fixture document."""
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        std_page = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        default_left = int(std_page.getPropertyValue("LeftMargin"))
        _base_saved, _by_action, ran_names, all_failures, _needs = _ensure_baseline(ctx, doc, default_left)

    action_problems = classify_known_failures(ran_names, all_failures, KNOWN_FAILURES)
    assert not action_problems, "edit-check action failures:\n" + "\n\n".join(action_problems)


@native_test(timeout=60)
def test_planted_faults_uno(ctx: Any) -> None:
    """Each planted fault is caught by its expected check, and its base action passes without the fault."""
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        std_page = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        default_left = int(std_page.getPropertyValue("LeftMargin"))
        cached = _BASELINE_CACHE.get(id(ctx))
        if cached is None:
            base_saved, clean_problems_by_action, _ran, _all, needs_rebuild = _ensure_baseline(
                ctx, doc, default_left
            )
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


def _pure_para(text: str, style: str = "Standard", *, numbered: bool = False) -> dict[str, Any]:
    return {
        "text": text,
        "ParaStyleName": style,
        "NumberingLevel": 0 if numbered else None,
        "ListLabelString": numbered,
        "PageDescName": None,
        "PageNumberOffset": None,
        "runs": [("text", (), text)] if text else [],
        "anchored": [],
    }


def _pure_snap(body: list[dict[str, Any]], **part_overrides: Any) -> dict[str, Any]:
    parts: dict[str, Any] = {
        "header": {"on": {"Standard": True}, "regions": {"Standard/HeaderText": [_pure_para("Hdr")]}},
        "footer": {"on": {"Standard": False}, "regions": {}},
        "page": {"first": ("Standard", None), "styles": {"Standard": {"LeftMargin": 2000}}},
        "notes": [],
        "comments": [],
        "bookmarks": {},
        "sections": [],
        "frames": [],
        "graphics": [],
        "embedded": [],
        "shapes": (),
        "indexes": 0,
        "redlines": 0,
    }
    parts.update(part_overrides)
    return {"body": body, "first_page_style": "Standard", "parts": parts}


@native_test
def test_writer_normalisations_and_allowances_uno(ctx: Any) -> None:
    """Block edit allowances, false-alarm normalisations, and save-baseline rules hold on synthetic snapshots."""
    del ctx
    before = _pure_snap([_pure_para("One"), _pure_para("Two"), _pure_para("Three"), _pure_para("Four")])
    replaced_one = _pure_snap([_pure_para("One"), _pure_para("TwoEdited"), _pure_para("Three"), _pure_para("Four")])
    assert writer_differences(before, replaced_one, Allowed(replaced=1)) == []
    assert writer_differences(before, replaced_one, Allowed(replaced=0)) != []

    # Deleting block 0 and duplicating block 3 is 1 removed + 1 added, not 1 replaced.
    shifted = _pure_snap([_pure_para("Two"), _pure_para("Three"), _pure_para("Four"), _pure_para("Four")])
    assert writer_differences(before, shifted, Allowed(replaced=1)) != []
    assert writer_differences(before, shifted, Allowed(added=1, removed=1)) == []

    # Full raw+visible normalisation: dynamic fields, footnote shifts, duplicated header shapes, and hoisted first page style.
    def make_raw(page_text: str, fn_num: str, fn_body: str, shapes_count: int, blocks: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "body": blocks,
            "notes": [("Footnotes", "", [])],
            "bookmarks": {},
            "sections": {},
            "frames": [],
            "graphics": [],
            "embedded": [],
            "shapes": tuple([("CustomShape", "AT_PARAGRAPH", "Logo")] * shapes_count),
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
            "redlines": 0,
            "_unused": (page_text, fn_num, fn_body),
        }

    def raw_block(
        text: str,
        runs: list[tuple[Any, ...]],
        *,
        style: str = "Standard",
        label: str = "",
        pdesc: str = "",
        poffset: int = 0,
    ) -> dict[str, Any]:
        return {
            "text": text,
            "ParaStyleName": style,
            "NumberingLevel": 0 if label else None,
            "ListLabelString": label,
            "PageDescName": pdesc,
            "PageNumberOffset": poffset,
            "runs": runs,
            "anchored": [],
        }

    b1 = raw_block(
        "Page 1 note1",
        [
            ("text", (), "Page "),
            ("TextField", ("PageNumber",), "1", (("Offset", 0),)),
            ("text", (), " note"),
            ("Footnote", "1", "Body A"),
        ],
        style="Heading 1",
        label="1.",
        pdesc="First Page",
        poffset=3,
    )
    b2_cover = raw_block("Cover", [("text", (), "Cover")], pdesc="First Page", poffset=3)
    b2_shifted = raw_block(
        "Page 2 note2",
        [
            ("text", (), "Page "),
            ("TextField", ("PageNumber",), "2", (("Offset", 0),)),
            ("text", (), " note"),
            ("Footnote", "2", "Body A"),
        ],
        style="Heading 1",
        label="2.",
        pdesc="",
        poffset=0,
    )
    raw1 = make_raw("1", "1", "Body A", 1, [b1])
    raw2 = make_raw("2", "2", "Body A", 3, [b2_cover, b2_shifted])
    vis1 = {**copy.deepcopy(raw1), "sections": [], "indexes": 0}
    vis2 = {**copy.deepcopy(raw2), "sections": [], "indexes": 0}
    snap1 = normalise_raw_snapshot(raw1, vis1)
    snap2 = normalise_raw_snapshot(raw2, vis2)
    assert writer_differences(snap1, snap2, Allowed(added=1)) == []

    # Changing footnote text is still caught.
    b2_bad_fn = raw_block(
        "Page 2 note2",
        [
            ("text", (), "Page "),
            ("TextField", ("PageNumber",), "2", (("Offset", 0),)),
            ("text", (), " note"),
            ("Footnote", "2", "Body CHANGED"),
        ],
        style="Heading 1",
        label="2.",
    )
    raw_bad = make_raw("2", "2", "Body CHANGED", 3, [b2_cover, b2_bad_fn])
    snap_bad = normalise_raw_snapshot(raw_bad, {**copy.deepcopy(raw_bad), "sections": [], "indexes": 0})
    assert writer_differences(snap1, snap_bad, Allowed(added=1)) != []

    # Save check forgives export losses shared with initial_saved and formatting look on newly added blocks.
    open_0 = _pure_snap([_pure_para("Keep", style="Text body"), _pure_para("Tail", style="Text body")])
    open_1 = _pure_snap([
        _pure_para("Keep", style="Text body"),
        _pure_para("Added item", style="Standard", numbered=True),
        _pure_para("Tail", style="Text body"),
    ])
    init_docx = _pure_snap([_pure_para("Keep", style="Body Text"), _pure_para("Tail", style="Body Text")])
    final_docx = _pure_snap([
        _pure_para("Keep", style="Body Text"),
        _pure_para("Added item", style="List Paragraph", numbered=False),
        _pure_para("Tail", style="Body Text"),
    ])
    assert writer_save_differences([open_0, open_1], init_docx, final_docx) == []

    bad_added = copy.deepcopy(final_docx)
    bad_added["body"][1]["text"] = "Corrupted text"
    assert writer_save_differences([open_0, open_1], init_docx, bad_added) != []

    assert writer_undo_cleared({"status": "ok", "warning": PAGE_STYLE_UNDO_CLEARED_WARNING})
