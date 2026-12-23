# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Calc formula error detection tools.

Each tool is a ToolBase subclass that instantiates CalcBridge,
CellInspector, and ErrorDetector per call using ``ctx.doc``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from plugin.calc.address_utils import format_address, qualify_a1
from plugin.calc.base import CALC_SHEET_PREFIX_NOTE, ToolCalcErrorBase
from plugin.calc.bridge import CalcBridge, used_range_address
from plugin.calc.error_detector import MAX_EXPLAINED_ERRORS, ErrorDetector, truncation_hint
from plugin.calc.inspector import CellInspector
from plugin.calc.suspicious_cells import suspicious_cells
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
from plugin.framework.errors import make_tool_ok, reraise_if_disposed

if TYPE_CHECKING:
    from collections.abc import Sequence

    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)

# The rules run in Python on the UI thread and take several seconds at this size.
MAX_SUSPICIOUS_SCAN_CELLS = 1_000_000


def find_suspicious(detector: ErrorDetector, ranges: Sequence[str]) -> dict[str, Any]:
    """Cells in *ranges* (active sheet if empty) that compute but look wrong.

    The rules compare a cell with its neighbours, so each sheet's whole used area is
    read once and the findings are then limited to the asked ranges.
    """
    found: list[dict[str, Any]] = []
    notes: list[str] = []
    try:
        areas: dict[str, tuple[Any, list[tuple[int, int, int, int]]]] = {}
        targets: Sequence[str | None] = ranges if ranges else (None,)
        for range_str in targets:
            sheet, box = detector.resolve_area(range_str)
            areas.setdefault(sheet.getName(), (sheet, []))[1].append(box)
        for name, (sheet, boxes) in areas.items():
            used = used_range_address(sheet)
            if (used.EndColumn - used.StartColumn + 1) * (used.EndRow - used.StartRow + 1) > MAX_SUSPICIOUS_SCAN_CELLS:
                notes.append(f"Sheet '{name}' was not checked for suspicious cells: it uses more than {MAX_SUSPICIOUS_SCAN_CELLS:,} cells.")
                continue
            block = sheet.getCellRangeByPosition(used.StartColumn, used.StartRow, used.EndColumn, used.EndRow)
            formulas = block.getFormulaArray()
            for cell in suspicious_cells(formulas, block.getDataArray(), name, used.StartRow, used.StartColumn):
                if any(left <= cell.column <= right and top <= cell.row <= bottom for left, top, right, bottom in boxes):
                    found.append({
                        "address": qualify_a1(name, format_address(cell.column, cell.row)),
                        "formula": formulas[cell.row - used.StartRow][cell.column - used.StartColumn],
                        "kind": cell.kind,
                        "confidence": cell.confidence,
                        "reason": cell.reason,
                    })
    except Exception as e:
        reraise_if_disposed(e)
        log.exception("Suspicious cell check failed")
        found, notes = [], ["The check for suspicious cells failed; only formula errors are reported."]
    found.sort(key=lambda item: item["confidence"] != "likely")
    return {
        "suspicious_count": len(found),
        "suspicious": found[:MAX_EXPLAINED_ERRORS],
        "suspicious_truncated": len(found) > MAX_EXPLAINED_ERRORS,
        **({"suspicious_note": " ".join(notes)} if notes else {}),
    }


class DetectErrors(ToolCalcErrorBase):
    """Find formula errors and suspicious cells in one or more ranges."""

    name: str | None = "detect_errors"
    description: str = (
        "Finds formula errors in the specified range(s), with an explanation and fix suggestion, "
        "and cells that show no error but look wrong (`suspicious`). "
        'A "maybe" finding is often fine: offer it as a question, not as a mistake. '
        f"Errors are capped at {MAX_EXPLAINED_ERRORS} per range and suspicious cells at {MAX_EXPLAINED_ERRORS} per call; "
        "the counts and truncated flags report any remainder."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"range": {"type": "array", "items": {"type": "string"}, "description": f"Range(s) to check; omit for the whole sheet. One entry per area: A1 or A1:D10. {CALC_SHEET_PREFIX_NOTE}"}}, "required": []}
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        raw = kwargs.get("range")
        if raw is not None and not isinstance(raw, (str, list)):
            return self._tool_error("range must be a string or a list of strings", code="INVALID_PARAM")
        entries = [raw] if isinstance(raw, str) else list(raw or [])
        ranges: list[str] = []
        for idx, entry in enumerate(entries):
            if not isinstance(entry, str) or not entry.strip():
                return self._tool_error(f"Invalid range entry {idx}: {entry!r}", code="INVALID_PARAM")
            ranges.append(entry.strip())

        bridge = CalcBridge(ctx.doc)
        inspector = CellInspector(bridge)
        error_detector = ErrorDetector(bridge, inspector)

        if len(ranges) <= 1:
            result = error_detector.detect_and_explain(range_str=ranges[0] if ranges else None)
            result.update(find_suspicious(error_detector, ranges))
            return make_tool_ok(result=result)

        results = [error_detector.detect_and_explain(range_str=r) for r in ranges]
        combined_errors: list[dict[str, Any]] = [
            err for res in results for err in res["errors"]
        ]
        total = sum(res["total_error_count"] for res in results)
        truncated = any(res["truncated"] for res in results)
        combined: dict[str, Any] = {
            "ranges": ranges,
            "total_error_count": total,
            "error_count": len(combined_errors),
            "truncated": truncated,
            "errors": combined_errors,
        }
        if truncated:
            combined["hint"] = truncation_hint(len(combined_errors), total)
        combined.update(find_suspicious(error_detector, ranges))
        return make_tool_ok(result=combined)
