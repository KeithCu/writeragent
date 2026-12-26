# Copyright (c) David Berlioz
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Impress speaker notes tools."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

from plugin.draw.base import DRAW_PAGE_PROPERTY, ToolDrawSpeakerNotesBase
from plugin.draw.bridge import DrawBridge, notes_text, set_notes_text
from plugin.draw.undo_helpers import capture_page_ref, edit_text_with_undo, resolve_live_notes_shape
from plugin.doc.text_helpers import normalize_linebreaks
from plugin.framework.errors import uno_read
from plugin.framework.i18n import _

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


class GetSpeakerNotes(ToolDrawSpeakerNotesBase):
    """Read speaker notes from a slide."""

    name: str | None = "slide_get_notes"
    description: str = "Read speaker notes from an Impress slide. Returns the notes text."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"page": DRAW_PAGE_PROPERTY}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge = DrawBridge(ctx.doc)
        page, actual_idx = bridge.resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        notes = notes_text(page)
        return {"status": "ok", "page": actual_idx, "notes": "" if notes is None else notes}


class SetSpeakerNotes(ToolDrawSpeakerNotesBase):
    """Set speaker notes on a slide."""

    name: str | None = "slide_set_notes"
    description: str = "Set or replace speaker notes on an Impress slide."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "Speaker notes text."}, "page": DRAW_PAGE_PROPERTY, "append": {"type": "boolean", "default": False, "description": "Append to existing notes instead of replacing."}},
        "required": ["text"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        text = kwargs["text"]
        append = kwargs["append"]

        bridge = DrawBridge(ctx.doc)
        page, actual_idx = bridge.resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        text = normalize_linebreaks(text)

        def _notes_unavailable_error() -> dict[str, Any]:
            notes_page = uno_read(lambda: page.getNotesPage(), None)
            detail = "no notes page" if notes_page is None else "a notes page but no notes body (no NotesShape)"
            return self._tool_error(
                "Slide %d has %s." % (actual_idx, detail),
                code="NOTES_UNAVAILABLE",
                page=actual_idx,
            )

        page_ref = capture_page_ref(page, actual_idx)
        resolve_notes = partial(resolve_live_notes_shape, ctx.doc, page_ref)

        if append:
            existing = notes_text(page)
            if existing is None:
                return _notes_unavailable_error()
            if existing.strip():
                text = existing + ("" if existing.endswith("\n") else "\n") + text
            edit_text_with_undo(ctx.doc, _("Speaker notes"), resolve_notes, partial(set_notes_text, page, text))
        elif not edit_text_with_undo(ctx.doc, _("Speaker notes"), resolve_notes, partial(set_notes_text, page, text)):
            return _notes_unavailable_error()

        return {"status": "ok", "page": actual_idx, "message": "Speaker notes updated."}
