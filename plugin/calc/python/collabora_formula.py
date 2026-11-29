# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""LibrePy / WriterAgent read-compat for Collabora Online ``=PY()`` files.

## Why this module exists (talking point for Collabora)

Calc does **not** store the display name ``=PY(...)``. It stores the add-in's
**OriginalName**: ``ServiceName.MethodName`` (see Core ``sc/source/core/tool/addincol.cxx``,
``pExactHashMap``). Typing ``=PY()`` looks up DisplayName; loading a file looks up
that exact token.

| Product | UNO service | IDL methods | Typical stored formula |
|---------|-------------|-------------|------------------------|
| LibrePy / WriterAgent | ``org.extension.writeragent.PythonFunction`` | ``py`` / ``python`` | ``ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY(...)`` |
| Collabora scaddins pythoncompute | ``org.collaboraoffice.sheet.addin.PythonComputeFunctions`` | ``getPy`` / ``getPython`` | ``ORG.COLLABORAOFFICE.SHEET.ADDIN.PYTHONCOMPUTEFUNCTIONS.GETPY(...)`` |

A file saved in Collabora Online / Collabora Office with the C++ AddIn therefore
``#NAME?`` under LibrePy: our add-in is a different OriginalName.

We do **not** register Collabora's UNO package from the OXT (that would put a
second function in the Function Wizard, even if DisplayName were ``GETPY``, and
would collide with Collabora Office Classic if both shipped the same service).
Instead, on document open we rewrite only the **prefix** to ``=PY(`` / ``=PYTHON(``
so the existing writeragent add-in evaluates. Rewritten cells are recalculated
on open, which runs their Python once (same as the Excel-PY apply path).
Arguments are left untouched.

If Collabora later aliases ``ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY`` in
Core, this rewrite becomes unnecessary for Online→desktop; desktop→Online still
needs a Core alias (we keep **writing** writeragent tokens).

``XCompatibilityNames`` returning ``PY`` is for Excel short names, not for mapping
two UNO OriginalNames — do not expect that API to make these files interop.
"""

from __future__ import annotations

import logging
from typing import Any

from plugin.calc.calc_utils import CELL_FLAG_FORMULA
from plugin.calc.python.formula_edit import match_py_alias
from plugin.calc.python.formula_locator_cache import iter_range_formula_texts
from plugin.doc.compound_undo import UndoLock
from plugin.framework.errors import best_effort, reraise_if_disposed
from plugin.framework.thread_guard import guard_uno

log = logging.getLogger(__name__)

# Spellings match_py_alias reports for Collabora's two OriginalNames (GETPY / GETPYTHON).
_COLLABORA_TARGETS = {"getpy": "PY", "getpython": "PYTHON"}


def rewrite_collabora_addin_prefix(formula: str) -> str:
    """If *formula* is a Collabora pythoncompute OriginalName, return ``=PY(`` / ``=PYTHON(``.

    ``GETPY`` → ``PY`` (same display name Collabora uses). ``GETPYTHON`` → ``PYTHON``.
    The prefix (leading whitespace/optional ``{``, ``=``, spacing) is preserved,
    the argument text is copied byte-for-byte. Non-matching formulas are returned unchanged.
    """
    if not isinstance(formula, str):
        return formula
    i = 0
    n = len(formula)
    while i < n and formula[i].isspace():
        i += 1
    if i < n and formula[i] == "{":
        i += 1
        while i < n and formula[i].isspace():
            i += 1
    if i >= n or formula[i] != "=":
        return formula
    i += 1
    while i < n and formula[i].isspace():
        i += 1
    alias_start = i
    matched = match_py_alias(formula[alias_start:], require_equals=False)
    if matched is None:
        return formula
    target = _COLLABORA_TARGETS.get(matched[1])
    if target is None:
        return formula
    # matched[0] is the index just after "(", relative to alias_start. Any whitespace between the name and "(" is dropped.
    return formula[:alias_start] + target + formula[alias_start + matched[0] - 1 :]


def _rewrite_sheet_formulas(sheet: Any) -> int:
    """Rewrite Collabora PY OriginalNames on *sheet*. Returns cells changed."""
    changed = 0
    try:
        formula_cells = sheet.queryContentCells(CELL_FLAG_FORMULA)
        if formula_cells is None:
            return 0
        count = int(formula_cells.getCount())
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("collabora PY rewrite: queryContentCells failed", exc_info=True)
        return 0

    for i in range(count):
        try:
            cell_range = formula_cells.getByIndex(i)
            for row, col, text in iter_range_formula_texts(sheet, cell_range, skip_cell_errors=True):
                new = rewrite_collabora_addin_prefix(text)
                if new == text:
                    continue
                try:
                    sheet.getCellByPosition(col, row).setFormula(new)
                    changed += 1
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("collabora PY rewrite: setFormula failed", exc_info=True)
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("collabora PY rewrite: formula range scan failed", exc_info=True)
    return changed


def maybe_rewrite_collabora_py_formulas(doc: Any) -> int:
    """In-place prefix rewrite so Collabora-saved ``=PY()`` cells run under LibrePy.

    Called from ``workbook_lifecycle``'s ``OnLoadFinished`` handler, the one
    ``GlobalEventBroadcaster`` listener. Returns the number of cells rewritten.

    After ``setFormula``, Calc usually marks the document modified. Snapshot
    ``isModified`` before the rewrite and write that flag back: a clean file
    stays clean, and a file the user had already edited stays dirty. **Save**
    still persists writeragent tokens (Collabora Online would then need a
    writeragent alias to evaluate those files).
    """
    if doc is None:
        return 0
    if not doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
        return 0

    doc = guard_uno(doc)
    # setFormula flips the dirty flag itself. Restore the value from before
    # the scan so a user edit stays dirty. setModified(False) after the
    # rewrite clears that flag.
    was_modified: bool | None = None
    try:
        was_modified = bool(doc.isModified())
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("collabora PY rewrite: isModified failed", exc_info=True)
    changed = 0
    # Scan failures propagate; the OnLoadFinished handler in workbook_lifecycle.py logs them.
    doc.lockControllers()
    try:
        # UndoLock(hide=True) hides the rewrite inside the existing undo action (or locks an empty stack), so opening the file adds no undo step.
        with UndoLock(doc, hide=True):
            sheets = doc.getSheets()
            for i in range(int(sheets.getCount())):
                changed += _rewrite_sheet_formulas(sheets.getByIndex(i))
    finally:
        try:
            doc.unlockControllers()
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("collabora PY rewrite: unlockControllers failed", exc_info=True)
        if changed:
            log.info("collabora PY rewrite: updated %s formula cell(s) to writeragent PY", changed)
            best_effort(lambda: doc.calculateAll(), "calculateAll after Collabora PY rewrite")
            if was_modified is not None:
                best_effort(lambda: doc.setModified(was_modified), "collabora PY rewrite: setModified restore failed")
    return changed
