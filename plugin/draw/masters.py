# Copyright (c) David Berlioz
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Impress/Draw master slide tools.

Master collection order is not slide order, master names are not guaranteed
unique (``slide_set_master`` assigns the first name match), and the
assignment is per slide (``page.MasterPage``); the same quirks apply to
master chrome in ``headers_footers.py``.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

from plugin.doc.compound_undo import UndoLock, add_undo_action
from plugin.draw.base import DRAW_PAGE_PROPERTY, ToolDrawSlideMastersBase
from plugin.draw.bridge import DrawBridge, write_layout_keeping
from plugin.draw.layouts import BLANK_LAYOUT_ID
from plugin.draw.undo_helpers import (
    capture_master_ref,
    capture_page_ref,
    resolve_live_master,
    resolve_live_page,
    unlocked_undo_manager,
)
from plugin.framework.errors import available_miss_details, is_disposal, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import uno_same

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


def assign_master_page(doc: Any, page: Any, master: Any) -> None:
    """Assign *master* to *page* and re-lay out master-dependent placeholders.

    ``SdDrawPage::setMasterPage`` (``sd/source/ui/unoidl/unopage.cxx:2370-2405``) updates
    the master reference without calling ``SetAutoLayout``, leaving placeholders at the old
    master's rectangles until the document is saved and reopened. Writing
    ``page.Layout = layout`` invokes ``SdPage::SetAutoLayout(layout, true)``
    (``sd/source/core/sdpage.cxx:1701``), which moves presentation shapes, can adopt and
    resize user pictures, tables, media, or charts when a placeholder is missing
    (``findAutoLayoutShapesImpl``, ``sd/source/core/sdpage.cxx:1543-1640``), and recreates
    deleted placeholders. Keep every non-dependent shape (hand-moved placeholders as well
    as pictures, tables, charts, and other user shapes) at its placement and drop recreated
    placeholders without recording a stray delete step on the undo stack.
    """
    layout = uno_read(lambda: page.getPropertyValue("Layout"), None)

    keep: list[Any] = []
    has_dependent = False

    if layout is not None and layout != BLANK_LAYOUT_ID:
        count = uno_read(lambda: int(page.getCount()), 0)
        for i in range(count):
            shape = page.getByIndex(i)
            dep = uno_read(lambda: shape.getPropertyValue("IsPlaceholderDependent"), None)
            if dep is True:
                has_dependent = True
            else:
                keep.append(shape)

    page.MasterPage = master

    if not has_dependent:
        return
    with UndoLock(doc):
        write_layout_keeping(page, layout, keep)


def iter_masters(doc: Any) -> list[tuple[int, Any, str]]:
    """Enumerate master pages as (index, master_page, name)."""
    if doc is None or not hasattr(doc, "getMasterPages"):
        return []
    try:
        masters = doc.getMasterPages()
    except Exception as exc:
        if is_disposal(exc):
            raise
        return []
    result: list[tuple[int, Any, str]] = []
    try:
        count = int(masters.getCount())
    except Exception as exc:
        if is_disposal(exc):
            raise
        return []
    for i in range(count):
        try:
            m = masters.getByIndex(i)
            name = m.Name
            result.append((i, m, name))
        except Exception as exc:
            if is_disposal(exc):
                raise
            break
    return result


def find_master(doc: Any, *, name: str | None = None, index: int | None = None) -> Any | None:
    """Find a master page by name or index."""
    if name is not None:
        for _idx, m, m_name in iter_masters(doc):
            if m_name == name:
                return m
        return None
    if index is not None:
        for idx, m, _m_name in iter_masters(doc):
            if idx == index:
                return m
        return None
    return None


class ListMasterSlides(ToolDrawSlideMastersBase):
    """List all master slides in a Draw/Impress document."""

    name: str | None = "slide_list_masters"
    description: str = "List all master slides (master pages) in the document with name and size (1/100 mm)."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        result = []
        for i, m, name in iter_masters(ctx.doc):
            result.append({
                "index": i,
                "name": name,
                "width": m.Width,
                "height": m.Height,
            })
        return {"status": "ok", "master_slides": result, "count": len(result)}


class GetSlideMaster(ToolDrawSlideMastersBase):
    """Get which master slide is assigned to a slide."""

    name: str | None = "slide_get_master"
    description: str = "Get the master slide assigned to a specific slide. Returns the master slide name."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"page": DRAW_PAGE_PROPERTY}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        return {"status": "ok", "page": actual_idx, "master": getattr(page.MasterPage, "Name", "")}


class SetSlideMaster(ToolDrawSlideMastersBase):
    """Assign a master slide to a slide."""

    name: str | None = "slide_set_master"
    description: str = "Assign a master slide to a specific slide by master name. Use slide_list_masters to see available masters."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"page": DRAW_PAGE_PROPERTY, "master": {"type": "string", "description": "Name of the master slide to assign."}}, "required": ["master"]}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        master_name = kwargs["master"].strip()
        if not master_name:
            return self._tool_error("master is required.")

        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)

        all_masters = iter_masters(ctx.doc)
        target = next((m for _i, m, name in all_masters if name == master_name), None)

        if target is None:
            available = [name for _i, _m, name in all_masters]
            return self._tool_error(
                "Master '%s' not found." % master_name,
                available=available,
                **available_miss_details(master_name, available),
            )

        old_master = uno_read(lambda: page.MasterPage, None)
        changed = old_master is None or not uno_same(old_master, target)
        um = unlocked_undo_manager(ctx.doc) if changed else None
        page_ref = capture_page_ref(page, actual_idx) if um is not None else None
        old_ref = capture_master_ref(ctx.doc, old_master) if (um is not None and old_master is not None) else None
        new_ref = capture_master_ref(ctx.doc, target) if um is not None else None

        assign_master_page(ctx.doc, page, target)

        if um is not None and page_ref is not None and old_ref is not None and new_ref is not None:
            doc = ctx.doc

            def _apply_master(m_ref: Any) -> None:
                live_page = resolve_live_page(doc, page_ref)
                live_master = resolve_live_master(doc, m_ref)
                if live_page is not None and live_master is not None:
                    assign_master_page(doc, live_page, live_master)

            add_undo_action(
                um,
                _("Assign slide master"),
                partial(_apply_master, old_ref),
                partial(_apply_master, new_ref),
            )
        return {"status": "ok", "page": actual_idx, "master": target.Name}
