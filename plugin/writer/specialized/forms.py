# WriterAgent - AI Writing Assistant for LibreOffice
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
"""
Form tools for Writer, Calc, and Draw/Impress (shared registration: union ``uno_services`` on ``ToolWriterFormBase``).
Adapted from OnlyOfficeAI patterns. Original source: onlyofficeai/scripts/helpers/helpers.js (generateForm)

These tools address live LibreOffice ControlShapes (com.sun.star.form.component.*).
They do not fill PDF/AcroForm widgets. Draw "paper forms" (empty TextShapes next
to labels) use shape_get_tree + shape_fill_fields / shape_upsert instead.
"""

import contextlib
from datetime import datetime
from functools import partial
import json
import logging
import re
from typing import TYPE_CHECKING, Any, cast

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER

from ..recorded_edit import commit_recorded_mutation, flag_tracked, flag_untracked_delete, record_write
from ..html_import import insert_html_fragment_at_cursor
from ..record_changes import insert_recorded_content
from ..specialized_base import ToolWriterFormBase, enum_param, index_error
from ..target_resolver import require_selection_range
from ..write_report import WriteReport, attach_write_report
from plugin.doc.compound_undo import UndoLock, UndoStepOrRollback, add_shape_insert_undo, edit_with_property_undo, write_object_value
from plugin.doc.text_helpers import clone_text_range
from plugin.doc.undo import commit_or_rollback_mutation
from plugin.doc.visual_helpers import get_active_draw_page, remove_shapes
from plugin.draw.tree import CONTROL_TYPE_MAP, coerce_control_state, control_snapshot, page_shape_names, readable_control_type
# Cycle: undo_helpers imports plugin.writer, which imports this module, so its names are read when used.
from plugin.draw import undo_helpers
from plugin.framework.config import get_api_config, get_config
from plugin.framework.doc_type import is_calc, is_draw, is_writer
from plugin.framework.errors import format_error_payload, make_tool_error, ToolExecutionError, is_disposal, reraise_if_disposed
from plugin.framework.html_stripper import HTML_TAG_RE
from plugin.framework.i18n import N_, _
from plugin.framework.queue_executor import main
from plugin.framework.tool_schema import page_index_param
from plugin.framework.uno_context import uno_same

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger("writeragent.writer.forms")


def _no_form_draw_page_payload() -> dict[str, Any]:
    return make_tool_error("No draw page available for form operations.")


def _resolve_form_page(doc: Any, page: Any = None) -> Any:
    """Active draw page, or a Draw/Impress page index when *page* is set.

    Writer/Calc ignore *page* (Writer has one canvas; Calc uses the active sheet).
    """
    if page is not None and is_draw(doc):
        # Lazy: cross-app; the Draw bridge and shape helpers load only when the target is a Draw/Impress document.
        from plugin.draw.bridge import DrawBridge

        try:
            pages = DrawBridge(doc).get_pages()
            # validate() checks only top-level arguments, so form_create's fields[].page reaches here unchecked.
            try:
                page_idx = int(page)
            except (ValueError, TypeError):
                raise ToolExecutionError(f"Page index must be an integer, got {page!r}.")
            n = pages.getCount()
            if not (0 <= page_idx < n):
                raise ToolExecutionError(f"Page index {page_idx} is out of range (document has {n} pages).")
            return pages.getByIndex(page_idx)
        except Exception as exc:
            if is_disposal(exc) or isinstance(exc, ToolExecutionError):
                raise
            return None
    return get_active_draw_page(doc)


def _find_control_shape(dp: Any, index: int | None = None, name: Any = None) -> tuple[Any, Any, dict[str, Any] | None]:
    """Resolve a ControlShape by draw-page index or control/shape Name.

    Index is the draw-page shape index from form_list_controls (not a
    control-only ordinal). Non-controls between widgets shift that index;
    Name is the stable address.
    """
    if index is not None:
        err = index_error(index, dp.getCount(), "draw-page shape")
        if err:
            return None, None, make_tool_error(err)
        shape = dp.getByIndex(index)
        if shape.getShapeType() != "com.sun.star.drawing.ControlShape":
            return None, None, make_tool_error(f"Shape at index {index} is not a form control")
        return index, shape, None

    wanted = (name or "").strip()
    if not wanted:
        return None, None, make_tool_error("Pass name or index to address the form control.")

    hits = []
    for i in range(dp.getCount()):
        shape = dp.getByIndex(i)
        if shape.getShapeType() != "com.sun.star.drawing.ControlShape":
            continue
        model = shape.Control
        model_name = model.Name
        shape_name = shape.Name
        if model_name == wanted or shape_name == wanted:
            hits.append((i, shape))
    if len(hits) == 1:
        return hits[0][0], hits[0][1], None
    if not hits:
        return None, None, make_tool_error(f"No form control named '{wanted}'.")
    hit_details = []
    for idx, shape in hits:
        m_label = getattr(shape.Control, "Label", "") or ""
        hit_details.append(f"index {idx} (label '{m_label}')")
    return None, None, make_tool_error(f"Several form controls match '{wanted}': {', '.join(hit_details)}; pass index as well.")


def _resolve_form_page_and_control(
    doc: Any, kwargs: dict[str, Any]
) -> tuple[Any, Any, Any, dict[str, Any] | None]:
    try:
        dp = _resolve_form_page(doc, kwargs.get("page"))
    except ToolExecutionError as exc:
        return None, None, None, format_error_payload(exc)
    if dp is None:
        return None, None, None, _no_form_draw_page_payload()
    idx, shape, err = _find_control_shape(dp, index=kwargs.get("index"), name=kwargs.get("name"))
    if err:
        return dp, None, None, err
    return dp, idx, shape, None


def _coerce_items(raw: Any) -> list[str] | None:
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw if str(x).strip()]
    elif isinstance(raw, str):
        stripped = raw.strip()
        parsed: Any = None
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
        if isinstance(parsed, list):
            items = [str(x) for x in parsed if str(x).strip()]
        else:
            items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        return None
    return items if items else None


def _parse_date_default_value(raw: str) -> tuple[int, int, int] | None:
    s = raw.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return (dt.year, dt.month, dt.day)
        except ValueError:
            pass
    return None


def _uno_date(year: int, month: int, day: int) -> Any:
    d_struct = cast("Any", uno.createUnoStruct("com.sun.star.util.Date"))
    d_struct.Year = year
    d_struct.Month = month
    d_struct.Day = day
    return d_struct


def _listbox_selection(items: list[str], raw: Any) -> tuple[tuple[int, ...], dict[str, Any] | None]:
    """``SelectedItems`` value for *raw*, or an error payload that lists *items*.

    A string matches an item label (exact, then ignoring case and outer
    whitespace) before it is read as a 0-based index, so a label such as "2"
    stays selectable. A blank string that is not an item clears the selection.
    """
    if isinstance(raw, str):
        if raw in items:
            return (items.index(raw),), None
        wanted = raw.strip().casefold()
        folded = [item.strip().casefold() for item in items]
        if wanted in folded:
            return (folded.index(wanted),), None
        if not wanted:
            return (), None
        if not wanted.isdecimal():
            return (), make_tool_error(f"List box has no item {raw!r} (items: {items}).")
    idx = int(raw)
    if not 0 <= idx < len(items):
        return (), make_tool_error(f"List box index {idx} is out of range (items: {items}).")
    return (idx,), None


def _items_or_error(kwargs: dict[str, Any]) -> tuple[list[str] | None, dict[str, Any] | None]:
    if "items" in kwargs and kwargs["items"] is not None:
        coerced_items = _coerce_items(kwargs["items"])
        if coerced_items is None:
            msg = "Parameter 'items' must be a list of strings or comma-separated string."
            return None, make_tool_error(msg)
        return coerced_items, None
    return None, None


_STACK_MARGIN_X = 5000
_STACK_GAP = 400


def _preferred_control_name(shape: Any) -> str:
    shape_name = shape.Name
    model_name = shape.Control.Name
    return shape_name or model_name


class _StackedDrawPageCursor:
    def __init__(self, dp: Any) -> None:
        self.control_names: set[str] = set()
        self.added: list[Any] = []
        bottom = 800
        for i in range(dp.getCount()):
            s = dp.getByIndex(i)
            pos = s.getPosition()
            sz = s.getSize()
            bottom = max(bottom, pos.Y + sz.Height)
            try:
                if s.getShapeType() == "com.sun.star.drawing.ControlShape":
                    ctrl_name = _preferred_control_name(s)
                    if ctrl_name:
                        self.control_names.add(ctrl_name)
            except Exception as exc:
                log.debug("Failed to inspect shape for existing control name: %s", exc)
        self.next_y: int = bottom + _STACK_GAP

    def next_position(self, height: int) -> Point:
        y = self.next_y
        self.next_y = y + height + _STACK_GAP
        return Point(_STACK_MARGIN_X, y)


# One cursor per draw page, so a field with page= stacks below the shapes of its own page, not the active one.
class _PageCursors:
    def __init__(self) -> None:
        self._entries: list[tuple[Any, _StackedDrawPageCursor]] = []

    def for_page(self, dp: Any) -> _StackedDrawPageCursor:
        for page, cursor in self._entries:
            if uno_same(page, dp):
                return cursor
        cursor = _StackedDrawPageCursor(dp)
        self._entries.append((dp, cursor))
        return cursor

    def added_shapes(self) -> list[Any]:
        return [shape for _page, cursor in self._entries for shape in cursor.added]

    def remove_added(self, doc: Any) -> None:
        for page, cursor in self._entries:
            remove_shapes(page, cursor.added, doc=doc)


def _form_page_cursors(doc: Any) -> _PageCursors | None:
    if is_calc(doc) or is_draw(doc):
        return _PageCursors()
    return None


def _commit_form_batch(
    ctx: Any,
    title: str,
    mutate: Any,
    what: str,
    rollback_msg: str,
    page_cursors: _PageCursors | None,
    record_inserts: bool,
) -> dict[str, Any] | None:
    """Run *mutate* as one undo step and return its error payload, or None on success.

    Writer records one reviewable change and rolls back on failure. In
    Calc/Draw/Impress a failure removes the shapes the batch added under
    ``UndoLock``, because ``SvxDrawPage::add`` records nothing and
    ``SvxDrawPage::remove`` records a delete (``svx/source/unodraw/unopage.cxx``),
    and then the group undo removes the default form
    ``FmFormPageImpl::getDefaultForm`` recorded and any Calc cell text
    written by ``form_generate``. When *record_inserts* is true, a batch
    that succeeds adds one insert entry per new shape inside the same step.
    Calc ``form_generate`` leaves it false (see :data:`_CALC_BATCH_UNDO_WARNING`).
    """
    doc = ctx.doc
    if page_cursors is None:
        err, _recording = commit_recorded_mutation(
            doc, ctx.ctx, title, mutate, what, rollback_msg,
        )
        return err

    def all_or_nothing() -> dict[str, Any] | None:
        try:
            err = mutate()
        except Exception as exc:
            if not is_disposal(exc):
                page_cursors.remove_added(doc)
            raise
        if err is not None:
            page_cursors.remove_added(doc)
        elif record_inserts:
            um = doc.getUndoManager()
            for shape in page_cursors.added_shapes():
                add_shape_insert_undo(um, title, shape)
        return err

    return commit_or_rollback_mutation(doc, title, all_or_nothing, what, rollback_msg)


# Calc form_generate records no insert entry for its controls: undoing the group would replay
# the label cells' undo, which turns recording back on and can crash LibreOffice (_create_control).
_CALC_BATCH_UNDO_WARNING = N_("Undo does not remove the form controls this call added in Calc. Tell the user.")

# XCell.getType() members that can take setString without dropping a number or formula.
_CALC_APPENDABLE_KINDS = frozenset({"EMPTY", "TEXT"})


def _calc_cell_content_kind(cell: Any) -> str:
    """Return EMPTY, TEXT, VALUE, FORMULA, or '' when the cell type is unknown.

    ``XCell.getType()`` is a ``CellContentType`` enum. PyUNO exposes the member
    name on ``.value`` (``'FORMULA'``). A plain string is accepted so a test
    double can stub the same check. Anything else is unknown: callers must not
    guess, because ``setString`` would replace whatever is really in the cell.
    """
    raw = getattr(cell.getType(), "value", cell.getType())
    return raw.strip().upper() if isinstance(raw, str) else ""


def _append_text_to_calc_active_area(doc: Any, text: str) -> None:
    """Append *text* to the active Calc cell when that will not destroy it.

    ``getString()`` + ``setString()`` stores the displayed characters
    as text. A formula or number in the active cell becomes a
    literal, plus the form label. ``FormGenerate._insert_text`` calls
    this for spreadsheet documents. VALUE and FORMULA cells are left
    unchanged. EMPTY and TEXT cells still take the append, which is
    where a Calc form label belongs. An unknown type is left unchanged
    too — guessing would risk the same rewrite.
    """
    controller = doc.getCurrentController()
    sheet = controller.ActiveSheet
    selection = controller.getSelection()
    col, row = 0, 0
    if selection is not None and hasattr(selection, "getRangeAddress"):
        addr = selection.getRangeAddress()
        col, row = addr.StartColumn, addr.StartRow
    elif selection is not None and hasattr(selection, "getRangeAddresses"):
        ranges = selection.getRangeAddresses()
        if ranges:
            # A multi-range has no getRangeAddress, and A1 is not that selection.
            addr = ranges[0]
            col, row = addr.StartColumn, addr.StartRow
    cell = sheet.getCellByPosition(col, row)
    kind = _calc_cell_content_kind(cell)
    if kind not in _CALC_APPENDABLE_KINDS:
        return
    prev = ""
    if kind == "TEXT":
        prev = cell.getString() or ""
    cell.setString(prev + (text or ""))


def _field_failure_result(
    results: list[Any], *, action: str, names: list[str],
) -> dict[str, Any] | None:
    """Return an error payload when any form field failed, else None.

    Every app undoes the whole batch on a field error, so the message tells the
    caller that none of the fields are in the document and how to retry.
    ``form_generate`` callers send only a description, so they are told to call
    it again or use ``form_create``; ``form_create`` callers are told to resend
    the full list. The payload still repeats each field result.
    """
    bits: list[str] = []
    for res, name in zip(results, names):
        if res.get("status") != "error":
            continue
        msg = str(res.get("message") or res.get("code") or "field failed")
        bits.append(f"{name}: {msg}" if name else msg)
    if not bits:
        return None
    shown = "; ".join(bits[:5])
    if len(bits) > 5:
        shown += "; ..."
    if action == "form_generate":
        retry = "call form_generate again or build the fields with form_create."
    else:
        retry = "fix the failed entries and send the full list again."
    kept = (
        "The whole batch was undone, so none of these fields (including those marked ok) are in "
        f"the document; {retry}"
    )
    return make_tool_error(
        f"{action}: {len(bits)} of {len(results)} fields failed. {shown}. {kept}",
        results=results,
    )


def _plain_text_for_calc_html_fragment(html: str) -> str:
    """Rough strip of HTML for inserting generated form labels into a cell."""
    t = re.sub(r"(?is)<script.*?>.*?</script>", "", html)
    t = HTML_TAG_RE.sub("", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


_PAGE_PROPERTY: dict[str, Any] = page_index_param("Draw/Impress only; the active page if omitted. Ignored in Writer/Calc.")
_PAGE_ONLY_PARAMETERS = {"type": "object", "properties": {"page": _PAGE_PROPERTY}, "required": []}


def _items_property(description: str) -> dict[str, Any]:
    # A string is split on commas by _coerce_items (JSON array strings are parsed first);
    # the union keeps coerce_call_args from wrapping "a,b" into a single option.
    return {"type": ["array", "string"], "items": {"type": "string"}, "description": description}


_CONTROL_PROPERTIES: dict[str, Any] = {
    "control": enum_param(list(CONTROL_TYPE_MAP), "The type of form control to create."),
    "label": {"type": "string", "description": "Label text for the control (e.g. 'I agree')."},
    "name": {"type": "string", "description": "Internal name/key for the control."},
    "group_name": {"type": "string", "description": "Group name for radio buttons (mutually exclusive in the same group)."},
    "items": _items_property("List of options for a combobox or list box."),
    "placeholder": {"type": "string", "description": "Placeholder/hint text for text fields."},
    "default_value": {"type": "string", "description": "Initial value for text or date fields."},
    "width": {"type": "integer", "description": "Width, 1/100 mm (default varies by type)."},
    "height": {"type": "integer", "description": "Height, 1/100 mm (default varies by type)."},
    "page": _PAGE_PROPERTY,
}


class FormCreateControl(ToolWriterFormBase):
    """Creates a single interactive form control at the current cursor position."""

    name: str | None = "form_create_control"
    description: str = (
        "Create one live LibreOffice form widget (checkbox, text field, radio, date, combobox, list box, or button) "
        "because the user asked for an interactive ControlShape. Writer: anchored As Character at the cursor. "
        "Calc: stacked on the active sheet draw page. Draw/Impress: stacked on the active page (or page=). "
        "Do not use this to fill paper-form blanks (empty TextShapes) — those are shape_fill_fields / shape_upsert targets."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            **_CONTROL_PROPERTIES,
        },
        "required": ["control", "name"],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        undo_title = _("WriterAgent: Form Control") if is_calc(doc) or is_draw(doc) else None
        return record_write(doc, ctx.ctx, lambda: _create_control(ctx, undo_title=undo_title, **kwargs))[0]


def _duplicate_name_error(name: str) -> dict[str, Any]:
    return make_tool_error(f"A form control named '{name}' already exists on this page.")


def _create_control(
    ctx: Any,
    *,
    page_cursors: Any = None,
    undo_title: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    doc = ctx.doc
    raw_control = kwargs.get("control")
    name = kwargs.get("name", "Field")
    label = kwargs.get("label", "")

    legal = ", ".join(CONTROL_TYPE_MAP.keys())
    if raw_control is None or (isinstance(raw_control, str) and not raw_control.strip()):
        return make_tool_error(
            f"Missing required key 'control'. Allowed values: {legal}",
            code="INVALID_PARAM",
            parameter="control",
        )
    control_type = str(raw_control)

    if control_type not in CONTROL_TYPE_MAP:
        return make_tool_error(
            f"Unknown control type '{control_type}'. Allowed values: {legal}",
            code="INVALID_PARAM",
            parameter="control",
        )

    date_val = None
    if control_type == "date" and kwargs.get("default_value"):
        date_val = _parse_date_default_value(kwargs["default_value"])
        if date_val is None:
            return make_tool_error(f"Invalid date format for default_value '{kwargs['default_value']}'; expected DD.MM.YYYY or YYYY-MM-DD.")

    coerced_items, items_err = _items_or_error(kwargs)
    if items_err:
        return items_err

    # Refuse a duplicate control name on the page before inserting.
    try:
        dp = _resolve_form_page(doc, kwargs.get("page"))
    except ToolExecutionError as exc:
        return format_error_payload(exc)
    cursor = None
    if page_cursors is not None and dp is not None:
        cursor = page_cursors.for_page(dp)
        if name in cursor.control_names:
            return _duplicate_name_error(name)
    elif dp is not None:
        for i in range(dp.getCount()):
            shape_i = dp.getByIndex(i)
            try:
                if shape_i.getShapeType() == "com.sun.star.drawing.ControlShape":
                    if _preferred_control_name(shape_i) == name:
                        return _duplicate_name_error(name)
            except Exception as exc:
                log.debug("Failed to inspect shape for name collision: %s", exc)

    full_comp_name = CONTROL_TYPE_MAP[control_type]

    try:
        model = doc.createInstance(full_comp_name)
        if not model:
            return make_tool_error(f"Failed to create form component {full_comp_name}")

        if hasattr(model, "Label"):
            model.Label = label

        # Type-specific settings
        if control_type == "text" and kwargs.get("placeholder"):
            model.HelpText = kwargs["placeholder"]

        if control_type == "text" and kwargs.get("default_value"):
            model.Text = kwargs["default_value"]

        if control_type == "date" and date_val is not None:
            # DateField declares DefaultDate as util::Date (forms/source/component/Date.cxx
            # ODateModel::describeFixedProperties) and Date comes from UnoControlDateFieldModel.idl.
            d_struct = _uno_date(*date_val)
            model.Date = d_struct
            model.DefaultDate = d_struct

        if control_type in ("combobox", "listbox") and coerced_items is not None:
            model.StringItemList = tuple(coerced_items)

        shape = doc.createInstance("com.sun.star.drawing.ControlShape")

        w = kwargs.get("width", 3000 if control_type not in ("checkbox", "radio") else 500)
        h = kwargs.get("height", 600 if control_type not in ("checkbox", "radio") else 500)
        shape.setSize(Size(w, h))

        shape.Control = model

        # Radios group by model Name; shape Name stays caller's name
        if control_type == "radio" and kwargs.get("group_name"):
            model.Name = kwargs["group_name"]
            group_name = kwargs["group_name"]
        else:
            model.Name = name
            group_name = model.Name
        if is_calc(doc) or is_draw(doc):
            # The name is set with undo recording locked. In Draw and Impress a recorded Name
            # would be a second undo step beside the insert. In Calc, if the name step
            # were recorded, undoing a form_generate group would run it after the label
            # cell's undo, whose ScSimpleUndo::EndUndo (sc/source/ui/undo/undobase.cxx)
            # turns recording back on via DisableUndoGuard. SdrUndoObjStrAttr::Undo ->
            # SdrObject::SetName (svx/source/svdraw/svdundo.cxx, svdobj.cxx) would then record
            # a new step whose redo-clear deletes the running group (SfxUndoManager::ImplClearRedo,
            # svl/source/undo/undo.cxx) and crashes LibreOffice.
            with UndoLock(doc):
                shape.Name = name
        else:
            shape.Name = name

        recorded = False
        if is_calc(doc) or is_draw(doc):
            if dp is None:
                return _no_form_draw_page_payload()
            if cursor is None:
                # Place new controls below existing shapes on a draw page (1/100 mm).
                cursor = _StackedDrawPageCursor(dp)
            pos = cursor.next_position(h)
            shape.setPosition(pos)
            # In Calc, LibreOffice renames a shape on insert when its name is empty
            # ("Control 1"), has outer whitespace (trimmed), or is already used by a
            # shape on any sheet ("name 1", ...), and records that rename
            # (SdrObject::MakeNameUnique, svx/source/svdraw/svdobj.cxx). That step
            # crashes Undo for the same reason as the shape-name step above, so the
            # add runs with recording locked. On a sheet with no form yet, the default
            # form the add creates is then not on the undo stack either.
            renamed_on_add = False
            if is_calc(doc):
                if not name or name != name.strip():
                    renamed_on_add = True
                else:
                    pages = doc.getDrawPages()
                    renamed_on_add = any(
                        name in page_shape_names(pages.getByIndex(i))
                        for i in range(pages.getCount())
                    )
            # Omit ``what`` so a locked undo manager still creates the control without refusing.
            with UndoStepOrRollback(doc, undo_title) if undo_title else contextlib.nullcontext() as step:
                with UndoLock(doc) if renamed_on_add else contextlib.nullcontext():
                    dp.add(shape)
                cursor.added.append(shape)
                cursor.control_names.add(name)
                # SvxDrawPage::add (svx/source/unodraw/unopage.cxx) records no undo of its own,
                # so without an explicit action the group would be discarded on leave when the
                # sheet already has a form, or only undo the default form creation on the first
                # control.
                if undo_title and step is not None and step.entered:
                    add_shape_insert_undo(doc.getUndoManager(), undo_title, shape)
        else:
            # Anchor 'As Character' so it flows with text
            shape.setPropertyValue("AnchorType", AS_CHARACTER)

            anchor = require_selection_range(ctx)
            # The anchor's XText owns that range.
            host = anchor.getText()
            recorded = insert_recorded_content(doc, host, anchor, shape)

        result: dict[str, Any] = {
            "status": "ok",
            "message": f"Created {control_type} control '{name}'",
            "control_name": shape.Name,
            "group_name": group_name,
        }
        if recorded:
            flag_tracked(result)
        return result

    except ToolExecutionError as exc:
        return format_error_payload(exc)
    except Exception as e:
        if is_disposal(e):
            raise
        log.exception("Error creating form control")
        return make_tool_error(f"Error creating form control: {e}")


class FormCreate(ToolWriterFormBase):
    """Fat API: Creates multiple form controls at once."""

    name: str | None = "form_create"
    description: str = (
        "Create several live form widgets in one call (Writer/Calc/Draw/Impress). "
        "Use this for interactive ControlShapes, not to fill empty paper-form text boxes."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "fields": {
                "type": "array",
                # Each field takes form_create_control's parameters, whose descriptions say what each key means.
                # Keep the keys, types and enums (strict providers reject undeclared keys) but not the copied descriptions.
                "description": "Controls to create; each item takes the same keys as form_create_control (see its parameters).",
                "items": {
                    "type": "object",
                    "properties": {
                        # page keeps its description: every page parameter must carry the 0-based page clause
                        # (tests/framework/test_tool_schema_defaults.py).
                        k: (dict(v) if k == "page" else {pk: pv for pk, pv in v.items() if pk != "description"})
                        for k, v in _CONTROL_PROPERTIES.items()
                    },
                    "required": ["control", "name"],
                },
            }
        },
        "required": ["fields"],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        fields = kwargs["fields"]
        doc = ctx.doc
        results: list[Any] = []
        names: list[str] = []
        page_cursors = _form_page_cursors(doc)

        def mutate() -> dict[str, Any] | None:
            for field in fields:
                res = _create_control(ctx, page_cursors=page_cursors, **field)
                results.append(res)
                names.append(str(field.get("name") or ""))
                if res.get("status") != "error":
                    self._insert_space(ctx)

            return _field_failure_result(
                results, action="form_create", names=names,
            )

        batch_err = _commit_form_batch(
            ctx,
            _("WriterAgent: Form Create"),
            mutate,
            "this form creation",
            "Could not create the form fields; the change was rolled back",
            page_cursors,
            record_inserts=True,
        )
        if batch_err is not None:
            return batch_err

        result: dict[str, Any] = {"status": "ok", "message": f"Processed {len(fields)} form fields", "results": results}
        if any(r.get("tracked") for r in results):
            flag_tracked(result)
        return result

    def _insert_space(self, ctx: Any) -> None:
        doc = ctx.doc
        if is_calc(doc) or is_draw(doc):
            # The space separates inline controls in Writer text; Calc and Draw controls float on the page.
            return
        rng = require_selection_range(ctx)
        rng.getText().insertString(rng, " ", False)


class FormGenerate(ToolWriterFormBase):
    """Thin API: Generates a form from a description using a specialized internal prompt."""

    name: str | None = "form_generate"
    description: str = (
        "Generate a layout with interactive form widgets from a description. "
        "Writer: HTML at the cursor. Calc: plain text in the active cell area; widgets on the sheet draw page. "
        "Draw/Impress: labels as TextShapes and widgets stacked on the active page. "
        "Not a PDF/AcroForm fill — paper-form blanks stay empty TextShapes."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"description": {"type": "string", "description": "Description of the form to generate (e.g. 'Medical intake form')."}}, "required": ["description"]}

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        # Lazy: LlmClient brings in the HTTP client stack (plugin.framework.client loads it on attribute access); only FormGenerate needs it.
        from plugin.framework.client.llm_client import LlmClient

        description = kwargs["description"]
        config = get_api_config()
        client = LlmClient(config, ctx.ctx)

        # System instructions inspired by OnlyOfficeAI
        instructions = """Generate a document template in HTML format.
Use simple HTML tags like <h1>, <p>, <b>, <ul>, <li> for text and structure. For interactive input fields, use the special syntax:
{FIELD:control='type',name='uniqueName',label='Label',items='opt1,opt2',placeholder='hint'}

Available Field Types:
- checkbox: {FIELD:control='checkbox',name='key',label='Description'}
- text: {FIELD:control='text',name='key',placeholder='Hint'}
- radio: {FIELD:control='radio',name='optionKey',group_name='groupKey',label='Option'}
- date: {FIELD:control='date',name='key',default_value='DD.MM.YYYY'}
- combobox: {FIELD:control='combobox',name='key',items='opt1,opt2',label='Choose'}
- listbox: {FIELD:control='listbox',name='key',items='opt1,opt2',label='Choose'}
- button: {FIELD:control='button',name='key',label='Submit'}

Output ONLY the HTML content. No explanations. No Markdown like # Header.
"""

        messages = [{"role": "system", "content": instructions}, {"role": "user", "content": f"Generate a {description}"}]

        try:
            if main.is_current():
                return self._tool_error("FormGenerate LLM call must not run on the UI thread")

            content = client.chat_completion_sync(
                messages,
                max_tokens=int(get_config("chat_max_tokens")),
                cancel=ctx.send_cancellation,
                status_callback=ctx.status_callback,
            )

            if not content.strip():
                return self._tool_error("The model returned no form content; nothing was inserted. Try again or shorten the description.")

            return main.run(self._process_form_content, ctx, content)

        except Exception as e:
            if is_disposal(e):
                raise
            if getattr(e, "code", None) == "USER_STOPPED":
                return format_error_payload(e)
            log.exception("Error in form_generate")
            return self._tool_error(f"Form generation failed: {e}")

    def _process_form_content(self, ctx: Any, content: str) -> dict[str, Any]:
        doc = ctx.doc
        parts = re.split(r"(\{FIELD:[^\}]+\})", content)

        field_results: list[Any] = []
        field_names: list[str] = []
        batch_names: set[str] = set()
        missing_pictures: list[str] = []

        page_cursors = _form_page_cursors(doc)

        def mutate() -> dict[str, Any] | None:
            for part in parts:
                if part.startswith("{FIELD:"):
                    params = self._parse_field_tag(part)
                    if params:
                        fname = params.get("name")
                        if fname and fname in batch_names:
                            err = self._tool_error(f"Duplicate control name '{fname}' in batch.")
                            field_results.append(err)
                            field_names.append(str(fname))
                            continue
                        if fname:
                            batch_names.add(fname)
                        res = _create_control(ctx, page_cursors=page_cursors, **params)
                        field_results.append(res)
                        field_names.append(str(params.get("name") or ""))
                    else:
                        snippet = part if len(part) <= 80 else part[:77] + "..."
                        field_results.append(self._tool_error(f"Could not parse form field tag: {snippet}"))
                        field_names.append("")
                elif part:
                    # Errors propagate: retrying after a partial insert would insert the text twice and hide the error.
                    missing_pictures.extend(self._insert_text(ctx, part, page_cursors=page_cursors))

            return _field_failure_result(
                field_results, action="form_generate", names=field_names,
            )

        batch_err = _commit_form_batch(
            ctx,
            _("WriterAgent: Form Generate"),
            mutate,
            "this form generation",
            "Could not generate the form; the change was rolled back",
            page_cursors,
            record_inserts=is_draw(doc),
        )
        if batch_err is not None:
            return batch_err

        result: dict[str, Any] = {"status": "ok", "message": "Form generation completed and inserted."}
        # A generated form can be text only, with no control to leave behind.
        if is_calc(doc) and any(r.get("status") == "ok" for r in field_results):
            result["warnings"] = [_(_CALC_BATCH_UNDO_WARNING)]
        if any(r.get("tracked") for r in field_results):
            flag_tracked(result)
        return attach_write_report(result, WriteReport(missing_pictures=missing_pictures))

    def _insert_text(self, ctx: Any, text: str, page_cursors: _PageCursors | None) -> list[str]:
        doc = ctx.doc
        if is_calc(doc) or is_draw(doc):
            plain = _plain_text_for_calc_html_fragment(text)
            if not plain:
                return []
            if is_calc(doc):
                _append_text_to_calc_active_area(doc, plain + " ")
                return []
            # Lazy: cross-app; the Draw bridge and shape helpers load only when the target is a Draw/Impress document.
            from plugin.draw.bridge import DrawBridge
            from plugin.draw.shapes import create_shape

            bridge = DrawBridge(doc)
            dp = bridge.get_active_page()
            # Create a text shape for the label/text
            w, h = 8000, 1000  # Default size for text labels
            assert page_cursors is not None
            cursor = page_cursors.for_page(dp)
            pos = cursor.next_position(h)
            shape = create_shape(
                doc, dp, "com.sun.star.drawing.TextShape", Point(pos.X, pos.Y), Size(w, h), writer=False
            )
            cursor.added.append(shape)
            shape.setString(plain)
            return []

        cursor_range = clone_text_range(require_selection_range(ctx))
        return insert_html_fragment_at_cursor(cursor_range, text, wrap=False, model=doc)

    def _parse_field_tag(self, tag: str) -> dict[str, Any] | None:
        matches = re.findall(r"(\w+)[:=](['\"])(.*?)\2", tag)
        params: dict[str, Any] = {m[0]: m[2] for m in matches}
        if "control" not in params or "name" not in params:
            return None
        if params["control"] not in CONTROL_TYPE_MAP:
            return None
        if "items" in params:
            coerced = _coerce_items(params["items"])
            if not coerced:
                return None
            params["items"] = coerced
        return params


class FormListControls(ToolWriterFormBase):
    """Lists all interactive form controls in the document."""

    name: str | None = "form_list_controls"
    description: str = (
        "List live form widgets (ControlShapes) with name, type, current text/date/State, and draw-page index "
        "so you can edit or delete by name. Writer: document draw page. Calc: active sheet only. "
        "Draw/Impress: active page, or page= for a specific slide. Index is the draw-page shape index — "
        "it shifts when non-controls sit between widgets; prefer name."
    )
    parameters: dict[str, Any] | None = _PAGE_ONLY_PARAMETERS

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        dp = _resolve_form_page(doc, kwargs.get("page"))
        if dp is None:
            return _no_form_draw_page_payload()
        controls = []

        for i in range(dp.getCount()):
            try:
                shape = dp.getByIndex(i)
                if shape.getShapeType() == "com.sun.star.drawing.ControlShape":
                    model = shape.Control
                    model_name = model.Name
                    ctrl_name = _preferred_control_name(shape)
                    snap = control_snapshot(model)
                    info = {"index": i, "name": ctrl_name, "type": snap.get("type", "unknown")}
                    if model_name and ctrl_name != model_name:
                        info["group_name"] = model_name
                    for k in ("label", "text", "date", "state", "items", "selected"):
                        if k in snap:
                            info[k] = snap[k]

                    pos = shape.getPosition()
                    sz = shape.getSize()
                    info["x"] = pos.X
                    info["y"] = pos.Y
                    info["width"] = sz.Width
                    info["height"] = sz.Height

                    controls.append(info)
            except Exception as e:
                reraise_if_disposed(e)
                controls.append({"index": i, "error": str(e), "stale": True})

        out: dict[str, Any] = {"status": "ok", "controls": controls, "count": len(controls)}
        if is_calc(doc):
            out["note"] = "Indices are ControlShapes on the active sheet draw page only."
        elif is_draw(doc):
            out["note"] = "Address controls by name; index is the draw-page shape index and shifts when other shapes sit between widgets."
        return out


class FormEditControl(ToolWriterFormBase):
    """Modifies properties of an existing form control."""

    name: str | None = "form_edit_control"
    description: str = (
        "Edit a live form widget by name (preferred) or draw-page index from form_list_controls. "
        "Set checkbox/radio State (0/1/2 or yes/no) and text-field Text. For a date field, text is the date "
        "(YYYY-MM-DD or DD.MM.YYYY). For a list box, text is the label of the one item to select, or its "
        "0-based index. Blank text clears either. Writer/Calc/Draw/Impress. "
        "When index is omitted, name looks up the control; use new_name to rename. "
        "When index is passed, name still renames (older callers)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "index": {"type": "integer", "description": "Draw-page shape index from form_list_controls (optional if name is set)."},
            "name": {"type": "string", "description": "Lookup Name when index is omitted; rename when index is passed."},
            "new_name": {"type": "string", "description": "Rename the control (use this when looking up by name)."},
            "group_name": {"type": "string", "description": "Group name for radio buttons (mutually exclusive in the same group)."},
            "label": {"type": "string", "description": "New label text."},
            "text": {
                "type": ["string", "integer"],
                "description": "New text value (for text fields); the date for a date field (YYYY-MM-DD or DD.MM.YYYY); the item label or 0-based index to select for a list box.",
            },
            "state": {"type": ["integer", "string", "boolean"], "description": "Checkbox/radio State: 0 unchecked, 1 checked, 2 indeterminate (yes/no/checked strings also accepted)."},
            "items": _items_property("New item list (for comboboxes or list boxes)."),
            "x": {"type": "integer"},
            "y": {"type": "integer"},
            "width": {"type": "integer"},
            "height": {"type": "integer"},
            "page": _PAGE_PROPERTY,
        },
        "required": [],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        dp, idx, shape, err = _resolve_form_page_and_control(ctx.doc, kwargs)
        if err:
            return err

        model = shape.Control
        ctrl_type = readable_control_type(model)
        is_date = ctrl_type == "date"
        is_listbox = ctrl_type == "listbox"

        # Refuse unsupported properties before mutating anything.
        if "label" in kwargs and not hasattr(model, "Label"):
            return self._tool_error(f"{ctrl_type} control has no label.")
        if "text" in kwargs and not is_listbox and not hasattr(model, "Text"):
            return self._tool_error(f"{ctrl_type} control has no text.")
        if "items" in kwargs and not hasattr(model, "StringItemList"):
            return self._tool_error(f"{ctrl_type} control has no items.")

        coerced_items, items_err = _items_or_error(kwargs)
        if items_err:
            return items_err

        new_date: Any = None
        new_selection: tuple[int, ...] = ()
        if "text" in kwargs:
            text = kwargs["text"]
            if is_date and str(text).strip():
                date_parts = _parse_date_default_value(str(text))
                if date_parts is None:
                    return self._tool_error(f"Could not interpret {text!r} as a date; expected DD.MM.YYYY or YYYY-MM-DD.")
                new_date = _uno_date(*date_parts)
            elif is_listbox:
                items = coerced_items if coerced_items is not None else list(model.StringItemList)
                new_selection, selection_err = _listbox_selection(items, text)
                if selection_err:
                    return selection_err

        if "state" in kwargs:
            if not hasattr(model, "State"):
                return self._tool_error("This control has no State (not a checkbox/radio).")
            coerced_state = coerce_control_state(kwargs["state"])
            if coerced_state is None:
                return self._tool_error(f"Could not interpret {kwargs['state']!r} as a checkbox/radio State.")
        else:
            coerced_state = None

        is_radio = ctrl_type == "radio"
        writer = is_writer(ctx.doc)
        captured_ref: list[Any] = []

        def mutate() -> None:
            rename_to = kwargs.get("new_name")
            if rename_to is None and "index" in kwargs and "name" in kwargs:
                rename_to = kwargs["name"]

            if rename_to is not None:
                shape.Name = rename_to
                if not is_radio:
                    model.Name = rename_to

            if is_radio and "group_name" in kwargs:
                model.Name = kwargs["group_name"]

            if "label" in kwargs:
                model.Label = kwargs["label"]
            if "text" in kwargs:
                if is_date:
                    # PyUNO refuses None through attribute assignment (model.Date = None raises
                    # CannotConvertException); setPropertyValue accepts it and clears the date.
                    model.setPropertyValue("Date", new_date)
                elif not is_listbox:
                    model.Text = str(kwargs["text"])
            if coerced_state is not None:
                model.State = coerced_state
            if coerced_items is not None:
                model.StringItemList = tuple(coerced_items)
            if is_listbox and "text" in kwargs:
                # Last: setting StringItemList clears SelectedItems and then re-applies DefaultSelection
                # (OListBoxModel::setFastPropertyValue_NoBroadcast, forms/source/component/ListBox.cxx).
                model.SelectedItems = new_selection

            if any(k in kwargs for k in ("x", "y")):
                pos = shape.getPosition()
                shape.setPosition(Point(kwargs.get("x", pos.X), kwargs.get("y", pos.Y)))

            if any(k in kwargs for k in ("width", "height")):
                sz = shape.getSize()
                shape.setSize(Size(kwargs.get("width", sz.Width), kwargs.get("height", sz.Height)))

            if writer:
                # Capture after any rename above: LibreOffice records the rename before
                # this undo entry, so the control has its new name when Undo or Redo runs.
                captured_ref[:] = [undo_helpers.capture_shape_ref(dp, 0, shape, idx)]

        def _find_live_control() -> Any | None:
            return undo_helpers.resolve_live_shape(ctx.doc, captured_ref[0]) if captured_ref else None

        # Writer and Calc record control property changes themselves; Draw and Impress do not,
        # and no app records a new place or size.
        targets: list[tuple[Any, tuple[str, ...]] | tuple[Any, tuple[str, ...], "Callable[[], Any | None]"]] = (
            [(shape, ("Position", "Size"), _find_live_control)] if writer else [(shape, ("Position", "Size"))]
        )
        if is_draw(ctx.doc):
            targets += [(shape, ("Name",)), (model, ("Name", "Label", "Date", "Text", "State", "StringItemList", "SelectedItems"))]
        title = _("WriterAgent: Edit form control")
        edit = partial(edit_with_property_undo, ctx.doc, title, targets, mutate)
        if is_draw(ctx.doc) and is_listbox and coerced_items is not None and "text" in kwargs and model.SelectedItems == new_selection:
            # Writing StringItemList back clears the pick, and an unchanged pick is not among
            # the values Undo writes, so it is written again after them.
            edit = partial(edit, after_write=partial(write_object_value, model, "SelectedItems", new_selection))
        batch_err = commit_or_rollback_mutation(
            ctx.doc,
            title,
            edit,
            "this form control edit",
            "Could not edit form control",
        )
        if batch_err is not None:
            return batch_err

        snap = control_snapshot(model)
        values: dict[str, Any] = {k: snap[k] for k in ("text", "date", "state", "selected") if k in snap}
        if is_listbox:
            # LibreOffice re-applies DefaultSelection without a range check when the items change,
            # so a selected index can lie past the end of a shorter list.
            values["selected_labels"] = [snap["items"][i] for i in snap["selected"] if i < len(snap["items"])]
        ctrl_name = _preferred_control_name(shape)
        out: dict[str, Any] = {
            "status": "ok",
            "message": f"Updated form control at index {idx}",
            "control_name": ctrl_name,
            "index": idx,
            **values,
        }
        if is_radio:
            out["group_name"] = model.Name
        return out


class FormDeleteControl(ToolWriterFormBase):
    """Delete a form control by name or draw-page index."""

    name: str | None = "form_delete_control"
    description: str = (
        "Delete a live form widget by name (preferred) or draw-page index. "
        "Writer/Calc/Draw/Impress. Index shifts when non-controls sit between widgets."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "index": {"type": "integer", "description": "Draw-page shape index (optional if name is set)."},
            "name": {"type": "string", "description": "Control Name from form_list_controls."},
            "page": _PAGE_PROPERTY,
        },
        "required": [],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        dp, idx, shape, err = _resolve_form_page_and_control(ctx.doc, kwargs)
        if err:
            return err

        def mutate() -> None:
            dp.remove(shape)

        batch_err = commit_or_rollback_mutation(
            ctx.doc,
            _("WriterAgent: Delete form control"),
            mutate,
            "this form control deletion",
            "Could not delete form control",
        )
        if batch_err is not None:
            return batch_err
        result: dict[str, Any] = {"status": "ok", "message": f"Deleted form control at index {idx}", "index": idx}
        flag_untracked_delete(result, ctx.doc, "form control")
        return result
