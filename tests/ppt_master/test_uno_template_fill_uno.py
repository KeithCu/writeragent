# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for apply_ppt_master_template_fill."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

from plugin.doc.compound_undo import UndoLock
from plugin.draw.bridge import DrawBridge
from plugin.draw.placeholders import find_placeholder
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.impress import guard_draw_page_exchange, open_draw_doc


def _exec(doc: Any, ctx: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    res = TestingFactory.execute_tool(doc, ctx, name, args, doc_type="impress")
    return res if isinstance(res, dict) else json.loads(res)


@native_test
def test_apply_ppt_master_template_fill_populates_title_body_reports_misses_and_undoes_in_one_step(ctx: Any) -> None:
    """apply_ppt_master_template_fill picks matching layouts, fills title/body, lists misses, and undoes in one step."""
    with open_draw_doc(ctx, "impress") as doc:
        pages = doc.getDrawPages()
        assert int(pages.getCount()) == 1
        pages.getByIndex(0).Name = "Original"

        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "fill_plan.json"
            plan_path.write_text(
                json.dumps({
                    "slides": [
                        {"layout": "no_such_layout", "replacements": {"title": "Cover Title", "subtitle": "Deck Subtitle"}},
                        {"replacements": {"title": "Agenda", "body": "Point A\nPoint B", "sidebar": "No slot"}},
                    ]
                }),
                encoding="utf-8",
            )

            um = doc.getUndoManager()
            um.clear()

            out = _exec(doc, ctx, "apply_ppt_master_template_fill", {"fill_plan_path": str(plan_path)})
            assert out.get("status") == "ok", out
            assert out.get("slides_created") == 2, out
            assert out.get("fills_recorded") == 4, out
            assert out.get("unmatched_replacements") == [{"slide": 1, "key": "sidebar"}], out
            assert out.get("unknown_layouts") == [{"slide": 0, "layout": "no_such_layout"}], out

            assert int(pages.getCount()) == 3
            s0, s1, s2 = pages.getByIndex(0), pages.getByIndex(1), pages.getByIndex(2)
            assert s2.Name == "Original"

            t0, _idx = find_placeholder(s0, "title")
            sub0, _idx = find_placeholder(s0, "subtitle")
            assert t0 is not None and t0.getString() == "Cover Title"
            assert sub0 is not None and sub0.getString() == "Deck Subtitle"

            t1, _idx = find_placeholder(s1, "title")
            b1, _idx = find_placeholder(s1, "body")
            assert t1 is not None and t1.getString() == "Agenda"
            assert b1 is not None and b1.getString() == "Point A\nPoint B"

            titles = tuple(um.getAllUndoActionTitles() or ())
            assert len(titles) == 1, f"expected 1 undo step, got {titles!r}"

            # Insert an unrecorded front slide before undoing: undo must remove only the filled slides by identity.
            add_front = _exec(doc, ctx, "slide_add", {"page": 0, "activate": False, "layout": "blank"})
            assert add_front.get("status") == "ok", add_front
            pages.getByIndex(0).Name = "UserFrontSlide"
            assert int(pages.getCount()) == 4

            um.undo()
            assert [pages.getByIndex(i).Name for i in range(int(pages.getCount()))] == ["UserFrontSlide", "Original"]

            um.redo()
            assert int(pages.getCount()) == 4
            um.undo()
            assert [pages.getByIndex(i).Name for i in range(int(pages.getCount()))] == ["UserFrontSlide", "Original"]

            # Repeat the front-slide case with fallback forced for slide_add: undo must follow
            # the filled slides' contents to their new page objects rather than deleting UserFrontSlide.
            pages.remove(pages.getByIndex(0))
            um.clear()
            out_fb = _exec(doc, ctx, "apply_ppt_master_template_fill", {"fill_plan_path": str(plan_path)})
            assert out_fb.get("status") == "ok", out_fb
            with guard_draw_page_exchange(ctx), patch.object(DrawBridge, "_try_native_move", return_value=False):
                add_front_fb = _exec(doc, ctx, "slide_add", {"page": 0, "activate": False, "layout": "blank"})
            assert add_front_fb.get("status") == "ok", add_front_fb
            pages.getByIndex(0).Name = "UserFrontSlide"
            assert int(pages.getCount()) == 4

            um.undo()
            assert [pages.getByIndex(i).Name for i in range(int(pages.getCount()))] == ["UserFrontSlide", "Original"]

            um.redo()
            assert int(pages.getCount()) == 4
            with guard_draw_page_exchange(ctx), patch.object(DrawBridge, "_try_native_move", return_value=False):
                add_front_after_redo = _exec(doc, ctx, "slide_add", {"page": 0, "activate": False, "layout": "blank"})
            assert add_front_after_redo.get("status") == "ok", add_front_after_redo
            pages.getByIndex(0).Name = "UserFrontAfterRedo"
            um.undo()
            assert [pages.getByIndex(i).Name for i in range(int(pages.getCount()))] == [
                "UserFrontAfterRedo",
                "UserFrontSlide",
                "Original",
            ]

            # Blank-first fill plan + forced-fallback front slide with user content: undo must not delete UserFrontSlide.
            while int(pages.getCount()) > 1:
                pages.remove(pages.getByIndex(0))
            assert pages.getByIndex(0).Name == "Original"
            um.clear()
            blank_plan_path = Path(td) / "blank_first_fill_plan.json"
            blank_plan_path.write_text(
                json.dumps({
                    "slides": [
                        {"layout": "blank", "replacements": {}},
                        {"replacements": {"title": "B", "body": "b"}},
                    ]
                }),
                encoding="utf-8",
            )
            out_blank = _exec(doc, ctx, "apply_ppt_master_template_fill", {"fill_plan_path": str(blank_plan_path)})
            assert out_blank.get("status") == "ok", out_blank
            with guard_draw_page_exchange(ctx), patch.object(DrawBridge, "_try_native_move", return_value=False):
                add_front_blank = _exec(doc, ctx, "slide_add", {"page": 0, "activate": False, "layout": "blank"})
            assert add_front_blank.get("status") == "ok", add_front_blank
            user_front = pages.getByIndex(0)
            user_front.Name = "UserFrontSlide"
            with UndoLock(doc):
                rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
                user_front.add(rect)
                rect.Name = "UserShape"
            assert int(pages.getCount()) == 4
            assert len(tuple(um.getAllUndoActionTitles() or ())) == 1

            um.undo()
            remaining_names = [pages.getByIndex(i).Name for i in range(int(pages.getCount()))]
            assert remaining_names[0] == "UserFrontSlide", remaining_names
            assert remaining_names[-1] == "Original", remaining_names
            assert int(pages.getCount()) == 3, remaining_names
            assert int(pages.getByIndex(0).getCount()) == 1
            assert pages.getByIndex(0).getByIndex(0).Name == "UserShape"
