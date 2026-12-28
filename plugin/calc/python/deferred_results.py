# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Write a =PY() result beside its cell when the call could not tell which cell it was for.

Calc never tells an add-in which cell is calling. A call whose code is in one cell is matched by that
code (``function.build_cell_context``). A call whose code is in several cells (a filled-down column, a
copied sheet), or one that runs off the UI thread, stores its result here instead. Once the
recalculation is over, ``_settle`` gives each cell the result made from the data its own arguments
hold now. Reading those arguments during the recalculation would interpret cells that may depend on
the cell being calculated, which gives them Err:522.
"""

from __future__ import annotations

from collections import Counter
from functools import partial
import hashlib
import logging
import marshal
import math
import re
from typing import Any, Iterator, NamedTuple

from plugin.calc.address_utils import split_sheet_prefix
from plugin.calc.calc_addin_data import split_python_addin_data_args
from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.python.formula_locator_cache import FormulaOrigin, formula_origins_at, locate_formula_origins
from plugin.calc.python.image_egress import clear_image_results_on_sheet, image_egress_cells, refresh_formula_images, set_image_cell_annotation
from plugin.calc.python.spill import adopt_copied_spills, write_spill_after_recalc
from plugin.calc.python.workbook_state import SETTLE_DELAY_SEC, WorkbookState
from plugin.framework.errors import uno_read
from plugin.framework.queue_executor import main

log = logging.getLogger(__name__)

_NUMBER_RE = re.compile(r"-?\d+(\.\d*)?(E[+-]?\d+)?", re.IGNORECASE)
_STRING_RE = re.compile(r'"(?:[^"]|"")*"')
# A named range whose content is one absolute area; a relative one moves with the cell that uses it.
_ABSOLUTE_AREA_RE = re.compile(r"[^;~]+\.\$[A-Z]+\$\d+(:\$[A-Z]+\$\d+)?")
# Notes on a plot cell whose image was withheld. These stay untranslated.
_UNREADABLE_ARGUMENT = "argument is not a plain cell, range, or name"
_PRECISION_AS_SHOWN = "Precision as shown is on"

ArgsKey = tuple[bytes, ...]


class DeferredResult(NamedTuple):
    """One finished call: its arguments' digests, the value its cell shows, and what goes beside the cell."""

    args: ArgsKey
    shown: float | str | None  # None: an error
    grid: list[list[Any]] | None  # [] clears the old spill, None leaves spills alone
    images: list[dict[str, Any]]
    withheld: str = ""  # reason the plot was withheld; empty when the images were kept


def _arg_digest(arg: Any) -> bytes:
    """Digest of one argument as Calc passes it, or as ``getDataArray`` returns the same cells."""
    rows = arg if isinstance(arg, tuple) else ((arg,),)
    if rows == (("",),):
        # A single empty cell reaches an add-in as 0.0 and getDataArray as "" (ScInterpreter::ScExternal).
        rows = ((0.0,),)
    # marshal version 2 has no references or interned marks, so equal values give equal bytes.
    # hash() is no substitute: hash(-1.0) == hash(-2.0).
    return hashlib.sha256(marshal.dumps(rows, 2)).digest()


def queue_result(ctx: Any, doc: Any, code: str, data: Any, shown: Any, grid: list[list[Any]] | None, images: list[dict[str, Any]]) -> None:
    """Keep a finished call's result until the recalculation is over. Makes no UNO call on *doc* here off the UI thread.

    *shown* is the number or text the cell shows; a number that is not finite shows as an error.
    """
    args = tuple(map(_arg_digest, split_python_addin_data_args(data)))
    if isinstance(shown, float) and not math.isfinite(shown):
        shown = None
    result = DeferredResult(args, shown, grid, images)

    def _store() -> None:
        # The UI thread is the only place the state may be created, and an off-main call may be
        # the first for its document.
        state = WorkbookState.for_doc(doc)
        if state is None:
            return
        state.deferred_results.setdefault(code, []).append(result)
        state.debounce.schedule(f"code:{code}", SETTLE_DELAY_SEC, partial(_settle, ctx, doc, state, code))

    if main.is_current():
        _store()
    else:
        main.post(_store)


class _ArgReader:
    """Digests of candidate cells' arguments, each range read once per settle."""

    def __init__(self, doc: Any) -> None:
        self.doc: Any = doc
        self.digests: dict[tuple[str, str], bytes | None] = {}

    def _values(self, sheet: Any, token: str) -> Any:
        if not token:
            return None
        if _NUMBER_RE.fullmatch(token):
            return float(token)
        if _STRING_RE.fullmatch(token):
            return token[1:-1].replace('""', '"')
        prefix, address = split_sheet_prefix(token)
        if prefix is not None:
            sheet = self.doc.getSheets().getByName(prefix)
        for names in (sheet.NamedRanges, self.doc.NamedRanges):
            if names.hasByName(address):
                content = names.getByName(address).getContent()
                if not _ABSOLUTE_AREA_RE.fullmatch(content):
                    raise ValueError(f"{address} is not one absolute area")
                return self._values(sheet, content)
        return sheet.getCellRangeByName(address).getDataArray()

    def key(self, origin: FormulaOrigin) -> ArgsKey | None:
        """The digests of *origin*'s arguments, or None when one is an expression this cannot read."""
        parsed = PyFormula.parse(origin.cell.getFormula())
        digests: list[bytes] = []
        for token in parsed.data_args() if parsed is not None else []:
            cache_key = (origin.sheet_name, token)
            if cache_key not in self.digests:
                self.digests[cache_key] = uno_read(lambda: _arg_digest(self._values(origin.sheet, token)), None)
            digest = self.digests[cache_key]
            if digest is None:
                return None
            digests.append(digest)
        return tuple(digests)


def results_for_cells(doc: Any, origins: list[FormulaOrigin], results: list[DeferredResult]) -> Iterator[tuple[FormulaOrigin, DeferredResult]]:
    """Pair each cell with the call that calculated it; a readable cell that was not recalculated is left out.

    The call has the cell's data and returned the value the cell shows, so two cells with random code
    and the same data each keep their own draw when the corner differs. Calls with the same data and
    the same corner are handed out one per cell, newest first, because random code can give each a
    different tail; which of those cells made which call cannot be known.
    A cell with an argument that cannot be read is paired by the shown value alone, and only when no
    cell of this code can be read and it is the one cell showing that value; otherwise its old output
    is cleared, never left beside a new value.
    An unreadable cell showing a batch's value is cleared whether or not it ran.
    """
    # Precision as shown rounds arguments and results, so neither can be compared.
    rounds = bool(doc.getPropertyValue("CalcAsShown"))
    if rounds:
        results = [r._replace(args=(), shown=None) for r in results]
    by_call: dict[tuple[ArgsKey, float | str | None], list[DeferredResult]] = {}
    for r in results:
        by_call.setdefault((r.args, r.shown), []).append(r)
    by_shown = {r.shown: r for r in results}
    reader = _ArgReader(doc)
    unread: list[tuple[FormulaOrigin, Any]] = []
    for origin in origins:
        cell = origin.cell
        shown = None if rounds or cell.getError() else cell.getDataArray()[0][0]
        args = None if rounds else reader.key(origin)
        if args is None:
            unread.append((origin, shown))
        elif calls := by_call.get((args, shown)):
            yield origin, calls.pop() if len(calls) > 1 else calls[0]
    showing = Counter(shown for _origin, shown in unread)
    reason = _PRECISION_AS_SHOWN if rounds else _UNREADABLE_ARGUMENT
    for origin, shown in unread:
        result = by_shown.get(shown)
        if result is None:
            continue
        if len(unread) < len(origins) or showing[shown] > 1:
            log.debug("=PY() output not placed at %s row %d column %d: %s", origin.sheet_name, origin.row, origin.col, reason)
            result = result._replace(
                grid=None if result.grid is None else [],
                images=[],
                withheld=reason if result.images else "",
            )
        yield origin, result


def _settle(ctx: Any, doc: Any, state: WorkbookState, code: str) -> None:
    """Write the stored results of *code* beside their cells. Runs on the UI thread after the recalculation."""
    results = state.deferred_results.pop(code, None)
    if not results:
        return
    try:
        with_images = image_egress_cells(doc)
        if any(r.grid or r.images for r in results) or state.may_have_spill(code):
            origins = locate_formula_origins(doc, code)
            adopt_copied_spills(ctx, doc, state, code, origins)
        else:
            # Scalars, and no old spill of this code: only cells with an old plot need a look, not the whole column.
            origins = formula_origins_at(doc, code, with_images)
        for origin, result in results_for_cells(doc, origins, results):
            if result.grid is not None:
                write_spill_after_recalc(ctx, doc, state, origin, code, result.grid)
            if result.images:
                failed = refresh_formula_images(doc, origin, result.images)
                if failed is not None:
                    set_image_cell_annotation(doc, origin, str(failed))
            elif (origin.sheet_name, origin.row, origin.col) in with_images:
                clear_image_results_on_sheet(doc, origin)
            # The clear above removes the cell's old note, so a withheld plot's reason is written after it.
            if result.withheld:
                set_image_cell_annotation(doc, origin, f"plot not placed: {result.withheld}")
    except Exception:
        log.exception("Could not write the output of =PY() cells with the same code")
