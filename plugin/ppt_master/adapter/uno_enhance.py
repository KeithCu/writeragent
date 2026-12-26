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

from plugin.doc.compound_undo import add_undo_action, unlocked_undo_manager
from plugin.draw.bridge import DrawBridge, find_notes_shape
from plugin.draw.transitions import TRANSITION_UNDO_PROPS
from plugin.draw.undo_helpers import (
    capture_page_ref,
    resolve_live_notes_shape,
    resolve_live_page,
    restore_edit_text,
    snapshot_edit_text,
)
from plugin.framework.doc_type import is_impress
from plugin.framework.errors import ToolExecutionError, format_error_payload, is_disposal
from plugin.framework.i18n import _

log = logging.getLogger(__name__)


def _transition_values(page: Any) -> tuple[Any, ...]:
    """Values of ``TRANSITION_UNDO_PROPS``; ``Effect`` alone cannot restore them (sd/source/core/EffectMigration.cxx)."""
    return tuple(page.getPropertyValue(name) for name in TRANSITION_UNDO_PROPS)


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
    transition_before: dict[int, tuple[Any, tuple[Any, ...]]] = {}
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
                    if um is not None and idx not in transition_before:
                        transition_before[idx] = (capture_page_ref(page, idx), _transition_values(page))
                    page.setPropertyValue("Effect", int(trans["type"]))
                applied += 1
            except Exception as exc:
                # A dead document must not look like a successful apply.
                if is_disposal(exc):
                    raise
                failures.append(f"slide {idx} transition: {exc}")
                log.warning("apply enhancement transition failed on slide %s: %s", idx, exc)

    if um is not None and (notes_before or transition_before):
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

        undo_transitions: list[tuple[Any, tuple[Any, ...]]] = []
        redo_transitions: list[tuple[Any, tuple[Any, ...]]] = []
        for idx, (page_ref, old_values) in transition_before.items():
            live_page = resolve_live_page(doc, page_ref)
            if live_page is None:
                continue
            new_values = _transition_values(live_page)
            if new_values != old_values:
                undo_transitions.append((page_ref, old_values))
                redo_transitions.append((page_ref, new_values))

        if undo_notes or undo_transitions:

            def _apply_enhance(
                note_ops: tuple[tuple[Any, tuple[Any, ...]], ...],
                transition_ops: tuple[tuple[Any, tuple[Any, ...]], ...],
            ) -> None:
                for p_ref, snap in note_ops:
                    live_notes = resolve_live_notes_shape(doc, p_ref)
                    if live_notes is not None:
                        restore_edit_text(doc, live_notes, snap)
                for p_ref, values in transition_ops:
                    live_page = resolve_live_page(doc, p_ref)
                    if live_page is not None:
                        for name, value in zip(TRANSITION_UNDO_PROPS, values):
                            live_page.setPropertyValue(name, value)

            add_undo_action(
                um,
                _("Enhance presentation"),
                partial(_apply_enhance, tuple(undo_notes), tuple(undo_transitions)),
                partial(_apply_enhance, tuple(redo_notes), tuple(redo_transitions)),
            )
    if failures:
        payload = format_error_payload(
            ToolExecutionError("Failed to apply enhancement: " + "; ".join(failures) + ".")
        )
        payload["applied"] = applied
        payload["failed"] = len(failures)
        return payload
    return {"status": "ok", "applied": applied}
