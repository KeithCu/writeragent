"""Unit tests for SheetAnalyzer helpers, including Calc chat context."""

from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from plugin.calc.analyzer import SheetAnalyzer, _header_text, get_calc_context_for_chat
from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException


def test_get_sheet_summary_used_range_letters():
    bridge = MagicMock()
    sheet = bridge.sheet_or_active.return_value
    sheet.getName.return_value = "Sheet1"
    addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=1, EndRow=2)
    sheet.createCursor.return_value.getRangeAddress.return_value = addr
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("Name", "Amt"),)
    sheet.getCharts.return_value.getCount.return_value = 0
    sheet.getCharts.return_value.getElementNames.return_value = ()
    sheet.getAnnotations.return_value.getCount.return_value = 0
    sheet.getPropertyValue.return_value = False
    sheet.DrawPage.getCount.return_value = 0

    summary = SheetAnalyzer(bridge).get_sheet_summary()

    assert summary["used_range"] == "A1:B3"


def test_get_sheet_summary_reraises_raw_disposed_exception():
    bridge = MagicMock()
    bridge.sheet_or_active.side_effect = DisposedException("Binary URP bridge disposed during call")
    with pytest.raises(DisposedException, match="URP"):
        SheetAnalyzer(bridge).get_sheet_summary()


def test_get_sheet_summary_missing_sheet_is_uno_object_error():
    from plugin.app import get_tools

    doc = MagicMock()
    sheets = doc.getSheets.return_value
    sheets.hasByName.side_effect = lambda name: name in ("Sheet1", "Data")
    sheets.getElementNames.return_value = ("Sheet1", "Data")

    tool = get_tools().get("get_sheet_summary")
    assert tool is not None
    res = tool.execute_safe(SimpleNamespace(doc=doc), sheet="Nope")

    assert res["status"] == "error"
    assert res["code"] == "UNO_OBJECT_ERROR"
    assert "Available: Sheet1, Data" in res["message"]
    assert "sheet_list" in res["details"]["hint"]


def test_get_calc_context_for_chat_requires_ctx():
    with pytest.raises(ValueError, match="ctx is required"):
        get_calc_context_for_chat(object())


def test_get_calc_context_for_chat_omits_leading_underscore_sheets():
    summary = {
        "sheet_name": "Sheet1",
        "used_range": "A1:B2",
        "row_count": 2,
        "col_count": 2,
        "headers": ["A", "B"],
    }
    analyzer = MagicMock()
    analyzer.get_sheet_summary.return_value = summary
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/demo.ods"
    model.getSheets.return_value.getElementNames.return_value = (
        "Sheet1",
        "_foo",
        "__Anonymous_Sheet_DB__0",
    )
    controller = MagicMock()
    controller.getSelection.return_value = None
    model.getCurrentController.return_value = controller
    bridge = MagicMock()
    bridge.get_active_sheet.return_value.getName.return_value = "Sheet1"
    with (
        patch("plugin.calc.analyzer.CalcBridge", return_value=bridge),
        patch("plugin.calc.analyzer.SheetAnalyzer", return_value=analyzer),
    ):
        text = get_calc_context_for_chat(model, ctx=object())
    assert "Sheets: ['Sheet1']" in text
    assert "_foo" not in text
    assert "__Anonymous_Sheet_DB__0" not in text
    assert "Active Sheet: Sheet1" in text


@pytest.mark.parametrize("raw_disposed", [False, True], ids=["document-disposed-error", "raw-disposed-exception"])
def test_get_calc_context_for_chat_disposed(raw_disposed):
    exc = DisposedException("stale") if raw_disposed else DocumentDisposedError("stale")
    model = MagicMock()
    model.supportsService.side_effect = lambda s: s == "com.sun.star.sheet.SpreadsheetDocument"
    model.getCurrentController.return_value.getActiveSheet.return_value.getName.return_value = "Sheet1"
    with patch("plugin.calc.analyzer.SheetAnalyzer.get_sheet_summary", side_effect=exc):
        with pytest.raises(DocumentDisposedError):
            get_calc_context_for_chat(model, 1000, ctx=MagicMock())


def test_header_text_normalization():
    assert _header_text(None) is None
    assert _header_text("") is None
    assert _header_text(2024.0) == "2024"
    assert _header_text(0.0) == "0"
    assert _header_text("Name") == "Name"
    assert _header_text("A, B") == "A, B"
    assert _header_text(1e16) == "1e+16"


def test_get_sheet_summary_header_normalization():
    bridge = MagicMock()
    sheet = bridge.sheet_or_active.return_value
    sheet.getName.return_value = "Sheet1"
    addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=4, EndRow=1)
    sheet.createCursor.return_value.getRangeAddress.return_value = addr
    header_range = sheet.getCellRangeByPosition.return_value
    header_range.getDataArray.return_value = (
        ("Name", 2024.0, 0.0, "A, B", ""),
    )

    def _header_cell(col, _row):
        cell = MagicMock()
        cell.getString.return_value = "2024" if col == 1 else "0"
        return cell

    header_range.getCellByPosition.side_effect = _header_cell
    sheet.getCharts.return_value.getCount.return_value = 0
    sheet.getCharts.return_value.getElementNames.return_value = ()
    sheet.getAnnotations.return_value.getCount.return_value = 0
    sheet.getPropertyValue.return_value = False
    sheet.DrawPage.getCount.return_value = 0

    summary = SheetAnalyzer(bridge).get_sheet_summary()
    assert summary["headers"] == ["Name", "2024", "0", "A, B", None]


def test_get_sheet_summary_header_uses_display_string_for_formatted_dates():
    bridge = MagicMock()
    sheet = bridge.sheet_or_active.return_value
    sheet.getName.return_value = "Sheet1"
    addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=2, EndRow=1)
    sheet.createCursor.return_value.getRangeAddress.return_value = addr
    header_range = sheet.getCellRangeByPosition.return_value
    header_range.getDataArray.return_value = (("Name", 46239.0, "Amount"),)
    header_range.getCellByPosition.return_value.getString.return_value = "2026-08-05"
    sheet.getCharts.return_value.getCount.return_value = 0
    sheet.getCharts.return_value.getElementNames.return_value = ()
    sheet.getAnnotations.return_value.getCount.return_value = 0
    sheet.getPropertyValue.return_value = False
    sheet.DrawPage.getCount.return_value = 0

    summary = SheetAnalyzer(bridge).get_sheet_summary()
    assert summary["headers"] == ["Name", "2026-08-05", "Amount"]
    header_range.getCellByPosition.assert_called_once_with(1, 0)


def test_get_calc_context_for_chat_caps_columns_at_100():
    headers = [f"Col{i}" for i in range(105)]
    summary = {
        "sheet_name": "Sheet1",
        "used_range": "A1:DA1",
        "row_count": 1,
        "col_count": 105,
        "headers": headers,
    }
    analyzer = MagicMock()
    analyzer.get_sheet_summary.return_value = summary
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/demo.ods"
    model.getSheets.return_value.getElementNames.return_value = ("Sheet1",)
    bridge = MagicMock()
    bridge.get_active_sheet.return_value.getName.return_value = "Sheet1"
    controller = MagicMock()
    controller.getSelection.return_value = None
    model.getCurrentController.return_value = controller
    with (
        patch("plugin.calc.analyzer.CalcBridge", return_value=bridge),
        patch("plugin.calc.analyzer.SheetAnalyzer", return_value=analyzer),
    ):
        text = get_calc_context_for_chat(model, ctx=object())
    assert "Col0" in text
    assert "Col99" in text
    assert "(+5 more columns)" in text
    assert "Col100" not in text


def test_get_calc_context_for_chat_truncation():
    summary = {
        "sheet_name": "Sheet1",
        "used_range": "A1:B10",
        "row_count": 10,
        "col_count": 2,
        "headers": ["ColA", "ColB"],
    }
    analyzer = MagicMock()
    analyzer.get_sheet_summary.return_value = summary
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/demo.ods"
    model.getSheets.return_value.getElementNames.return_value = ("Sheet1",)
    bridge = MagicMock()
    bridge.get_active_sheet.return_value.getName.return_value = "Sheet1"
    controller = MagicMock()
    controller.getSelection.return_value = None
    model.getCurrentController.return_value = controller

    with (
        patch("plugin.calc.analyzer.CalcBridge", return_value=bridge),
        patch("plugin.calc.analyzer.SheetAnalyzer", return_value=analyzer),
    ):
        out = get_calc_context_for_chat(model, max_context=50, ctx=object())
        assert out.endswith("\n\n[... document truncated ...]")
        assert len(out) == 50 + len("\n\n[... document truncated ...]")

        out_neg = get_calc_context_for_chat(model, max_context=-1, ctx=object())
        assert out_neg == "\n\n[... document truncated ...]"

        out_bool = get_calc_context_for_chat(model, max_context=True, ctx=object())
        assert out_bool == "\n\n[... document truncated ...]"


def test_get_calc_context_for_chat_long_selection_truncation():
    summary = {
        "sheet_name": "Sheet1",
        "used_range": "A1:B10",
        "row_count": 10,
        "col_count": 2,
        "headers": ["ColA", "ColB"],
    }
    analyzer = MagicMock()
    analyzer.get_sheet_summary.return_value = summary
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/demo.ods"
    model.getSheets.return_value.getElementNames.return_value = ("Sheet1",)
    bridge = MagicMock()
    bridge.get_active_sheet.return_value.getName.return_value = "Sheet1"
    controller = MagicMock()
    selection = MagicMock()
    addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=1, EndRow=10)
    selection.getRangeAddress.return_value = addr
    controller.getSelection.return_value = selection
    model.getCurrentController.return_value = controller

    inspector = MagicMock()
    inspector.read_range.return_value = [[{"value": "V" * 200}, {"value": "W" * 200}]]

    with (
        patch("plugin.calc.analyzer.CalcBridge", return_value=bridge),
        patch("plugin.calc.analyzer.SheetAnalyzer", return_value=analyzer),
        patch("plugin.calc.analyzer.CellInspector", return_value=inspector),
    ):
        out = get_calc_context_for_chat(model, max_context=150, ctx=object())
    assert out.endswith("\n\n[... document truncated ...]")
    assert len(out) == 150 + len("\n\n[... document truncated ...]")


def test_get_calc_context_for_chat_hidden_active_sheet_omits_selection():
    visible_summary = {
        "sheet_name": "Sales",
        "used_range": "A1:B2",
        "row_count": 2,
        "col_count": 2,
        "headers": ["A", "B"],
    }
    analyzer = MagicMock()
    analyzer.get_sheet_summary.return_value = visible_summary
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/demo.ods"
    model.getSheets.return_value.getElementNames.return_value = (
        "__Anonymous_Sheet_DB__0",
        "Sales",
    )
    bridge = MagicMock()
    bridge.get_active_sheet.return_value.getName.return_value = "__Anonymous_Sheet_DB__0"

    controller = MagicMock()
    selection = MagicMock()
    controller.getSelection.return_value = selection
    model.getCurrentController.return_value = controller

    with (
        patch("plugin.calc.analyzer.CalcBridge", return_value=bridge),
        patch("plugin.calc.analyzer.SheetAnalyzer", return_value=analyzer),
    ):
        text = get_calc_context_for_chat(model, ctx=object())

    assert "Active Tab: __Anonymous_Sheet_DB__0 (internal; not summarized)" in text
    assert "Inspected Sheet: Sales" in text
    assert 'Pass sheet="Sales"' in text
    assert "Selection omitted: the selection belongs to the internal active tab, not the inspected sheet." in text
    assert "Active Sheet: Sales" not in text
    assert "Selection Content (CSV-like):" not in text
    analyzer.get_sheet_summary.assert_called_once_with(sheet_name="Sales", include_extras=False)


@pytest.mark.parametrize("scenario", ["none_controller", "selection_error", "read_range_error"])
def test_get_calc_context_for_chat_selection_failure_preserves_summary(scenario):
    summary = {
        "sheet_name": "Sheet1",
        "used_range": "A1:B2",
        "row_count": 2,
        "col_count": 2,
        "headers": ["A", "B"],
    }
    analyzer = MagicMock()
    analyzer.get_sheet_summary.return_value = summary
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/demo.ods"
    model.getSheets.return_value.getElementNames.return_value = ("Sheet1",)
    bridge = MagicMock()
    bridge.get_active_sheet.return_value.getName.return_value = "Sheet1"

    if scenario == "none_controller":
        model.getCurrentController.return_value = None
    elif scenario == "selection_error":
        controller = MagicMock()
        controller.getSelection.side_effect = RuntimeError("failed to get selection")
        model.getCurrentController.return_value = controller
    else:
        controller = MagicMock()
        selection = MagicMock()
        selection.getRangeAddress.return_value = MagicMock(StartColumn=0, StartRow=0, EndColumn=1, EndRow=1)
        controller.getSelection.return_value = selection
        model.getCurrentController.return_value = controller

    inspector = MagicMock()
    inspector.read_range.side_effect = RuntimeError("range read error")

    with (
        patch("plugin.calc.analyzer.CalcBridge", return_value=bridge),
        patch("plugin.calc.analyzer.SheetAnalyzer", return_value=analyzer),
        patch("plugin.calc.analyzer.CellInspector", return_value=inspector),
    ):
        text = get_calc_context_for_chat(model, ctx=object())

    assert "Active Sheet: Sheet1" in text
    assert "Used Range: A1:B2" in text
    assert "Selection Content (CSV-like):" not in text


def test_get_calc_context_for_chat_disposed_from_read_range():
    summary = {
        "sheet_name": "Sheet1",
        "used_range": "A1:B2",
        "row_count": 2,
        "col_count": 2,
        "headers": ["A", "B"],
    }
    analyzer = MagicMock()
    analyzer.get_sheet_summary.return_value = summary
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/demo.ods"
    model.getSheets.return_value.getElementNames.return_value = ("Sheet1",)
    bridge = MagicMock()
    bridge.get_active_sheet.return_value.getName.return_value = "Sheet1"
    controller = MagicMock()
    selection = MagicMock()
    selection.getRangeAddress.return_value = MagicMock(StartColumn=0, StartRow=0, EndColumn=1, EndRow=1)
    controller.getSelection.return_value = selection
    model.getCurrentController.return_value = controller

    inspector = MagicMock()
    inspector.read_range.side_effect = DisposedException("object disposed")

    with (
        patch("plugin.calc.analyzer.CalcBridge", return_value=bridge),
        patch("plugin.calc.analyzer.SheetAnalyzer", return_value=analyzer),
        patch("plugin.calc.analyzer.CellInspector", return_value=inspector),
    ):
        with pytest.raises(DocumentDisposedError):
            get_calc_context_for_chat(model, ctx=object())


@pytest.mark.parametrize("failing_attr", ["getCharts", "getAnnotations", "getPropertyValue", "DrawPage"])
def test_get_sheet_summary_disposed_on_optional_metric_raises(failing_attr):
    bridge = MagicMock()
    sheet = bridge.sheet_or_active.return_value
    sheet.getName.return_value = "Sheet1"
    addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=1, EndRow=2)
    sheet.createCursor.return_value.getRangeAddress.return_value = addr
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("Name", "Amt"),)

    sheet.getCharts.return_value.getCount.return_value = 0
    sheet.getCharts.return_value.getElementNames.return_value = ()
    sheet.getAnnotations.return_value.getCount.return_value = 0
    sheet.getPropertyValue.return_value = False
    sheet.DrawPage.getCount.return_value = 0

    if failing_attr == "DrawPage":
        type(sheet).DrawPage = PropertyMock(side_effect=DisposedException("DrawPage disposed"))
    elif failing_attr == "getPropertyValue":
        sheet.getPropertyValue.side_effect = DisposedException("property disposed")
    elif failing_attr == "getAnnotations":
        sheet.getAnnotations.side_effect = DisposedException("annotations disposed")
    elif failing_attr == "getCharts":
        sheet.getCharts.side_effect = DisposedException("charts disposed")

    analyzer = SheetAnalyzer(bridge)
    with pytest.raises(DocumentDisposedError):
        analyzer.get_sheet_summary(include_extras=True)


@pytest.mark.parametrize("failing_attr", ["getCharts", "getAnnotations", "getPropertyValue", "DrawPage"])
def test_get_sheet_summary_value_error_on_optional_metric_uses_defaults(failing_attr):
    bridge = MagicMock()
    sheet = bridge.sheet_or_active.return_value
    sheet.getName.return_value = "Sheet1"
    addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=1, EndRow=2)
    sheet.createCursor.return_value.getRangeAddress.return_value = addr
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("Name", "Amt"),)

    sheet.getCharts.return_value.getCount.return_value = 0
    sheet.getCharts.return_value.getElementNames.return_value = ()
    sheet.getAnnotations.return_value.getCount.return_value = 0
    sheet.getPropertyValue.return_value = False
    sheet.DrawPage.getCount.return_value = 0

    if failing_attr == "DrawPage":
        type(sheet).DrawPage = PropertyMock(side_effect=ValueError("no draw page"))
    elif failing_attr == "getPropertyValue":
        sheet.getPropertyValue.side_effect = ValueError("no property")
    elif failing_attr == "getAnnotations":
        sheet.getAnnotations.side_effect = ValueError("no annotations")
    elif failing_attr == "getCharts":
        sheet.getCharts.side_effect = ValueError("no charts")

    analyzer = SheetAnalyzer(bridge)
    summary = analyzer.get_sheet_summary(include_extras=True)
    if failing_attr == "DrawPage":
        assert summary["shape_count"] == 0
    elif failing_attr == "getPropertyValue":
        assert summary["has_merges"] is None
    elif failing_attr == "getAnnotations":
        assert summary["annotation_count"] == 0
    elif failing_attr == "getCharts":
        assert summary["chart_count"] == 0
        assert summary["charts"] == []


def test_get_sheet_summary_include_extras_false_skips_optional_metrics():
    bridge = MagicMock()
    sheet = bridge.sheet_or_active.return_value
    sheet.getName.return_value = "Sheet1"
    addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=1, EndRow=2)
    sheet.createCursor.return_value.getRangeAddress.return_value = addr
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("Name", "Amt"),)

    analyzer = SheetAnalyzer(bridge)
    summary = analyzer.get_sheet_summary(include_extras=False)
    sheet.getCharts.assert_not_called()
    sheet.getAnnotations.assert_not_called()
    sheet.getPropertyValue.assert_not_called()
    assert "chart_count" not in summary
    assert "charts" not in summary
    assert "annotation_count" not in summary
    assert "has_merges" not in summary
    assert "shape_count" not in summary


def test_get_sheet_summary_first_empty_cells():
    bridge = MagicMock()
    sheet = bridge.sheet_or_active.return_value
    sheet.getName.return_value = "Sheet1"
    addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=1, EndRow=2)
    sheet.createCursor.return_value.getRangeAddress.return_value = addr
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("Name", "Amt"),)

    summary = SheetAnalyzer(bridge).get_sheet_summary(include_extras=False)
    assert summary["first_empty_col"] == "C"
    assert summary["first_empty_row"] == 4

    empty_addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=0, EndRow=0)
    sheet.createCursor.return_value.getRangeAddress.return_value = empty_addr
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("",),)
    sheet.getCellRangeByPosition.return_value.getCellByPosition.return_value.getFormula.return_value = ""
    empty_summary = SheetAnalyzer(bridge).get_sheet_summary(include_extras=False)
    assert empty_summary["first_empty_col"] == "A"
    assert empty_summary["first_empty_row"] == 1

    max_col_addr = MagicMock(StartColumn=0, StartRow=0, EndColumn=16383, EndRow=2)
    sheet.createCursor.return_value.getRangeAddress.return_value = max_col_addr
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("Name",),)
    max_summary = SheetAnalyzer(bridge).get_sheet_summary(include_extras=False)
    assert max_summary["first_empty_col"] is None
    assert max_summary["first_empty_row"] == 4


def test_get_sheet_summary_columns_with_letters():
    bridge = MagicMock()
    sheet = bridge.sheet_or_active.return_value
    sheet.getName.return_value = "Sheet1"

    # Used area starts at column B (index 1) with a blank header in C.
    sheet.createCursor.return_value.getRangeAddress.return_value = MagicMock(
        StartColumn=1, StartRow=1, EndColumn=3, EndRow=4
    )
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("Amount", "", "Notes"),)
    summary_b = SheetAnalyzer(bridge).get_sheet_summary(include_extras=False)
    assert summary_b["headers"] == ["Amount", None, "Notes"]
    assert summary_b["columns"] == [
        {"col": "B", "header": "Amount"},
        {"col": "C", "header": None},
        {"col": "D", "header": "Notes"},
    ]

    # Used area starts at column A (index 0).
    sheet.createCursor.return_value.getRangeAddress.return_value = MagicMock(
        StartColumn=0, StartRow=0, EndColumn=1, EndRow=2
    )
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("Name", "Amt"),)
    summary_a = SheetAnalyzer(bridge).get_sheet_summary(include_extras=False)
    assert summary_a["headers"] == ["Name", "Amt"]
    assert summary_a["columns"] == [
        {"col": "A", "header": "Name"},
        {"col": "B", "header": "Amt"},
    ]

    # Empty sheet does not fail (both single blank A1 and empty data array).
    sheet.createCursor.return_value.getRangeAddress.return_value = MagicMock(
        StartColumn=0, StartRow=0, EndColumn=0, EndRow=0
    )
    sheet.getCellRangeByPosition.return_value.getCellByPosition.return_value.getFormula.return_value = ""
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (("",),)
    empty_a1 = SheetAnalyzer(bridge).get_sheet_summary(include_extras=False)
    assert empty_a1["headers"] == [None]
    assert empty_a1["columns"] == [{"col": "A", "header": None}]

    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = ()
    empty_none = SheetAnalyzer(bridge).get_sheet_summary(include_extras=False)
    assert empty_none["headers"] == []
    assert empty_none["columns"] == []
