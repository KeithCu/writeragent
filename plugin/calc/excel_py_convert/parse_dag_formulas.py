# SPDX-License-Identifier: GPL-3.0-or-later
"""Scan a workbook for DAG-style ``=PY`` / ``=PYTHON`` formulas (stdlib ZipFile)."""

from __future__ import annotations

import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET  # nosemgrep: use-defused-xml  # local .xlsx ZIP parts

from plugin.calc.excel_py_convert.models import DagFormulaItem
from plugin.calc.excel_py_convert.ooxml_util import (
    find_all,
    find_child,
    workbook_sheets,
)
from plugin.calc.excel_py_convert.parse_excel_ooxml import (
    shared_formula_map,
    expand_shared,
    shift_xlws_py_dep,
)
from plugin.calc.python.formula_edit import PyFormula


def _shift_py_formula_args(body: str, rows: int, cols: int) -> str | None:
    """Shift a =PY/=PYTHON master's data arguments by (rows, cols) for the DAG scan."""
    parts = PyFormula.parse(body)
    if parts is None:
        return None
    shifted_args: list[str] = []
    for arg in parts.data_args():
        s_arg = shift_xlws_py_dep(arg, rows, cols) if arg else arg
        if s_arg is None:
            return None
        shifted_args.append(s_arg)
    return parts.render(parts.code, data_args=shifted_args)


def _sheet_formulas(ws_root: ET.Element) -> dict[str, str]:
    """Map A1 → formula text with a leading ``=``, shared formulas expanded; cells without a formula are left out."""
    masters = shared_formula_map(ws_root)
    out: dict[str, str] = {}
    for c in find_all(ws_root, "c"):
        a1 = (c.attrib.get("r") or "").replace("$", "").upper()
        f = find_child(c, "f")
        if not a1 or f is None:
            continue
        # ElementTree already decodes entities; a second unescape corrupts Python with a literal &lt;.
        formula = "".join(f.itertext()).strip()
        si = f.attrib.get("si") or ""
        if (f.attrib.get("t") or "") == "shared" and not formula and si in masters:
            formula = expand_shared(masters[si], a1, shift_other=_shift_py_formula_args) or ""
        if formula:
            out[a1] = formula if formula.startswith("=") else "=" + formula
    return out


def iter_dag_py_formulas_xlsx(path: str | Path) -> list[DagFormulaItem]:
    """Return ``DagFormulaItem(sheet_title, cell, formula)`` for PY/PYTHON cells in an ``.xlsx``."""
    out: list[DagFormulaItem] = []
    with zipfile.ZipFile(Path(path), "r") as zf:
        for sh in workbook_sheets(zf):
            if not sh.part_name:
                continue
            try:
                ws_root = ET.fromstring(zf.read(sh.part_name))
            except KeyError:
                continue
            for a1, formula in _sheet_formulas(ws_root).items():
                if PyFormula.parse(formula) is not None:
                    out.append(DagFormulaItem(sh.title, a1, formula))
    return out
