# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Tools for manipulating headers, footers, page numbers, and dates in presentations."""

from __future__ import annotations

from functools import partial
import logging
from typing import TYPE_CHECKING, Any, Iterator

from plugin.doc.compound_undo import add_undo_action, edit_with_property_undo
from plugin.draw.undo_helpers import (
    capture_master_ref,
    resolve_live_master,
    restore_edit_text,
    snapshot_edit_text,
    unlocked_undo_manager,
)
from plugin.framework.errors import WriterAgentException, is_disposal, uno_read, uno_write
from plugin.framework.i18n import _
from plugin.framework.tool_schema import page_index_param
from plugin.framework.uno_context import supports_service

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

from plugin.draw.base import ToolDrawHeaderFooterBase
from plugin.draw.bridge import DrawBridge, shape_text

log = logging.getLogger(__name__)


def _get_page(ctx: ToolContext, page_index: int, is_master_page: bool) -> Any:
    """Resolve the draw page to read/write header-footer properties.

    When ``is_master_page`` is True, ``page_index`` selects a **slide**; the
    tool targets that slide's assigned ``MasterPage``. Using
    ``getMasterPages().getByIndex(n)`` is wrong here because master collection
    order does not match slide order in Impress.
    """
    slide, _idx = DrawBridge(ctx.doc).resolve_page(page_index)
    if is_master_page:
        try:
            master = slide.MasterPage
        except Exception as e:
            if is_disposal(e):
                raise
            raise WriterAgentException(f"Could not resolve master page for slide {page_index}: {e}", code="NO_MASTER") from e
        if master is None:
            raise WriterAgentException(f"Slide {page_index} has no master page assigned.", code="NO_MASTER")
        return master
    return slide


# Impress slide masters omit HeaderText/FooterText from XPropertySet (see sd unopage.cxx
# aMasterPagePropertyMap_Impl vs slide draw page map). Header/footer content lives on
# presentation placeholder shapes instead.
_SVC_HEADER = "com.sun.star.presentation.HeaderShape"
_SVC_FOOTER = "com.sun.star.presentation.FooterShape"
_SVC_DATETIME = "com.sun.star.presentation.DateTimeShape"
_SVC_SLIDENO = "com.sun.star.presentation.SlideNumberShape"

# Field table: schema key, UNO property, service, kind
_FIELDS = (
    ("header", "HeaderText", _SVC_HEADER, "text"),
    ("footer", "FooterText", _SVC_FOOTER, "text"),
    ("date_time", "DateTimeText", _SVC_DATETIME, "text"),
    ("header_visible", "IsHeaderVisible", _SVC_HEADER, "visible"),
    ("footer_visible", "IsFooterVisible", _SVC_FOOTER, "visible"),
    ("page_number_visible", "IsPageNumberVisible", _SVC_SLIDENO, "visible"),
    ("date_time_visible", "IsDateTimeVisible", _SVC_DATETIME, "visible"),
    ("date_time_fixed", "IsDateTimeFixed", None, "fixed"),
)
_SLIDE_PROPS = tuple(prop for key, prop, _svc, _kind in _FIELDS if not key.startswith("header"))

def _iter_shapes_on_page(page: Any) -> Iterator[Any]:
    n = uno_read(lambda: int(page.getCount()), None)
    if n is None:
        return
    for i in range(n):
        # uno_read calls the lambda immediately, so i is the current index.
        shape = uno_read(lambda: page.getByIndex(i), None)
        if shape is not None:
            yield shape


def _hf_shape_hit(shape: Any, svc: str, base: str, *, strict: bool) -> bool:
    if strict:
        st = getattr(shape, "ShapeType", None)
        if st is None and hasattr(shape, "getShapeType"):
            st = shape.getShapeType()
        if st and (st == svc or str(st).endswith("." + base)):
            return True
        return supports_service(shape, svc)
    if not hasattr(shape, "getSupportedServiceNames"):
        return False
    suffix = "." + base
    for name in shape.getSupportedServiceNames():
        nm = str(name)
        if nm == svc or nm.endswith(suffix):
            return True
    return False


def _collect_hf_shapes(page: Any) -> dict[str, Any]:
    services = (_SVC_HEADER, _SVC_FOOTER, _SVC_DATETIME, _SVC_SLIDENO)
    found: dict[str, Any] = dict.fromkeys(services)
    shapes = list(_iter_shapes_on_page(page))
    bases = {svc: svc.rsplit(".", 1)[-1] for svc in services}
    for strict in (True, False):
        for shape in shapes:
            for svc in services:
                if found[svc] is not None:
                    continue
                hit = uno_read(lambda: _hf_shape_hit(shape, svc, bases[svc], strict=strict), False)
                if hit:
                    found[svc] = shape
    return found


def _set_text(shape: Any, text: str) -> bool:
    return shape is not None and uno_write(lambda: shape.setString(text))


def _set_visible(shape: Any, vis: bool) -> bool:
    return shape is not None and uno_write(lambda: shape.setPropertyValue("Visible", vis))


def _get_bool(shape: Any, name: str) -> bool:
    if shape is None:
        return False
    return uno_read(lambda: bool(shape.getPropertyValue(name)), False)


def _read_impress_master_hf_shapes(page: Any, out: dict[str, Any]) -> None:
    # A master publishes no fixed-date flag or DateTimeFormat (sd/source/ui/unoidl/unopage.cxx
    # ImplGetMasterPagePropertySet), so the master read reports only the placeholder shapes.
    shapes = _collect_hf_shapes(page)
    for _schema_key, uno_prop, svc, kind in _FIELDS:
        if kind == "text":
            assert svc is not None
            out[uno_prop] = shape_text(shapes[svc]) or ""
        elif kind == "visible":
            assert svc is not None
            out[uno_prop] = _get_bool(shapes[svc], "Visible")


def _write_impress_master_hf_shapes(doc: Any, page: Any, kwargs: dict[str, Any]) -> tuple[int, list[str]]:
    shapes = _collect_hf_shapes(page)
    um = unlocked_undo_manager(doc)
    before: list[tuple[str, str, Any]] = []
    if um is not None:
        for schema_key, _uno_prop, svc, kind in _FIELDS:
            if schema_key not in kwargs or not svc:
                continue
            shape = shapes[svc]
            if shape is None:
                continue
            val = snapshot_edit_text(shape) if kind == "text" else _get_bool(shape, "Visible")
            before.append((svc, kind, val))

    updated = 0
    failed: list[str] = []
    for schema_key, _uno_prop, svc, kind in _FIELDS:
        if schema_key not in kwargs or not svc:
            continue
        shape = shapes[svc]
        ok = _set_text(shape, str(kwargs[schema_key])) if kind == "text" else _set_visible(shape, kwargs[schema_key])
        if ok:
            updated += 1
        else:
            failed.append(schema_key)

    if um is not None and before:
        undo_items: list[tuple[str, str, Any]] = []
        redo_items: list[tuple[str, str, Any]] = []
        for svc, kind, old_val in before:
            shape = shapes[svc]
            new_val = snapshot_edit_text(shape) if kind == "text" else _get_bool(shape, "Visible")
            if new_val != old_val:
                undo_items.append((svc, kind, old_val))
                redo_items.append((svc, kind, new_val))
        if undo_items:
            master_ref = capture_master_ref(doc, page)

            def _apply_master_hf(items: tuple[tuple[str, str, Any], ...]) -> None:
                live_master = resolve_live_master(doc, master_ref)
                if live_master is None:
                    return
                live_shapes = _collect_hf_shapes(live_master)
                for svc_name, kind_name, val in items:
                    live_shape = live_shapes[svc_name]
                    if live_shape is None:
                        continue
                    if kind_name == "text":
                        restore_edit_text(doc, live_shape, val)
                    else:
                        _set_visible(live_shape, bool(val))

            add_undo_action(
                um,
                _("Master header and footer"),
                partial(_apply_master_hf, tuple(undo_items)),
                partial(_apply_master_hf, tuple(redo_items)),
            )

    return updated, failed


def _resolve_hf_page(ctx: ToolContext, kwargs: dict[str, Any]) -> tuple[int, bool, Any]:
    page_index = int(kwargs["page"])
    is_master_page = kwargs["is_master_page"]
    return page_index, is_master_page, _get_page(ctx, page_index, is_master_page)


class GetHeadersFooters(ToolDrawHeaderFooterBase):
    """Tool for reading header and footer properties of a presentation slide or master page."""

    name: str | None = "slide_get_header_footer"
    description: str = "Retrieves header, footer, date/time, and slide number configuration for a specific slide or master page in a presentation."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": page_index_param("When is_master_page is false, reads that slide. When true, reads the master page assigned to that slide (not the master list index)."),
            "is_master_page": {"type": "boolean", "default": False, "description": "If True, read the master page linked to the slide at page."},
        },
        "required": ["page"],
    }

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page_index, is_master_page, page = _resolve_hf_page(ctx, kwargs)

        result: dict[str, Any] = {"status": "ok", "page": page_index, "is_master_page": is_master_page, "properties": {}}

        props = result["properties"]
        if is_master_page:
            _read_impress_master_hf_shapes(page, props)
        else:
            props_to_fetch = [uno_prop for _unused, uno_prop, _unused2, _unused3 in _FIELDS] + ["DateTimeFormat"]
            for prop_name in props_to_fetch:
                try:
                    props[prop_name] = page.getPropertyValue(prop_name)
                except Exception as e:
                    if is_disposal(e):
                        raise
                    log.debug("Could not read property %s: %s", prop_name, e)

        return result


class SetHeadersFooters(ToolDrawHeaderFooterBase):
    """Tool for updating header and footer properties of a presentation slide or master page."""

    name: str | None = "slide_set_header_footer"
    description: str = "Updates header, footer, date/time, and slide number configuration for a specific slide or master page in a presentation."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": page_index_param("When is_master_page is false, updates that slide. When true, updates the master page assigned to that slide."),
            "is_master_page": {"type": "boolean", "default": False, "description": "If True, update the master page linked to the slide at page."},
            "header": {"type": "string", "description": "Header text. Slide master only (written to the master's header shape); not available on a normal slide."},
            "footer": {"type": "string", "description": "The text for the footer. Setting it enables footer_visible unless footer_visible is passed."},
            "date_time": {"type": "string", "description": "The fixed date/time text. On a slide, setting it enables date_time_visible and date_time_fixed unless those are passed."},
            "header_visible": {"type": "boolean", "description": "Whether the header is visible."},
            "footer_visible": {"type": "boolean", "description": "Whether the footer is visible."},
            "page_number_visible": {"type": "boolean", "description": "Whether the slide number is visible."},
            "date_time_visible": {"type": "boolean", "description": "Whether the date/time is visible."},
            "date_time_fixed": {"type": "boolean", "description": "If True, uses 'date_time'. If False, LibreOffice automatically updates it. Slide property only; a master DateTimeShape has no fixed-date flag."},
        },
        "required": ["page"],
    }

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page_index, is_master_page, page = _resolve_hf_page(ctx, kwargs)

        if not is_master_page and ("header" in kwargs or "header_visible" in kwargs):
            # A normal slide's property map has FooterText / DateTimeText and no
            # HeaderText (sd unopage.cxx aDrawPagePropertyMap_Impl).
            return self._tool_error("header/header_visible is not available on a normal slide; set it on the slide master (is_master_page=true).")
        if is_master_page and "date_time_fixed" in kwargs:
            # DateTimeShape has no IsFixed, and a normal master does not publish the
            # page property either (sd unoobj.cxx IMPRESS_MAP_ENTRIES).
            return self._tool_error("date_time_fixed is not available on a master page. Set it on the slide.")

        # Writing text implies the matching flag; a flag the caller passed (true or
        # false) always wins.
        for text_key, flag in (("header", "header_visible"), ("footer", "footer_visible"), ("date_time", "date_time_visible")):
            if text_key in kwargs and flag not in kwargs:
                kwargs[flag] = True
        if not is_master_page and "date_time" in kwargs and "date_time_fixed" not in kwargs:
            kwargs["date_time_fixed"] = True

        updated_count = 0
        failed: list[str] = []
        if is_master_page:
            updated_count, failed = _write_impress_master_hf_shapes(ctx.doc, page, kwargs)
        else:
            def write() -> None:
                nonlocal updated_count
                for schema_key, prop_name, _svc, _kind in _FIELDS:
                    if schema_key not in kwargs:
                        continue
                    try:
                        page.setPropertyValue(prop_name, kwargs[schema_key])
                        updated_count += 1
                    except Exception as e:
                        if is_disposal(e):
                            raise
                        log.debug("Could not set property %s: %s", prop_name, e)
                        failed.append(schema_key)

            edit_with_property_undo(ctx.doc, _("Header and footer"), page, _SLIDE_PROPS, write)

        if failed:
            return self._tool_error("Could not set %s." % ", ".join(failed), updated_properties=updated_count)
        return {"status": "ok", "updated_properties": updated_count, "message": f"Successfully updated {updated_count} header/footer properties on {'master page' if is_master_page else 'slide'} {page_index}."}
