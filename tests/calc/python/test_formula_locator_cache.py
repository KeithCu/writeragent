# WriterAgent - Tests for formula locator and array-formula origin detection
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from plugin.calc.calc_utils import CELL_FLAG_FORMULA
from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.python.formula_locator_cache import (
    FormulaOrigin,
    is_matching_py_formula,
    iter_range_formula_texts,
    locate_formula_origins,
)
from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import CalcDocStub, CalcSheetStub, DisposedException


def _ctx_with_doc(doc: CalcDocStub):
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = doc
    smgr = MagicMock()
    smgr.createInstanceWithContext.return_value = desktop
    return SimpleNamespace(ServiceManager=smgr)


def _coords(origins: list[FormulaOrigin]) -> list[tuple[str, int, int]]:
    return [(o.sheet_name, o.row, o.col) for o in origins]


def test_is_matching_py_formula_variants():
    doc = CalcDocStub()
    matches = partial(is_matching_py_formula, sheet=doc.getSheets().getByIndex(0), doc=doc)
    assert matches('=PY("plt.plot([1, 2])")', "plt.plot([1, 2])")
    assert matches('=PYTHON("x = ""hello""")', 'x = "hello"')
    assert matches('=PYTHON("x = ""hello""", A1:B10)', 'x = "hello"')
    assert matches(
        '=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY("plt.figure(); plt.show()")',
        "plt.figure(); plt.show()",
    )
    assert matches(
        '=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY("import matplotlib.pyplot as plt\nplt.show()")',
        "import matplotlib.pyplot as plt\nplt.show()",
    )
    assert matches(
        '=ORG.COLLABORAOFFICE.SHEET.ADDIN.PYTHONCOMPUTEFUNCTIONS.GETPY("result = 1")',
        "result = 1",
    )
    assert matches('{=PY("result = 1")}', "result = 1")
    assert not matches('=SUM(A1:A10)', "plt.plot()")
    assert not matches('', "plt.plot()")
    assert not matches('=PY("plt.plot([1, 2])")', "")
    # Shared 30-char prefix must not match a different script.
    code_a = "plt.figure(); plt.plot([1, 2, 3]); plt.title('Sales')"
    code_b = "plt.figure(); plt.plot([1, 2, 3]); plt.title('Costs')"
    assert code_a[:30] == code_b[:30]
    assert not matches(f'=PY("{code_a}")', code_b)
    # Tail after call, tail inside call, and heads not in _PY_CALLS do not match.
    assert not matches('=PY("x")+1', "x")
    assert not matches('=PY("x"+1)', "x")
    assert not matches('=GETPY("x")', "x")
    assert not matches('=ORG.EXTENSION.OTHER.FOO.PY("x")', "x")
    long_code = "result = '" + "a" * 1500 + "'"
    assert matches(PyFormula.compose(long_code, []), long_code)


def test_locate_formula_origins_secondary_sheet_when_active_sheet_differs():
    """Formula cell on secondary sheet (viz) is located even when controller active sheet is analysis."""
    sheet_analysis = CalcSheetStub("analysis")
    sheet_viz = CalcSheetStub("viz")
    doc = CalcDocStub(sheets=[sheet_analysis, sheet_viz], url="file:///test_demo.ods", active_sheet="analysis")

    code = "import matplotlib.pyplot as plt; plt.plot([1, 2, 3]); plt.plot([3, 2, 1])"
    # Formula is on viz sheet at B2 (col=1, row=1)
    sheet_viz.getCellByPosition(1, 1).setFormula(
        f'=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PYTHON("{code}")'
    )

    origins = locate_formula_origins(doc, code)
    assert _coords(origins) == [("viz", 1, 1)]


def test_untitled_docs_locate_independently():
    """Empty getURL() must not collide; each doc locates formulas independently."""
    code = "plt.plot([1])"
    doc1 = CalcDocStub(url="", props={"RuntimeUID": "uid-untitled-1"})
    doc2 = CalcDocStub(url="", props={"RuntimeUID": "uid-untitled-2"})

    doc1.getSheets().getByIndex(0).getCellByPosition(0, 0).setFormula(f'=PY("{code}")')
    doc2.getSheets().getByIndex(0).getCellByPosition(5, 5).setFormula(f'=PY("{code}")')

    assert _coords(locate_formula_origins(doc1, code)) == [("Sheet1", 0, 0)]
    assert _coords(locate_formula_origins(doc2, code)) == [("Sheet1", 5, 5)]


@pytest.mark.parametrize(
    ("positions", "url"),
    [
        pytest.param([(0, 0), (0, 5)], "file:///dup.ods", id="gapped"),
        pytest.param([(0, 0), (0, 1), (0, 2)], "file:///filldown.ods", id="fill-down"),
    ],
)
def test_locate_duplicate_py_formulas_returns_every_origin(positions, url):
    """Duplicate cells with the same code are all returned so each can keep its own spill."""
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet], url=url)
    code = "result = [1, 2]"
    for col, row in positions:
        sheet.getCellByPosition(col, row).setFormula(f'=PY("{code}")')
    assert _coords(locate_formula_origins(doc, code)) == [("Sheet1", row, col) for col, row in positions]


def test_locate_reads_only_the_top_of_a_filled_down_column(monkeypatch: pytest.MonkeyPatch):
    """Each cell of the column looks for itself, so reading the whole column each time is quadratic."""
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet], url="file:///long.ods")
    for row in range(400):
        sheet.getCellByPosition(1, row).setFormula(f'=PY("data*2";A{row + 1})')
    sheet.getCellByPosition(1, 300).setFormula('=PY("data*3";A301)')

    checked = []
    real = is_matching_py_formula

    def counting(formula, *args, **kwargs):
        checked.append(formula)
        return real(formula, *args, **kwargs)

    monkeypatch.setattr("plugin.calc.python.formula_locator_cache.is_matching_py_formula", counting)
    origins = locate_formula_origins(doc, "data*2", limit=2)
    assert len(origins) == 2
    assert len(checked) == 2
    # A formula that stands only once is still found below the first rows.
    located = locate_formula_origins(doc, "data*3")
    assert _coords(located) == [("Sheet1", 300, 1)]


def test_locate_array_formula_returns_single_top_left_origin():
    """A multi-cell array formula spanning A1:B2 returns one origin at top-left (0, 0)."""
    code = "result = [[1, 2], [3, 4]]"
    formula = f'=PY("{code}")'

    class _Cursor:
        def collapseToCurrentArray(self):
            pass

        def getRangeAddress(self):
            return SimpleNamespace(StartColumn=0, StartRow=0, EndColumn=1, EndRow=1)

    class _ArrayRange:
        def getArrayFormula(self) -> str:
            return formula

        def getRangeAddress(self):
            return SimpleNamespace(StartColumn=0, StartRow=0, EndColumn=1, EndRow=1)

        def getFormulaArray(self):
            return (
                (formula, formula),
                (formula, formula),
            )

    class _ArraySheet:
        def getName(self):
            return "Sheet1"

        def createCursorByRange(self, _rng):
            return _Cursor()

        def getCellRangeByPosition(self, c1, r1, c2, r2):
            return _ArrayRange()

        def getCellByPosition(self, col, row):
            cell = MagicMock()
            cell.getFormula.return_value = formula
            return cell

        def queryContentCells(self, _flags):
            return SimpleNamespace(
                getCount=lambda: 1,
                getByIndex=lambda _i: _ArrayRange(),
            )

    doc = MagicMock()
    doc.getSheets.return_value = SimpleNamespace(
        getCount=lambda: 1,
        getByIndex=lambda _i: _ArraySheet(),
    )

    origins = locate_formula_origins(doc, code)
    assert len(origins) == 1
    assert (origins[0].row, origins[0].col) == (0, 0)


def test_locate_uses_get_formula_array_and_skips_per_cell_get_formula():
    """Locate calls getFormulaArray once per range and avoids per-cell getFormula calls."""
    code = "result = 42"
    formula = f'=PY("{code}")'
    get_formula_array_calls = 0
    get_formula_calls = 0

    class _TrackingCell:
        def __init__(self, c, r):
            self.col = c
            self.row = r

        def getFormula(self):
            nonlocal get_formula_calls
            get_formula_calls += 1
            return formula if (self.col == 1 and self.row == 1) else ""

    class _TrackingRange:
        def getRangeAddress(self):
            return SimpleNamespace(StartColumn=0, StartRow=0, EndColumn=2, EndRow=2)

        def getFormulaArray(self):
            nonlocal get_formula_array_calls
            get_formula_array_calls += 1
            # 3x3 grid, only (1, 1) matches
            return (
                ("", "", ""),
                ("", formula, ""),
                ("", "", ""),
            )

    class _TrackingSheet:
        def getName(self):
            return "Sheet1"

        def createCursorByRange(self, _rng):
            cursor = MagicMock()
            # Ordinary cell collapses to itself
            cursor.getRangeAddress.return_value = SimpleNamespace(
                StartColumn=1, StartRow=1, EndColumn=1, EndRow=1
            )
            return cursor

        def getCellRangeByPosition(self, c1, r1, c2, r2):
            return _TrackingRange()

        def getCellByPosition(self, col, row):
            return _TrackingCell(col, row)

        def queryContentCells(self, _flags):
            return SimpleNamespace(
                getCount=lambda: 1,
                getByIndex=lambda _i: _TrackingRange(),
            )

    doc = MagicMock()
    doc.getSheets.return_value = SimpleNamespace(
        getCount=lambda: 1,
        getByIndex=lambda _i: _TrackingSheet(),
    )

    origins = locate_formula_origins(doc, code)
    assert len(origins) == 1
    assert (origins[0].row, origins[0].col) == (1, 1)
    assert get_formula_array_calls == 1
    assert get_formula_calls == 0


def test_locate_formula_with_unquoted_code_ref():
    sheet = CalcSheetStub("Sheet1")
    sheet.getCellByPosition(0, 0).setString("result = 1")
    sheet.getCellByPosition(1, 0).setFormula("=PY($A$1)")
    doc = CalcDocStub(sheets=[sheet], url="file:///test_ref.ods")

    origins = locate_formula_origins(doc, "result = 1")
    assert _coords(origins) == [("Sheet1", 0, 1)]


def test_locate_formula_with_unquoted_code_ref_duplicate_returns_both():
    sheet = CalcSheetStub("Sheet1")
    sheet.getCellByPosition(0, 0).setString("result = 1")
    sheet.getCellByPosition(1, 0).setFormula("=PY($A$1)")
    sheet.getCellByPosition(2, 0).setFormula("=PY($A$1)")
    doc = CalcDocStub(sheets=[sheet], url="file:///test_ref_dup.ods")

    assert _coords(locate_formula_origins(doc, "result = 1")) == [("Sheet1", 0, 1), ("Sheet1", 0, 2)]


def test_locate_formula_with_unquoted_code_ref_missing_sheet_is_empty():
    sheet = CalcSheetStub("Sheet1")
    sheet.getCellByPosition(0, 0).setString("result = 1")
    sheet.getCellByPosition(1, 0).setFormula("=PY(NoSuchSheet.$A$1)")
    doc = CalcDocStub(sheets=[sheet], url="file:///test_ref_missing.ods")

    assert locate_formula_origins(doc, "result = 1") == []


def test_code_ref_on_disposed_sheet_raises_instead_of_not_matching():
    sheet = MagicMock()
    sheet.getCellByPosition.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        is_matching_py_formula("=PY($A$1)", "result = 1", sheet=sheet, doc=MagicMock())


def test_locate_formula_quoted_still_works():
    sheet = CalcSheetStub("Sheet1")
    sheet.getCellByPosition(0, 0).setString("result = 1")
    sheet.getCellByPosition(1, 0).setFormula('=PY("result = 1")')
    doc = CalcDocStub(sheets=[sheet], url="file:///test_quoted.ods")

    origins = locate_formula_origins(doc, "result = 1")
    assert _coords(origins) == [("Sheet1", 0, 1)]


def test_iter_range_formula_texts():
    doc = CalcDocStub(data=(("=A1+1", "=A2+2"), ("=B1+1", "=B2+2")))
    sheet = doc.getSheets().getByIndex(0)
    ranges = sheet.queryContentCells(CELL_FLAG_FORMULA)
    cell_range = ranges.getByIndex(0)
    items = list(iter_range_formula_texts(sheet, cell_range))
    assert len(items) == 4
    assert items[0] == (0, 0, "=A1+1")
    assert items[1] == (0, 1, "=A2+2")
    assert items[2] == (1, 0, "=B1+1")
    assert items[3] == (1, 1, "=B2+2")


def test_iter_range_formula_texts_reads_get_formula_array():
    class _Range:
        def getRangeAddress(self):
            return SimpleNamespace(StartColumn=0, StartRow=0, EndColumn=1, EndRow=0)

        def getFormulaArray(self):
            return (("=A1+1", "=A2+2"),)

    class _Sheet:
        def getCellByPosition(self, col, row):
            raise AssertionError("per-cell getFormula() must not run when getFormulaArray works")

    assert list(iter_range_formula_texts(_Sheet(), _Range())) == [(0, 0, "=A1+1"), (0, 1, "=A2+2")]


def test_locate_formula_origins_finds_on_secondary_sheet() -> None:
    """locate_formula_origins locates formula cell on non-active sheet."""

    sheet1 = CalcSheetStub("Overview")
    sheet2 = CalcSheetStub("Viz_Gallery")
    doc = CalcDocStub(sheets=[sheet1, sheet2], active_sheet="Overview")

    code = "plt.plot([10, 20])"
    formula_cell = sheet2.getCellByPosition(3, 6)
    formula_cell.setFormula(f'=PY("{code}")')

    origins = locate_formula_origins(doc, code)
    assert len(origins) == 1
    origin = origins[0]
    assert origin.sheet is sheet2
    assert origin.cell == formula_cell
    assert (origin.sheet_name, origin.row, origin.col) == ("Viz_Gallery", 6, 3)
