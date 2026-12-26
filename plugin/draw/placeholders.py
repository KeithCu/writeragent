# Copyright (c) David Berlioz
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Impress/Draw slide placeholder tools.

Presentation placeholders (title, subtitle, body, etc.) are shapes on the
slide with specific presentation types. These tools provide direct access
to placeholders by role rather than shape index.
"""

from __future__ import annotations

from functools import partial
from typing import Any, NamedTuple

from plugin.draw.base import DRAW_PAGE_PROPERTY
from plugin.draw.bridge import DrawBridge, shape_has_text, shape_text
from plugin.draw.shapes import set_shape_string
from plugin.draw.undo_helpers import capture_shape_ref, edit_text_with_undo, resolve_live_shape
from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL
from plugin.framework.doc_type import IMPRESS_DOCUMENT_SERVICE
from plugin.framework.errors import make_tool_error, suggest_call, uno_read
from plugin.framework.i18n import _
from plugin.framework.tool import ToolBase, ToolContext

# Specific tokens first so matching is not shape-order / substring-any.
# Name tags, not class names. "title" is also a substring of "subtitle" — subtitle first.
_ROLE_PRIORITY = (
    ("titletext", "title"),
    ("subtitle", "subtitle"),
    ("outliner", "body"),
    ("outline", "body"),
    ("title", "title"),
    ("body", "body"),
    ("notes", "notes"),
)

class _ScanRow(NamedTuple):
    shape_index: int
    shape: Any
    shape_type: str
    role: str
    name: str
    has_text: bool


def _role_from_label(label: Any) -> str | None:
    """Map a shape Name tag to a role. First matching token wins."""
    if not label:
        return None
    lower = str(label).lower()
    for token, role in _ROLE_PRIORITY:
        if token in lower:
            return role
    return None


def _shape_type(shape: Any) -> str:
    """Short UNO service name, e.g. ``TitleTextShape``."""
    raw = uno_read(lambda: shape.getShapeType(), "")
    return str(raw).rsplit(".", 1)[-1] if raw else ""


def _scan_shapes(page: Any) -> list[_ScanRow]:
    """Read the page once. A broken shape is skipped; disposal still raises."""
    out = []
    for i in range(page.getCount()):
        shape = page.getByIndex(i)
        name = uno_read(lambda: str(shape.Name), "")
        shape_type = _shape_type(shape)
        role = _role_from_label(shape_type) or ""
        has_text = shape_has_text(shape)
        out.append(_ScanRow(i, shape, shape_type, role, name, has_text))
    return out


def find_placeholder(page: Any, role: str, scan: list[_ScanRow] | None = None) -> tuple[Any | None, int | None]:
    """Find a placeholder shape by role name.

    Tries multiple identification strategies:
    1. shape-type role from _role_from_label
    2. shape Name through the same table. Never by position.
    """
    role_lower = role.lower()
    if scan is None:
        scan = _scan_shapes(page)

    # Strategy 1: role taken from the shape type
    for row in scan:
        if row.role == role_lower:
            return row.shape, row.shape_index

    # Strategy 2: shape Name via _role_from_label
    for row in scan:
        if row.name and _role_from_label(row.name) == role_lower:
            return row.shape, row.shape_index

    return None, None


def slide_title(page: Any) -> str:
    """Return the title placeholder's text for *page*, or ``""`` when none exists."""
    shape, _idx = find_placeholder(page, "title")
    if shape is None:
        return ""
    return shape_text(shape) or ""


def _list_placeholders(scan: list[_ScanRow]) -> list[dict[str, Any]]:
    """List all text-capable shapes on a page with role detection."""
    result = []
    for row in scan:
        text = shape_text(row.shape)
        if text is None:
            continue
        entry: dict[str, Any] = {"index": row.shape_index, "text": text}
        if row.name:
            entry["name"] = row.name
        if row.shape_type:
            entry["class"] = row.shape_type
        role = row.role or _role_from_label(row.name)
        if role:
            entry["role"] = role
        result.append(entry)
    return result


# An empty "available" list means the slide has no presentation placeholders. The hint points at the slide_layouts delegate because slide_set_layout is not on the main tool list.
_EMPTY_PLACEHOLDER_HINT = "Slide may lack a text layout. Delegate domain=slide_layouts with layout='text', then placeholder_list."


def _role_miss_error_kwargs(scan: list[_ScanRow]) -> dict[str, Any]:
    """Details for placeholder_get_text / placeholder_set_text when role lookup fails."""
    available = _list_placeholders(scan)
    extra: dict[str, Any] = {"available": available}
    if available:
        return extra
    extra["hint"] = _EMPTY_PLACEHOLDER_HINT
    extra["suggest_layout"] = "text"
    extra["shape_text_count"] = sum(1 for row in scan if row.has_text)
    fallback: list[dict[str, Any]] = []
    for row in scan:
        if not row.has_text and (row.shape_type or row.name):
            item: dict[str, Any] = {"index": row.shape_index}
            if row.shape_type:
                item["class"] = row.shape_type
            if row.name:
                item["name"] = row.name
            fallback.append(item)
    if fallback:
        extra["fallback_indices"] = fallback
    return extra


def _locate_placeholder(
    ctx: ToolContext,
    kwargs: dict[str, Any],
    *,
    suggest_layout_call: bool = False,
) -> tuple[Any, int, Any, int] | dict[str, Any]:
    """Resolve page and shape by index or role; return (shape, index, page, page_index) or a tool-error payload (role misses carry the available/hint details).

    *suggest_layout_call* is set only by ``placeholder_set_text`` so ``placeholder_get_text``'s
    role-miss payload stays unchanged.
    """
    page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
    role = kwargs.get("role")
    shape_index = kwargs.get("index")
    if shape_index is not None:
        if shape_index < 0 or shape_index >= page.getCount():
            return make_tool_error("Shape index out of range.")
        return page.getByIndex(shape_index), shape_index, page, actual_idx
    if role:
        scan = _scan_shapes(page)
        shape, found_index = find_placeholder(page, role, scan)
        # found_index is only None when shape is None; checked together to narrow the type.
        if shape is None or found_index is None:
            miss_details = _role_miss_error_kwargs(scan)
            suggested = (
                suggest_call(
                    DELEGATE_SUBAGENT_TOOL,
                    domain="slide_layouts",
                    task=f"set layout 'text' on page {actual_idx}",
                )
                if suggest_layout_call and not miss_details["available"]
                else None
            )
            return make_tool_error(
                "Placeholder '%s' not found on this slide." % role,
                suggested_call=suggested,
                **miss_details,
            )
        return shape, found_index, page, actual_idx
    return make_tool_error("Specify role or index.")


class ListPlaceholders(ToolBase):
    """List all text placeholders on a slide."""

    name: str | None = "placeholder_list"
    description: str = "List all text placeholders on a slide with their role (title, subtitle, body), text content, and index. Call this before placeholder_set_text. If count=0, delegate domain=slide_layouts with layout='text', then retry."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"page": DRAW_PAGE_PROPERTY}, "required": []}
    uno_services: list[str] | None = [IMPRESS_DOCUMENT_SERVICE]

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        scan = _scan_shapes(page)
        placeholders = _list_placeholders(scan)
        return {"status": "ok", "page": actual_idx, "placeholders": placeholders, "count": len(placeholders)}


class GetPlaceholderText(ToolBase):
    """Get text from a slide placeholder by role or shape index."""

    name: str | None = "placeholder_get_text"
    description: str = "Get text from a slide placeholder. Specify role ('title', 'subtitle', 'body') or index. Prefer placeholder_list first; use index when roles are missing."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"role": {"type": "string", "description": "Placeholder role: 'title', 'subtitle', or 'body'."}, "index": {"type": "integer", "description": "Shape index (from placeholder_list)."}, "page": DRAW_PAGE_PROPERTY},
        "required": [],
    }
    uno_services: list[str] | None = [IMPRESS_DOCUMENT_SERVICE]

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        located = _locate_placeholder(ctx, kwargs)
        if isinstance(located, dict):
            return located
        shape, shape_index, _page, _page_idx = located

        text = shape_text(shape)
        if text is None:
            return self._tool_error("Shape has no text.")

        return {"status": "ok", "text": text, "role": kwargs.get("role"), "index": shape_index}


class SetPlaceholderText(ToolBase):
    """Set text on a slide placeholder by role or shape index."""

    name: str | None = "placeholder_set_text"
    description: str = "Set text on a slide placeholder. Specify role ('title', 'subtitle', 'body') or index. Prefer placeholder_list first; prefer index when role lookup fails. Empty available means the slide lacks a text layout — set layout 'text' then retry, not a missing argument."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Text to set on the placeholder."},
            "role": {"type": "string", "description": "Placeholder role: 'title', 'subtitle', or 'body'."},
            "index": {"type": "integer", "description": "Shape index (from placeholder_list)."},
            "page": DRAW_PAGE_PROPERTY,
        },
        "required": ["text"],
    }
    uno_services: list[str] | None = [IMPRESS_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        located = _locate_placeholder(ctx, kwargs, suggest_layout_call=True)
        if isinstance(located, dict):
            return located
        shape, shape_index, page, actual_idx = located

        if not shape_has_text(shape):
            return self._tool_error("Shape does not support text.")

        text = kwargs["text"]
        shape_ref = capture_shape_ref(page, actual_idx, shape, shape_index)
        edit_text_with_undo(
            ctx.doc,
            _("Edit placeholder text"),
            partial(resolve_live_shape, ctx.doc, shape_ref),
            partial(set_shape_string, shape, text),
        )
        return {"status": "ok", "text": text, "role": kwargs.get("role"), "index": shape_index}
