# WriterAgent - =PYTHON() return coercion tests

from __future__ import annotations

import logging
import math
import struct
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import plugin.calc.python.addin_values as _addin_values
import plugin.calc.python.image_egress as _image_egress
import plugin.calc.python.function as _function
import plugin.calc.python.spill as _spill
from plugin.calc.calc_utils import EMPTY
from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.python.formula_locator_cache import FormulaOrigin
from plugin.calc.python.function import build_cell_context, finalize_python_return
from plugin.calc.python.image_egress import _DRAW_GRAPHIC_SERVICE, _IMAGE_ANNOTATION_PREFIX, _format_plot_tag
from plugin.calc.python.spill import SpillRecord
from plugin.calc.python.workbook_state import WorkbookState
from plugin.scripting.calc_range import materialize_inputs
from plugin.scripting.payload_codec import is_multi_data
from tests.calc.python.test_venv_image import _AnchoredShape, _DrawPage, _NoteList, _set_tag
from tests.harness.strip_bundle import skip_if_release_build


def _cell(ctx: Any, code: str, doc: Any = None, *, on_main: bool | None = None, data: Any = None):
    from plugin.framework.queue_executor import main

    return build_cell_context(
        ctx, doc, code, on_main=main.is_current() if on_main is None else on_main, data=data
    )


from plugin.tests.testing_utils import CalcDocStub
from tests.calc.python.calc_workbook_test_access import (
    SPILL_REGISTRY,
    ctx_with_doc as _ctx_with_doc,
    reset_calc_workbook_states,
)


@pytest.fixture(autouse=True)
def _assume_pyuno_accepts_returned_any(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub contexts in this module are not PyUNO proxies, so run as on LibreOffice 26.8+."""
    monkeypatch.setattr(_addin_values, "accepts_returned_any", lambda _ctx: True)


def _patch_immediate_debounce(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.calc.python.workbook_state import Debounce

    def _immediate(self: Debounce, key: str, delay: float, fn: Any) -> None:
        fn()

    monkeypatch.setattr(Debounce, "schedule", _immediate)


def test_finalize_python_return_scalar_nan_becomes_error() -> None:
    """Scalar NaN from worker becomes a Calc error (not silent empty)."""
    class _Ctx:
        pass

    val = finalize_python_return(_cell(_Ctx(), "c"), float("nan"))
    assert math.isnan(val)


@pytest.fixture
def _image_egress_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub tempfile, uno, and com.sun.star.awt for image-egress unit tests."""
    import plugin.scripting.payload_codec as payload_codec

    class _TmpFile:
        name = "/tmp/fake.png"

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def write(self, _data):
            return None

    monkeypatch.setattr(payload_codec.tempfile, "NamedTemporaryFile", lambda **kwargs: _TmpFile())
    monkeypatch.setattr("uno.systemPathToFileUrl", lambda path: f"file://{path}")
    monkeypatch.setattr(_image_egress, "Size", lambda w, h: SimpleNamespace(Width=w, Height=h))
    monkeypatch.setattr(_image_egress, "Point", lambda x, y: SimpleNamespace(X=x, Y=y))


def test_insert_image_result_uses_merged_safe_geometry(
    monkeypatch: pytest.MonkeyPatch, _image_egress_env: None
) -> None:
    doc = CalcDocStub(selection="C4")
    shape = MagicMock()
    doc._created["com.sun.star.drawing.GraphicObjectShape"] = shape
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.TableLayout = 0
    cell = sheet.getCellByPosition(2, 3)
    cell.IsMerged = True

    pos = SimpleNamespace(X=111, Y=222)
    size = SimpleNamespace(Width=8000, Height=5000)
    monkeypatch.setattr(_image_egress, "get_cell_geometry", lambda _sheet, _cell: (pos, size))

    _image_egress.insert_image_result_on_sheet({"data": b"abc", "format": "png"}, doc=doc)

    shape.setPosition.assert_called_once_with(pos)
    shape.setSize.assert_any_call(size)
    shape.setPropertyValue.assert_any_call("Anchor", cell)
    shape.setPropertyValue.assert_any_call("ResizeWithCell", True)


def test_insert_image_result_thin_merged_cell_preserves_default_size(
    monkeypatch: pytest.MonkeyPatch, _image_egress_env: None
) -> None:
    """A 1-row thin merged block (e.g. A1:H1 banner) uses DEFAULT_CHART_SIZE and ResizeWithCell=False."""
    doc = CalcDocStub(selection="A1")
    shape = MagicMock()
    doc._created["com.sun.star.drawing.GraphicObjectShape"] = shape
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.TableLayout = 0
    cell = sheet.getCellByPosition(0, 0)
    cell.IsMerged = True

    pos = SimpleNamespace(X=0, Y=0)
    # Thin 1-row banner: wide (20000) but short (1270 HMM / ~12.7 mm)
    size = SimpleNamespace(Width=20000, Height=1270)
    monkeypatch.setattr(_image_egress, "get_cell_geometry", lambda _sheet, _cell: (pos, size))

    _image_egress.insert_image_result_on_sheet({"data": b"abc", "format": "png"}, doc=doc)

    shape.setPosition.assert_called_once_with(SimpleNamespace(X=19990, Y=0))
    shape.setSize.assert_any_call(SimpleNamespace(Width=10000, Height=6000))
    shape.setPropertyValue.assert_any_call("Anchor", cell)
    shape.setPropertyValue.assert_any_call("ResizeWithCell", False)


def test_insert_image_result_targets_formula_cell_sheet_when_another_sheet_active(
    monkeypatch: pytest.MonkeyPatch, _image_egress_env: None
) -> None:
    """Issue #385: When Overview is active, plots for formulas on Viz_Gallery land on Viz_Gallery."""
    from plugin.tests.testing_utils import CalcSheetStub

    sheet_overview = CalcSheetStub("Overview")
    sheet_viz = CalcSheetStub("Viz_Gallery")
    sheet_viz.TableLayout = 0

    doc = CalcDocStub(
        sheets=[sheet_overview, sheet_viz],
        active_sheet="Overview",
        selection="A1:H1",
    )
    shape = MagicMock()
    doc._created["com.sun.star.drawing.GraphicObjectShape"] = shape

    # Formula cell is on Viz_Gallery!D7 (col 3, row 6)
    viz_cell = sheet_viz.getCellByPosition(3, 6)
    code_str = "plt.figure(); plt.plot([1, 2, 3]); plt.title('Sales Trend')"
    viz_cell.setFormula(f'=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY("{code_str}")')
    viz_cell.IsMerged = True

    pos = SimpleNamespace(X=5000, Y=3000)
    size = SimpleNamespace(Width=9000, Height=6000)
    monkeypatch.setattr(_image_egress, "get_cell_geometry", lambda _sheet, _cell: (pos, size))

    _image_egress.insert_image_result_on_sheet(
        {"data": b"abc", "format": "png"},
        origin=FormulaOrigin(sheet_viz, viz_cell, "Viz_Gallery", 6, 3),
        doc=doc,
    )

    # Must be added to Viz_Gallery's DrawPage, NOT Overview's DrawPage
    sheet_viz.DrawPage.add.assert_called_once_with(shape)
    sheet_overview.DrawPage.add.assert_not_called()
    shape.setPropertyValue.assert_any_call("Anchor", viz_cell)
    shape.setPropertyValue.assert_any_call("ResizeWithCell", True)
    shape.setSize.assert_any_call(size)


def test_insert_image_result_unmerged_single_cell_default_size(
    monkeypatch: pytest.MonkeyPatch, _image_egress_env: None
) -> None:
    doc = CalcDocStub(selection="C4")
    shape = MagicMock()
    doc._created["com.sun.star.drawing.GraphicObjectShape"] = shape
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.TableLayout = 0
    cell = sheet.getCellByPosition(2, 3)
    cell.IsMerged = False

    pos = SimpleNamespace(X=111, Y=222)
    size = SimpleNamespace(Width=333, Height=444)
    monkeypatch.setattr(_image_egress, "get_cell_geometry", lambda _sheet, _cell: (pos, size))

    _image_egress.insert_image_result_on_sheet({"data": b"abc", "format": "png"}, doc=doc)

    shape.setPosition.assert_called_once_with(SimpleNamespace(X=434, Y=222))
    # For single unmerged cells, default size (10000, 6000) should be applied and not overwritten by cell size
    shape.setSize.assert_any_call(SimpleNamespace(Width=10000, Height=6000))
    shape.setPropertyValue.assert_any_call("Anchor", cell)
    shape.setPropertyValue.assert_any_call("ResizeWithCell", False)


def test_finalize_python_return_triggers_spill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that a list result triggers deferred spilling when not in a matrix selection."""
    doc = CalcDocStub(url="file:///fake.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PYTHON("test_code")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    _patch_immediate_debounce(monkeypatch)
    # Deferred spill posts to the main-thread queue; run immediately in unit tests.
    monkeypatch.setattr(
        "plugin.framework.queue_executor.main.post",
        lambda fn, *a, **k: fn(*a, **k),
    )

    result = [10.0, 20.0]  # 1D list, will be treated as shape (2, 1)
    val = finalize_python_return(_cell(ctx, "test_code", doc), result)

    assert val == 10.0
    # B2 is the formula cell (left alone); spill writes B3 via setDataArray.
    assert sheet.getCellByPosition(1, 2).getValue() == 20.0

    key = ("file:///fake.ods", sheet.getName(), 1, 1)
    assert key in SPILL_REGISTRY
    assert (SPILL_REGISTRY[key].rows, SPILL_REGISTRY[key].cols) == (2, 1)


def test_finalize_python_return_spills_on_secondary_sheet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auto-spill locates the formula cell and spills correctly even when a different sheet is active."""
    from plugin.tests.testing_utils import CalcSheetStub

    sheet1 = CalcSheetStub("Overview")
    sheet2 = CalcSheetStub("Viz_Gallery")
    doc = CalcDocStub(sheets=[sheet1, sheet2], url="file:///multi.ods", active_sheet="Overview", selection="A1")
    sheet2.getCellByPosition(1, 1).setFormula('=PYTHON("secondary_code")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    _patch_immediate_debounce(monkeypatch)
    monkeypatch.setattr(
        "plugin.framework.queue_executor.main.post",
        lambda fn, *a, **k: fn(*a, **k),
    )

    result = [100.0, 200.0]
    val = finalize_python_return(_cell(ctx, "secondary_code", doc), result)

    assert val == 100.0
    assert sheet2.getCellByPosition(1, 2).getValue() == 200.0
    key = ("file:///multi.ods", "Viz_Gallery", 1, 1)
    assert key in SPILL_REGISTRY
    assert (SPILL_REGISTRY[key].rows, SPILL_REGISTRY[key].cols) == (2, 1)


def test_finalize_python_return_matrix_formula_does_not_spill() -> None:
    """No calling document, so there is nothing to spill and a UNO [][]any matrix is returned.

    The multi-cell selection on the stub is not what suppresses spill. A known
    non-matrix formula cell still spills; see test_selection_does_not_suppress_spill.
    """
    doc = CalcDocStub()
    sheet = doc.getSheets().getByName("Sheet1")
    # EndColumn > StartColumn means it is a matrix selection
    doc.CurrentController.Selection = sheet.getCellRangeByPosition(1, 1, 2, 1)
    ctx = _ctx_with_doc(doc)

    result = [[1.0, 2.0], [3.0, 4.0]]
    with patch("uno.Any", side_effect=lambda t, v: (t, v)):
        val = finalize_python_return(_cell(ctx, "test_code_matrix", None), result)

    assert val == ("[][]any", ((1.0, 2.0), (3.0, 4.0)))


def test_spill_collision_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that finalize_python_return returns #SPILL! when a cell in the spill target is occupied."""
    doc = CalcDocStub(url="file:///fake.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PYTHON("test_code_spill_blocked")')
    # Occupied spill target (getType() != EMPTY)
    sheet.getCellByPosition(1, 2).setValue(1.0)
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    val = finalize_python_return(_cell(ctx, "test_code_spill_blocked", doc), [[100], [200]])

    assert val == "#SPILL!"
    key = ("file:///fake.ods", "Sheet1", 1, 1)
    assert SPILL_REGISTRY.get(key) is None


def test_build_cell_context_off_main_skips_uno_and_init_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #402: off main, build_cell_context must not touch UNO; the caller doc is only passed through because its init script is UNO."""
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)

    def boom(_doc: object) -> dict[str, Any]:
        raise AssertionError("must not read document scripts off-main")

    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", boom)

    doc = MagicMock()
    doc.getURL.side_effect = AssertionError("getURL off main")
    for target_doc in (None, doc):
        cell = _cell(MagicMock(), "print('hello')", target_doc, on_main=False)
        assert cell.origin is None and cell.session_id is None and cell.is_matrix is False
        assert cell.init_kwargs == {}
    doc.getURL.assert_not_called()


def test_build_cell_context_sends_the_cached_settings_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """On the UI thread the block is read once per document; off it the cached copy goes with no UNO."""
    doc = MagicMock()
    state = WorkbookState(key="settings-doc")
    reads: list[object] = []

    def read(_ctx: object, read_doc: object) -> dict[str, Any]:
        reads.append(read_doc)
        return {"null_date": [1904, 1, 1]}

    monkeypatch.setattr("plugin.calc.python.doc_settings.read_calc_settings", read)
    monkeypatch.setattr(WorkbookState, "for_doc", classmethod(lambda _cls, _doc: state))
    monkeypatch.setattr(WorkbookState, "known", classmethod(lambda _cls, _doc: state))
    monkeypatch.setattr(_function, "_init_kwargs_for_doc", lambda _doc, *, shared_session: {})
    for on_main in (True, True, False):
        assert _cell(MagicMock(), "result = 1", doc, on_main=on_main).calc_settings == {"null_date": [1904, 1, 1]}
    assert reads == [doc]


def test_finalize_python_return_triggers_spill_2d(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that a 2D result triggers block spills via setDataArray on appropriate ranges."""
    doc = CalcDocStub(url="file:///fake2d.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PYTHON("test_code_2d")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    _patch_immediate_debounce(monkeypatch)
    monkeypatch.setattr(
        "plugin.framework.queue_executor.main.post",
        lambda fn, *a, **k: fn(*a, **k),
    )

    result = [[10.0, 20.0], [30.0, 40.0]]
    val = finalize_python_return(_cell(ctx, "test_code_2d", doc), result)

    assert val == 10.0
    assert sheet.getCellByPosition(2, 1).getValue() == 20.0  # C2
    assert sheet.getCellByPosition(1, 2).getValue() == 30.0  # B3
    assert sheet.getCellByPosition(2, 2).getValue() == 40.0  # C3

    key = ("file:///fake2d.ods", "Sheet1", 1, 1)
    assert key in SPILL_REGISTRY
    assert (SPILL_REGISTRY[key].rows, SPILL_REGISTRY[key].cols) == (2, 2)


def _install_immediate_spill_timer(
    monkeypatch: pytest.MonkeyPatch,
    *,
    on_main_after_start: dict[str, bool] | None = None,
) -> None:
    """Run the 0.1s spill debounce inline; optionally flip on_main when it fires."""
    _patch_immediate_debounce(monkeypatch)

    def _post(fn, *a, **k):
        if on_main_after_start is not None:
            on_main_after_start["value"] = True
        fn(*a, **k)

    monkeypatch.setattr("plugin.framework.queue_executor.main.post", _post)


def test_spilltest_a1_off_main_paints_full_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    """SpillTest!A1 ``=PY("result=[[11,22],[33,44]]")`` must paint 11,22 / 33,44.

    Headed repro (Scrolly): worker returns the full grid, then
    ``PYTHON eval: target_doc=False on_main=False`` / ``returning scalar: 11``
    with zero ``Spill:`` lines. Off-main finalize passes the caller document
    through and deferred-spills the neighbors on the UI thread.
    """
    from plugin.tests.testing_utils import CalcSheetStub

    spilltest_code = "result=[[11,22],[33,44]]"
    sheet = CalcSheetStub("SpillTest")
    doc = CalcDocStub(
        sheets=[sheet],
        url="file:///SpillTest.ods",
        active_sheet="SpillTest",
        selection="A1",
    )
    formula_cell = sheet.getCellByPosition(0, 0)
    formula_cell.setFormula(f'=PY("{spilltest_code}")')
    formula_cell.show_result(11)
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    WorkbookState.for_doc(doc)

    on_main = {"value": False}
    monkeypatch.setattr(
        "plugin.framework.queue_executor.main.is_current",
        lambda: on_main["value"],
    )
    # The front window is never consulted; the caller doc is the only source.
    _install_immediate_spill_timer(monkeypatch, on_main_after_start=on_main)

    with patch("uno.Any", side_effect=lambda t, v: (t, v)):
        val = finalize_python_return(_cell(ctx, spilltest_code, doc), [[11, 22], [33, 44]])

    assert val == ("[][]any", ((11.0, 22.0), (33.0, 44.0)))
    assert sheet.getCellByPosition(1, 0).getValue() == 22  # B1
    assert sheet.getCellByPosition(0, 1).getValue() == 33  # A2
    assert sheet.getCellByPosition(1, 1).getValue() == 44  # B2
    key = ("file:///SpillTest.ods", "SpillTest", 0, 0)
    assert key in SPILL_REGISTRY
    assert (SPILL_REGISTRY[key].rows, SPILL_REGISTRY[key].cols) == (2, 2)


def test_finalize_python_return_spills_off_main_into_caller_doc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off-main finalize with the caller doc defers locate+write to the UI thread.

    Treating it as a matrix formula returned only grid[0][0] (SpillTest
    [[11,22],[33,44]] painted 11) with zero Spill: logs.
    """
    doc = CalcDocStub(url="file:///offmain-spill.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    formula_cell = sheet.getCellByPosition(1, 1)
    formula_cell.setFormula('=PYTHON("off_main_spill")')
    formula_cell.show_result(11)
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    WorkbookState.for_doc(doc)

    on_main = {"value": False}
    monkeypatch.setattr(
        "plugin.framework.queue_executor.main.is_current",
        lambda: on_main["value"],
    )
    _install_immediate_spill_timer(monkeypatch, on_main_after_start=on_main)

    with patch("uno.Any", side_effect=lambda t, v: (t, v)):
        val = finalize_python_return(_cell(ctx, "off_main_spill", doc), [[11, 22], [33, 44]])

    assert val == ("[][]any", ((11.0, 22.0), (33.0, 44.0)))
    assert sheet.getCellByPosition(2, 1).getValue() == 22  # C2
    assert sheet.getCellByPosition(1, 2).getValue() == 33  # B3
    assert sheet.getCellByPosition(2, 2).getValue() == 44  # C3
    key = ("file:///offmain-spill.ods", "Sheet1", 1, 1)
    assert key in SPILL_REGISTRY
    assert (SPILL_REGISTRY[key].rows, SPILL_REGISTRY[key].cols) == (2, 2)


def test_finalize_python_return_spills_dataframe_payload_off_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DataFrame envelopes must spill header+body off-main, not only the first header."""
    doc = CalcDocStub(url="file:///offmain-df.ods", selection="A1")
    sheet = doc.getSheets().getByName("Sheet1")
    formula_cell = sheet.getCellByPosition(0, 0)
    formula_cell.setFormula('=PYTHON("df_spill")')
    formula_cell.show_result("Region")
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    WorkbookState.for_doc(doc)

    on_main = {"value": False}
    monkeypatch.setattr(
        "plugin.framework.queue_executor.main.is_current",
        lambda: on_main["value"],
    )
    _install_immediate_spill_timer(monkeypatch, on_main_after_start=on_main)

    payload = {
        "__wa_payload__": "dataframe",
        "columns": ["Region", "Channel"],
        "data": [["North", "Search"], ["South", "Email"]],
    }
    with patch("uno.Any", side_effect=lambda t, v: (t, v)):
        val = finalize_python_return(_cell(ctx, "df_spill", doc), payload)

    assert val == ("[][]string", (("Region", "Channel"), ("North", "Search"), ("South", "Email")))
    assert sheet.getCellByPosition(1, 0).getString() == "Channel"
    assert sheet.getCellByPosition(0, 1).getString() == "North"
    assert sheet.getCellByPosition(1, 1).getString() == "Search"
    assert sheet.getCellByPosition(0, 2).getString() == "South"
    assert sheet.getCellByPosition(1, 2).getString() == "Email"


def test_finalize_python_return_off_main_no_spill_without_doc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No caller doc: do not guess which book to spill into (front window ignored)."""
    doc = CalcDocStub(url="file:///ambig.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PYTHON("ambig_spill")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    spill_started = {"n": 0}

    class _NoStartTimer:
        def __init__(self, interval, function, args=(), kwargs={}):
            self.function = function

        def start(self):
            spill_started["n"] += 1

        def cancel(self):
            return None

    monkeypatch.setattr(threading, "Timer", _NoStartTimer)

    with patch("uno.Any", side_effect=lambda t, v: (t, v)):
        val = finalize_python_return(_cell(ctx, "ambig_spill", None), [[11, 22], [33, 44]])

    assert val == ("[][]any", ((11.0, 22.0), (33.0, 44.0)))
    assert spill_started["n"] == 0
    assert sheet.getCellByPosition(2, 1).getValue() in (0, 0.0, None, "")
    assert SPILL_REGISTRY.get(("file:///ambig.ods", "Sheet1", 1, 1)) is None


def test_finalize_python_return_off_main_skips_session_key_on_cached_doc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spill-disabled list results must not locate the cached model off-main."""
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.calc.python.function.get_config", lambda _key: False)
    doc = MagicMock()
    doc.getURL.side_effect = AssertionError("getURL off main")
    with patch("uno.Any", side_effect=lambda t, v: (t, v)):
        val = finalize_python_return(_cell(MagicMock(), "c", doc, on_main=False), [10, 20, 30])
    assert val == ("[][]any", ((10.0,), (20.0,), (30.0,)))
    doc.getURL.assert_not_called()


def test_calc_python_function_zero_event_pumping_invariant() -> None:
    """Static invariant: function.py must not import event loop pumping or UI draining functions.

    Pumping during recalc re-enters the formula engine (#VALUE!); see plugin/calc/AGENTS.md.
    """
    import ast

    banned_modules = {"async_stream", "vcl_pumping"}
    pump_names = {
        "processEventsToIdle",
        "process_events_to_idle",
        "run_async_worker_with_drain",
        "pump_vcl_events",
        "wait_while_pumping",
    }
    tree = ast.parse(Path(_function.__file__).read_text(encoding="utf-8"))
    flagged: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if any(node.module.endswith(mod) for mod in banned_modules):
                flagged.append(node.module)
            for alias in node.names:
                full = f"{node.module}.{alias.name}"
                if any(full.endswith(mod) for mod in banned_modules):
                    flagged.append(full)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if any(alias.name.endswith(mod) for mod in banned_modules):
                    flagged.append(alias.name)
        if isinstance(node, ast.alias) and node.name in pump_names:
            flagged.append(node.name)
        elif isinstance(node, ast.Name) and node.id in pump_names:
            flagged.append(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in pump_names:
            flagged.append(node.attr)
    assert flagged == []


def test_function_module_avoids_document_helpers_import() -> None:
    """First =PY() must not load document_helpers → SheetAnalyzer or the dialog stack."""
    from tests.harness.import_guards import assert_no_toplevel_import

    addin_modules = (_function, _spill, _addin_values)
    forbidden = {
        "plugin.doc.document_helpers",
        "plugin.calc.analyzer",
        "plugin.scripting.document_scripts",
        "plugin.chatbot.dialogs",
    }
    for mod in addin_modules:
        assert_no_toplevel_import(mod, forbidden)


def test_function_module_import_does_not_load_document_scripts() -> None:
    """Importing the =PY() add-in must not load document_scripts or the domain registry, including via venv_worker -> host_rpc."""
    repo_root = Path(__file__).resolve().parents[3]

    def run_child(code: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=60,
        )

    # The =PY() add-in imports uno/pyuno. Where pyuno cannot load (dev venv on macOS/Windows,
    # release-verify, which does not link system UNO), skip instead of failing on that import.
    if run_child("import uno, pyuno").returncode != 0:
        pytest.skip("UNO (pyuno) is not importable in this interpreter")
    proc = run_child(
        "import sys; import plugin.calc.python.function; "
        "print('plugin.scripting.document_scripts' in sys.modules, 'plugin.scripting.domain_registry' in sys.modules)"
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False False"


def test_execute_python_addin_maps_missing_venv_error(monkeypatch) -> None:
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {
            "status": "error",
            "code": "VENV_NOT_FOUND",
            "message": "No python executable found under configured venv: '/missing'",
        },
    )
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    out = _function.execute_python_addin(_ctx_with_doc(CalcDocStub()), "1+1")
    assert "Settings" in out


def test_execute_python_addin_maps_timeout_error(monkeypatch) -> None:
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {
            "status": "error",
            "code": "EXECUTION_TIMEOUT",
            "message": "Code execution exceeded the maximum execution time of 10 seconds",
        },
    )
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    out = _function.execute_python_addin(_ctx_with_doc(CalcDocStub()), "1+1")
    assert isinstance(out, str)
    assert out.startswith("Error:")
    assert "Settings" in out


def _formula_plot(name: str, anchor: Any) -> Any:
    """A WriterAgentPlot stub whose tag says ``=PY()`` placed it on *anchor*."""
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, name, anchor)
    addr = anchor.getCellAddress()
    _set_tag(shape, _format_plot_tag((addr.Column, addr.Row), (addr.Column, addr.Row), by_formula=True))
    return shape


def _silence_py_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)


def test_execute_python_addin_image_failure_still_processes_later_slots(monkeypatch) -> None:
    """A failed plot slot does not stop later slots; the first error is reported after all slots.

    The failure is an ImageEgressError, so the cell's existing plots stay. Clearing them
    would wipe the later slots this loop just refreshed.
    """
    reset_calc_workbook_states()
    doc = CalcDocStub(url="file:///img-fail-slots.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    b2 = sheet.getCellByPosition(1, 1)
    b2.setFormula('=PY("plots()")')
    kept = _formula_plot("WriterAgentPlot_2", b2)
    page = _DrawPage([kept])
    sheet.DrawPage = page
    image = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNG"}
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "ok", "result": [dict(image), dict(image), dict(image)]},
    )
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)

    seen: list[int] = []

    def fake_insert(_img, *, image_index, **_kwargs):
        seen.append(image_index)
        if image_index == 0:
            raise _image_egress.ImageEgressError("could not anchor plot to the formula cell")

    monkeypatch.setattr(_image_egress, "insert_image_result_on_sheet", fake_insert)
    out = _function.execute_python_addin(_ctx_with_doc(doc), "plots()", doc=doc)

    # Revert target: the try/except around each insert in the =PY() image loop,
    # and the ImageEgressError guard that does not clear the plots that loop kept.
    assert seen == [0, 1, 2]
    assert "could not anchor plot" in out
    assert kept in page.shapes


def test_execute_python_addin_plot_load_failure_is_error_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plot that fails to load is the cell's error text; a load that succeeds is still "Image inserted"."""
    reset_calc_workbook_states()
    doc = CalcDocStub(url="file:///plot-loadfail.ods", selection="A1")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.TableLayout = 0
    page = _DrawPage([])
    sheet.DrawPage = page
    cell = sheet.getCellByPosition(0, 0)
    code = "loadfail"
    cell.setFormula(f'=PY("{code}")')
    image = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNG"}
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr(_image_egress, "get_cell_geometry", lambda _sheet, _cell: (SimpleNamespace(X=0, Y=0), SimpleNamespace(Width=3000, Height=1000)))
    _silence_py_host(monkeypatch)
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": dict(image)})

    failed = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)

    def _set_fail(prop, _val):
        if prop == "GraphicURL":
            raise RuntimeError("graphic load error")

    failed.setPropertyValue = _set_fail
    doc._created[_DRAW_GRAPHIC_SERVICE] = failed
    out = _function.execute_python_addin(_ctx_with_doc(doc), code, doc=doc)
    # Revert target: _place_new_plot raises ImageEgressError, and function.py returns that as the cell text.
    assert out.startswith("Error:")
    assert "could not load image" in out
    assert out != "Image inserted"
    assert failed not in page.shapes

    placed = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)
    doc._created[_DRAW_GRAPHIC_SERVICE] = placed
    out = _function.execute_python_addin(_ctx_with_doc(doc), code, doc=doc)
    assert out == "Image inserted"
    assert placed in page.shapes


def test_mixed_image_result_drops_values_and_clears_old_spill(monkeypatch: pytest.MonkeyPatch) -> None:
    """A list of an image and a scalar inserts the image, drops 42, and clears the old spill."""
    reset_calc_workbook_states()
    doc = CalcDocStub(url="file:///mixed.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PYTHON("mixed_code")')
    sheet.getCellByPosition(1, 2).setValue(99.0)
    ctx = _ctx_with_doc(doc)

    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.loaded = True
    st.spills[("Sheet1", 1, 1)] = SpillRecord(
        code="mixed_code",
        rows=2,
        cols=1,
        values=(((99.0,),),),
    )

    _patch_immediate_debounce(monkeypatch)
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr("plugin.framework.queue_executor.main.post", lambda fn, *a, **k: fn(*a, **k))
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)

    image = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNG"}
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "ok", "result": [dict(image), 42]},
    )

    inserted: list[int] = []
    monkeypatch.setattr(
        _image_egress,
        "insert_image_result_on_sheet",
        lambda _img, *, image_index, **_k: inserted.append(image_index),
    )

    out = _function.execute_python_addin(ctx, "mixed_code", doc=doc)
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    assert out == "Image inserted"
    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert (st.spills[("Sheet1", 1, 1)].rows, st.spills[("Sheet1", 1, 1)].cols) == (1, 1)
    assert inserted == [0]


def test_mixed_dataframe_with_image_column_drops_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    """A DataFrame envelope that holds an image inserts that image and drops the grid."""
    reset_calc_workbook_states()
    doc = CalcDocStub(url="file:///df_mixed.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PYTHON("df_mixed")')
    ctx = _ctx_with_doc(doc)

    _patch_immediate_debounce(monkeypatch)
    monkeypatch.setattr("plugin.framework.queue_executor.main.post", lambda fn, *a, **k: fn(*a, **k))
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    inserted: list[int] = []
    monkeypatch.setattr(
        _image_egress,
        "insert_image_result_on_sheet",
        lambda *_a, **_k: inserted.append(1),
    )

    image = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNG"}
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {
            "status": "ok",
            "result": {"__wa_payload__": "dataframe", "columns": ["fig", "val"], "data": [[dict(image), 42]]},
        },
    )

    out = _function.execute_python_addin(ctx, "df_mixed", doc=doc)
    assert out == "Image inserted"
    assert sheet.getCellByPosition(2, 1).getType() == EMPTY
    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert sheet.getCellByPosition(2, 2).getType() == EMPTY
    assert inserted == [1]


@pytest.mark.parametrize(
    ("result_factory", "expected_text"),
    [
        (lambda img: dict(img), "Image inserted"),
        (lambda img: [dict(img), None], "Image inserted"),
        (lambda img: [dict(img), dict(img)], "Images inserted"),
        (lambda img: {"a": dict(img), "b": dict(img)}, "Images inserted"),
        (
            lambda img: {"status": "ok", "helper": "quick_plot", "image": dict(img), "title": "t"},
            "Image inserted",
        ),
        (lambda img: [dict(img), {"a": 1}], "Image inserted"),
        (lambda img: [[dict(img), [1, 2]]], "Image inserted"),
        (
            lambda img: [dict(img), {"__wa_payload__": "dataframe", "columns": ["x"], "data": [[1]]}],
            "Image inserted",
        ),
    ],
)
def test_image_result_without_cell_values_keeps_text(
    monkeypatch: pytest.MonkeyPatch,
    result_factory: Any,
    expected_text: str,
) -> None:
    """Image-only results, dicts, and lists holding non-scalars keep the inserted text."""
    image = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNG"}
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "ok", "result": result_factory(image)},
    )
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    monkeypatch.setattr(_image_egress, "insert_image_result_on_sheet", lambda *_a, **_k: None)

    doc = CalcDocStub()
    doc.getSheets().getByName("Sheet1").getCellByPosition(0, 0).setFormula('=PY("plots()")')
    out = _function.execute_python_addin(_ctx_with_doc(doc), "plots()", doc=doc)
    assert out == expected_text


def test_execute_python_addin_from_background_thread_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #402: external PyUNO setFormula runs on a bridge thread (Dummy-N).

    Must run without triggering Layer A UNO thread violations or deadlocking against main thread.
    """
    skip_if_release_build("Thread-guard background tests require active dev thread_guard (stripped in release bundles)")
    from plugin.framework import thread_guard as tg

    monkeypatch.setattr(tg, "GUARD_ON", True)
    monkeypatch.setattr("plugin.scripting.session_manager.python_session_mode", lambda: "isolated")

    ctx = _ctx_with_doc(None)

    def fake_run(code, **kwargs):
        return {"status": "ok", "result": 2.0}

    monkeypatch.setattr(_function, "run_code_in_user_venv", fake_run)
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)

    result_holder: list[Any] = []
    exc_holder: list[BaseException] = []

    def worker():
        try:
            res = _function.execute_python_addin(ctx, "1+1")
            result_holder.append(res)
        except BaseException as e:
            exc_holder.append(e)

    t = threading.Thread(target=worker, name="Dummy-2")
    t.start()
    t.join(timeout=3.0)

    assert not exc_holder
    assert result_holder == [2.0]


def test_execute_python_addin_from_background_thread_shared_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #402: shared mode off-main falls back safely if main-thread marshal fails."""
    skip_if_release_build("Thread-guard background tests require active dev thread_guard (stripped in release bundles)")
    from plugin.framework import thread_guard as tg

    monkeypatch.setattr(tg, "GUARD_ON", True)
    monkeypatch.setattr("plugin.scripting.session_manager.python_session_mode", lambda: "shared")

    # Simulate main.call timing out because main thread is blocked in UNO dispatch
    def fake_execute_on_main(fn, *args, **kwargs):
        raise TimeoutError("Main-thread execution timed out")

    monkeypatch.setattr("plugin.framework.queue_executor.main.call", fake_execute_on_main)

    ctx = _ctx_with_doc(None)

    def fake_run(code, session_id=None, **kwargs):
        # Even with timeout in shared mode, it falls back to isolated (session_id=None) and returns result
        return {"status": "ok", "result": 42.0}

    monkeypatch.setattr(_function, "run_code_in_user_venv", fake_run)
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)

    result_holder: list[Any] = []
    exc_holder: list[BaseException] = []

    def worker():
        try:
            res = _function.execute_python_addin(ctx, "6*7")
            result_holder.append(res)
        except BaseException as e:
            exc_holder.append(e)

    t = threading.Thread(target=worker, name="Dummy-3")
    t.start()
    t.join(timeout=3.0)

    assert not exc_holder
    assert result_holder == [42.0]


def test_text_single_cell_arg_spills_instead_of_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Single-cell text and numeric arguments are both inputs and spill normally."""
    doc = CalcDocStub()
    doc.getSheets().getByName("Sheet1").getCellByPosition(0, 0).setFormula('=PY("[data]*3")')
    ctx = _ctx_with_doc(doc)

    received_data: list[Any] = []

    def fake_run(_code, data=None, **_k):
        received_data.append(data)
        return {"status": "ok", "result": ["hello", "world"]}

    monkeypatch.setattr(_function, "run_code_in_user_venv", fake_run)
    spill_calls: list[int] = []
    monkeypatch.setattr(
        _function,
        "prepare_auto_spill",
        lambda *_a, **_k: _spill.PreparedSpill("Sheet1", 0, 0, sheet=doc.getSheets().getByName("Sheet1"), key="file:///u.ods", code="[data]*3"),
    )
    monkeypatch.setattr(
        _function,
        "queue_deferred_spill_write",
        lambda *_a, **_k: spill_calls.append(1),
    )

    # Text arg: A1 contains "text"
    res_text = _function._execute_python_addin_impl(ctx, "[data]*3", data=[["text"]], doc=doc)
    assert res_text == "hello"
    assert len(spill_calls) == 1

    # Numeric arg: treated as an input, not a list index
    res_num = _function._execute_python_addin_impl(ctx, "[data]*3", data=[[5.0]], doc=doc)
    assert res_num == "hello"
    assert len(spill_calls) == 2
    assert received_data[-1]["data"] == [[5.0]]


def test_lone_numeric_arg_is_input_not_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lone numeric argument is passed as data even when the result is a shorter list."""
    doc = CalcDocStub()
    ctx = _ctx_with_doc(doc)
    seen: list[Any] = []

    def fake_run(_code, data=None, **_k):
        seen.append(data)
        return {"status": "ok", "result": [5, 10, 15]}

    monkeypatch.setattr(_function, "run_code_in_user_venv", fake_run)
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)

    with patch("uno.Any", side_effect=lambda t, v: (t, v)):
        out = _function.execute_python_addin(ctx, "result = [int(data)*k for k in range(1, 4)]", data=5.0, doc=doc)

    assert out == ("[][]any", ((5.0,), (10.0,), (15.0,)))
    assert seen[0]["data"] == [[5.0]]


def test_finalize_python_return_located_array_skips_spill_and_returns_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """A uniquely located {=PY()} array block suppresses auto-spill and returns the full matrix."""
    doc = CalcDocStub()
    ctx = _ctx_with_doc(doc)
    sheet = doc.getSheets().getByName("Sheet1")
    formula_cell = sheet.getCellByPosition(0, 0)
    monkeypatch.setattr("plugin.calc.python.function.get_config", lambda _k: True)
    spill_calls: list[Any] = []
    monkeypatch.setattr(_function, "prepare_auto_spill", lambda *a, **k: spill_calls.append(a))
    with (
        patch(
            "plugin.calc.python.function.locate_formula_origins",
            return_value=[FormulaOrigin(sheet, formula_cell, "Sheet1", 0, 0)],
        ),
        patch("uno.Any", side_effect=lambda t, v: (t, v)),
    ):
        monkeypatch.setattr(_function, "cell_is_matrix", lambda _s, _c: True)
        out = _function.finalize_python_return(_cell(ctx, "unique_arr", doc), [10, 20, 30])
    assert out == ("[][]any", ((10.0,), (20.0,), (30.0,)))
    assert spill_calls == []


def test_finalize_python_return_dataframe_block_returns_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """A DataFrame payload in a uniquely located {=PY()} array block returns headers + rows as a matrix."""
    doc = CalcDocStub()
    ctx = _ctx_with_doc(doc)
    sheet = doc.getSheets().getByName("Sheet1")
    formula_cell = sheet.getCellByPosition(0, 0)
    monkeypatch.setattr("plugin.calc.python.function.get_config", lambda _k: True)
    spill_calls: list[Any] = []
    monkeypatch.setattr(_function, "prepare_auto_spill", lambda *a, **k: spill_calls.append(a))
    payload = {"__wa_payload__": "dataframe", "columns": ["n", "s"], "data": [[1.5, "x"], [None, "y"]]}
    with (
        patch(
            "plugin.calc.python.function.locate_formula_origins",
            return_value=[FormulaOrigin(sheet, formula_cell, "Sheet1", 0, 0)],
        ),
        patch("uno.Any", side_effect=lambda t, v: (t, v)),
    ):
        monkeypatch.setattr(_function, "cell_is_matrix", lambda _s, _c: True)
        out = _function.finalize_python_return(_cell(ctx, "unique_df_arr", doc), payload)
    assert out == ("[][]any", (("n", "s"), (1.5, "x"), ("", "y")))
    assert spill_calls == []


def test_finalize_python_return_auto_spill_off_returns_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """With auto-spill disabled, a non-matrix origin returns [][]any without scheduling spill."""
    doc = CalcDocStub()
    ctx = _ctx_with_doc(doc)
    sheet = doc.getSheets().getByName("Sheet1")
    formula_cell = sheet.getCellByPosition(0, 0)
    monkeypatch.setattr("plugin.calc.python.function.get_config", lambda _k: False)
    spill_calls: list[Any] = []
    monkeypatch.setattr(_function, "prepare_auto_spill", lambda *a, **k: spill_calls.append(a))
    with (
        patch(
            "plugin.calc.python.function.locate_formula_origins",
            return_value=[FormulaOrigin(sheet, formula_cell, "Sheet1", 0, 0)],
        ),
        patch("uno.Any", side_effect=lambda t, v: (t, v)),
    ):
        monkeypatch.setattr(_function, "cell_is_matrix", lambda _s, _c: False)
        out = _function.finalize_python_return(_cell(ctx, "auto_spill_off", doc), [10, 20])
    assert out == ("[][]any", ((10.0,), (20.0,)))
    assert spill_calls == []


def test_matrix_result_shapes_and_types(caplog: pytest.LogCaptureFixture) -> None:
    """matrix_result handles empty, 1x1 scalars, all-text [][]string, ragged mixed [][]any, errors, and nested lists."""

    caplog.set_level(logging.DEBUG, logger="plugin.calc.python.addin_values")
    with patch("uno.Any", side_effect=lambda t, v: (t, v)):
        assert _addin_values.matrix_result(None, []) == ""
        assert _addin_values.matrix_result(None, [[]]) == ""
        assert _addin_values.matrix_result(None, [[42]]) == 42.0
        assert _addin_values.matrix_result(None, ["North"]) == "North"
        assert _addin_values.matrix_result(None, ["North", "South"]) == ("[][]string", (("North",), ("South",)))
        assert _addin_values.matrix_result(None, [["a", "b"], ["c"]]) == ("[][]string", (("a", "b"), ("c",)))
        assert _addin_values.matrix_result(None, [[1, "a"], [2]]) == ("[][]any", ((1.0, "a"), (2.0,)))
        assert _addin_values.matrix_result(None, [[], [1]]) == ("[][]any", ((), (1.0,)))

        err_res = _addin_values.matrix_result(None, ["#N/A", "#DIV/0!"])
        assert err_res[0] == "[][]any"
        assert struct.unpack("Q", struct.pack("d", err_res[1][0][0]))[0] & 0xFFFF == 0x7FFF
        assert struct.unpack("Q", struct.pack("d", err_res[1][1][0]))[0] & 0xFFFF == 532

        nested_res = _addin_values.matrix_result(None, [[[1, 2], 3]])
        assert nested_res[0] == "[][]any"
        assert struct.unpack("Q", struct.pack("d", nested_res[1][0][0]))[0] & 0xFFFF == 519
        assert nested_res[1][0][1] == 3.0


def test_build_cell_context_without_doc_does_not_guess_init_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    """No caller document means no init kwargs; the front window is not consulted."""

    def boom(_ctx: object) -> object:
        raise AssertionError("must not look up the front window")

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr("plugin.scripting.document_scripts.get_calc_document_from_ctx", boom)
    assert _cell(MagicMock(), "").init_kwargs == {}


def test_build_cell_context_registers_unload_listener_on_for_doc(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///fake_lifecycle.ods")
    calls: list[tuple] = []

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {"dummy": True})
    monkeypatch.setattr(
        "plugin.calc.python.workbook_lifecycle.ensure_calc_workbook_unload_resets_python",
        lambda doc, *, state: calls.append((doc, state)),
    )

    ctx = MagicMock()
    cell = build_cell_context(ctx, doc, "x", on_main=True)
    assert cell.init_kwargs == {"dummy": True}
    assert len(calls) == 1
    assert calls[0][0] is doc


def test_build_cell_context_survives_listener_install_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///fake_lifecycle_fail.ods")

    def _boom(_doc, *, state):
        raise RuntimeError("listener failed")

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {"dummy": True})
    monkeypatch.setattr(
        "plugin.calc.python.workbook_lifecycle.ensure_calc_workbook_unload_resets_python",
        _boom,
    )
    cell = build_cell_context(MagicMock(), doc, "x", on_main=True)
    assert cell.init_kwargs == {"dummy": True}


def test_build_cell_context_scoped_dir_none_without_doc() -> None:
    assert _cell(MagicMock(), "").scoped_dir is None


def test_build_cell_context_scoped_dir_off_main_skips_document_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Yellow / #402: off-main recalc must not call getURL() on the caller doc."""
    called: list[int] = []

    def boom(doc: object) -> str:
        called.append(1)
        raise AssertionError("must not touch UNO off-main")

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.calc.python.function.get_document_directory", boom)
    assert _cell(MagicMock(), "", object(), on_main=False).scoped_dir is None
    assert called == []


def test_build_cell_context_scoped_dir_on_main_uses_document_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr(
        "plugin.calc.python.function.get_document_directory",
        lambda doc: "/tmp/workbook-dir",
    )
    doc = CalcDocStub()
    assert _cell(MagicMock(), "", doc).scoped_dir == "/tmp/workbook-dir"


def test_execute_python_addin_binds_scoped_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(*_a: object, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"status": "ok", "result": 1.0}

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr(
        "plugin.calc.python.function.get_document_directory",
        lambda doc: "/folder",
    )
    monkeypatch.setattr(_function, "run_code_in_user_venv", fake_run)
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    doc = CalcDocStub()
    out = _function.execute_python_addin(_ctx_with_doc(doc), "1+1", doc=doc)
    assert out == 1.0
    assert captured.get("bindings") == {"scoped_dir": "/folder"}


def test_execute_python_addin_reuses_session_key_sid(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(*_a: object, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"status": "ok", "result": 1.0}

    session_calls = 0
    current_sid: str | None = "calc:file:///once.ods"

    def mock_session_id(*_a: object, **_k: object) -> str | None:
        nonlocal session_calls
        session_calls += 1
        return current_sid

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr(_function, "run_code_in_user_venv", fake_run)
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", mock_session_id)
    monkeypatch.setattr("plugin.scripting.session_manager.workbook_session_id", mock_session_id)

    doc = CalcDocStub()
    out = _function.execute_python_addin(_ctx_with_doc(doc), "1+1", doc=doc)
    assert out == 1.0
    assert session_calls == 1
    assert captured.get("session_id") == "calc:file:///once.ods"

    captured.clear()
    session_calls = 0
    current_sid = None
    out2 = _function.execute_python_addin(_ctx_with_doc(doc), "2+2", doc=doc)
    assert out2 == 1.0
    assert session_calls == 1
    assert captured.get("session_id") is None


def test_execute_python_addin_off_main_passes_doc_through_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off-main the caller doc yields no session id, init kwargs, or folder (all UNO)."""
    captured: dict[str, Any] = {}

    def fake_run(*_a: object, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"status": "ok", "result": 1.0}

    def boom(*_a: object, **_k: object) -> object:
        raise AssertionError("must not derive a session off-main")

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr(_function, "run_code_in_user_venv", fake_run)
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr(_function, "workbook_session_id", boom)
    out = _function.execute_python_addin(_ctx_with_doc(None), "result=1", doc=CalcDocStub())
    assert out == 1.0
    assert captured.get("bindings") == {"scoped_dir": None}
    assert captured.get("session_id") is None
    assert "init_script" not in captured


def test_selection_does_not_suppress_spill(monkeypatch: pytest.MonkeyPatch) -> None:
    """CalcDocStub selection is a multi-cell range, the located formula cell is a single cell, finalize_python_return still spills. Fallback does not spill."""

    doc = CalcDocStub(url="file:///sel_spill.ods", selection="A1:D10")
    sheet = doc.getSheets().getByName("Sheet1")
    formula_cell = sheet.getCellByPosition(0, 0)
    formula_cell.setFormula('=PY("code_single")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    _install_immediate_spill_timer(monkeypatch)

    with patch(
        "plugin.calc.python.function.locate_formula_origins",
        return_value=[FormulaOrigin(sheet, formula_cell, "Sheet1", 0, 0)],
    ):
        val = _function.finalize_python_return(_cell(ctx, "code_single", doc), [10, 20, 30])

    assert val == 10
    assert sheet.getCellByPosition(0, 1).getValue() == 20
    key = ("file:///sel_spill.ods", "Sheet1", 0, 0)
    assert key in SPILL_REGISTRY
    assert (SPILL_REGISTRY[key].rows, SPILL_REGISTRY[key].cols) == (3, 1)

    # Second case: locate returns None -> returns UNO matrix without reading selection or queuing spill
    doc.getCurrentController = lambda: pytest.fail("selection must not be read")
    with (
        patch("plugin.calc.python.function.locate_formula_origins", return_value=[]),
        patch("uno.Any", side_effect=lambda t, v: (t, v)),
    ):
        val_fallback = _function.finalize_python_return(_cell(ctx, "code_fallback", doc), [10, 20, 30])
    assert val_fallback == ("[][]any", ((10.0,), (20.0,), (30.0,)))


def test_execute_python_addin_worker_errors(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    doc = CalcDocStub()
    ctx = _ctx_with_doc(doc)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)

    # 1. ValueError-shaped worker dict -> the 519 double, not a string
    rec_diag = MagicMock()
    monkeypatch.setattr(_function, "_record_py_diagnostic", rec_diag)
    err_msg = "Code execution failed at line 'bad' due to: ValueError: invalid literal"
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "error", "message": err_msg},
    )
    out = _function.execute_python_addin(ctx, "bad_code", doc=doc)
    assert isinstance(out, float)
    raw = struct.unpack("Q", struct.pack("d", out))[0]
    assert raw & 0xFFFF == 519
    rec_diag.assert_called_with("bad_code", {"status": "error", "message": err_msg}, status="error", message=err_msg, workbook_key="calc:test://calc")

    # 2. ZeroDivisionError-shaped dict -> 532
    div_msg = "Code execution failed at line '1/0' due to: ZeroDivisionError: division by zero"
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "error", "message": div_msg},
    )
    out_div = _function.execute_python_addin(ctx, "1/0", doc=doc)
    assert isinstance(out_div, float)
    raw_div = struct.unpack("Q", struct.pack("d", out_div))[0]
    assert raw_div & 0xFFFF == 532

    # 3. Existing timeout and venv-not-found tests still expect a string containing Settings
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {
            "status": "error",
            "code": "VENV_NOT_FOUND",
            "message": "No python executable found under configured venv: '/missing'",
        },
    )
    out_venv = _function.execute_python_addin(ctx, "venv_code", doc=doc)
    assert isinstance(out_venv, str) and "Settings" in out_venv

    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {
            "status": "error",
            "code": "VENV_TIMEOUT",
            "message": "Python worker failed: timed out after 10 seconds",
        },
    )
    out_to = _function.execute_python_addin(ctx, "to_code", doc=doc)
    assert isinstance(out_to, str) and "timed out" in out_to.lower()

    # 4. code="USER_STOPPED", message Stopped by user. -> a string, no ERROR log
    caplog.clear()
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "error", "code": "USER_STOPPED", "message": "Stopped by user."},
    )
    with caplog.at_level(logging.ERROR, logger="plugin.calc.python.addin_values"):
        out_stop = _function.execute_python_addin(ctx, "stop_code", doc=doc)
    assert isinstance(out_stop, str)
    assert "Stopped" in out_stop or "USER_STOPPED" in out_stop
    assert not [r for r in caplog.records if r.name == "plugin.calc.python.addin_values"]

    # 5. Monkeypatch run_code_in_user_venv to raise RuntimeError("host blew up") -> still a string from format_addin_error_for_display
    def _raise_runtime(*_a, **_k):
        raise RuntimeError("host blew up")
    monkeypatch.setattr(_function, "run_code_in_user_venv", _raise_runtime)
    out_exc = _function.execute_python_addin(ctx, "exc_code", doc=doc)
    assert isinstance(out_exc, str)
    assert "host blew up" in out_exc

    # 5b. Missing-name worker error formatted as due to: InterpreterError: name 'bad' is not defined -> 519 double
    missing_msg = "Code execution failed at line 'bad' due to: InterpreterError: name 'bad' is not defined"
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "error", "message": missing_msg},
    )
    out_missing = _function.execute_python_addin(ctx, "bad", doc=doc)
    assert isinstance(out_missing, float)
    raw_missing = struct.unpack("Q", struct.pack("d", out_missing))[0]
    assert raw_missing & 0xFFFF == 519

    # 6. Successful result="#N/A" -> the 32767 double
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "ok", "result": "#N/A"},
    )
    out_na = _function.execute_python_addin(ctx, "na_code", doc=doc)
    assert isinstance(out_na, float)
    raw_na = struct.unpack("Q", struct.pack("d", out_na))[0]
    assert raw_na & 0xFFFF == 32767

    # 7. Successful result=["#NUM!", 2] is a column spill; worker status: error does not write SPILL_REGISTRY
    reset_calc_workbook_states()
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "error", "message": err_msg},
    )
    _function.execute_python_addin(ctx, "spill_fail_code", doc=doc)
    assert len(SPILL_REGISTRY) == 0

    monkeypatch.setattr(
        "plugin.framework.queue_executor.main.post",
        lambda fn, *a, **k: fn(*a, **k),
    )
    doc_spill = CalcDocStub(url="file:///fake_col_addin.ods", selection="A1")
    sheet_spill = doc_spill.getSheets().getByName("Sheet1")
    sheet_spill.getCellByPosition(0, 0).setFormula('=PYTHON("num_spill_code")')
    ctx_spill = _ctx_with_doc(doc_spill)
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "ok", "result": ["#NUM!", 2]},
    )
    out_spill = _function.execute_python_addin(ctx_spill, "num_spill_code", doc=doc_spill)
    assert isinstance(out_spill, float)
    assert struct.unpack("Q", struct.pack("d", out_spill))[0] & 0xFFFF == 503

    st_spill = WorkbookState.for_doc(doc_spill)
    assert st_spill is not None
    st_spill.debounce.flush_for_tests("spill:Sheet1:0:0")
    key_spill = ("file:///fake_col_addin.ods", "Sheet1", 0, 0)
    assert key_spill in SPILL_REGISTRY


def test_execute_python_addin_helper_error_dict(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    doc = CalcDocStub()
    ctx = _ctx_with_doc(doc)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    rec_diag = MagicMock()
    monkeypatch.setattr(_function, "_record_py_diagnostic", rec_diag)

    err = {
        "status": "error",
        "code": "UNKNOWN_COLUMN",
        "message": "Unknown columns: Region",
        "helper": "quick_stats",
    }
    worker = {"status": "ok", "result": err}
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: worker)
    with caplog.at_level(logging.ERROR, logger="plugin.calc.python.addin_values"):
        out = _function.execute_python_addin(ctx, "helper_err", doc=doc)
    assert isinstance(out, float)
    assert struct.unpack("Q", struct.pack("d", out))[0] & 0xFFFF == 519
    assert len([r for r in caplog.records if r.levelname == "ERROR" and r.name == "plugin.calc.python.addin_values"]) == 1
    rec_diag.assert_called_once()
    assert rec_diag.call_args.kwargs.get("status") == "error"
    assert "UNKNOWN_COLUMN" in rec_diag.call_args.kwargs["message"]
    assert rec_diag.call_args.kwargs.get("workbook_key") == "calc:test://calc"

    # Message text that would stay a Settings string on the worker-status path is still #VALUE! here.
    caplog.clear()
    rec_diag.reset_mock()
    timed = {
        "status": "error",
        "code": "INVALID_PARAM",
        "message": "connection timed out",
        "helper": "describe_data",
    }
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "ok", "result": timed},
    )
    with caplog.at_level(logging.ERROR, logger="plugin.calc.python.addin_values"):
        out_timed = _function.execute_python_addin(ctx, "helper_timeout_word", doc=doc)
    assert isinstance(out_timed, float)
    assert struct.unpack("Q", struct.pack("d", out_timed))[0] & 0xFFFF == 519
    assert any(r.levelname == "ERROR" and r.name == "plugin.calc.python.addin_values" for r in caplog.records)

    # Ordinary dict stays text. Diagnostic is the ok record, not an error record.
    caplog.clear()
    rec_diag.reset_mock()
    plain = {"hello": "world"}
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "ok", "result": plain},
    )
    with caplog.at_level(logging.ERROR, logger="plugin.calc.python.addin_values"):
        out_plain = _function.execute_python_addin(ctx, "plain_dict", doc=doc)
    assert isinstance(out_plain, str)
    assert "hello" in out_plain
    assert not [r for r in caplog.records if r.name == "plugin.calc.python.addin_values"]
    rec_diag.assert_called_once_with("plain_dict", {"status": "ok", "result": plain}, status="ok", workbook_key="calc:test://calc")

    # Worker USER_STOPPED is still the text path (status on the envelope, not a helper result).
    caplog.clear()
    rec_diag.reset_mock()
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "error", "code": "USER_STOPPED", "message": "Stopped by user."},
    )
    with caplog.at_level(logging.ERROR, logger="plugin.calc.python.addin_values"):
        out_stop = _function.execute_python_addin(ctx, "stop_still_text", doc=doc)
    assert isinstance(out_stop, str)
    assert "Stopped" in out_stop
    assert not [r for r in caplog.records if r.name == "plugin.calc.python.addin_values"]


def test_spill_with_calc_error_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.doc_stubs import CalcRangeStub

    monkeypatch.setattr(
        "plugin.framework.queue_executor.main.post",
        lambda fn, *a, **k: fn(*a, **k),
    )
    reset_calc_workbook_states()

    recorded_set_data: list[tuple[Any, ...]] = []
    orig_set_data = CalcRangeStub.setDataArray

    def recording_set_data(self, data):
        recorded_set_data.append(data)
        return orig_set_data(self, data)

    monkeypatch.setattr(CalcRangeStub, "setDataArray", recording_set_data)

    # 1. Column [1, "#VALUE!", "#DIV/0!", "#N/A"]
    doc = CalcDocStub(url="file:///fake_col.ods", selection="A1")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PYTHON("col_err_test")')
    ctx = _ctx_with_doc(doc)

    col_result = [1, "#VALUE!", "#DIV/0!", "#N/A"]
    ret_corner = _function.finalize_python_return(_cell(ctx, "col_err_test", doc), col_result)
    state = WorkbookState.for_doc(doc)
    assert state is not None
    state.debounce.flush_for_tests("spill:Sheet1:0:0")
    assert ret_corner == 1.0
    assert sheet.getCellByPosition(0, 1).getFormula() == "=#ERR519!"
    assert sheet.getCellByPosition(0, 2).getFormula() == "=#ERR532!"
    # The #N/A slot in the recorded setDataArray data is None, and that cell is not given a formula
    assert sheet.getCellByPosition(0, 3).getFormula() == ""
    all_recorded_cells = [cell for call in recorded_set_data for row in call for cell in row]
    assert None in all_recorded_cells
    key_col = ("file:///fake_col.ods", sheet.getName(), 0, 0)
    assert key_col in SPILL_REGISTRY
    assert (SPILL_REGISTRY[key_col].rows, SPILL_REGISTRY[key_col].cols) == (4, 1)

    # 2. 2x2 [[1, "#NUM!"], ["#REF!", "#NAME?"]]
    recorded_set_data.clear()
    reset_calc_workbook_states()
    doc2 = CalcDocStub(url="file:///fake_2x2.ods", selection="A1")
    sheet2 = doc2.getSheets().getByName("Sheet1")
    sheet2.getCellByPosition(0, 0).setFormula('=PYTHON("grid_2x2_test")')
    ctx2 = _ctx_with_doc(doc2)

    grid_result = [[1, "#NUM!"], ["#REF!", "#NAME?"]]
    ret_corner2 = _function.finalize_python_return(_cell(ctx2, "grid_2x2_test", doc2), grid_result)
    state2 = WorkbookState.for_doc(doc2)
    assert state2 is not None
    state2.debounce.flush_for_tests("spill:Sheet1:0:0")
    assert ret_corner2 == 1.0
    assert sheet2.getCellByPosition(1, 0).getFormula() == "=#ERR503!"
    assert sheet2.getCellByPosition(0, 1).getFormula() == "=#ERR524!"
    assert sheet2.getCellByPosition(1, 1).getFormula() == "=#ERR525!"
    recorded_cells_2x2 = [cell for call in recorded_set_data for row in call for cell in row]
    assert all(c == "" for c in recorded_cells_2x2)

    # 3. [[ "#NULL!" ]] (one cell): return value is the 521 double. No neighbor formula.
    reset_calc_workbook_states()
    doc3 = CalcDocStub(url="file:///fake_1x1.ods", selection="A1")
    sheet3 = doc3.getSheets().getByName("Sheet1")
    sheet3.getCellByPosition(0, 0).setFormula('=PYTHON("one_cell_test")')
    ctx3 = _ctx_with_doc(doc3)
    ret_corner3 = _function.finalize_python_return(_cell(ctx3, "one_cell_test", doc3), [["#NULL!"]])
    assert isinstance(ret_corner3, float)
    assert struct.unpack("Q", struct.pack("d", ret_corner3))[0] & 0xFFFF == 521
    state3 = WorkbookState.for_doc(doc3)
    assert state3 is not None
    assert state3.debounce.pending_for_tests() == {"spill:Sheet1:0:0"}
    state3.debounce.flush_for_tests("spill:Sheet1:0:0")
    assert (state3.spills[("Sheet1", 0, 0)].rows, state3.spills[("Sheet1", 0, 0)].cols) == (1, 1)
    assert sheet3.getCellByPosition(1, 0).getFormula() == ""
    assert sheet3.getCellByPosition(0, 1).getFormula() == ""


def test_finalize_python_return_empty_row_does_not_spill(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///empty-row.ods", selection="A1")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(0, 0).setFormula('=PYTHON("empty_row")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()

    st = WorkbookState.for_doc(doc)
    if st is not None:
        st.loaded = True
        st.debounce.cancel_all()

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    val = finalize_python_return(_cell(ctx, "empty_row", doc), [[]])
    assert val == ""
    assert ("file:///empty-row.ods", "Sheet1", 0, 0) not in SPILL_REGISTRY
    assert st is not None
    assert "spill:Sheet1:0:0" not in st.debounce.pending_for_tests()

    # Repeat off the main thread: the empty row is stored and settled, and no spill is written.
    on_main = {"value": False}
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: on_main["value"])
    _install_immediate_spill_timer(monkeypatch, on_main_after_start=on_main)
    sheet.getCellByPosition(0, 0).show_result("")
    val_off = finalize_python_return(_cell(ctx, "empty_row", doc, on_main=False), [[]])
    assert val_off == ""
    assert ("file:///empty-row.ods", "Sheet1", 0, 0) not in SPILL_REGISTRY


def test_execute_python_addin_string_result_returns_text(monkeypatch) -> None:
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": "hi"})
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    assert _function.execute_python_addin(_ctx_with_doc(CalcDocStub()), "'hi'", ((10.0,),)) == "hi"


def test_build_cell_context_carries_origin_and_is_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///origin_matrix.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("o")')
    ctx = _ctx_with_doc(doc)

    cell = _function.build_cell_context(ctx, doc, "o", on_main=True)
    assert cell.origin is not None
    assert (cell.origin.row, cell.origin.col) == (1, 1)
    assert cell.origin.sheet_name == "Sheet1"
    assert cell.is_matrix is False

    monkeypatch.setattr(_function, "cell_is_matrix", lambda _s, _c: True)
    matrix_cell = _function.build_cell_context(ctx, doc, "o", on_main=True)
    assert matrix_cell.origin is not None
    assert matrix_cell.is_matrix is True

    sheet.getCellByPosition(2, 2).setFormula('=PY("o")')
    dup_cell = _function.build_cell_context(ctx, doc, "o", on_main=True)
    assert dup_cell.origin is None
    assert dup_cell.is_matrix is False


def test_finalize_python_return_locates_once(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///locate_once.ods")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("sp_once")')
    ctx = _ctx_with_doc(doc)
    reset_calc_workbook_states()
    _install_immediate_spill_timer(monkeypatch)

    calls: list[str] = []
    real_locate = _function.locate_formula_origins

    def spy_locate(d: Any, c: str, limit: int | None = None) -> Any:
        calls.append(c)
        return real_locate(d, c, limit=limit)

    monkeypatch.setattr(_function, "locate_formula_origins", spy_locate)
    cell = _function.build_cell_context(ctx, doc, "sp_once", on_main=True)
    out = _function.finalize_python_return(cell, [10, 20, 30])

    assert out == 10.0
    assert len(calls) == 1
    assert sheet.getCellByPosition(1, 2).getValue() == 20.0
    assert ("file:///locate_once.ods", "Sheet1", 1, 1) in SPILL_REGISTRY


def test_build_cell_context_diag_key_uses_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///diag_owner.ods")
    ctx = _ctx_with_doc(doc)
    calls: list[Any] = []

    def fake_diag_key(d: Any) -> str:
        calls.append(d)
        return "calc:x"

    monkeypatch.setattr(_function, "diagnostics_workbook_key", fake_diag_key)
    on_main_cell = _function.build_cell_context(ctx, doc, "c", on_main=True)
    assert on_main_cell.diag_workbook_key == "calc:x"
    assert len(calls) == 1

    off_main_cell = _function.build_cell_context(ctx, doc, "c", on_main=False)
    assert off_main_cell.diag_workbook_key == "unknown"
    assert len(calls) == 1


def test_execute_python_addin_multi_range_uses_multi_envelope():
    ctx = SimpleNamespace()
    col_a = ((1.0,), (2.0,), (3.0,))
    col_b = ((4.0,), (5.0,))
    with patch("plugin.calc.python.function.run_code_in_user_venv") as mock_run:
        mock_run.return_value = {"status": "ok", "result": 15.0}
        res = _function.execute_python_addin(ctx, "result = float(np.sum(data[0])) + float(np.sum(data[1]))", (col_a, col_b))
        assert res == 15.0
        mock_run.assert_called_once()
        wire = mock_run.call_args.kwargs["data"]
        assert is_multi_data(wire)
        assert len(wire["items"]) == 2


def test_execute_python_addin_single_range_unchanged():
    from plugin.scripting.payload_codec import is_calc_range_payload

    ctx = SimpleNamespace()
    col = ((1.0,), (2.0,), (3.0,))
    with patch("plugin.calc.python.function.run_code_in_user_venv") as mock_run:
        mock_run.return_value = {"status": "ok", "result": 6.0}
        res = _function.execute_python_addin(ctx, "result = float(np.sum(data))", col)
        assert res == 6.0
        wire = mock_run.call_args.kwargs["data"]
        assert not is_multi_data(wire)
        assert is_calc_range_payload(wire)
        assert wire["shape"] == [3, 1]
        assert wire["data"] == [[1.0], [2.0], [3.0]]
        assert mock_run.call_args.kwargs.get("python_tool_domain") == ""
        assert "image_formats" not in mock_run.call_args.kwargs


def test_execute_python_addin_wrapped_varargs_single_range():
    ctx = SimpleNamespace()
    col = ((1.0,), (2.0,), (3.0,))
    with patch("plugin.calc.python.function.run_code_in_user_venv") as mock_run:
        mock_run.return_value = {"status": "ok", "result": 6.0}
        res = _function.execute_python_addin(ctx, "result = float(np.sum(data))", (col,))
        assert res == 6.0
        wire = mock_run.call_args.kwargs["data"]
        assert not is_multi_data(wire)


def test_execute_python_addin_two_single_cells_not_treated_as_index():
    """Spreadsheet import SUM(C7,C12) must keep both scalar precedents."""
    ctx = SimpleNamespace()
    cell_a = ((23750.0,),)
    cell_b = ((14000.0,),)
    with patch("plugin.calc.python.function.run_code_in_user_venv") as mock_run:
        mock_run.return_value = {"status": "ok", "result": 37750.0}
        res = _function.execute_python_addin(ctx, "ranges[0].values[0][0] + ranges[1].values[0][0]", (cell_a, cell_b))
        assert res == 37750.0
        wire = mock_run.call_args.kwargs["data"]
        assert is_multi_data(wire)
        assert len(wire["items"]) == 2


@pytest.mark.parametrize(
    "varargs, online_json",
    [
        pytest.param((5.0, 6.0), [5, 6], id="two_scalars"),
        pytest.param((((1.0,), (2.0,), (3.0,)), 2.0), [[[1], [2], [3]], 2], id="range_then_number"),
    ],
)
def test_every_argument_is_an_input_like_online(varargs: tuple[Any, ...], online_json: list[Any]) -> None:
    """A trailing single cell is an input, as on Online, not an index into the list result."""
    ctx = SimpleNamespace()
    with (
        patch("plugin.calc.python.function.run_code_in_user_venv") as mock_run,
        patch("uno.Any", side_effect=lambda t, v: (t, v)),
    ):
        mock_run.return_value = {"status": "ok", "result": [10, 20, 30, 40, 50, 60, 70]}
        res = _function.execute_python_addin(ctx, "result = [10, 20, 30, 40, 50, 60, 70]", varargs)
        assert res == ("[][]any", ((10.0,), (20.0,), (30.0,), (40.0,), (50.0,), (60.0,), (70.0,)))
        wire = mock_run.call_args.kwargs["data"]
        assert [(r.shape, r.values) for r in materialize_inputs(wire)] == [
            (r.shape, r.values) for r in materialize_inputs(online_json)
        ]


def test_build_cell_context_marks_shared_session_for_init_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///fake_shared_flag.ods")
    seen_shared: list[bool] = []

    def _stub(d: Any, *, shared_session: bool = False) -> dict[str, Any]:
        seen_shared.append(shared_session)
        return {}

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", _stub)
    monkeypatch.setattr(_function, "workbook_session_id", lambda _d: "calc:doc-1")
    build_cell_context(MagicMock(), doc, "x", on_main=True)
    monkeypatch.setattr(_function, "workbook_session_id", lambda _d: None)
    build_cell_context(MagicMock(), doc, "x", on_main=True)
    assert seen_shared == [True, False]


def test_failed_init_read_names_no_init_session(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///fake_init_fail.ods")

    def _boom(_doc: Any, *, shared_session: bool = False) -> dict[str, Any]:
        raise RuntimeError("read failed")

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", _boom)
    monkeypatch.setattr(_function, "workbook_session_id", lambda _d: "calc:doc-1")
    cell = build_cell_context(MagicMock(), doc, "x", on_main=True)
    assert cell.init_kwargs == {}


@pytest.mark.parametrize("new_result", [42, []], ids=["scalar", "empty_list"])
def test_finalize_python_return_clears_stale_spill_on_scalar_and_empty(
    monkeypatch: pytest.MonkeyPatch, new_result: Any
) -> None:
    doc = CalcDocStub(url="file:///stale-spill.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("stale_code")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()
    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.debounce.cancel_all()
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)

    assert finalize_python_return(_cell(ctx, "stale_code", doc), [10, 20, 30]) == 10.0
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    assert sheet.getCellByPosition(1, 2).getValue() == 20.0
    assert sheet.getCellByPosition(1, 3).getValue() == 30.0

    val = finalize_python_return(_cell(ctx, "stale_code", doc), new_result)
    assert val == (42.0 if new_result == 42 else "")
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert sheet.getCellByPosition(1, 3).getType() == EMPTY
    rec = st.spills[("Sheet1", 1, 1)]
    assert (rec.rows, rec.cols) == (1, 1)


def test_finalize_python_return_off_main_clears_stale_spill(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///stale-spill-off.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("off_stale")')
    sheet.getCellByPosition(1, 2).setValue(20.0)
    sheet.getCellByPosition(1, 3).setValue(30.0)
    ctx = _ctx_with_doc(doc)
    reset_calc_workbook_states()

    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.loaded = True
    st.spills[("Sheet1", 1, 1)] = SpillRecord(
        code="off_stale",
        rows=3,
        cols=1,
        values=(((20.0,), (30.0,)),),
    )

    posted: list[Any] = []
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.framework.queue_executor.main.post", lambda fn: posted.append(fn))
    sheet.getCellByPosition(1, 1).show_result(42)
    val = finalize_python_return(_cell(ctx, "off_stale", doc), 42)
    assert val == 42.0
    assert len(posted) == 1

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    posted[0]()
    st.debounce.flush_for_tests("code:off_stale")
    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert sheet.getCellByPosition(1, 3).getType() == EMPTY
    assert (st.spills[("Sheet1", 1, 1)].rows, st.spills[("Sheet1", 1, 1)].cols) == (1, 1)


def test_finalize_python_return_scalar_with_user_formula_in_old_spill_returns_value_and_keeps_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = CalcDocStub(url="file:///stale-spill-formula.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("stale_uf")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()
    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.debounce.cancel_all()
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)

    finalize_python_return(_cell(ctx, "stale_uf", doc), [10, 20, 30])
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    sheet.getCellByPosition(1, 2).setFormula("=1+1")

    assert finalize_python_return(_cell(ctx, "stale_uf", doc), 42) == 42.0
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    assert sheet.getCellByPosition(1, 2).getFormula() == "=1+1"
    rec = st.spills[("Sheet1", 1, 1)]
    assert (rec.rows, rec.cols) == (3, 1)


def test_finalize_python_return_array_then_scalar_without_flush_does_not_write_stale_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = CalcDocStub(url="file:///array-then-scalar.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("race_code")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()
    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.loaded = True
    st.debounce.cancel_all()
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)

    # 1. Plain array -> scalar -> flush (second schedule replaces first).
    assert finalize_python_return(_cell(ctx, "race_code", doc), [10, 20, 30]) == 10.0
    assert finalize_python_return(_cell(ctx, "race_code", doc), 42) == 42.0
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert sheet.getCellByPosition(1, 3).getType() == EMPTY
    assert ("Sheet1", 1, 1) not in st.spills

    # 2. Already-posted first write runs after the second scalar evaluation.
    scheduled: list[Any] = []
    orig_schedule = st.debounce.schedule

    def _capture_schedule(key: str, delay: float, fn: Any) -> None:
        scheduled.append(fn)
        orig_schedule(key, delay, fn)

    monkeypatch.setattr(st.debounce, "schedule", _capture_schedule)
    assert finalize_python_return(_cell(ctx, "race_code", doc), [10, 20, 30]) == 10.0
    assert finalize_python_return(_cell(ctx, "race_code", doc), 42) == 42.0
    scheduled[0]()
    st.debounce.flush_for_tests("spill:Sheet1:1:1")

    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert sheet.getCellByPosition(1, 3).getType() == EMPTY
    assert ("Sheet1", 1, 1) not in st.spills


def test_finalize_python_return_off_main_array_then_scalar_without_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = CalcDocStub(url="file:///offmain-array-then-scalar.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("off_race")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()
    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.loaded = True
    st.debounce.cancel_all()

    posted: list[Any] = []
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.framework.queue_executor.main.post", lambda fn: posted.append(fn))

    formula_cell = sheet.getCellByPosition(1, 1)
    finalize_python_return(_cell(ctx, "off_race", doc), [10, 20, 30])
    assert finalize_python_return(_cell(ctx, "off_race", doc), 42) == 42.0
    assert len(posted) == 2
    formula_cell.show_result(42)

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    posted[0]()
    posted[1]()
    st.debounce.flush_for_tests("code:off_race")

    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert sheet.getCellByPosition(1, 3).getType() == EMPTY
    assert ("Sheet1", 1, 1) not in st.spills


def test_queued_spill_write_survives_sheet_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.calc.python.sheet_modify import migrate_sheet_rename

    doc = CalcDocStub(url="file:///rename-queued-spill.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("rename_code")')
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()
    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.loaded = True
    st.debounce.cancel_all()
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)

    assert finalize_python_return(_cell(ctx, "rename_code", doc), [10, 20, 30]) == 10.0
    sheet.setName("Renamed")
    migrate_sheet_rename(doc, "Sheet1", "Renamed")
    st.debounce.flush_for_tests("spill:Sheet1:1:1")

    assert sheet.getCellByPosition(1, 2).getValue() == 20.0
    assert sheet.getCellByPosition(1, 3).getValue() == 30.0
    assert ("Renamed", 1, 1) in st.spills
    assert not st.pending_spills


def test_execute_python_addin_image_only_clears_stale_spill(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = CalcDocStub(url="file:///image-clears-spill.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("img_code")')
    sheet.getCellByPosition(1, 2).setValue(20.0)
    sheet.getCellByPosition(1, 3).setValue(30.0)
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()
    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.loaded = True
    st.spills[("Sheet1", 1, 1)] = SpillRecord(
        code="img_code",
        rows=3,
        cols=1,
        values=(((20.0,), (30.0,)),),
    )

    img_payload = {"__wa_payload__": "image", "format": "png", "data": b"\x00"}
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": img_payload})
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    monkeypatch.setattr(_image_egress, "insert_image_result_on_sheet", lambda *_a, **_k: None)

    out = _function.execute_python_addin(ctx, "img_code", doc=doc)
    assert out == "Image inserted"
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert sheet.getCellByPosition(1, 3).getType() == EMPTY
    assert (st.spills[("Sheet1", 1, 1)].rows, st.spills[("Sheet1", 1, 1)].cols) == (1, 1)


@pytest.mark.parametrize(
    "error_kind",
    ["worker_error", "helper_error_dict", "image_egress_error", "size_error"],
)
def test_execute_python_addin_error_clears_stale_spill(monkeypatch: pytest.MonkeyPatch, error_kind: str) -> None:
    doc = CalcDocStub(url=f"file:///error-clears-spill-{error_kind}.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("err_code")')
    sheet.getCellByPosition(1, 2).setValue(20.0)
    sheet.getCellByPosition(1, 3).setValue(30.0)
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()
    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.loaded = True
    st.spills[("Sheet1", 1, 1)] = SpillRecord(
        code="err_code",
        rows=3,
        cols=1,
        values=(((20.0,), (30.0,)),),
    )

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)

    if error_kind == "worker_error":
        monkeypatch.setattr(
            _function,
            "run_code_in_user_venv",
            lambda *_a, **_k: {"status": "error", "code": "EXECUTION_ERROR", "message": "boom"},
        )
    elif error_kind == "helper_error_dict":
        monkeypatch.setattr(
            _function,
            "run_code_in_user_venv",
            lambda *_a, **_k: {"status": "ok", "result": {"status": "error", "code": "VALUE_ERROR", "message": "bad"}},
        )
    elif error_kind == "image_egress_error":
        img_payload = {"__wa_payload__": "image", "format": "png", "data": b"\x00"}
        monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": img_payload})

        def _raise_img(*_a, **_k):
            raise _image_egress.ImageEgressError("img fail")

        monkeypatch.setattr(_image_egress, "insert_image_result_on_sheet", _raise_img)
    elif error_kind == "size_error":
        monkeypatch.setattr(_function, "check_python_data_size", lambda *_a, **_k: "too many cells")

    _function.execute_python_addin(ctx, "err_code", data=((1.0,),), doc=doc)
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    assert sheet.getCellByPosition(1, 2).getType() == EMPTY
    assert sheet.getCellByPosition(1, 3).getType() == EMPTY
    assert (st.spills[("Sheet1", 1, 1)].rows, st.spills[("Sheet1", 1, 1)].cols) == (1, 1)


@pytest.mark.parametrize(
    "status_code",
    ["VENV_NOT_FOUND", "VENV_TIMEOUT", "EXECUTION_TIMEOUT", "USER_STOPPED"],
)
def test_execute_python_addin_setup_or_stop_keeps_stale_spill(
    monkeypatch: pytest.MonkeyPatch,
    status_code: str,
) -> None:
    doc = CalcDocStub(url=f"file:///setup-stop-keeps-spill-{status_code}.ods", selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    sheet.getCellByPosition(1, 1).setFormula('=PY("err_code")')
    sheet.getCellByPosition(1, 2).setValue(20.0)
    sheet.getCellByPosition(1, 3).setValue(30.0)
    ctx = _ctx_with_doc(doc)

    reset_calc_workbook_states()
    st = WorkbookState.for_doc(doc)
    assert st is not None
    st.loaded = True
    st.spills[("Sheet1", 1, 1)] = SpillRecord(
        code="err_code",
        rows=3,
        cols=1,
        values=(((20.0,), (30.0,)),),
    )

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "error", "code": status_code, "message": "stopped"},
    )

    out = _function.execute_python_addin(ctx, "err_code", doc=doc)
    assert isinstance(out, str)
    st.debounce.flush_for_tests("spill:Sheet1:1:1")
    assert sheet.getCellByPosition(1, 2).getValue() == 20.0
    assert sheet.getCellByPosition(1, 3).getValue() == 30.0
    assert (st.spills[("Sheet1", 1, 1)].rows, st.spills[("Sheet1", 1, 1)].cols) == (3, 1)


def _formula_sheet(code: str, url: str) -> tuple[Any, Any, Any]:
    doc = CalcDocStub(url=url, selection="B2")
    sheet = doc.getSheets().getByName("Sheet1")
    cell = sheet.getCellByPosition(1, 1)
    cell.setFormula(f'=PY("{code}")')
    return doc, sheet, cell


@pytest.mark.parametrize("result", [42, "hello"])
def test_execute_python_addin_non_image_recalc_clears_stale_plot(
    monkeypatch: pytest.MonkeyPatch, result: Any
) -> None:
    """A scalar or text recalc removes this cell's plots and leaves other shapes."""
    reset_calc_workbook_states()
    doc, sheet, b2 = _formula_sheet("scalar_code", f"file:///stale-plot-{result}.ods")
    c2 = sheet.getCellByPosition(2, 1)
    slot0 = _formula_plot("WriterAgentPlot", b2)
    slot1 = _formula_plot("WriterAgentPlot_2", b2)
    user = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "Picture 1", b2)
    other = _formula_plot("WriterAgentPlot", c2)
    page = _DrawPage([slot0, slot1, user, other])
    sheet.DrawPage = page

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    _silence_py_host(monkeypatch)
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": result})

    out = _function.execute_python_addin(_ctx_with_doc(doc), "scalar_code", doc=doc)
    assert out == (42.0 if result == 42 else "hello")
    assert slot0 not in page.shapes
    assert slot1 not in page.shapes
    assert user in page.shapes
    assert other in page.shapes


@pytest.mark.parametrize("error_kind", ["worker_error", "helper_error_dict", "size_error", "unexpected_exception"])
def test_execute_python_addin_error_clears_stale_plot(monkeypatch: pytest.MonkeyPatch, error_kind: str) -> None:
    """A data-size error, a helper error, a worker error, or an unexpected exception removes the plot."""
    reset_calc_workbook_states()
    doc, sheet, b2 = _formula_sheet("err_code", f"file:///err-plot-{error_kind}.ods")
    plot = _formula_plot("WriterAgentPlot", b2)
    page = _DrawPage([plot])
    sheet.DrawPage = page

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    _silence_py_host(monkeypatch)
    if error_kind == "worker_error":
        monkeypatch.setattr(
            _function,
            "run_code_in_user_venv",
            lambda *_a, **_k: {"status": "error", "code": "EXECUTION_ERROR", "message": "boom"},
        )
    elif error_kind == "helper_error_dict":
        monkeypatch.setattr(
            _function,
            "run_code_in_user_venv",
            lambda *_a, **_k: {"status": "ok", "result": {"status": "error", "code": "VALUE_ERROR", "message": "bad"}},
        )
    elif error_kind == "size_error":
        monkeypatch.setattr(_function, "check_python_data_size", lambda *_a, **_k: "too many cells")
    else:
        def _boom(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr(_function, "run_code_in_user_venv", _boom)

    data = ((1.0,),) if error_kind == "size_error" else None
    _function.execute_python_addin(_ctx_with_doc(doc), "err_code", data=data, doc=doc)
    assert plot not in page.shapes


@pytest.mark.parametrize(
    "status_code",
    ["VENV_NOT_FOUND", "VENV_TIMEOUT", "EXECUTION_TIMEOUT", "USER_STOPPED"],
)
def test_execute_python_addin_setup_or_stop_keeps_stale_plot(
    monkeypatch: pytest.MonkeyPatch,
    status_code: str,
) -> None:
    """A missing venv, a timeout, or a stopped run leaves the previous plot on the sheet."""
    reset_calc_workbook_states()
    doc, sheet, b2 = _formula_sheet("err_code", f"file:///keep-plot-{status_code}.ods")
    plot = _formula_plot("WriterAgentPlot", b2)
    page = _DrawPage([plot])
    sheet.DrawPage = page

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    _silence_py_host(monkeypatch)
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda *_a, **_k: {"status": "error", "code": status_code, "message": "stopped"},
    )

    out = _function.execute_python_addin(_ctx_with_doc(doc), "err_code", doc=doc)
    assert isinstance(out, str)
    assert plot in page.shapes


def test_execute_python_addin_off_main_non_image_recalc_clears_stale_plot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off the UI thread the plot stays until the posted clear runs on the main thread."""
    reset_calc_workbook_states()
    doc, sheet, b2 = _formula_sheet("off_plot", "file:///off-plot.ods")
    plot = _formula_plot("WriterAgentPlot", b2)
    page = _DrawPage([plot])
    sheet.DrawPage = page

    posted: list[Any] = []
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.framework.queue_executor.main.post", lambda fn: posted.append(fn))
    _silence_py_host(monkeypatch)
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": 42})

    b2.show_result(42)
    out = _function.execute_python_addin(_ctx_with_doc(doc), "off_plot", doc=doc)
    assert out == 42.0
    assert plot in page.shapes
    assert len(posted) == 1

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    posted[0]()
    st = WorkbookState.known(doc)
    assert st is not None
    st.debounce.flush_for_tests("code:off_plot")
    assert plot not in page.shapes


def test_non_image_recalc_keeps_tool_plot(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tool plot owned by B2 stays when B2 recalculates to a number; the formula's plot does not."""
    reset_calc_workbook_states()
    doc, sheet, b2 = _formula_sheet("scalar_code", "file:///tool-plot-survives.ods")
    tool = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot", b2)
    addr = b2.getCellAddress()
    _set_tag(tool, _format_plot_tag((addr.Column, addr.Row), (addr.Column, addr.Row)))
    formula = _formula_plot("WriterAgentPlot_2", b2)
    page = _DrawPage([tool, formula])
    sheet.DrawPage = page

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    _silence_py_host(monkeypatch)
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": 42})

    out = _function.execute_python_addin(_ctx_with_doc(doc), "scalar_code", doc=doc)
    assert out == 42.0
    assert tool in page.shapes
    assert formula not in page.shapes


def test_non_image_recalc_keeps_result_when_plot_tag_reread_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plot-tag read that fails while clearing must not replace a real result such as 42."""
    reset_calc_workbook_states()
    doc, sheet, b2 = _formula_sheet("scalar_code", "file:///tag-read-fail.ods")
    plot = _formula_plot("WriterAgentPlot", b2)
    page = _DrawPage([plot])
    sheet.DrawPage = page
    reads = {"n": 0}
    original = plot.getPropertyValue

    def _flaky(key: str) -> Any:
        if key == "UserDefinedAttributes":
            reads["n"] += 1
            if reads["n"] > 1:
                raise RuntimeError("plot tag unreadable")
        return original(key)

    plot.getPropertyValue = _flaky
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    _silence_py_host(monkeypatch)
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": 42})

    out = _function.execute_python_addin(_ctx_with_doc(doc), "scalar_code", doc=doc)

    # Revert target: best_effort around the recalc clear in clear_image_results_on_sheet.
    assert reads["n"] >= 2
    assert out == 42.0
    assert plot in page.shapes


def test_off_main_non_image_recalc_skips_locate_when_no_plots(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no plot slot and no WriterAgent image: note, the posted clear does not locate the formula cell."""
    reset_calc_workbook_states()
    doc, sheet, _b2 = _formula_sheet("off_plot", "file:///off-no-plot.ods")
    sheet.DrawPage = _DrawPage([])
    sheet.getAnnotations = lambda: _NoteList([])

    posted: list[Any] = []
    located: list[str] = []
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.framework.queue_executor.main.post", lambda fn: posted.append(fn))
    _silence_py_host(monkeypatch)
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": 42})

    import plugin.calc.python.deferred_results as _deferred

    real_locate = _deferred.locate_formula_origins

    def _spy_locate(target_doc: Any, code: str, limit: int | None = None) -> Any:
        located.append(code)
        return real_locate(target_doc, code, limit=limit)

    monkeypatch.setattr(_deferred, "locate_formula_origins", _spy_locate)

    _b2.show_result(42)
    out = _function.execute_python_addin(_ctx_with_doc(doc), "off_plot", doc=doc)
    assert out == 42.0
    assert len(posted) == 1
    assert located == []

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    posted[0]()
    st = WorkbookState.known(doc)
    assert st is not None
    # An unloaded registry still looks for an old spill; this skip is for a loaded workbook with none.
    st.loaded = True
    st.debounce.flush_for_tests("code:off_plot")
    assert located == []


def test_off_main_non_image_recalc_removes_stale_image_note_without_plot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plot-free workbook still drops a stale WriterAgent image: note when the cell returns a scalar."""
    reset_calc_workbook_states()
    doc, sheet, b2 = _formula_sheet("off_note", "file:///off-image-note.ods")
    sheet.DrawPage = _DrawPage([])
    note_text = f"{_IMAGE_ANNOTATION_PREFIX}could not place plot"
    b2.getAnnotation = lambda: SimpleNamespace(getString=lambda: note_text)
    note = SimpleNamespace(
        getString=lambda: note_text,
        getPosition=lambda: SimpleNamespace(Column=1, Row=1),
    )
    notes = _NoteList([note])
    sheet.getAnnotations = lambda: notes

    posted: list[Any] = []
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.framework.queue_executor.main.post", lambda fn: posted.append(fn))
    _silence_py_host(monkeypatch)
    monkeypatch.setattr(_function, "run_code_in_user_venv", lambda *_a, **_k: {"status": "ok", "result": 42})

    b2.show_result(42)
    out = _function.execute_python_addin(_ctx_with_doc(doc), "off_note", doc=doc)
    assert out == 42.0
    assert notes.items == [note]
    assert len(posted) == 1

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    posted[0]()
    st = WorkbookState.known(doc)
    assert st is not None
    st.debounce.flush_for_tests("code:off_note")

    # Revert target: image_egress_cells treats a WriterAgent image: note as egress.
    assert notes.items == []


def test_py_cell_inserts_only_the_current_figure(monkeypatch) -> None:
    from tests.scripting.sandbox_support import sandbox_run

    recorded: list[tuple[dict[str, Any], int]] = []
    monkeypatch.setattr(_function, "_record_py_diagnostic", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    monkeypatch.setattr(_function, "_clear_old_spill", lambda *_a, **_k: None)
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda code, **kw: sandbox_run(code, one_figure=kw.get("one_figure", False)),
    )
    monkeypatch.setattr(
        _image_egress,
        "insert_image_result_on_sheet",
        lambda img, **kw: recorded.append((img, kw["image_count"])),
    )

    code = (
        "import matplotlib.pyplot as plt\n"
        "f1 = plt.figure(); a1 = f1.add_subplot(); a1.set_gid('first'); a1.plot([1])\n"
        "f2 = plt.figure(); a2 = f2.add_subplot(); a2.set_gid('second'); a2.plot([2, 3])\n"
        "plt.plot([4, 5])"
    )
    doc = CalcDocStub()
    doc.getSheets().getByName("Sheet1").getCellByPosition(0, 0).setFormula(PyFormula.compose(code))
    _function.execute_python_addin(_ctx_with_doc(doc), code, doc=doc)
    assert len(recorded) == 1
    img, image_count = recorded[0]
    assert image_count == 1
    svg = img["data"].decode("utf-8")
    assert 'id="second"' in svg
    assert 'id="first"' not in svg


def test_execute_python_addin_returns_spill_echo_without_running_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the located origin is in state.spill_echo, return it without running Python or queuing a spill."""
    reset_calc_workbook_states()
    doc, _sheet, _b2 = _formula_sheet("echo_code", "file:///echo.ods")
    state = WorkbookState.for_doc(doc)
    assert state is not None

    runs: list[str] = []
    diagnostics: list[str] = []
    image_clears: list[Any] = []
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    monkeypatch.setattr("plugin.scripting.document_scripts.build_python_eval_init_kwargs", lambda *_a, **_k: {})
    monkeypatch.setattr(_function, "workbook_session_id", lambda *_a, **_k: None)
    monkeypatch.setattr(
        _function,
        "run_code_in_user_venv",
        lambda code, **_k: runs.append(code) or {"status": "ok", "result": [[99.0, 100.0]]},
    )
    monkeypatch.setattr(
        _function,
        "_record_py_diagnostic",
        lambda code, *_a, **_k: diagnostics.append(code),
    )
    monkeypatch.setattr(
        _function,
        "clear_image_results_on_sheet",
        lambda _doc, origin: image_clears.append(origin),
    )

    try:
        state.spill_echo = {("Sheet1", 1, 1): 0.0}
        out = _function.execute_python_addin(_ctx_with_doc(doc), "echo_code", doc=doc)
        assert out == 0.0
        assert runs == []
        assert diagnostics == []
        assert image_clears == []
        assert not state.pending_spills
        assert not state.debounce.pending_for_tests()

        state.spill_echo = {}
        out = _function.execute_python_addin(_ctx_with_doc(doc), "echo_code", doc=doc)
        assert out == 99.0
        assert runs == ["echo_code"]
        assert len(image_clears) == 1
        assert ("Sheet1", 1, 1) in state.pending_spills
    finally:
        WorkbookState.forget_key(state.key)
