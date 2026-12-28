# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests: =PY() cells with the same code each keep their own spill and plot."""

from __future__ import annotations

import threading
import time
from typing import Any

import unohelper
from com.sun.star.awt import XCallback

from plugin.calc.python.image_egress import _read_plot_tag
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.harness.uno_profile_config import repo_venv_in_profile

_SPILL_CODE = "result = [[data, data*10]]"
_CORNER_CODE = 'result = [[""h"", (0.0 if data.values[0][0] is None else float(data.values[0][0])) * 10 + 1]]'
_PLOT_CODE = "plt.figure(); plt.plot([float(data)])"


def _poll_formula(cell: Any, pred: Any, timeout: float = 15.0) -> None:
    """Wait until *pred* holds, reading the formula cell so a hidden sheet and posted work run."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = (cell.getFormula(), cell.getValue(), cell.getString(), cell.getError())
        if pred(cell):
            return
    raise AssertionError(f"formula cell did not settle: {last}")


def _on_ui(ctx: Any, fn: Any) -> None:
    done = threading.Event()
    err: list[BaseException] = []

    class Callback(unohelper.Base, XCallback):
        def notify(self, _data: Any) -> None:
            try:
                fn()
            except BaseException as exc:
                err.append(exc)
            finally:
                done.set()

    poster = ctx.ServiceManager.createInstanceWithContext("com.sun.star.awt.AsyncCallback", ctx)
    poster.addCallback(Callback(), None)
    assert done.wait(15.0), "AsyncCallback did not fire"
    if err:
        raise err[0]


def _plot_sha(sheet: Any) -> str | None:
    page = sheet.DrawPage
    if page.getCount() != 1:
        return None
    tag = _read_plot_tag(page.getByIndex(0))
    return None if tag is None else tag.sha


def _fill_spill_column(sheet: Any, values: tuple[float, ...]) -> None:
    for row, value in enumerate(values):
        sheet.getCellByPosition(0, row).setValue(value)
        sheet.getCellByPosition(2, row).setFormula(f'=PY("{_SPILL_CODE}";A{row + 1})')


def _assert_spill_column(sheet: Any, values: tuple[float, ...]) -> None:
    for row, value in enumerate(values):
        cell = sheet.getCellByPosition(2, row)
        _poll_formula(cell, lambda c, v=value: c.getValue() == v)
        _poll_formula(cell, lambda _c, r=row, v=value: sheet.getCellByPosition(3, r).getValue() == v * 10)
        assert cell.getValue() == value
        assert sheet.getCellByPosition(3, row).getValue() == value * 10


@native_test
@with_native_doc("calc")
def test_fill_down_spills_every_row_uno(ctx, doc):
    with repo_venv_in_profile():
        sheet = doc.getSheets().getByIndex(0)
        values = (10.0, 20.0, 30.0, 40.0)
        _fill_spill_column(sheet, values)
        _assert_spill_column(sheet, values)


@native_test(nightly=True)
@with_native_doc("calc")
def test_changed_input_updates_its_spill_uno(ctx, doc):
    with repo_venv_in_profile():
        sheet = doc.getSheets().getByIndex(0)
        sheet.getCellByPosition(0, 0).setValue(10)
        sheet.getCellByPosition(2, 0).setFormula(f'=PY("{_SPILL_CODE}";A1)')
        _assert_spill_column(sheet, (10.0,))

        def _edit() -> None:
            sheet.getCellByPosition(0, 0).setValue(7)

        _on_ui(ctx, _edit)
        _assert_spill_column(sheet, (7.0,))

        sheet.getCellByPosition(0, 0).setValue(8)
        _assert_spill_column(sheet, (8.0,))


@native_test(nightly=True)
@with_native_doc("calc")
def test_copied_sheet_spills_update_on_both_sheets_uno(ctx, doc):
    with repo_venv_in_profile():
        sheets = doc.getSheets()
        sheet = sheets.getByIndex(0)
        sheet.getCellByPosition(0, 0).setValue(10)
        sheet.getCellByPosition(2, 0).setFormula(f'=PY("{_SPILL_CODE}";A1)')
        _assert_spill_column(sheet, (10.0,))
        sheets.copyByName(sheet.getName(), "Copy", 1)
        copy = sheets.getByName("Copy")
        sheet.getCellByPosition(0, 0).setValue(7)
        _assert_spill_column(sheet, (7.0,))
        copy.getCellByPosition(0, 0).setValue(5)
        _assert_spill_column(copy, (5.0,))
        assert sheet.getCellByPosition(3, 0).getValue() == 70.0
        doc.calculateAll()
        _assert_spill_column(sheet, (7.0,))
        _assert_spill_column(copy, (5.0,))


@native_test(nightly=True)
@with_native_doc("calc")
def test_copied_sheet_plots_redraw_separately_uno(ctx, doc):
    with repo_venv_in_profile():
        sheets = doc.getSheets()
        sheet = sheets.getByIndex(0)
        sheet.getCellByPosition(0, 0).setValue(1)
        sheet.getCellByPosition(2, 0).setFormula(f'=PY("{_PLOT_CODE}";A1)')
        _poll_formula(sheet.getCellByPosition(2, 0), lambda c: c.getString() == "Image inserted")
        _poll_formula(sheet.getCellByPosition(2, 0), lambda _c: _plot_sha(sheet) is not None)
        first_sha = _plot_sha(sheet)
        sheets.copyByName(sheet.getName(), "CopyPlot", 1)
        copy = sheets.getByName("CopyPlot")
        sheet.getCellByPosition(0, 0).setValue(2)
        copy.getCellByPosition(0, 0).setValue(3)
        _poll_formula(sheet.getCellByPosition(2, 0), lambda c: c.getString() == "Image inserted")
        _poll_formula(copy.getCellByPosition(2, 0), lambda c: c.getString() == "Image inserted")
        _poll_formula(sheet.getCellByPosition(2, 0), lambda _c: _plot_sha(sheet) not in (None, first_sha))
        _poll_formula(copy.getCellByPosition(2, 0), lambda _c: _plot_sha(copy) not in (None, first_sha))
        sha1 = _plot_sha(sheet)
        sha2 = _plot_sha(copy)
        assert sheet.DrawPage.getCount() == 1
        assert copy.DrawPage.getCount() == 1
        assert sha1 is not None and sha2 is not None
        assert sha1 != sha2


@native_test(nightly=True)
@with_native_doc("calc")
def test_row_insert_and_delete_in_filled_column_uno(ctx, doc):
    with repo_venv_in_profile():
        sheet = doc.getSheets().getByIndex(0)
        _fill_spill_column(sheet, (10.0, 20.0, 30.0))
        _assert_spill_column(sheet, (10.0, 20.0, 30.0))

        sheet.getRows().insertByIndex(1, 1)
        sheet.getCellByPosition(0, 1).setValue(15)
        sheet.getCellByPosition(2, 1).setFormula(f'=PY("{_SPILL_CODE}";A2)')
        _assert_spill_column(sheet, (10.0, 15.0, 20.0, 30.0))

        sheet.getRows().removeByIndex(1, 1)
        _assert_spill_column(sheet, (10.0, 20.0, 30.0))


@native_test(nightly=True)
@with_native_doc("calc")
def test_same_corner_different_data_uno(ctx, doc):
    """Filled-down cells that all show the same corner still spill from their own arguments."""
    with repo_venv_in_profile():
        sheet = doc.getSheets().getByIndex(0)
        sheet.getCellByPosition(0, 0).setValue(10)
        sheet.getCellByPosition(1, 0).setValue(3)
        sheet.getCellByPosition(0, 1).setValue(20)
        sheet.getCellByPosition(2, 0).setFormula(f'=PY("{_CORNER_CODE}";A1)')
        sheet.getCellByPosition(2, 1).setFormula(f'=PY("{_CORNER_CODE}";A2)')
        sheet.getCellByPosition(2, 2).setFormula(f'=PY("{_CORNER_CODE}";A3)')
        sheet.getCellByPosition(2, 3).setFormula(f'=PY("{_CORNER_CODE}";A1:B1)')
        expected = ((0, 101.0), (1, 201.0), (2, 1.0), (3, 101.0))
        for row, second in expected:
            cell = sheet.getCellByPosition(2, row)
            _poll_formula(cell, lambda c: c.getString() == "h")
            _poll_formula(cell, lambda _c, r=row, v=second: sheet.getCellByPosition(3, r).getValue() == v)
            assert cell.getString() == "h"
            assert sheet.getCellByPosition(3, row).getValue() == second
