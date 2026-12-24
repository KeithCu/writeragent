# Copyright (c) David Berlioz
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Calc search tools: search_cells, replace_cells."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from plugin.calc.base import ToolCalcSearchBase
from plugin.calc.cells import check_editable
from plugin.calc.spreadsheet_search import (
    configure_search_descriptor,
    iter_target_sheets,
    search_spreadsheet_cells,
)
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
from plugin.framework.errors import ToolExecutionError, make_tool_ok
from plugin.writer.search_options import (
    case_sensitive_param,
    invalid_regex_tool_message,
    resolve_case_sensitive,
    validate_icu_regex,
)

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


def _validate_regex(ctx: ToolContext, pattern: str) -> None:
    err = validate_icu_regex(ctx.ctx, pattern)
    if err:
        raise ToolExecutionError(invalid_regex_tool_message(err), code="INVALID_REGEX")


class SearchInSpreadsheet(ToolCalcSearchBase):
    """Search for text in the spreadsheet."""

    name: str | None = "search_cells"
    description: str = "Search for text or values in a Calc spreadsheet. Returns matching cells with their addresses and values."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Search string or regex pattern."},
            "regex": {"type": "boolean", "default": False, "description": "Use regular expression (ICU syntax)."},
            "case_sensitive": case_sensitive_param(),
            "max_results": {"type": "integer", "minimum": 1, "default": 50, "description": "Maximum results to return. Must be a positive integer."},
            "sheet": {"type": "string", "description": "Sheet to search (active sheet if omitted)."},
            "all_sheets": {"type": "boolean", "default": False, "description": "Search all sheets."},
        },
        "required": ["pattern"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        pattern = kwargs["pattern"]
        if not pattern:
            return self._tool_error("pattern is required.", code="INVALID_PARAM")

        max_results = kwargs["max_results"]
        # Type is settled by the schema; minimum is advertised but not enforced, so the bound is checked here.
        if max_results < 1:
            return self._tool_error("max_results must be a positive integer.", code="INVALID_PARAM")

        use_regex = kwargs["regex"]
        if use_regex:
            _validate_regex(ctx, pattern)

        case_sensitive = resolve_case_sensitive(kwargs.get("case_sensitive"))
        matches = search_spreadsheet_cells(
            ctx.doc,
            pattern,
            regex=use_regex,
            case_sensitive=case_sensitive,
            max_results=max_results,
            all_sheets=kwargs["all_sheets"],
            sheet_name=kwargs.get("sheet"),
            cancel=ctx.send_cancellation,
        )

        return make_tool_ok(matches=matches, count=len(matches), matched_case_sensitive=case_sensitive)


class ReplaceInSpreadsheet(ToolCalcSearchBase):
    """Find and replace in the spreadsheet."""

    name: str | None = "replace_cells"
    description: str = "Find and replace text or values in a Calc spreadsheet. Returns count of replacements made."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "search": {"type": "string", "description": "Text or regex pattern to find."},
            "replace": {"type": "string", "description": "Replacement text."},
            "regex": {"type": "boolean", "default": False, "description": "Use regular expression (ICU syntax)."},
            "case_sensitive": case_sensitive_param(),
            "sheet": {"type": "string", "description": "Sheet to operate on (active sheet if omitted)."},
            "all_sheets": {"type": "boolean", "default": False, "description": "Replace across all sheets."},
        },
        "required": ["search", "replace"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        search = kwargs["search"]
        replace = kwargs["replace"]
        if not search:
            return self._tool_error("search is required.", code="INVALID_PARAM")

        use_regex = kwargs["regex"]
        if use_regex:
            _validate_regex(ctx, search)

        case_sensitive = resolve_case_sensitive(kwargs.get("case_sensitive"))
        targets = list(iter_target_sheets(ctx.doc, all_sheets=kwargs["all_sheets"], sheet_name=kwargs.get("sheet")))
        check_editable(ctx.doc)
        for sheet, _name in targets:
            check_editable(ctx.doc, sheet=sheet)
        total = 0
        for sheet, _name in targets:
            rd = sheet.createReplaceDescriptor()
            configure_search_descriptor(rd, search, regex=use_regex, case_sensitive=case_sensitive)
            rd.ReplaceString = replace
            total += sheet.replaceAll(rd)

        return make_tool_ok(
            replacements=total,
            search=search,
            replace=replace,
            matched_case_sensitive=case_sensitive,
        )
