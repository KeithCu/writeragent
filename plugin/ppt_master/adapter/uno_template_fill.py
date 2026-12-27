# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO template-fill: apply fill_plan.json to Impress via placeholders."""

from __future__ import annotations

from functools import partial
import json
import logging
from pathlib import Path
from typing import Any

from plugin.doc.compound_undo import UndoLock, add_undo_action
from plugin.draw.bridge import DrawBridge, shape_has_text
from plugin.draw.layouts import BLANK_LAYOUT_ID, apply_slide_layout, layout_id
from plugin.draw.pages import inherit_master_from_neighbor
from plugin.draw.placeholders import find_placeholder
from plugin.framework.doc_type import is_impress
from plugin.framework.errors import ToolExecutionError, format_error_payload, is_disposal, uno_read
from plugin.framework.i18n import _
from plugin.framework.thread_guard import unwrap_uno
from plugin.framework.uno_context import uno_same

log = logging.getLogger(__name__)


def _require_layout_id(name: str) -> int:
    lid = layout_id(name)
    assert lid is not None, f"missing layout {name!r}"
    return lid


_TITLE_LAYOUT_ID = _require_layout_id("title")
_TEXT_LAYOUT_ID = _require_layout_id("text")
_TITLE_ONLY_LAYOUT_ID = _require_layout_id("title_only")


def _choose_layout_id(item: dict[str, Any], replacements: Any) -> tuple[int, Any | None]:
    """Pick an AutoLayout id for *item*, plus any unrecognized explicit ``layout`` value."""
    unknown: Any | None = None
    explicit = item.get("layout")
    if explicit is not None:
        resolved = layout_id(explicit)
        if resolved is not None:
            return resolved, None
        unknown = explicit
    if isinstance(replacements, str):
        return (_TEXT_LAYOUT_ID if replacements.strip() else BLANK_LAYOUT_ID), unknown
    if isinstance(replacements, dict):
        roles = {str(k).strip().lower() for k, v in replacements.items() if v}
        if "body" in roles:
            return _TEXT_LAYOUT_ID, unknown
        if "subtitle" in roles:
            return _TITLE_LAYOUT_ID, unknown
        if "title" in roles:
            return _TITLE_ONLY_LAYOUT_ID, unknown
    return BLANK_LAYOUT_ID, unknown


def _remove_pages_by_identity(pages: Any, targets: list[Any]) -> None:
    """Remove each page in *targets* still present in *pages*, keeping at least one slide."""
    for target in reversed(targets):
        count = int(pages.getCount())
        if count <= 1:
            break
        for i in range(count):
            candidate = pages.getByIndex(i)
            if uno_same(candidate, target):
                pages.remove(candidate)
                break


def _apply_slide_specs(
    doc: Any,
    ctx: Any,
    specs: list[tuple[int, Any]],
) -> tuple[int, list[dict[str, Any]], list[tuple[Any, Any | None]]]:
    """Insert slides for *specs*, assign layouts, and fill placeholders under ``UndoLock``."""
    bridge = DrawBridge(doc, ctx=ctx)
    impress_doc = is_impress(doc)
    tracked_pages: list[tuple[Any, Any | None]] = []
    filled = 0
    unmatched: list[dict[str, Any]] = []
    try:
        for offset, (lid, replacements) in enumerate(specs):
            page, _landed = bridge.create_slide(offset, switch=False)
            # Track the page before the layout step, so rollback removes it if that step raises.
            tracked_pages.append((page, None))
            if impress_doc:
                inherit_master_from_neighbor(bridge.get_pages(), page, offset)
                apply_slide_layout(page, lid)
            # Hold the first shape from here on, so later getByIndex(0) calls return this same wrapper.
            # Over URP a dropped wrapper is destroyed on another thread, and a late ~SvxShape detaches
            # the wrapper that replaced it (svx/source/unodraw/unoshape.cxx:194-199,
            # SdrObject::setUnoShape in svx/source/svdraw/svdobj.cxx). getParent() is then None, and
            # undo falls back to `page`, which holds the user's slide after a fallback exchange.
            if uno_read(lambda: int(page.getCount()), 0) > 0:
                tracked_pages[-1] = (page, page.getByIndex(0))
            if isinstance(replacements, dict):
                for key, text in replacements.items():
                    if not text:
                        continue
                    shape, _ph_idx = find_placeholder(page, key)
                    if shape is not None and shape_has_text(shape):
                        shape.setString(text)
                        filled += 1
                    else:
                        unmatched.append({"slide": offset, "key": key})
            elif isinstance(replacements, str) and replacements.strip():
                shape, _ph_idx = find_placeholder(page, "body")
                if shape is None:
                    shape, _ph_idx = find_placeholder(page, "title")
                if shape is not None and shape_has_text(shape):
                    shape.setString(replacements)
                    filled += 1
                else:
                    unmatched.append({"slide": offset, "key": "body"})
    except Exception as exc:
        if is_disposal(exc):
            raise
        try:
            _remove_pages_by_identity(bridge.get_pages(), [page for page, _anchor in tracked_pages])
        except Exception as rm_exc:
            if is_disposal(rm_exc):
                raise
            log.debug("template fill rollback remove failed", exc_info=True)
        raise
    return filled, unmatched, tracked_pages


def _remove_inserted_slides(doc: Any, tracked_pages: list[tuple[Any, Any | None]]) -> None:
    targets: list[Any] = []
    for page, anchor in tracked_pages:
        if anchor is None:
            # An anchorless (blank) slide that now holds shapes received someone else's
            # content in a fallback exchange; skip it rather than deleting the user's slide.
            if uno_read(lambda: int(page.getCount()), 1) == 0:
                targets.append(page)
            continue
        parent = uno_read(anchor.getParent, None)
        targets.append(parent if parent is not None else page)
    with UndoLock(doc):
        _remove_pages_by_identity(DrawBridge(doc).get_pages(), targets)
        tracked_pages.clear()


def _reapply_inserted_slides(
    doc: Any,
    ctx: Any,
    specs: list[tuple[int, Any]],
    tracked_pages: list[tuple[Any, Any | None]],
) -> None:
    with UndoLock(doc):
        _filled, _unmatched, new_tracked = _apply_slide_specs(doc, ctx, specs)
        tracked_pages[:] = new_tracked


def apply_fill_plan_to_doc(doc: Any, plan: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    """Insert one laid-out slide per plan item, fill placeholders, and record one undo step."""
    slides = plan.get("slides")
    if not isinstance(slides, list) or not slides:
        return format_error_payload(ToolExecutionError("fill_plan must contain a non-empty slides list."))

    specs: list[tuple[int, Any]] = []
    unknown_layouts: list[dict[str, Any]] = []
    for item in slides:
        if not isinstance(item, dict):
            continue
        replacements = item.get("replacements") or item.get("text") or {}
        lid, unknown = _choose_layout_id(item, replacements)
        if unknown is not None:
            unknown_layouts.append({"slide": len(specs), "layout": unknown})
        specs.append((lid, replacements))

    if not specs:
        return format_error_payload(ToolExecutionError("fill_plan must contain a non-empty slides list."))

    with UndoLock(doc):
        filled, unmatched, tracked_pages = _apply_slide_specs(doc, ctx, specs)

    um = uno_read(lambda: unwrap_uno(doc).getUndoManager(), None)
    if um is not None:
        add_undo_action(
            um,
            _("Apply template fill"),
            partial(_remove_inserted_slides, doc, tracked_pages),
            partial(_reapply_inserted_slides, doc, ctx, specs, tracked_pages),
        )

    return {
        "status": "ok",
        "slides_created": len(specs),
        "fills_recorded": filled,
        "unmatched_replacements": unmatched,
        "unknown_layouts": unknown_layouts,
        "note": "Use export after SVG pipeline for full fidelity; template-fill UNO path is incremental.",
    }


def apply_fill_plan_file(doc: Any, plan_path: Path, ctx: Any = None) -> dict[str, Any]:
    data = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    return apply_fill_plan_to_doc(doc, data, ctx=ctx)
