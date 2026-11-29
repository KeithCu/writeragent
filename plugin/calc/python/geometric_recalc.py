# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Geometric Recalc Order (Experimental) — list-diff, attach, UDProp map, eval-time strip.

Provides the runtime state, UNO listeners, and document reconciliation for:
- Enforcing row-major calculation order of =PY() cells on Calc sheets.
- Maintaining the attach map in document UserDefinedProperties and memory.
- Stripping attached predecessor arguments before Python execution.
- Subscribing to Settings changes to enable or disable geometric chaining.
"""

from __future__ import annotations

from dataclasses import replace
import json
import logging
import threading
from typing import TYPE_CHECKING, Any, Mapping, final

from plugin.calc.address_utils import local_a1, parse_local, split_sheet_prefix
from plugin.calc.python.cell_discovery import (
    MAX_PYTHON_CELLS_FOUND,
    discover_python_cells_on_sheet,
    sheet_name_of,
)
from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.python.sheet_modify import ensure_sheet_modify_listener, reset_sheet_modify_runtime_for_tests
from plugin.calc.python.workbook_state import WorkbookState
from plugin.calc.python.geometric_recalc_core import (
    CONFIG_KEY,
    FEATURE_TITLE,
    GEOMETRIC_REGISTRY_PROP,
    EvalIndexKey,
    GeometricCell,
    GeometricPatch,
    GeometricRecord,
    compute_eval_index,
    compute_sheet_repair,
)
from plugin.doc.compound_undo import UndoLock
from plugin.doc.udprops import read_document_property, set_document_property
from plugin.framework.config import get_config
from plugin.framework.errors import best_effort, is_disposal, uno_read
from plugin.framework.event_bus import get_event_bus
from plugin.framework.i18n import _
from plugin.framework.queue_executor import main
from plugin.framework.uno_context import get_ctx
from plugin.scripting.session_manager import calc_workbook_base_session_id, focused_calc_document

if TYPE_CHECKING:
    from plugin.calc.python.function import CellContext  # function.py imports this module at its top

log = logging.getLogger(__name__)


@final
class GeometricRuntime:
    """Encapsulates in-memory attach records, eval strip snapshots, and state flags."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        # Keyed by (WorkbookState.key, sheet_name, local_a1), one open document each,
        # so a hidden copy or a reloaded document with the same URL has its own entries.
        self.records: dict[tuple[str, str, str], GeometricRecord] = {}
        # Keyed by (calc_workbook_base_session_id(doc), sheet_name), not WorkbookState.key,
        # so a reopened or hidden copy of an already reported workbook does not show the box again.
        self.cap_hit_notified: set[tuple[str, str]] = set()
        self.strip_safe: frozenset[EvalIndexKey]
        self.repairing: bool
        self.last_flag: bool | None
        self.loaded_workbooks: set[str] = set()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.records.clear()
            self.strip_safe = frozenset()
            self.repairing = False
            self.last_flag = None
            self.cap_hit_notified.clear()
            self.loaded_workbooks.clear()


_RUNTIME = GeometricRuntime()


def is_geometric_repairing() -> bool:
    """Re-entrancy: ``setFormula`` during repair must not schedule another pass."""
    return _RUNTIME.repairing


def reset_geometric_runtime_for_tests() -> None:
    """Drop in-memory maps. Tests only."""
    _RUNTIME.reset()
    best_effort(reset_sheet_modify_runtime_for_tests, "reset_sheet_modify_runtime_for_tests")


def geometric_flag_enabled() -> bool:
    """Settings flag. Default false; missing schema is off, not an exception."""
    return bool(get_config(CONFIG_KEY))


def replace_geometric_strip_safe(workbook_key: str, safe: frozenset[EvalIndexKey]) -> None:
    """Rebind the strip-safe snapshot for one workbook. Other workbooks stay."""
    with _RUNTIME.lock:
        kept = frozenset(k for k in _RUNTIME.strip_safe if k.workbook_key != workbook_key)
        _RUNTIME.strip_safe = kept | frozenset(safe)


def records_for_sheet(workbook_key: str, sheet_name: str) -> dict[str, GeometricRecord]:
    with _RUNTIME.lock:
        return {
            addr: rec
            for (wk, sheet, addr), rec in _RUNTIME.records.items()
            if wk == workbook_key and sheet == sheet_name
        }


def replace_records_for_sheet(workbook_key: str, sheet_name: str, records: Mapping[str, GeometricRecord]) -> None:
    with _RUNTIME.lock:
        stale = [key for key in _RUNTIME.records if key[0] == workbook_key and key[1] == sheet_name]
        for key in stale:
            del _RUNTIME.records[key]
        for addr, rec in records.items():
            _RUNTIME.records[(workbook_key, sheet_name, local_a1(addr))] = rec


def load_geometric_registry_for_doc(doc: Any, workbook_key: str) -> None:
    """Load UDProp into the in-memory map under *workbook_key* until a read succeeds."""
    if not workbook_key:
        return
    with _RUNTIME.lock:
        if workbook_key in _RUNTIME.loaded_workbooks:
            return
    try:
        raw = read_document_property(doc, GEOMETRIC_REGISTRY_PROP, None)
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.exception("Failed to load geometric registry from document property")
        return
    if not isinstance(raw, str) or not raw.strip():
        with _RUNTIME.lock:
            _RUNTIME.loaded_workbooks.add(workbook_key)
        return
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError(f"Expected dict in geometric registry, got {type(payload).__name__}")
    except Exception:
        log.warning("Geometric registry payload is unparsable; resetting to empty", exc_info=True)
        with _RUNTIME.lock:
            _RUNTIME.loaded_workbooks.add(workbook_key)
        return
    sheets = payload.get("sheets")
    with _RUNTIME.lock:
        if isinstance(sheets, dict):
            for sheet_name, addrs in sheets.items():
                if not isinstance(addrs, dict):
                    continue
                for addr, pred in addrs.items():
                    if not isinstance(pred, str) or not pred:
                        continue
                    key = (workbook_key, str(sheet_name), local_a1(str(addr)))
                    # Keep any in-memory record written this session before load completed.
                    _RUNTIME.records.setdefault(key, GeometricRecord(predecessor=local_a1(pred)))
        _RUNTIME.loaded_workbooks.add(workbook_key)


def save_geometric_registry_for_doc(doc: Any, workbook_key: str) -> None:
    """Persist this workbook's attach records when loaded. Sibling of save_spill_registry_for_doc."""
    if not workbook_key:
        return
    try:
        sheets: dict[str, dict[str, str]] = {}
        with _RUNTIME.lock:
            # An unloaded map is not the full registry, so saving it would drop stored records.
            if workbook_key not in _RUNTIME.loaded_workbooks:
                return
            for (wk, sheet, addr), rec in _RUNTIME.records.items():
                if wk != workbook_key:
                    continue
                sheets.setdefault(sheet, {})[addr] = rec.predecessor
        payload = json.dumps({"sheets": sheets})
        if read_document_property(doc, GEOMETRIC_REGISTRY_PROP, None) == payload:
            return
        set_document_property(doc, GEOMETRIC_REGISTRY_PROP, payload)
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.exception("Failed to save geometric registry to document property")


def clear_in_memory_geometric_state(*, workbook_key: str) -> None:
    """Drop instance-scoped geometric maps. UDProp is left for a later open."""
    with _RUNTIME.lock:
        for key in [k for k in _RUNTIME.records if k[0] == workbook_key]:
            del _RUNTIME.records[key]
        _RUNTIME.strip_safe = frozenset(k for k in _RUNTIME.strip_safe if k.workbook_key != workbook_key)
        _RUNTIME.loaded_workbooks.discard(workbook_key)


def notify_geometric_cap_hit(ctx: Any, sheet_name: str, *, session_id: str = "") -> bool:
    """Log the skip and show one message box per sheet. UI thread only.

    Returns True when a box was shown. A process-wide set keyed by
    ``(session_id, sheet_name)`` persists across reconcile / 0.1s debounce
    / save / open so one repair pass cannot storm the user.
    """
    persist_key = (session_id, sheet_name)
    with _RUNTIME.lock:
        if persist_key in _RUNTIME.cap_hit_notified:
            return False

    message = _(
        "Geometric Recalc Order skipped sheet '%(sheet)s': found %(cap)s or more Python cells (discovery cap). The sheet was left unchained so a partial list is not treated as complete."
    ) % {"sheet": sheet_name, "cap": MAX_PYTHON_CELLS_FOUND}
    log.error("Geometric Recalc Order: %s", message)

    if not main.is_current():
        # Off-main still logs. Do not persist — a later UI-thread call
        # must still be able to show the first box.
        return False

    # Lazy: function.py imports this module at its top, and the first =PY() must not load the chat dialog stack.
    from plugin.chatbot.dialogs import msgbox

    msgbox(ctx, _(FEATURE_TITLE), message, box_type=3)
    with _RUNTIME.lock:
        _RUNTIME.cap_hit_notified.add(persist_key)
    return True


def maybe_strip_geometric_eval_args(
    resolved_code: str,
    args: list[Any],
    cell: CellContext,
) -> list[Any]:
    """Drop the last split arg when the triple is strip-safe.

    Must run after ``split_python_addin_data_args`` and before
    ``calc_addin_args_from_split`` packs the inputs.
    Off the UI thread, or with no workbook state, args come back unchanged;
    ``strip_safe`` is only refreshed on the UI thread.
    """
    if not args or not cell.on_main or cell.state is None:
        return args
    key = EvalIndexKey(cell.state.key, resolved_code, len(args))
    if key not in _RUNTIME.strip_safe:
        return args
    return args[:-1]


def _read_code_ref_text(doc: Any, default_sheet: Any, ref: str) -> str:
    """Cell contents of an unquoted ``=PY($A$1)`` code ref (resolved source)."""
    sheet_name, rest = split_sheet_prefix(ref)
    if sheet_name:
        try:
            sheet = doc.getSheets().getByName(sheet_name)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.warning("geometric_recalc: getByName(%s) failed", sheet_name, exc_info=True)
            return ""
    else:
        sheet = default_sheet
    cell = _cell_on_sheet(sheet, rest)
    if cell is None:
        return ""
    try:
        return cell.getString()
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.warning("geometric_recalc: read code cell failed at %s", ref, exc_info=True)
        return ""


def _resolved_code_for_discovered(doc: Any, sheet: Any, formula: str) -> str:
    parts = PyFormula.parse(formula)
    if parts is None:
        return ""
    if parts.code_is_ref:
        return _read_code_ref_text(doc, sheet, parts.code)
    return parts.code


def geometric_cells_on_sheet(doc: Any, sheet: Any) -> tuple[list[GeometricCell], str, bool]:
    """Discover one sheet as Phase 1 cells. Address is local A1 (per-sheet map).

    The third value is discovery's ``truncated`` flag; callers skip a capped
    sheet on that flag (a completed scan of exactly ``MAX_PYTHON_CELLS_FOUND`` cells is not capped).
    """
    discovery = discover_python_cells_on_sheet(sheet)
    name = sheet_name_of(sheet)
    cells = [
        GeometricCell(
            address=local_a1(info.address),
            formula=info.formula,
            resolved_code=_resolved_code_for_discovered(doc, sheet, info.formula),
        )
        for info in discovery.cells
    ]
    return cells, name, discovery.truncated


def _iter_sheets(doc: Any) -> list[Any]:
    out: list[Any] = []
    try:
        sheets = doc.getSheets()
        for i in range(sheets.getCount()):
            out.append(sheets.getByIndex(i))
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.warning("geometric_recalc: sheet walk failed", exc_info=True)
    return out


def _sheet_of_cell(cell: Any, doc: Any) -> Any | None:
    if cell is not None and hasattr(cell, "getSpreadsheet"):
        sheet = uno_read(cell.getSpreadsheet, None)
        if sheet is not None:
            return sheet
    ctrl = uno_read(doc.getCurrentController, None) if doc is not None else None
    if ctrl is not None:
        return uno_read(ctrl.getActiveSheet, None)
    return None


def _cell_on_sheet(sheet: Any, address: str) -> Any | None:
    parsed = parse_local(address)
    if parsed is None:
        return None
    col, row = parsed
    return uno_read(lambda: sheet.getCellByPosition(col, row), None)


def _apply_patches_to_sheet(sheet: Any, patches: tuple[GeometricPatch, ...]) -> set[str]:
    """``setFormula`` for each patch. Caller holds ``UndoLock(doc, hide=True)`` + re-entrancy."""
    applied: set[str] = set()
    for patch in patches:
        cell = _cell_on_sheet(sheet, patch.address)
        if cell is None:
            continue
        try:
            current = cell.getFormula()
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.warning("geometric_recalc: getFormula failed at %s", patch.address, exc_info=True)
            continue
        if current != patch.old_formula:
            # Stale: user or Calc changed the cell since we computed the patch.
            continue
        try:
            cell.setFormula(patch.new_formula)
            applied.add(local_a1(patch.address))
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.warning("geometric_recalc: setFormula failed at %s", patch.address, exc_info=True)
    return applied


def _rebuild_strip_safe_from_doc(
    ctx: Any,
    doc: Any,
    workbook_key: str,
    *,
    known_sheets: Mapping[str, list[GeometricCell]] | None = None,
) -> None:
    """Workbook-wide unanimous-ours. Cap-hit sheets are omitted (cannot prove)."""
    all_cells: list[GeometricCell] = []
    all_records: dict[str, GeometricRecord] = {}
    known = known_sheets or {}
    for sheet in _iter_sheets(doc):
        sheet_name = sheet_name_of(sheet)
        if not sheet_name:
            continue
        if sheet_name in known:
            cells = known[sheet_name]
        else:
            cells, _unused_name, truncated = geometric_cells_on_sheet(doc, sheet)
            if truncated:
                notify_geometric_cap_hit(ctx, sheet_name, session_id=calc_workbook_base_session_id(doc))
                replace_geometric_strip_safe(workbook_key, frozenset())
                return
        for cell in cells:
            scoped = f"{sheet_name}:{local_a1(cell.address)}"
            all_cells.append(GeometricCell(scoped, cell.formula, cell.resolved_code))
        for addr, rec in records_for_sheet(workbook_key, sheet_name).items():
            all_records[f"{sheet_name}:{addr}"] = rec
    replace_geometric_strip_safe(workbook_key, compute_eval_index(all_cells, all_records, workbook_key))


def _repair_one_sheet(
    ctx: Any,
    doc: Any,
    sheet: Any,
    workbook_key: str,
) -> tuple[str, list[GeometricCell]] | None:
    cells, name, truncated = geometric_cells_on_sheet(doc, sheet)
    if not name:
        # A closed document's sheets have no name and are skipped, not filed under an invented one.
        return None
    if truncated:
        notify_geometric_cap_hit(ctx, name, session_id=calc_workbook_base_session_id(doc))
        return None
    incoming = records_for_sheet(workbook_key, name)
    patches, records = compute_sheet_repair(cells, incoming, sheet_name=name)

    final_records = dict(records)
    actual_cells = cells
    if patches:
        applied_addrs = _apply_patches_to_sheet(sheet, patches)
        # An unapplied patch reverts its key to the pre-patch state: keep
        # the incoming record when there was one, otherwise leave the key
        # absent. _apply_patches_to_sheet can fail (a protected sheet throws
        # in setFormula, or the cell formula changed concurrently). Saving
        # ``compute_sheet_repair``'s records unchanged would keep those failed
        # appends and removes, and a stale record marks a group strip-safe and
        # strips real data.
        unapplied_patches = [p for p in patches if local_a1(p.address) not in applied_addrs]
        for patch in unapplied_patches:
            key = local_a1(patch.address)
            if key in incoming:
                final_records[key] = incoming[key]
            else:
                final_records.pop(key, None)

        applied_formulas = {
            patch.address: patch.new_formula
            for patch in patches
            if local_a1(patch.address) in applied_addrs
        }
        actual_cells = [
            replace(cell, formula=applied_formulas.get(cell.address, cell.formula))
            for cell in cells
        ]

    replace_records_for_sheet(workbook_key, name, final_records)
    return name, actual_cells


def reconcile(
    ctx: Any,
    doc: Any,
    sheet: Any = None,
) -> None:
    """UI thread only. Flag-on / doc-open / save-path attach: repair sheets in one locked undo unit."""
    if doc is None or _RUNTIME.repairing:
        return
    state = WorkbookState.for_doc(doc)
    if state is None:
        return
    workbook_key = state.key
    load_geometric_registry_for_doc(doc, workbook_key)
    _RUNTIME.repairing = True
    repaired_sheets: dict[str, list[GeometricCell]] = {}
    try:
        with UndoLock(doc, hide=True):
            sheet_list = _iter_sheets(doc) if sheet is None else [sheet]
            for one_sheet in sheet_list:
                ensure_sheet_modify_listener(ctx, doc, one_sheet)
                repaired = _repair_one_sheet(ctx, doc, one_sheet, workbook_key)
                if repaired is not None:
                    name, cells = repaired
                    repaired_sheets[name] = cells
            save_geometric_registry_for_doc(doc, workbook_key)
        _rebuild_strip_safe_from_doc(ctx, doc, workbook_key, known_sheets=repaired_sheets)
    finally:
        _RUNTIME.repairing = False


def reconcile_geometric_sheet(ctx: Any, doc: Any, sheet: Any) -> None:
    """Save-path attach for one sheet. Neighbors on this sheet may retarget."""
    reconcile(ctx, doc, sheet=sheet)


def after_py_cell_save(doc: Any, cell: Any) -> None:
    """Primary attach path: Monaco / native Save is already outside recalc."""
    if not geometric_flag_enabled() or doc is None:
        return
    ctx = uno_read(get_ctx, None)
    sheet = _sheet_of_cell(cell, doc)
    if sheet is None:
        return
    reconcile_geometric_sheet(ctx, doc, sheet)


def maybe_geometric_on_document_open(ctx: Any, doc: Any) -> None:
    """Load the geometric UDProp on open.

    With the flag on, reconcile every sheet; with it off, still rebuild the strip-safe index so the
    eval strip works for cells that are already attached.
    """
    if doc is None or not uno_read(lambda: doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"), False):
        return
    if geometric_flag_enabled():
        reconcile(ctx, doc)
    else:
        state = WorkbookState.for_doc(doc)
        if state is None:
            return
        workbook_key = state.key
        load_geometric_registry_for_doc(doc, workbook_key)
        _rebuild_strip_safe_from_doc(ctx, doc, workbook_key)


def ensure_geometric_strip_index_for_eval(cell: CellContext) -> None:
    """UI-thread only: rebuild the strip-safe index (``_RUNTIME.strip_safe``) from UDProp before packing ``data``."""
    if not cell.on_main or cell.doc is None or cell.state is None:
        return
    workbook_key = cell.state.key
    if geometric_flag_enabled() and any(key.workbook_key == workbook_key for key in _RUNTIME.strip_safe):
        return
    load_geometric_registry_for_doc(cell.doc, workbook_key)
    with _RUNTIME.lock:
        has_records = any(key[0] == workbook_key for key in _RUNTIME.records)
    if not has_records:
        replace_geometric_strip_safe(workbook_key, frozenset())
        return
    _rebuild_strip_safe_from_doc(cell.ctx, cell.doc, workbook_key)


def _on_geometric_config_changed(**kwargs: Any) -> None:
    """Flag-on walks all sheets. Flag-off leaves refs and the map."""
    now = geometric_flag_enabled()
    with _RUNTIME.lock:
        was = _RUNTIME.last_flag
        _RUNTIME.last_flag = now
    if not now or was is not False:
        return
    ctx = kwargs.get("ctx")
    if ctx is None:
        return
    doc = focused_calc_document(ctx)
    if doc is None:
        return
    reconcile(ctx, doc)


def install_geometric_recalc() -> None:
    """Subscribe to Settings so flag-on can attach. Idempotent."""
    with _RUNTIME.lock:
        # None means the listener is not installed (reset() clears it);
        # a bool, including False, means it is already installed.
        if _RUNTIME.last_flag is not None:
            return
        _RUNTIME.last_flag = geometric_flag_enabled()
    get_event_bus().subscribe("config:changed", _on_geometric_config_changed)
