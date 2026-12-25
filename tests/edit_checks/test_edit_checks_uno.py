# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the edit-checks harness, starter Writer actions, and planted faults."""

from __future__ import annotations

import copy
import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from plugin.framework.i18n import _
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING
from tests.edit_checks.core import Action, Call, CheckName, Failure, check_edits
from tests.edit_checks.faults import PLANTED_FAULTS, run_with_fault
from tests.edit_checks.generic_faults import GENERIC_FAULTS
from tests.edit_checks.runner import (
    DEFAULT_SEED,
    classify_known_failures,
    registered_suites,
    run_clean_action,
    run_fault_step,
)
from tests.edit_checks.writer import (
    ADD_COMMENT,
    Allowed,
    REPLACE_WORD,
    SET_HEADER_TEXT,
    SET_TABLE_CELL,
    WRITER_ACTIONS,
    WRITER_APP,
    WRITER_KNOWN_FAILURES,
    WriterSnap,
    build_writer_fixture,
    make_writer_preparer,
    normalise_raw_snapshot,
    writer_differences,
    writer_save_differences,
    writer_undo_cleared,
)
from tests.writer.roundtrip import differences as roundtrip_differences, visible


@dataclass(frozen=True)
class _BaselineResult:
    base_saved: dict[str, Any]
    by_action: dict[str, list[str]]
    ran_names: list[str]
    all_failures: list[Failure]
    needs_rebuild: bool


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
        assert action.make(base_open, random.Random(DEFAULT_SEED)) is not None, (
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
            prepare=prepare,
            needs_rebuild=needs_rebuild,
        )
        all_failures.extend(act_failures)
        by_action[action.name] = classify_known_failures([action.name], act_failures, WRITER_KNOWN_FAILURES)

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
    """All six starter Writer actions pass every check (modulo WRITER_KNOWN_FAILURES) on the fixture document."""
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        prepare = make_writer_preparer(doc)
        baseline = _ensure_baseline(ctx, doc, prepare)

    action_problems = classify_known_failures(baseline.ran_names, baseline.all_failures, WRITER_KNOWN_FAILURES)
    assert not action_problems, "edit-check action failures:\n" + "\n\n".join(action_problems)


@native_test(timeout=60)
def test_planted_faults_uno(ctx: Any) -> None:
    """Each planted fault is caught by its expected check, and its base action passes without the fault."""
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        prepare = make_writer_preparer(doc)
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


@native_test(timeout=60)
def test_header_enable_resets_undo_baseline_uno(ctx: Any) -> None:
    """Switching a header on clears LibreOffice undo; the tool warns and undo checks resume after it."""
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        build_writer_fixture(doc, with_header=False)
        failures = check_edits(
            ctx,
            doc,
            WRITER_APP,
            [REPLACE_WORD, SET_HEADER_TEXT, SET_TABLE_CELL],
            seed=DEFAULT_SEED,
        )
    assert failures == [], failures


def _make_add_two_paragraphs(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Multi-part Writer action used as a smoke fallback until WRITER_ACTIONS includes a multi-part edit."""
    candidates = [
        (idx, block["text"])
        for idx, block in enumerate(view["body"])
        if "cells" not in block and block["text"] and "\x00" not in block["text"] and not block["ListLabelString"]
    ]
    if not candidates:
        return None
    target_idx, anchor_text = rng.choice(candidates)
    first_text = f"Inserted part one {rng.randrange(1000, 9999)}."
    second_text = f"Inserted part two {rng.randrange(1000, 9999)}."

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return (
            len(after["body"]) == len(before["body"]) + 2
            and after["body"][target_idx + 1]["text"] == first_text
            and after["body"][target_idx + 2]["text"] == second_text
        )

    return Call(
        args={
            "target": "search",
            "position": "after",
            "old_content": anchor_text,
            "content": f"<p>{first_text}</p><p>{second_text}</p>",
        },
        allowed=Allowed(added=2),
        landed=landed,
    )


_ADD_TWO_PARAGRAPHS = Action("add_two_paragraphs", "apply_content", "text", _make_add_two_paragraphs)


@native_test(timeout=60)
def test_generic_faults_smoke_uno(ctx: Any) -> None:
    """CI smoke check: run one planted generic fault of each of the 8 kinds on one action per registered app."""
    problems: list[str] = []
    for suite in registered_suites():
        with TestingFactory.native_doc(ctx, doc_type=suite.doc_type) as doc:
            prepare = suite.make_preparer(doc)
            prepare()
            base_open = suite.app.snapshot(doc)
            base_saved = suite.app.save_snapshots(ctx, doc)
            needs_rebuild = False
            baseline_failed_by_action: dict[str, frozenset[CheckName]] = {}
            baseline_checked_save: set[str] = set()

            extra_actions: tuple[Action[Any, Any], ...] = (_ADD_TWO_PARAGRAPHS,) if suite.doc_type == "writer" else ()
            candidates = (*suite.actions, *extra_actions)

            for fault in GENERIC_FAULTS:
                fault_needs_save = "save" in fault.caught_by
                ran_applicable = False
                for action in candidates:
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


@native_test
def test_known_failures_table_rejects_unexpected_pass_uno(ctx: Any) -> None:
    """An entry in WRITER_KNOWN_FAILURES that starts passing fails classification until removed."""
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
        "cells": [(cname, {}, [_pure_para(txt)]) for cname, txt in cells],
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
        "cells": [(cname, txt, dict(cprops), [_raw_para(txt)]) for cname, txt in cells],
    }


def _raw_doc(
    blocks: list[dict[str, Any]],
    *,
    shapes: tuple[tuple[str, str, str], ...] = (),
    frames: list[tuple[str, str, list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    return {
        "body": blocks,
        "notes": [("Footnotes", "", [])],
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
    raw1 = _raw_doc([b1], shapes=(("CustomShape", "AT_PARAGRAPH", "Logo"),))
    raw2 = _raw_doc([b2_cover, b2_shifted], shapes=(("CustomShape", "AT_PARAGRAPH", "Logo"),) * 3)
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
    raw_bad = _raw_doc([b2_cover, b2_bad_fn], shapes=(("CustomShape", "AT_PARAGRAPH", "Logo"),) * 3)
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
    at_page = ("RectangleShape", "AT_PAGE", "")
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
            ("Frame1", "AT_PARAGRAPH", [_raw_para("Zulu")]),
            (
                "Frame2",
                "AT_PARAGRAPH",
                [_raw_para("Able first"), _raw_para("Able second"), _raw_para("Able third", bottom_margin=0)],
            ),
        ],
    )
    f_damaged = _raw_doc(
        [],
        frames=[
            ("Frame1", "AT_PARAGRAPH", [_raw_para("Zulu")]),
            (
                "Frame2",
                "AT_PARAGRAPH",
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
            ("Frame1", "AT_PARAGRAPH", [_raw_para("Zulu")]),
            ("Frame2", "AT_PARAGRAPH", [_raw_table("TableInFrame", [("A1", "Cell")])]),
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
    c_old = ("Ann", "para one\npara two", False, "Alpha", True)
    c_old_docx = ("Ann", "para onepara two", False, "Alpha", True)
    c_new = ("Bob", "new note", False, "Bravo", True)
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
        ("bookmarks", {"bm1": (True, "One")}),
        ("sections", [(True, 2)]),
        ("frames", [("AT_PARAGRAPH", [_pure_para("InFrame")])]),
        ("graphics", [("AT_PARAGRAPH", 1000, 1000)]),
        ("embedded", [("AS_CHARACTER", "clsid")]),
        ("shapes", (("RectangleShape", "AT_PAGE", ""),)),
        ("indexes", 1),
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
