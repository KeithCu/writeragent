# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Options dialog for Calc's "Convert Sheet to Python" (Dialogs/SpreadsheetImportDialog.xdl); runs pipeline.run_sheet_conversion."""

from __future__ import annotations

import logging
from itertools import groupby
from typing import Any, Literal, TYPE_CHECKING

from plugin.calc.address_utils import format_address, parse_address
from plugin.calc.bridge import CalcBridge
from plugin.calc.manipulator import not_editable_reason, not_editable_user_text
from plugin.calc.spreadsheet_import.pipeline import run_sheet_conversion
from plugin.chatbot.dialogs import (
    DismissDialogListener,
    get_checkbox_state,
    load_writeragent_dialog_detail,
    msgbox,
    run_dialog_with_listeners,
)
from plugin.framework.doc_type import is_calc
from plugin.framework.i18n import _
from plugin.framework.uno_context import get_desktop, get_document_from_frame
from plugin.framework.uno_listeners import BaseActionListener

if TYPE_CHECKING:
    from plugin.calc.spreadsheet_import.models import ReportCode
    from collections.abc import Iterable

log = logging.getLogger(__name__)


_MAX_REASONS = 12
_MAX_AREAS = 6


def _areas(addresses: Iterable[str]) -> list[str]:
    """The cells as ranges, by row: B2, B3, C2 and C3 are B2:C3."""
    columns: dict[int, list[int]] = {}
    for col, row in sorted(map(parse_address, addresses)):
        columns.setdefault(col, []).append(row)
    # (first row, last row) -> the columns that hold that run of cells
    runs: dict[tuple[int, int], list[int]] = {}
    for col, rows in columns.items():
        for _offset, group in groupby(enumerate(rows), key=lambda item: item[1] - item[0]):
            run = [row for _index, row in group]
            runs.setdefault((run[0], run[-1]), []).append(col)
    areas = []
    for (top, bottom), cols in sorted(runs.items()):
        for _offset, group in groupby(enumerate(cols), key=lambda item: item[1] - item[0]):
            line = [col for _index, col in group]
            first, last = format_address(line[0], top), format_address(line[-1], bottom)
            areas.append(first if first == last else f"{first}:{last}")
    return areas


def _reason_text(reason: ReportCode, function: str) -> str:
    texts: dict[ReportCode, str] = {
        "PARSE_ERROR": _("a link to another file, #REF! or something else that cannot be read"),
        "PROMPT": _("an AI prompt"),
        "ARRAY_FORMULA": _("an array formula"),
        "CIRCULAR_REF": _("a circular reference"),
        "EMIT_ERROR": _("an unexpected error, see the log"),
        "VERIFY_MISMATCH": _("Python gave another value"),
    }
    return texts.get(reason) or _("{0} is not converted here").format(function or _("part of the formula"))


def native_cells_text(report: dict[str, Any]) -> str:
    """The cells that stayed Calc formulas, one line per reason, the reasons with the most cells first."""
    by_reason: dict[str, list[str]] = {}
    for cell in report["skipped"]:
        by_reason.setdefault(_reason_text(cell["reason"], cell["function"]), []).append(cell["address"])
    lines = []
    for text, addresses in sorted(by_reason.items(), key=lambda item: -len(item[1])):
        areas = _areas(addresses)
        shown = ", ".join(areas[:_MAX_AREAS]) + (", …" if len(areas) > _MAX_AREAS else "")
        lines.append(f"{shown} ({len(addresses)}): {text}")
    if len(lines) > _MAX_REASONS:
        lines[_MAX_REASONS:] = [_("… and {0} more reasons").format(len(lines) - _MAX_REASONS)]
    if lines:
        lines.insert(0, _("These stayed Calc formulas:"))
    plain = len(report["pass_through"]) - len(report["skipped"])
    if plain:
        lines.append(_("{0} formula(s) without a function, like =A1*2, stay as they are.").format(plain))
    return "\n".join(lines)


def result_message(outcome: dict[str, Any]) -> tuple[str, str]:
    """Title and body for the result box; warns when verification found mismatches."""
    native = native_cells_text(outcome["report"])
    summary = outcome["summary"] + (f"\n\n{native}" if native else "")
    failed = outcome["failed_verifications"]
    if failed:
        first = failed[0]
        return (
            _("Conversion finished with mismatches"),
            _("{0} cell(s) did not verify (original formula kept).\nFirst: {1}: {2}\n\n{3}").format(
                len(failed),
                first.get("address"),
                first.get("message"),
                summary,
            ),
        )
    return _("Success"), _("Conversion completed successfully!\n\n{0}").format(summary)


def show_import_dialog(ctx: Any, frame: Any = None) -> None:
    """Show the "Convert Sheet to Python" options dialog and run the conversion on OK.

    *frame*: the window whose menu was used; None for the active one.
    """
    try:
        doc = get_desktop(ctx).getCurrentComponent() if frame is None else get_document_from_frame(frame)
        if not is_calc(doc):
            msgbox(ctx, _("Error"), _("Active document is not a spreadsheet."))
            return
        reason = not_editable_reason(doc)
        if reason is not None:
            # Stop before opening the options dialog; Calc cannot copy or convert a read-only workbook.
            msgbox(ctx, _("Error"), reason)
            return

        source_sheet = CalcBridge(doc).get_active_sheet()

        dlg: Any  # the nested listener does not see the None check below
        dlg, load_detail = load_writeragent_dialog_detail("SpreadsheetImportDialog", ctx)
        if dlg is None:
            msgbox(ctx, _("Error"), _("Failed to open import dialog: {0}").format(load_detail), box_type=3)
            return

        _outcome: dict[str, Any] | None = None

        class _OkListener(BaseActionListener):
            def actionPerformed(self, rEvent: Any) -> None:
                nonlocal _outcome
                try:
                    scope: Literal["sheet", "selection"] = (
                        "selection" if get_checkbox_state(dlg.getControl("ScopeSelection")) == 1 else "sheet"
                    )
                    output_mode: Literal["new_sheet", "in_place"] = (
                        "in_place" if get_checkbox_state(dlg.getControl("ModeReplace")) == 1 else "new_sheet"
                    )
                    vectorize = get_checkbox_state(dlg.getControl("OptVector")) == 1
                    verify = get_checkbox_state(dlg.getControl("OptVerify")) == 1

                    _outcome = run_sheet_conversion(
                        doc,
                        source_sheet,
                        scope=scope,
                        output_mode=output_mode,
                        vectorize=vectorize,
                        verify=verify,
                    )
                    dlg.endDialog(1)
                except Exception as e:
                    user_text = not_editable_user_text(e)
                    if user_text is not None:
                        msgbox(ctx, _("Error"), user_text)
                    else:
                        log.exception("Sheet conversion failed inside dialog")
                        msgbox(ctx, _("Error"), _("Conversion failed: {0}").format(e))
                    dlg.endDialog(0)

        run_dialog_with_listeners(dlg, _OkListener(), DismissDialogListener(dlg, 0))

        if _outcome:
            title, text = result_message(_outcome)
            msgbox(ctx, title, text)

    except Exception as e:
        log.exception("show_import_dialog failed")
        msgbox(ctx, _("Error"), _("Failed to open import dialog: {0}").format(e))
