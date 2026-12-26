# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for the Writer combination map (:mod:`tests.edit_checks.squares`)."""

from __future__ import annotations

import shlex
from typing import Any
from unittest.mock import patch

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.recipes import PLACES
from tests.edit_checks.run import SquareSession
from tests.edit_checks.squares import (
    Square,
    format_square_record_line,
    replay_square_command,
    target_words_for,
)

# 12 squares covering all 10 places in recipes.PLACES, shared-document reuse after Undo
# (body/table_next x2, table_cell/plain x2), refused_by_design, and known_bug.
_CI_SQUARES: tuple[Square, ...] = (
    Square("body", "bullet_list", "after", "table_next"),
    Square("body", "paragraph", "replace", "table_next"),
    Square("list_item", "link", "replace", "list_around"),
    Square("table_cell", "paragraph", "replace", "plain"),
    Square("table_cell", "paragraph", "after", "plain"),  # refused_by_design
    Square("nested_table_cell", "paragraph", "replace", "plain"),
    Square("header", "paragraph", "replace", "watermark"),
    Square("first_page_header", "paragraph", "replace", "plain"),
    Square("footer", "page_number", "replace", "plain"),
    Square("footnote", "paragraph", "replace", "plain"),
    Square("text_frame", "paragraph", "replace", "plain"),  # known_bug (LO-DOCX-FRAME)
    Square("section", "formatted_paragraph", "replace", "sections"),
)


@native_test(timeout=180)
def test_combination_map_twelve_squares_all_places_uno(ctx: Any) -> None:
    """Run 12 combination-map squares (one per place plus refused and shared-doc reuse) through all five checks."""
    assert {sq.place for sq in _CI_SQUARES} == set(PLACES)

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        records = SquareSession(ctx, doc, seed=0).run_all(_CI_SQUARES)

    assert len(records) == len(_CI_SQUARES)
    unexpected = [rec for rec in records if rec.verdict == "failed"]
    assert not unexpected, "Combination-map square(s) failed:\n" + "\n".join(
        format_square_record_line(rec) for rec in unexpected
    )
    by_id = {rec.square: rec for rec in records}
    assert by_id["table_cell/paragraph/after/plain"].verdict == "refused_by_design"
    assert by_id["text_frame/paragraph/replace/plain"].verdict == "known_bug"


@native_test(timeout=120)
def test_combination_map_planted_wrong_place_fault_replays_uno(ctx: Any) -> None:
    """A planted fault diverting a header edit into the body fails its square and its replay line fails again."""
    sq = Square("header", "paragraph", "replace", "plain")
    _lead, hdr_needle, _tail = target_words_for("header")
    real_exec = TestingFactory.execute_tool

    def misdirected_to_body(target_doc: Any, exec_ctx: Any, tool_name: str, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        # Planted fault: instead of editing the header match, write into the first body paragraph.
        if tool_name == "apply_content" and args.get("old_content") == hdr_needle:
            body_text = target_doc.getText()
            cur = body_text.createTextCursor()
            cur.gotoStart(False)
            body_text.insertString(cur, f"{args['content']} ", False)
            return {"status": "ok", "replaced_count": 1}
        return real_exec(target_doc, exec_ctx, tool_name, args, **kwargs)

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=misdirected_to_body):
            first_recs = SquareSession(ctx, doc, seed=0, check_save=False).run_all([sq])

        assert len(first_recs) == 1
        rec = first_recs[0]
        assert rec.verdict == "failed", format_square_record_line(rec)
        checks = {f["check"] for f in rec.failures}
        assert "landed" in checks and "neighbours" in checks, rec.failures

        formatted = format_square_record_line(rec)
        expected_replay = replay_square_command(sq.id, seed=0)
        assert expected_replay in formatted, formatted

        # Extract the --square argument from the printed replay line and verify replaying it fails again.
        tokens = shlex.split(expected_replay)
        replay_sq = Square.parse(tokens[tokens.index("--square") + 1])
        assert replay_sq == sq
        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=misdirected_to_body):
            replay_recs = SquareSession(ctx, doc, seed=0, check_save=False).run_all([replay_sq])
        assert len(replay_recs) == 1
        assert replay_recs[0].verdict == "failed"
        assert {"landed", "neighbours"} <= {f["check"] for f in replay_recs[0].failures}


@native_test(timeout=120)
def test_combination_map_planted_before_after_swap_fails_uno(ctx: Any) -> None:
    """Swapping position='before' to 'after' on a before square fails the landed side check."""
    sq = Square("body", "paragraph", "before", "plain")
    real_exec = TestingFactory.execute_tool

    def swap_before_after(
        target_doc: Any, exec_ctx: Any, tool_name: str, args: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        if tool_name == "apply_content" and args.get("position") == "before":
            args = {**args, "position": "after"}
        return real_exec(target_doc, exec_ctx, tool_name, args, **kwargs)

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=swap_before_after):
            recs = SquareSession(ctx, doc, seed=0, check_save=False).run_all([sq])

    assert len(recs) == 1
    assert recs[0].verdict == "failed", format_square_record_line(recs[0])
    assert "landed" in {f["check"] for f in recs[0].failures}, recs[0].failures
