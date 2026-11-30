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

from typing import TYPE_CHECKING, Any

from plugin.calc.base import CALC_SHEET_PREFIX_NOTE, ToolCalcErrorBase

from plugin.calc.bridge import CalcBridge
from plugin.calc.inspector import CellInspector
from plugin.calc.error_detector import MAX_EXPLAINED_ERRORS, ErrorDetector, truncation_hint
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
from plugin.framework.errors import make_tool_ok

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


class DetectErrors(ToolCalcErrorBase):
    """Detect and explain formula errors in a range."""

    name: str | None = "detect_errors"
    description: str = (
        f"Detects formula errors in the specified range(s) and provides an explanation and fix suggestion. "
        f"Explanations are capped at {MAX_EXPLAINED_ERRORS} per range; truncated and total_error_count report any remainder."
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
            return make_tool_ok(result=error_detector.detect_and_explain(range_str=ranges[0] if ranges else None))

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
        return make_tool_ok(result=combined)
