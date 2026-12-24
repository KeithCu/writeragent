# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.app import get_tools
from plugin.calc.error_detector import MAX_EXPLAINED_ERRORS
from plugin.calc.errors import DetectErrors, MAX_SUSPICIOUS_SCAN_CELLS, find_suspicious
from plugin.calc.suspicious_cells import SuspiciousCell
from plugin.framework.errors import DocumentDisposedError


class _FakeBlock:
    def __init__(self, formulas: tuple[tuple[str, ...], ...], values: tuple[tuple[Any, ...], ...]) -> None:
        self._formulas = formulas
        self._values = values
        self.formula_reads = 0
        self.data_reads = 0

    def getFormulaArray(self) -> tuple[tuple[str, ...], ...]:
        self.formula_reads += 1
        return self._formulas

    def getDataArray(self) -> tuple[tuple[Any, ...], ...]:
        self.data_reads += 1
        return self._values


class _FakeSheet:
    def __init__(
        self,
        name: str,
        used: tuple[int, int, int, int],
        formulas: tuple[tuple[str, ...], ...] = (("",),),
        values: tuple[tuple[Any, ...], ...] = (("",),),
    ) -> None:
        self._name = name
        self._used = SimpleNamespace(
            StartColumn=used[0], StartRow=used[1], EndColumn=used[2], EndRow=used[3]
        )
        self.block = _FakeBlock(formulas, values)
        self.range_reads = 0

    def getName(self) -> str:
        return self._name

    def createCursor(self) -> Any:
        used = self._used
        return SimpleNamespace(
            gotoStartOfUsedArea=lambda _expand: None,
            gotoEndOfUsedArea=lambda _expand: None,
            getRangeAddress=lambda: used,
        )

    def getCellRangeByPosition(self, _c1: int, _r1: int, _c2: int, _r2: int) -> _FakeBlock:
        self.range_reads += 1
        return self.block


def _typed_gap_sheet(name: str = "Sheet1") -> _FakeSheet:
    """Eight-row sheet with A1:A8 inputs, B1:B8 formulas =A*2, and typed 17 at B4."""
    formulas = tuple(
        (str(row + 1), "17" if row == 3 else f"=A{row + 1}*2")
        for row in range(8)
    )
    values = tuple(
        (float(row + 1), 17.0 if row == 3 else float((row + 1) * 2))
        for row in range(8)
    )
    return _FakeSheet(name, (0, 0, 1, 7), formulas, values)


@pytest.mark.parametrize("invalid_range", [[""], [123], {"a": 1}])
def test_detect_errors_invalid_range(invalid_range):
    ctx = MagicMock()
    tool = DetectErrors()

    with patch("plugin.calc.errors.ErrorDetector") as mock_detector:
        res = tool.execute(ctx, range=invalid_range)

    assert res["status"] == "error"
    assert res.get("code") == "INVALID_PARAM"
    mock_detector.assert_not_called()


def test_detect_errors_single_range():
    ctx = MagicMock()
    tool = DetectErrors()

    with patch("plugin.calc.errors.CalcBridge"), \
         patch("plugin.calc.errors.CellInspector"), \
         patch("plugin.calc.errors.ErrorDetector") as mock_detector_cls:
        instance = mock_detector_cls.return_value
        instance.detect_and_explain.return_value = {
            "range": "A1:A2",
            "total_error_count": 1,
            "error_count": 1,
            "truncated": False,
            "errors": [{"address": "Sheet1.A1"}],
        }
        instance.resolve_area.return_value = (_FakeSheet("Sheet1", (0, 0, 0, 0)), (0, 0, 0, 0))

        res = tool.execute(ctx, range=" A1:A2 ")

    assert res["status"] == "ok"
    instance.detect_and_explain.assert_called_once_with(range_str="A1:A2")
    assert res["result"] is instance.detect_and_explain.return_value
    assert "ranges" not in res["result"]
    assert "suspicious_note" not in res["result"]


def test_detect_errors_multi_range_aggregates():
    ctx = MagicMock()
    tool = DetectErrors()

    result1 = {
        "range": "A1:A2",
        "total_error_count": 5,
        "error_count": 2,
        "truncated": True,
        "errors": [{"address": "Sheet1.A1"}, {"address": "Sheet1.A2"}],
    }
    result2 = {
        "range": "B1:B2",
        "total_error_count": 0,
        "error_count": 0,
        "truncated": False,
        "errors": [],
    }

    with patch("plugin.calc.errors.CalcBridge"), \
         patch("plugin.calc.errors.CellInspector"), \
         patch("plugin.calc.errors.ErrorDetector") as mock_detector_cls:
        instance = mock_detector_cls.return_value
        instance.detect_and_explain.side_effect = [result1, result2]
        instance.resolve_area.return_value = (_FakeSheet("Sheet1", (0, 0, 0, 0)), (0, 0, 0, 0))

        res = tool.execute(ctx, range=["A1:A2", "B1:B2"])

    assert res["status"] == "ok"
    data = res["result"]
    assert data["ranges"] == ["A1:A2", "B1:B2"]
    assert data["total_error_count"] == 5
    assert data["error_count"] == 2
    assert data["truncated"] is True
    assert data["hint"].startswith("First 2 of 5.")
    assert data["errors"] == result1["errors"]
    assert "suspicious_note" not in res["result"]


def test_error_detect_registry_rejects_bad_range_as_invalid_param():
    ctx = MagicMock()
    with patch("plugin.calc.errors.ErrorDetector") as mock_detector:
        res = get_tools().get("detect_errors").execute_safe(ctx, range=[123])
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    mock_detector.assert_not_called()


def test_find_suspicious_caps_with_likely_first():
    formulas = tuple((f"=B{row + 1}",) for row in range(60))
    values = tuple((1.0,) for _idx in range(60))
    sheet = _FakeSheet("Sheet1", (0, 0, 0, 59), formulas, values)
    detector = MagicMock()
    detector.resolve_area.return_value = (sheet, (0, 0, 0, 59))
    findings = [
        SuspiciousCell(row=row, column=0, kind="different", confidence="maybe", reason=f"m{row}")
        for row in range(51)
    ] + [
        SuspiciousCell(row=51, column=0, kind="typed", confidence="likely", reason="typed number")
    ]

    with patch("plugin.calc.errors.suspicious_cells", return_value=findings):
        res = find_suspicious(detector, ["A1:A60"])

    assert res["suspicious_count"] == 52
    assert len(res["suspicious"]) == MAX_EXPLAINED_ERRORS
    assert res["suspicious_truncated"] is True
    assert "suspicious_note" not in res
    assert res["suspicious"][0]["confidence"] == "likely"
    assert res["suspicious"][0]["address"] == "Sheet1.A52"
    assert res["suspicious"][1]["confidence"] == "maybe"
    assert res["suspicious"][1]["address"] == "Sheet1.A1"


def test_find_suspicious_skips_oversized_sheet_with_note():
    big = _FakeSheet("Huge", (0, 0, 0, MAX_SUSPICIOUS_SCAN_CELLS))
    only_big = MagicMock()
    only_big.resolve_area.return_value = (big, (0, 0, 0, 10))

    res_only = find_suspicious(only_big, ["Huge.A1:A11"])
    assert res_only["suspicious"] == []
    assert res_only["suspicious_count"] == 0
    assert res_only["suspicious_truncated"] is False
    assert "Huge" in res_only["suspicious_note"]
    assert big.range_reads == 0
    assert big.block.formula_reads == 0
    assert big.block.data_reads == 0

    small = _typed_gap_sheet("Small")
    both = MagicMock()
    both.resolve_area.side_effect = [(big, (0, 0, 0, 10)), (small, (0, 0, 1, 7))]

    res_both = find_suspicious(both, ["Huge.A1:A11", "Small.A1:B8"])
    assert big.range_reads == 0
    assert big.block.formula_reads == 0
    assert "Huge" in res_both["suspicious_note"]
    assert res_both["suspicious_count"] == 1
    assert [item["address"] for item in res_both["suspicious"]] == ["Small.B4"]


def test_detect_errors_keeps_errors_when_suspicious_check_fails():
    ctx = MagicMock()
    tool = DetectErrors()
    sheet = _typed_gap_sheet("Sheet1")

    with patch("plugin.calc.errors.CalcBridge"), \
         patch("plugin.calc.errors.CellInspector"), \
         patch("plugin.calc.errors.ErrorDetector") as mock_detector_cls, \
         patch("plugin.calc.errors.suspicious_cells", side_effect=RuntimeError("boom")):
        instance = mock_detector_cls.return_value
        instance.detect_and_explain.return_value = {
            "range": "A1:B8",
            "total_error_count": 1,
            "error_count": 1,
            "truncated": False,
            "errors": [{"address": "Sheet1.B1"}],
        }
        instance.resolve_area.return_value = (sheet, (0, 0, 1, 7))

        res = tool.execute(ctx, range="A1:B8")

    assert res["status"] == "ok"
    data = res["result"]
    assert data["error_count"] == 1
    assert data["errors"] == [{"address": "Sheet1.B1"}]
    assert data["suspicious"] == []
    assert data["suspicious_count"] == 0
    assert data["suspicious_truncated"] is False
    assert data["suspicious_note"]


def test_find_suspicious_reraises_disposal():
    detector = MagicMock()
    detector.resolve_area.side_effect = DocumentDisposedError("gone")

    with pytest.raises(DocumentDisposedError):
        find_suspicious(detector, ["A1:B8"])


def test_detect_errors_overlapping_ranges_list_a_cell_once():
    ctx = MagicMock()
    tool = DetectErrors()
    sheet = _typed_gap_sheet("Sheet1")
    empty_res = {
        "range": "B1:B6",
        "total_error_count": 0,
        "error_count": 0,
        "truncated": False,
        "errors": [],
    }

    with patch("plugin.calc.errors.CalcBridge"), \
         patch("plugin.calc.errors.CellInspector"), \
         patch("plugin.calc.errors.ErrorDetector") as mock_detector_cls:
        instance = mock_detector_cls.return_value
        instance.detect_and_explain.side_effect = [dict(empty_res), dict(empty_res, range="B3:B8")]
        instance.resolve_area.side_effect = [(sheet, (1, 0, 1, 5)), (sheet, (1, 2, 1, 7))]

        res = tool.execute(ctx, range=["B1:B6", "B3:B8"])

    assert res["status"] == "ok"
    data = res["result"]
    assert data["suspicious_count"] == 1
    assert len(data["suspicious"]) == 1
    assert data["suspicious"][0]["address"] == "Sheet1.B4"
    assert data["suspicious"][0]["formula"] == "17"
    assert data["suspicious"][0]["kind"] == "typed"
    assert data["suspicious"][0]["confidence"] == "likely"
    assert sheet.block.formula_reads == 1
    assert sheet.block.data_reads == 1
