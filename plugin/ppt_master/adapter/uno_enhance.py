# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO native-enhance: notes, transitions from ppt-master project metadata."""

from __future__ import annotations

from functools import partial
import json
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

from plugin.doc.compound_undo import add_undo_action
from plugin.draw.bridge import DrawBridge, find_notes_shape
from plugin.draw.undo_helpers import (
    capture_page_ref,
    resolve_live_notes_shape,
    resolve_live_page,
    restore_edit_text,
    snapshot_edit_text,
    unlocked_undo_manager,
)
from plugin.framework.doc_type import is_impress
from plugin.framework.errors import ToolExecutionError, format_error_payload, is_disposal, uno_read
from plugin.framework.i18n import _

log = logging.getLogger(__name__)


def apply_enhancement_project(doc: Any, project_path: Path) -> dict[str, Any]:
    """Apply notes/transitions from project enhancement JSON if present."""
    plan_path = project_path / "enhancement_plan.json"
    if not plan_path.is_file():
        return {"status": "ok", "message": "No enhancement_plan.json; nothing to apply.", "applied": 0}

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    bridge = DrawBridge(doc)
    pages = bridge.get_pages()
    impress = is_impress(doc)
    um = unlocked_undo_manager(doc)
    notes_before: dict[int, tuple[Any, tuple[Any, ...]]] = {}
    effect_before: dict[int, tuple[Any, Any]] = {}
    applied = 0
    failures: list[str] = []
    for item in plan.get("slides") or []:
        if not isinstance(item, dict):
            continue
        slide_idx = item.get("slide_index")
        if slide_idx is None:
            slide_idx = item.get("index")
        idx = int(slide_idx) if slide_idx is not None else 0
        if idx < 0 or idx >= pages.getCount():
            continue
        notes = item.get("notes")
        if notes and impress:
            # find_notes_shape is the NotesShape lookup the notes tools use.
            # Header, footer, and date chrome also implement setString and can
            # precede the notes body. Dispose propagates. applied increments
            # only after setString returns; a miss is status error.
            try:
                page = pages.getByIndex(idx)
                shape = find_notes_shape(page.getNotesPage())
                if shape is None:
                    failures.append(f"slide {idx} notes: no NotesShape")
                else:
                    if um is not None and idx not in notes_before:
                        notes_before[idx] = (capture_page_ref(page, idx), snapshot_edit_text(shape))
                    shape.setString(str(notes))
                    applied += 1
            except Exception as exc:
                if is_disposal(exc):
                    raise
                failures.append(f"slide {idx} notes: {exc}")
                log.warning("apply enhancement notes failed on slide %s: %s", idx, exc)
        trans = item.get("transition")
        if trans and isinstance(trans, dict):
            try:
                page = pages.getByIndex(idx)
                if "type" in trans:
                    if um is not None and idx not in effect_before:
                        effect_before[idx] = (capture_page_ref(page, idx), uno_read(lambda: page.getPropertyValue("Effect"), None))
                    page.setPropertyValue("Effect", int(trans["type"]))
                applied += 1
            except Exception as exc:
                # A dead document must not look like a successful apply.
                if is_disposal(exc):
                    raise
                failures.append(f"slide {idx} transition: {exc}")
                log.warning("apply enhancement transition failed on slide %s: %s", idx, exc)

    if um is not None and (notes_before or effect_before):
        undo_notes: list[tuple[Any, tuple[Any, ...]]] = []
        redo_notes: list[tuple[Any, tuple[Any, ...]]] = []
        for idx, (page_ref, old_snap) in notes_before.items():
            shape = resolve_live_notes_shape(doc, page_ref)
            if shape is None:
                continue
            new_snap = snapshot_edit_text(shape)
            if new_snap != old_snap:
                undo_notes.append((page_ref, old_snap))
                redo_notes.append((page_ref, new_snap))

        undo_effects: list[tuple[Any, Any]] = []
        redo_effects: list[tuple[Any, Any]] = []
        for idx, (page_ref, old_eff) in effect_before.items():
            live_page = resolve_live_page(doc, page_ref)
            if live_page is None or old_eff is None:
                continue
            page_for_read = live_page
            new_eff = uno_read(lambda: page_for_read.getPropertyValue("Effect"), None)
            if new_eff is not None and new_eff != old_eff:
                undo_effects.append((page_ref, old_eff))
                redo_effects.append((page_ref, new_eff))

        if undo_notes or undo_effects:

            def _apply_enhance(
                note_ops: tuple[tuple[Any, tuple[Any, ...]], ...],
                eff_ops: tuple[tuple[Any, Any], ...],
            ) -> None:
                for p_ref, snap in note_ops:
                    live_notes = resolve_live_notes_shape(doc, p_ref)
                    if live_notes is not None:
                        restore_edit_text(doc, live_notes, snap)
                for p_ref, eff in eff_ops:
                    live_page = resolve_live_page(doc, p_ref)
                    if live_page is not None:
                        live_page.setPropertyValue("Effect", eff)

            add_undo_action(
                um,
                _("Enhance presentation"),
                partial(_apply_enhance, tuple(undo_notes), tuple(undo_effects)),
                partial(_apply_enhance, tuple(redo_notes), tuple(redo_effects)),
            )
    if failures:
        payload = format_error_payload(
            ToolExecutionError("Failed to apply enhancement: " + "; ".join(failures) + ".")
        )
        payload["applied"] = applied
        payload["failed"] = len(failures)
        return payload
    return {"status": "ok", "applied": applied}
