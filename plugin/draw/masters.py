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

from typing import TYPE_CHECKING, Any

from plugin.doc.compound_undo import UndoLock
from plugin.draw.base import DRAW_PAGE_PROPERTY, ToolDrawSlideMastersBase
from plugin.draw.bridge import DrawBridge, drop_added_shapes, shape_type_name
from plugin.draw.layouts import BLANK_LAYOUT_ID
from plugin.framework.errors import available_miss_details, is_disposal, uno_read

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


def _snapshot_shape_geometry(shape: Any) -> tuple[Any, Any, Any]:
    """Capture ``(Transformation, Position, Size)`` for restoring a placeholder's placement."""
    pos = uno_read(lambda: shape.getPosition(), None)
    size = uno_read(lambda: shape.getSize(), None)
    tf = uno_read(lambda: shape.getPropertyValue("Transformation"), None)
    return tf, pos, size


def _restore_shape_geometry(shape: Any, geom: tuple[Any, Any, Any]) -> None:
    """Restore placement captured by :func:`_snapshot_shape_geometry`."""
    tf, pos, size = geom
    if tf is not None:
        shape.setPropertyValue("Transformation", tf)
        return
    if pos is not None:
        shape.setPosition(pos)
    if size is not None:
        shape.setSize(size)


def assign_master_page(doc: Any, page: Any, master: Any) -> None:
    """Assign *master* to *page* and re-lay out master-dependent placeholders.

    ``SdDrawPage::setMasterPage`` (``sd/source/ui/unoidl/unopage.cxx:2370-2405``) updates
    the master reference without calling ``SetAutoLayout``, leaving placeholders at the old
    master's rectangles until the document is saved and reopened. Writing
    ``page.Layout = layout`` invokes ``SdPage::SetAutoLayout(layout, true)``
    (``sd/source/core/sdpage.cxx:1701``), which moves every presentation shape and recreates
    deleted ones. Snapshot shapes beforehand so any placeholder the user moved by hand
    (``IsPlaceholderDependent == False``, ``sd/source/ui/unoidl/unoobj.cxx:997-1021``)
    keeps its placement and any deleted placeholder stays absent without recording a stray
    delete step on the undo stack.
    """
    layout = uno_read(lambda: page.getPropertyValue("Layout"), None)

    before_shapes: list[Any] = []
    hand_moved: list[tuple[Any, tuple[Any, Any, Any]]] = []
    has_dependent = False

    if layout is not None and layout != BLANK_LAYOUT_ID:
        count = uno_read(lambda: int(page.getCount()), 0)
        for i in range(count):
            shape = page.getByIndex(i)
            before_shapes.append(shape)
            if not shape_type_name(shape).startswith("com.sun.star.presentation."):
                continue
            dep = uno_read(lambda: shape.getPropertyValue("IsPlaceholderDependent"), None)
            if dep is False:
                hand_moved.append((shape, _snapshot_shape_geometry(shape)))
            elif dep is True:
                has_dependent = True

    page.MasterPage = master

    if not has_dependent:
        return
    with UndoLock(doc):
        page.Layout = layout
        drop_added_shapes(page, before_shapes)
        for shape, geom in hand_moved:
            _restore_shape_geometry(shape, geom)
            shape.setPropertyValue("IsPlaceholderDependent", False)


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

        assign_master_page(ctx.doc, page, target)
        return {"status": "ok", "page": actual_idx, "master": target.Name}
