# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Open the Python cell editor for the active Calc cell's ``=PY()`` formula.

# =========================================================================================
# WARNING: PARITY INVARIANT WITH MONACO calc_cell FRONTEND
# Load payload keys, save modes, and toolbar labels must stay aligned with:
#   - Native Dialog Layout:     extension/Dialogs/PythonCellEditorDialog.xdl
#   - Native Controller:        plugin/calc/python/cell_editor_ui.py
#   - Monaco HTML / Toolbar:    plugin/contrib/scripting/assets/editor/index.html
#   - Monaco Editor Script:     plugin/contrib/scripting/assets/editor/editor_shell.js
#   - UI Strings Catalog:       plugin/scripting/editor_ui_strings.py (_calc_cell_ui_strings)
# =========================================================================================
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
from typing import Any, TypeGuard

from plugin.calc.address_utils import format_address
from plugin.calc.calc_utils import FORMULA
from plugin.calc.manipulator import not_editable_reason
from plugin.calc.python.diagnostics import diagnostics_workbook_key, get_diagnostics_store
from plugin.calc.python.editor_context_menu import install_calc_cell_context_menu
from plugin.calc.python.formula_edit import (
    CALC_PYTHON_FN,
    PyFormula,
    build_data_suffix,
    build_editor_formula_save,
    data_args_from_binding_text,
    format_data_binding_display,
    format_data_binding_text,
)
from plugin.calc.python.formula_locator_cache import resolve_code_ref_cell
from plugin.calc.python.geometric_recalc import after_py_cell_save
from plugin.calc.python.xl_static_rewrite import apply_xl_static_rewrite
from plugin.chatbot.dialogs import ask_save_discard_cancel, msgbox, msgbox_with_report
from plugin.doc.compound_undo import WriterCompoundUndo
from plugin.framework.config import get_config
from plugin.framework.doc_type import is_calc
from plugin.framework.errors import best_effort, is_disposal, uno_read
from plugin.framework.i18n import _
from plugin.framework.thread_guard import guard_uno, main_thread_only
from plugin.framework.uno_context import get_desktop, get_runtime_uid, product_display_name
from plugin.scripting.document_scripts import document_scripts_identity
from plugin.scripting.editor_host import launch_monaco_editor, monaco_editor_available
from plugin.scripting.editor_errors import editor_error_markers, failure_message

log = logging.getLogger(__name__)


def _cell_formula_strings(cell: Any) -> list[str]:
    """Collect formula strings LibreOffice exposes for a formula cell.

    A TEXT cell's getFormula() returns its text, so a PY-looking literal must not open as a formula.
    """
    if cell.getType() != FORMULA:
        return []
    out: list[str] = []
    f = cell.getFormula()
    if f:
        out.append(f)
    local = uno_read(lambda: cell.getPropertyValue("FormulaLocal"), None)
    if local and local not in out:
        out.append(local)
    return out


def _same_calc_cell(left: Any, right: Any) -> bool:
    if left is right:
        return True
    a = left.getCellAddress()
    b = right.getCellAddress()
    return int(a.Column) == int(b.Column) and int(a.Row) == int(b.Row) and int(a.Sheet) == int(b.Sheet)


def is_follow(code_ref: str | None, code_cell: Any, cell: Any) -> TypeGuard[str]:
    """True when saving into a separate referenced cell (``=PY($A$1)`` in B1).

    A self-ref (``=PY(A1)`` in A1) is not a follow, because writing it as one
    would overwrite the cell's own formula with the code text. The ``TypeGuard``
    lets callers pass ``code_ref`` on as ``str``.
    """
    return bool(code_ref) and code_cell is not None and not _same_calc_cell(code_cell, cell)


def _load_cell_editor_code(cell: Any, formulas: list[str]) -> tuple[str, PyFormula | None, str | None]:
    """Return Monaco source: stripped PYTHON code or plain cell text."""
    for raw in formulas:
        parts = PyFormula.parse(raw)
        if parts is not None:
            return parts.code, parts, raw
    return cell.getString(), None, None


def format_cell_a1(cell: Any) -> str:
    """Active-sheet A1 label (``A1``, ``AA100``)."""
    addr = cell.getCellAddress()
    return format_address(int(addr.Column), int(addr.Row))


@main_thread_only
def confirm_unsaved_cell_edit(ctx: Any, cell_addr: str) -> str:
    """Ask Save / Don't save / Cancel. Returns ``save``, ``discard``, or ``cancel``."""
    title = product_display_name(ctx)
    where = cell_addr or _("this cell")
    message = _("Save changes to {0}?\n\nYes saves. No discards and opens the new cell. Cancel keeps editing {0}.").format(where)
    return ask_save_discard_cancel(ctx, title=title, message=message, log_label="confirm_unsaved_cell_edit")


@main_thread_only
def _get_active_calc_cell(ctx: Any) -> tuple[Any, Any] | None:
    """Return (doc, cell) for the current selection, or None."""
    desktop = get_desktop(ctx)
    if desktop is None:
        log.warning("python_editor: no desktop")
        return None
    frame = desktop.getCurrentFrame()
    if frame is None:
        log.warning("python_editor: no current frame")
        return None
    controller = frame.getController()
    if controller is None:
        log.warning("python_editor: no controller")
        return None
    model = guard_uno(controller.getModel())
    if not is_calc(model):
        log.warning("python_editor: not a spreadsheet document")
        return None
    cc = model.getCurrentController()
    if cc is None:
        log.warning("python_editor: no CurrentController")
        return None
    selection = cc.getSelection()
    if selection is None:
        log.warning("python_editor: no selection on CurrentController")
        return None
    try:
        addr = selection.getRangeAddress()
    except Exception:
        log.warning("python_editor: selection has no RangeAddress", exc_info=True)
        return None
    # The selection's sheet can differ from the active sheet. Do not fall back
    # to get_active_sheet(): it would read the same column and row on the wrong
    # sheet. Refuse; the caller already explains that no cell was selected.
    sheet_idx = int(addr.Sheet)
    sheets = model.getSheets()
    sheet = uno_read(lambda: sheets.getByIndex(sheet_idx), None)
    if sheet is None:
        log.warning("python_editor: selection sheet missing")
        return None
    cell = sheet.getCellByPosition(addr.StartColumn, addr.StartRow)
    return model, cell


def data_binding_display(parts: PyFormula | None) -> str:
    return "" if parts is None else format_data_binding_display(parts.data_suffix)


def _existing_data_args(parsed_parts: PyFormula | None) -> list[str]:
    return [] if parsed_parts is None else parsed_parts.data_args()


def _maybe_apply_xl_static_rewrite(new_code: str, data_binding_text: str | None, *, parsed_parts: PyFormula | None = None) -> tuple[str, str | None] | dict[str, Any]:
    """When ``scripting.xl_static_rewrite`` is on, lift ``xl("A1")`` into data args.

    Returns ``(code, data_binding_text)`` or an error dict that every editor shows as the save status.
    """
    enabled = best_effort(lambda: bool(get_config("scripting.xl_static_rewrite")), "xl_static_rewrite config read", False)
    if not enabled:
        return new_code, data_binding_text
    if data_binding_text is not None:
        existing = data_args_from_binding_text(parsed_parts, data_binding_text)
    else:
        existing = _existing_data_args(parsed_parts)
    # The rewrite numbers data[n] without empty arguments, so a formula that has one keeps its xl() calls.
    if "" in existing:
        return new_code, data_binding_text
    result = apply_xl_static_rewrite(new_code, existing)
    if result.issues:
        detail = "; ".join(result.issues[:5])
        return {"type": "error", "message": _("Could not rewrite xl() range literals into =PY data arguments: %s") % detail}
    if not result.changed:
        return new_code, data_binding_text
    return result.code, format_data_binding_text(result.data_args)


def _apply_formula_save(cell: Any, *, parsed_parts: PyFormula | None, new_code: str, data_binding_text: str | None = None) -> dict[str, Any]:
    new_formula = build_editor_formula_save(
        parsed_parts=parsed_parts,
        new_code=new_code,
        data_binding_text=data_binding_text,
    )
    cell.setFormula(new_formula)
    return {"type": "saved", "ok": True, "save_as_plain": False}


def _apply_followed_ref_save(
    formula_cell: Any,
    *,
    code_cell: Any,
    code_ref: str,
    new_code: str,
    write_code: bool,
    new_data_args: list[str] | None,
    parsed_parts: PyFormula | None = None,
) -> dict[str, Any]:
    """Write Python to the referenced code cell; keep ``=PY($A$1; …)`` as a ref."""
    if write_code:
        code_cell.setString(new_code)
    if new_data_args is not None:
        # Keep the original ref token ($A$1). format_py_data_range strips $
        # which would make an absolute code ref relative after save.
        # build_data_suffix already includes the closing ')'.
        # Keep parsed_parts.prefix (=PYTHON(, add-in names, etc.) instead of hardcoding =PY(.
        prefix = parsed_parts.prefix if parsed_parts is not None and parsed_parts.prefix else f"={CALC_PYTHON_FN}("
        formula_cell.setFormula(f"{prefix}{code_ref.strip()}{build_data_suffix(new_data_args)}")
    return {"type": "saved", "ok": True, "save_as_plain": False, "status_ok_text": _("Saved code in {0}.").format(code_ref)}


def editor_load_save_as_plain(*, parsed_parts: PyFormula | None, initial_code: str, follow_code_ref: bool = False) -> bool:
    """Default plain-text checkbox on editor load: on for plain cells, off for ``=PY()`` or empty."""
    if follow_code_ref:
        return True
    return parsed_parts is None and bool(initial_code.strip())


def apply_cell_save(doc: Any, cell: Any, *, parsed_parts: PyFormula | None, new_code: str, save_as_plain: bool, data_binding_text: str | None = None, code_cell: Any | None = None, code_ref: str | None = None) -> dict[str, Any]:
    # The xl("A1") sugar applies to every save that ends in a =PY() formula: a
    # formula-mode save, and a follow save (code text in the referenced cell,
    # ranges on the =PY($A$1; …) formula cell, where follow ignores the plain box).
    # Monaco, CodeMirror and the built-in dialog all save through here. A plain
    # "Save without =PY()" has no formula to carry the ranges, so it keeps the text.
    follow = is_follow(code_ref, code_cell, cell)
    refreshed: dict[str, Any] = {}
    if follow or not save_as_plain:
        typed_code = new_code
        rewritten = _maybe_apply_xl_static_rewrite(new_code, data_binding_text, parsed_parts=parsed_parts)
        if isinstance(rewritten, dict):
            return rewritten
        new_code, data_binding_text = rewritten
        if new_code != typed_code:
            # Every editor replaces its buffer and Data field with these so the next save starts from what is in the cell.
            refreshed = {"code": new_code, "data_binding": data_binding_text or ""}
    # Check editability before opening WriterCompoundUndo so a refused save leaves no undo entry.
    # In follow mode, decide once which cell(s) change: skip rewriting an unchanged code cell,
    # and leave the formula cell alone when only the code changed (save always sends Data, and
    # rewriting =PY($A$1) when the ranges are unchanged gives Err:508).
    write_code = False
    new_data_args: list[str] | None = None
    if follow and code_cell is not None:
        write_code = new_code != code_cell.getString()
        if data_binding_text is not None:
            data_args = data_args_from_binding_text(parsed_parts, data_binding_text)
            if data_args != _existing_data_args(parsed_parts):
                new_data_args = data_args
        targets = [target for target, needed in ((code_cell, write_code), (cell, new_data_args is not None)) if needed]
    else:
        targets = [cell]
    for target in targets or (None,):
        msg = not_editable_reason(doc, cell_range=target)
        if msg is not None:
            return {"type": "error", "message": msg}
    # Follow saves touch code and formula cells plus geometric recalc; compound undo groups one undo step.
    with WriterCompoundUndo(doc, _("WriterAgent: Save Python cell")):
        if is_follow(code_ref, code_cell, cell):
            result = _apply_followed_ref_save(
                cell,
                code_cell=code_cell,
                code_ref=code_ref,
                new_code=new_code,
                write_code=write_code,
                new_data_args=new_data_args,
                parsed_parts=parsed_parts,
            )
        elif save_as_plain:
            cell.setString(new_code)
            result = {"type": "saved", "ok": True, "save_as_plain": True, "status_ok_text": _("Saved without =PY().")}
        else:
            result = _apply_formula_save(cell, parsed_parts=parsed_parts, new_code=new_code, data_binding_text=data_binding_text)
        result.update(refreshed)
        # Plain-text downgrades must run after_py_cell_save to prune stale geometric registry rows.
        after_py_cell_save(doc, cell)
        best_effort(doc.calculateAll, "calculateAll after editor save")
        return result


def parts_after_save(parsed_parts: PyFormula | None, outcome: dict[str, Any], data_binding_text: str | None) -> PyFormula | None:
    """Formula parts whose ranges are the Data text just saved; the next follow save compares with these.

    The Data text is kept as typed (with $). Reading the cell back would pick up shifted or appended refs.
    """
    saved = outcome.get("data_binding", data_binding_text)
    if parsed_parts is None or outcome.get("type") != "saved" or saved is None:
        return parsed_parts
    args = data_args_from_binding_text(parsed_parts, saved)
    if "" in args:
        # Only Data text left alone keeps an empty argument, and parsed_parts already matches that text.
        return parsed_parts
    return replace(parsed_parts, data_suffix=f";{format_data_binding_text(args)})" if args else ")")


def _current_editor_parts(cell: Any) -> tuple[str, PyFormula | None]:
    """Code and parsed ``=PY()`` parts now in *cell*, matching editor load."""
    code, parts, _raw = _load_cell_editor_code(cell, _cell_formula_strings(cell))
    return code, parts


@dataclass(frozen=True)
class _CellEditorSnapshot:
    """Facts that decide whether Save still targets the cell the editor loaded."""

    in_place: bool
    sheet_name: str
    kind: str
    content: str
    follow_code: str | None = None
    follow_resolves: bool | None = None


def _cell_in_place(cell: Any) -> bool:
    """True while *cell* still occupies its address on a live sheet.

    ``ScRangeList::UpdateReference`` (`sc/source/core/tool/rangelst.cxx`) empties
    the object's range list after a row or column delete, while
    ``ScCellObj::RefChanged`` (`cellsuno.cxx:5747`) keeps the old address.
    ``queryIntersection`` (`cellsuno.cxx:3625`) then reports count 0.
    """
    return int(cell.queryIntersection(cell.getRangeAddress()).getCount()) != 0


def _editor_cell_snapshot(
    doc: Any,
    cell: Any,
    *,
    follow: bool,
    code_cell: Any | None,
    follow_resolves: bool | None = None,
) -> tuple[_CellEditorSnapshot, PyFormula | None]:
    """Snapshot *cell* and return the ``=PY()`` parts from the same read.

    Content ignores data ranges so a moved formula still matches. Follow mode
    stores the code cell's text and whether the ref still resolves, not the ref
    text, because ``$A$1`` changes when rows move. Non-``=PY()`` cells use
    ``getFormula()`` so a displayed value cannot hide a formula edit.
    Load already resolved the ref, so the first snapshot can take that result.
    """
    _code, parts = _current_editor_parts(cell)
    if parts is None:
        kind = "formula" if cell.getType() == FORMULA else "plain"
        content = str(cell.getFormula() or "")
    elif parts.code_is_ref:
        kind = "ref"
        content = "" if follow else parts.code
    else:
        kind = "inline"
        content = parts.code
    follow_code: str | None = None
    resolved = follow_resolves
    if follow:
        follow_code = "" if code_cell is None else str(code_cell.getString() or "")
        if resolved is None:
            resolved = False
            if parts is not None and parts.code_is_ref and code_cell is not None:
                try:
                    followed = resolve_code_ref_cell(doc, cell.getSpreadsheet(), parts.code)
                except Exception as exc:
                    if is_disposal(exc):
                        raise
                else:
                    resolved = _same_calc_cell(followed, code_cell)
    snapshot = _CellEditorSnapshot(
        in_place=_cell_in_place(cell),
        sheet_name=str(cell.getSpreadsheet().getName() or ""),
        kind=kind,
        content=content,
        follow_code=follow_code,
        follow_resolves=resolved if follow else None,
    )
    return snapshot, parts


def _cell_at_current_address(cell: Any) -> Any:
    """The live cell at *cell*'s address. A deleted UNO object no longer tracks the sheet."""
    addr = cell.getCellAddress()
    return cell.getSpreadsheet().getCellByPosition(int(addr.Column), int(addr.Row))


def _same_py_kind(loaded: PyFormula | None, current: PyFormula | None) -> bool:
    return loaded is not None and current is not None and loaded.code_is_ref == current.code_is_ref


def load_python_cell_editor(doc: Any, cell: Any) -> tuple[str, PyFormula | None, Any | None, str | None]:
    """Return editor code, parsed parts, followed code cell, and code ref.

    A ``=PY($A$1)`` formula loads the referenced cell's text. A self-ref stays
    on the formula cell so Save does not overwrite the formula with code text.
    """
    initial_code, parsed_parts, _source = _load_cell_editor_code(cell, _cell_formula_strings(cell))
    code_cell: Any | None = None
    code_ref: str | None = None
    if parsed_parts is not None and parsed_parts.code_is_ref:
        followed = resolve_code_ref_cell(doc, cell.getSpreadsheet(), parsed_parts.code)
        if not _same_calc_cell(followed, cell):
            initial_code = followed.getString()
            code_cell = followed
            code_ref = parsed_parts.code
    return initial_code, parsed_parts, code_cell, code_ref


class CellEditorSave:
    """Save handler for one open Python cell editor session.

    The web editor stays open after Save, so the sheet can move under it. Unchanged
    Data keeps the formula's current ranges; a first mismatch refuses the write.
    After a successful Save this handler reads the cell back: the built-in dialog
    can keep typed Data via ``parts_after_save``, but this session must see ranges
    and refs as they are on the sheet for the next Save.
    """

    def __init__(
        self,
        doc: Any,
        cell: Any,
        *,
        parsed_parts: PyFormula | None,
        code_cell: Any | None = None,
        code_ref: str | None = None,
    ) -> None:
        self.doc: Any = doc
        self.cell: Any = cell
        self.parsed_parts: PyFormula | None = parsed_parts
        self.code_cell: Any | None = code_cell
        self.code_ref: str | None = code_ref
        self.follow: bool = False
        self.loaded_data: str = ""
        self._loaded: _CellEditorSnapshot
        self._refused: _CellEditorSnapshot | None = None
        self.reset_loaded(parsed_parts=parsed_parts, code_cell=code_cell, code_ref=code_ref)

    def reset_loaded(
        self,
        *,
        parsed_parts: PyFormula | None,
        code_cell: Any | None,
        code_ref: str | None,
    ) -> None:
        """Take the cell as it is now, so the next Save compares against that snapshot."""
        self.parsed_parts = parsed_parts
        self.code_cell = code_cell
        self.code_ref = code_ref
        self.follow = is_follow(code_ref, code_cell, self.cell)
        self.loaded_data = data_binding_display(parsed_parts)
        self._loaded = _editor_cell_snapshot(
            self.doc, self.cell, follow=self.follow, code_cell=code_cell, follow_resolves=self.follow or None
        )[0]
        self._refused = None

    def loaded_cell_in_place(self) -> bool:
        """False when the loaded cell's row, column or sheet is gone and the object now names another cell."""
        return _cell_in_place(self.cell) and str(self.cell.getSpreadsheet().getName() or "") == self._loaded.sheet_name

    def __call__(self, code: str, save_as_plain: bool, data_binding: str | None = None, _action: str = "cell_save") -> dict[str, Any]:
        try:
            return self._save(code, save_as_plain, data_binding)
        except Exception as exc:
            if is_disposal(exc):
                return {"type": "error", "message": _("The document was closed.")}
            raise

    def _save(self, code: str, save_as_plain: bool, data_binding: str | None) -> dict[str, Any]:
        # Closed Calc documents keep answering cell reads with empty values; getURL raises.
        self.doc.getURL()
        current, current_parts = _editor_cell_snapshot(
            self.doc, self.cell, follow=self.follow, code_cell=self.code_cell
        )
        matches = current == self._loaded
        overwrite = False
        if not matches:
            if current != self._refused:
                self._refused = current
                return {"type": "error", "message": _("This cell was moved or changed since you opened it")}
            overwrite = True
        else:
            self._refused = None
        typed = "" if data_binding is None else data_binding
        data_unchanged = typed.strip() == self.loaded_data.strip()
        parsed_parts = self.parsed_parts
        code_ref = self.code_ref
        data_binding_text = data_binding
        cell = self.cell
        code_cell = self.code_cell
        still_in_place = current.in_place and current.sheet_name == self._loaded.sheet_name
        if overwrite:
            cell = _cell_at_current_address(cell)
            if self.follow and code_cell is not None:
                code_cell = _cell_at_current_address(code_cell)
                # The formula no longer names this code cell, so status and a Data rewrite must use the cell that is written.
                if not current.follow_resolves:
                    code_ref = str(code_cell.AbsoluteName)
        # A renamed sheet, or a cell cut to another sheet, changes only the sheet name.
        # A deleted copied sheet looks the same, so the confirmed overwrite keeps the remaining formula's ranges.
        only_sheet_differs = replace(current, sheet_name=self._loaded.sheet_name) == self._loaded
        use_current_parts = only_sheet_differs or (still_in_place and _same_py_kind(self.parsed_parts, current_parts))
        if use_current_parts and current_parts is not None:
            parsed_parts = current_parts
            if current.follow_resolves:
                code_ref = current_parts.code
            if data_unchanged:
                data_binding_text = data_binding_display(current_parts)
        outcome = apply_cell_save(
            self.doc,
            cell,
            parsed_parts=parsed_parts,
            new_code=code,
            save_as_plain=save_as_plain,
            data_binding_text=data_binding_text,
            code_cell=code_cell if self.follow else None,
            code_ref=code_ref if self.follow else None,
        )
        if outcome.get("type") != "saved":
            return outcome
        self.cell = cell
        self.code_cell = code_cell
        self.code_ref = code_ref
        self._refused = None
        # Read the written cell back so the next Save sees moved ranges and refs.
        if self.follow or not save_as_plain:
            _saved_code, saved_parts = _current_editor_parts(self.cell)
            if saved_parts is not None:
                self.parsed_parts = saved_parts
                self.loaded_data = data_binding_display(saved_parts)
                outcome["data_binding"] = self.loaded_data
        else:
            self.parsed_parts = None
            self.loaded_data = ""
        self._loaded = _editor_cell_snapshot(
            self.doc, self.cell, follow=self.follow, code_cell=self.code_cell
        )[0]
        return outcome


def _cell_editor_load_fields(
    doc: Any,
    cell: Any,
    *,
    code: str,
    parsed_parts: PyFormula | None,
    code_cell: Any | None,
    code_ref: str | None,
) -> dict[str, Any]:
    """Cell-dependent load fields for the first open and for a later re-read."""
    follow = is_follow(code_ref, code_cell, cell)
    display_cell = code_cell if follow else cell
    label = format_cell_a1(display_cell)
    fields: dict[str, Any] = {
        "code": code,
        "save_as_plain": editor_load_save_as_plain(parsed_parts=parsed_parts, initial_code=code, follow_code_ref=follow),
        "follow_code_ref": follow,
        "data_binding": data_binding_display(parsed_parts),
        "cell_address": label,
        "resource": label,
    }
    entry = best_effort(lambda: get_diagnostics_store().latest_for_code(diagnostics_workbook_key(doc), code), "diagnostics lookup for editor markers", None)
    if entry is not None and entry.is_error:
        found = editor_error_markers(entry.message, entry.traceback, code)
        if found:
            fields["markers"] = found
    return fields


def _launch_editor_with_code(ctx: Any, doc: Any, cell: Any, *, initial_code: str, parsed_parts: PyFormula | None, exe: str, code_cell: Any | None = None, code_ref: str | None = None) -> None:
    on_save = CellEditorSave(
        doc,
        cell,
        parsed_parts=parsed_parts,
        code_cell=code_cell,
        code_ref=code_ref,
    )

    doc_url = best_effort(lambda: document_scripts_identity(doc), "doc_url for session target", "")
    load_msg: dict[str, Any] = {
        "type": "load",
        "mode": "calc_cell",
        "language": "python",
        "title": _("Python cell editor"),
        "plain_text_label": _("Save without =PY()"),
        "save_label": _("Save"),
        "show_plain_text": True,
        "show_data_binding": True,
        "doc_url": doc_url,
        "doc_uid": get_runtime_uid(doc),
        **_cell_editor_load_fields(
            doc, cell, code=initial_code, parsed_parts=parsed_parts, code_cell=code_cell, code_ref=code_ref
        ),
    }

    def _refresh_cell_load(load: dict[str, Any]) -> dict[str, Any]:
        # The load was built before the unsaved-changes question; re-read after Save.
        if not on_save.loaded_cell_in_place():
            # The cell object now names another cell. Keep the opened text and its snapshot so the first Save refuses.
            return load
        code, parts, refreshed_code_cell, refreshed_code_ref = load_python_cell_editor(doc, cell)
        on_save.reset_loaded(parsed_parts=parts, code_cell=refreshed_code_cell, code_ref=refreshed_code_ref)
        fields = _cell_editor_load_fields(
            doc, cell, code=code, parsed_parts=parts, code_cell=refreshed_code_cell, code_ref=refreshed_code_ref
        )
        refreshed = {**load, **fields}
        if "markers" not in fields:
            refreshed.pop("markers", None)
        return refreshed

    load_msg["_refresh"] = _refresh_cell_load
    # launch_monaco_editor confirms or flushes every unsaved buffer (calc cell, Run Script, init script, LaTeX) before this load replaces the window.
    launch_monaco_editor(ctx, exe=exe, load_message=load_msg, on_save=on_save)


def open_python_cell_editor(ctx: Any) -> None:
    """Launch Monaco or the native cell editor for the active Calc cell."""
    log.info("python_editor: open_python_cell_editor")
    try:
        install_calc_cell_context_menu(ctx)
        _open_python_cell_editor_impl(ctx)
    except Exception as e:
        log.exception("python_editor: unhandled failure")
        msg = failure_message(_("The Python editor failed unexpectedly."), exc=e)
        msgbox_with_report(ctx, product_display_name(ctx), msg, reportable=True, report_title="Python cell editor failed", report_extra=msg)


def _open_python_cell_editor_impl(ctx: Any) -> None:
    resolved = _get_active_calc_cell(ctx)
    if resolved is None:
        msgbox(ctx, product_display_name(ctx), _("Select a cell in a Calc spreadsheet to edit Python."))
        return
    doc, cell = resolved

    # Follow =PY($A$1) into A1 (plain code cell). Do not quote the ref on save.
    try:
        initial_code, parsed_parts, code_cell, code_ref = load_python_cell_editor(doc, cell)
    except Exception:
        _code, failed_parts, _source = _load_cell_editor_code(cell, _cell_formula_strings(cell))
        if failed_parts is None or not failed_parts.code_is_ref:
            raise
        log.debug("python_editor: could not resolve code ref %r", failed_parts.code, exc_info=True)
        msgbox(ctx, product_display_name(ctx), _("Could not open the code cell {0}.").format(failed_parts.code))
        return

    log.info("python_editor: initial_code len=%s parsed=%s follow=%s", len(initial_code), parsed_parts is not None, code_ref)

    exe, monaco_available = monaco_editor_available()
    if not monaco_available or exe is None:
        # Lazy: cell_editor_ui imports this module at its top.
        from plugin.calc.python.cell_editor_ui import show_native_python_cell_editor

        log.info("python_editor: editor unavailable; opening native cell editor")
        opened, detail = show_native_python_cell_editor(ctx, doc=doc, cell=cell, initial_code=initial_code, parsed_parts=parsed_parts, code_cell=code_cell, code_ref=code_ref)
        if opened:
            return
        msg = detail or _("Could not open the built-in Python cell editor.")
        msgbox(ctx, product_display_name(ctx), msg)
        return

    _launch_editor_with_code(ctx, doc, cell, initial_code=initial_code, parsed_parts=parsed_parts, exe=exe, code_cell=code_cell, code_ref=code_ref)
