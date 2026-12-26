# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for apply_ppt_master_native_enhance undo and redo."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from plugin.draw.bridge import notes_text
from plugin.draw.transitions import TRANSITION_UNDO_PROPS
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.draw.draw_tool_helpers import exec_tool


@native_test
@with_native_doc("impress", reuse=False)
def test_apply_native_enhance_undo_redo_uno(ctx: Any, doc: Any) -> None:
    """apply_ppt_master_native_enhance records one undo step covering notes and transitions, with Undo/Redo."""
    page = doc.getDrawPages().getByIndex(0)
    orig_effect = page.getPropertyValue("Effect")
    um = doc.getUndoManager()
    um.clear()

    with tempfile.TemporaryDirectory() as tmpdir:
        plan_path = Path(tmpdir) / "enhancement_plan.json"
        plan_path.write_text(
            json.dumps({"slides": [{"slide_index": 0, "notes": "Enhanced speaker notes", "transition": {"type": 1}}]}),
            encoding="utf-8",
        )
        res = exec_tool(doc, ctx, "apply_ppt_master_native_enhance", {"project_path": tmpdir})
        assert res.get("status") == "ok", res
        assert notes_text(page) == "Enhanced speaker notes"
        new_effect = page.getPropertyValue("Effect")
        assert new_effect != orig_effect
        titles = tuple(um.getAllUndoActionTitles() or ())
        assert len(titles) == 1, titles

        # Re-applying the exact same plan changes nothing and leaves no extra step.
        noop = exec_tool(doc, ctx, "apply_ppt_master_native_enhance", {"project_path": tmpdir})
        assert noop.get("status") == "ok", noop
        assert tuple(um.getAllUndoActionTitles() or ()) == titles

    um.undo()
    assert notes_text(page) == ""
    assert page.getPropertyValue("Effect") == orig_effect

    um.redo()
    assert notes_text(page) == "Enhanced speaker notes"
    assert page.getPropertyValue("Effect") == new_effect


@native_test
@with_native_doc("impress", reuse=False)
def test_apply_native_enhance_undo_restores_smooth_fade_uno(ctx: Any, doc: Any) -> None:
    """Undo restores a smooth fade, which ``Effect`` alone reads back as dissolve."""
    page = doc.getDrawPages().getByIndex(0)
    page.setPropertyValue("TransitionType", 37)
    page.setPropertyValue("TransitionSubtype", 101)
    page.setPropertyValue("TransitionDirection", True)

    def _values() -> list[Any]:
        return [page.getPropertyValue(name) for name in TRANSITION_UNDO_PROPS]

    start = _values()
    um = doc.getUndoManager()
    with tempfile.TemporaryDirectory() as tmpdir:
        for effect in (1, 31):
            plan_path = Path(tmpdir) / "enhancement_plan.json"
            plan_path.write_text(json.dumps({"slides": [{"slide_index": 0, "transition": {"type": effect}}]}), encoding="utf-8")
            um.clear()
            for _attempt in range(2):
                res = exec_tool(doc, ctx, "apply_ppt_master_native_enhance", {"project_path": tmpdir})
                assert res.get("status") == "ok", res
                assert _values() != start, effect
                assert len(tuple(um.getAllUndoActionTitles() or ())) == 1, effect
            um.undo()
            assert _values() == start, effect
