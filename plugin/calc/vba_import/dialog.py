# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Calc's "Convert VBA Functions to Python": shows what would happen to each function, and does it on OK."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from plugin.calc.vba_import.convert import NotConverted, apply, plan_conversion
from plugin.chatbot.dialogs import DismissDialogListener, load_writeragent_dialog_detail, msgbox, run_dialog_with_listeners, set_control_visible
from plugin.doc.compound_undo import undo_unavailable_user_text
from plugin.framework.doc_type import is_calc
from plugin.framework.errors import ToolExecutionError
from plugin.framework.i18n import _
from plugin.framework.uno_context import create_property_value, get_desktop, get_document_from_frame
from plugin.framework.uno_listeners import BaseActionListener

if TYPE_CHECKING:
    from plugin.calc.vba_import.convert import Outcome, Plan


def outcome_line(outcome: Outcome) -> str:
    """What the report says about one function."""
    name, cells = outcome.function.procedure.name, len(outcome.function.cells)
    if outcome.why_not:
        parts = [_("{0} stays VBA.").format(name), outcome.why_not]
        if cells:
            parts.append(_("Cells that call it: {0}.").format(cells))
        return " ".join(parts)
    parts = [_("{0} can be converted.").format(name)]
    if outcome.from_excel:
        parts.append(_("Cells that give the answer Excel saved: {0}.").format(outcome.from_excel))
    if outcome.as_before:
        parts.append(_("Cells that give the answer they show now: {0}.").format(outcome.as_before))
    if outcome.unchecked:
        parts.append(_("Cells without an answer to compare with: {0}.").format(outcome.unchecked))
    if outcome.errors:
        parts.append(_("Cells that give an error, and gave one before or had no answer: {0}.").format(outcome.errors))
    if outcome.left:
        parts.append(_("Cells that keep calling the VBA function: {0}.").format(", ".join(outcome.left)))
    if not cells:
        parts.append(_("No cell calls it."))
    return " ".join(parts)


def report(plan: Plan, macros_on: bool) -> tuple[str, str]:
    """The summary, and a line for each function: first those that can be converted, and those that cells call."""
    converted = [o for o in plan.outcomes if not o.why_not]
    summary = _("VBA functions that can be converted: {0} of {1}. Cells that would change: {2}.").format(len(converted), len(plan.outcomes), len(plan.formulas))
    if not macros_on and any(o.left or (o.why_not and o.function.cells) for o in plan.outcomes):
        summary += " " + _("Macros are off, so a cell that keeps calling a VBA function shows an error as soon as it recalculates.")
    if plan.lost:
        summary += " " + _("Converting makes {0} of them do that now, because they use a cell that changes, and undo does not bring their answers back.").format(len(plan.lost))
    ordered = sorted(plan.outcomes, key=lambda o: (bool(o.why_not), not o.function.cells))
    lines = [outcome_line(outcome) for outcome in ordered]
    if plan.lost:
        lines.append(_("Cells that would show an error after converting: {0}. With macros on they keep working.").format(", ".join(plan.lost)))
    if any(o.left for o in plan.outcomes):
        lines.append(_("A cell keeps calling a function that can be converted when it passes a logical value, a date or nothing where that would count differently in Python, when it also calls one that stays VBA, and when it is protected or part of an array formula."))
    return summary, "\n\n".join(lines)


def _loads_basic_code(ctx: Any) -> bool:
    provider = ctx.getServiceManager().createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", ctx)
    node = create_property_value("nodepath", "/org.openoffice.Office.Calc/Filter/Import/VBA")
    return provider.createInstanceWithArguments("com.sun.star.configuration.ConfigurationAccess", (node,)).getPropertyValue("Load")


def show_vba_dialog(ctx: Any, frame: Any = None) -> None:
    """*frame*: the window whose menu was used; None for the active one."""
    doc = get_desktop(ctx).getCurrentComponent() if frame is None else get_document_from_frame(frame)
    title = _("Convert VBA Functions to Python")
    if not is_calc(doc):
        msgbox(ctx, title, _("Active document is not a spreadsheet."))
        return
    try:
        plan = plan_conversion(doc)
        if not plan.outcomes:
            text = _("This workbook has no VBA functions that cells can call.")
            if not _loads_basic_code(ctx):
                text += " " + _('LibreOffice did not read its VBA code, because "Load Basic code" is off in Tools > Options > Load/Save > VBA Properties.')
            msgbox(ctx, title, text)
            return
        dialog: Any  # the nested listener does not see the None check below
        dialog, load_detail = load_writeragent_dialog_detail("VbaReportDialog", ctx)
        if dialog is None:
            msgbox(ctx, title, _("Failed to open the conversion report: {0}").format(load_detail), box_type=3)
            return
        summary, lines = report(plan, doc.AllowMacroExecution)
        dialog.getControl("SummaryLbl").setText(summary)
        dialog.getControl("ReportEdit").setText(lines)
        confirmed = False

        class _OkListener(BaseActionListener):
            def on_action_performed(self, rEvent: Any) -> None:
                nonlocal confirmed
                confirmed = True
                dialog.endDialog(1)

        set_control_visible(dialog.getControl("BtnOK"), any(not outcome.why_not for outcome in plan.outcomes))
        run_dialog_with_listeners(dialog, _OkListener(), DismissDialogListener(dialog, 0))
        if confirmed:
            apply(doc, plan)
    except NotConverted as error:
        msgbox(ctx, title, str(error))
    except ToolExecutionError as error:
        text = undo_unavailable_user_text(error)
        if text is None:
            raise
        msgbox(ctx, title, text)
