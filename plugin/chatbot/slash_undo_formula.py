# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Slash commands /undo and /formula."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import plugin.framework.config as config
from plugin.framework.errors import (
    CalcError,
    format_error_for_display,
    format_error_message,
    reraise_if_disposed,
)
from plugin.framework.i18n import N_, _
from plugin.chatbot.send_state import spawn_scope
from plugin.chatbot.tool_loop_actions import assign_send_outcome

if TYPE_CHECKING:
    from plugin.chatbot.slash_commands import SlashHost

log = logging.getLogger(__name__)

FORMULA_UNDO_TITLE = N_("WriterAgent: Formula")


class SlashFormulaPromptError(Exception):
    """User-visible /formula prompt build failure."""


def run_slash_undo(host: SlashHost) -> None:
    if host.slash_agent_edit_in_flight():
        host.append_output("\n" + _("Wait for the current operation to finish before /undo.") + "\n")
        return
    model = host.slash_document_model()
    if model is None:
        host.append_output("\n" + _("No document is open.") + "\n")
        return
    # Lazy: UNO-free boundary (agent_undo imports UNO document helpers).
    from plugin.doc.agent_undo import undo_last_agent_edit

    host.append_output("\n" + undo_last_agent_edit(model) + "\n")


def clean_formula_model_reply(text: str) -> str:
    """Strip fences and whitespace from a one-line formula completion."""
    raw = text.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            raw = "\n".join(lines[1:-1]).strip()
        else:
            raw = raw.strip("`").strip()
    return raw


def _header_row_text(header_range: Any) -> str:
    data = header_range.getDataArray()
    if not data or not data[0]:
        return ""
    parts: list[str] = []
    for offset, val in enumerate(data[0]):
        if isinstance(val, float):
            val = header_range.getCellByPosition(offset, 0).getString()
        text = str(val or "").strip()
        if text:
            parts.append(text)
    return " | ".join(parts)


def _check_formula_cell_editable(model: Any, cell: Any) -> str | None:
    """Return user-facing error text when *cell* cannot be edited, else None."""
    # Lazy: UNO-free boundary (manipulator imports UNO constants).
    from plugin.calc.manipulator import check_editable, not_editable_user_text

    try:
        check_editable(model, cell_range=cell)
    except CalcError as exc:
        msg = not_editable_user_text(exc)
        if msg is not None:
            return msg
        raise
    return None


def build_slash_formula_prompt(model: Any, description: str) -> tuple[str, str, Any]:
    """Return (prompt, target_cell_address, cell) for the active Calc cell."""
    # Lazy: UNO-free boundary (calc_utils/address_utils import UNO helpers).
    from plugin.calc.address_utils import format_address, format_range
    from plugin.calc.calc_utils import selection_top_left_cell

    view = model.CurrentController
    sheet = view.ActiveSheet
    sheet_name = sheet.getName()
    cell = selection_top_left_cell(view, sheet)
    if cell is None:
        raise SlashFormulaPromptError(_("Select a cell first."))
    not_editable = _check_formula_cell_editable(model, cell)
    if not_editable is not None:
        raise SlashFormulaPromptError(not_editable)
    addr = cell.getCellAddress()
    target = format_address(addr.Column, addr.Row)

    cursor = sheet.createCursor()
    cursor.gotoStartOfUsedArea(False)
    cursor.gotoEndOfUsedArea(True)
    used = cursor.getRangeAddress()
    used_label = format_range(used.StartColumn, used.StartRow, used.EndColumn, used.EndRow)
    header_range = sheet.getCellRangeByPosition(
        used.StartColumn,
        used.StartRow,
        used.EndColumn,
        used.StartRow,
    )
    header_row = _header_row_text(header_range)

    prompt = (
        _("Write exactly one LibreOffice Calc formula for this request: {0}").format(description.strip())
        + "\n\n"
        + _("Target cell: {0} on sheet \"{1}\".").format(target, sheet_name)
        + "\n"
        + _("Used range: {0}.").format(used_label)
        + "\n"
        + _("Header row: {0}.").format(header_row or _("(empty)"))
        + "\n\n"
        + _(
            "Reply with the formula only. It must start with =. "
            "Use English function names. No prose or markdown."
        )
    )
    return prompt, target, cell


def insert_slash_formula_on_main(
    host: SlashHost,
    *,
    model: Any,
    cell: Any,
    target_addr: str,
    chunks: list[str],
) -> None:
    # Lazy: UNO-free boundary (formula_dialect/doc undo import UNO helpers).
    from plugin.calc.formula_dialect import to_api
    from plugin.doc.agent_undo import record_agent_turn_after, record_agent_turn_before
    from plugin.doc.compound_undo import commit_or_rollback, undo_unavailable_user_text

    formula = clean_formula_model_reply("".join(chunks))
    if not formula.startswith("="):
        assign_send_outcome(host, "error")
        host.append_output("\n" + formula + "\n")
        return

    not_editable = _check_formula_cell_editable(model, cell)
    if not_editable is not None:
        assign_send_outcome(host, "error")
        host.append_output("\n" + not_editable + "\n")
        return

    formula = to_api(model, formula, cell.getCellAddress())
    record_agent_turn_before(model)

    def mutate() -> None:
        cell.setFormula(formula)

    try:
        outcome = commit_or_rollback(model, _(FORMULA_UNDO_TITLE), mutate, what="this formula insert")
        outcome.raise_failure()
    except Exception as exc:
        # Skip record_agent_turn_after on disposal: it reads the closed document's undo stack and would replace this error.
        reraise_if_disposed(exc)
        assign_send_outcome(host, "error")
        record_agent_turn_after(model)
        msg = undo_unavailable_user_text(exc)
        if msg is not None:
            host.append_output("\n" + msg + "\n")
            return
        log.exception("slash /formula insert failed")
        host.append_output("\n" + format_error_message(exc) + "\n")
        return
    record_agent_turn_after(model)
    assign_send_outcome(host, "ready")
    lines = [_("Formula for {0}: {1}").format(target_addr, formula)]
    try:
        if int(cell.getError()) != 0:
            lines.append(_("The cell shows an error"))
    except Exception:
        log.debug("slash /formula: could not read cell error", exc_info=True)
    host.append_output("\n" + "\n".join(lines) + "\n")


def run_slash_formula_worker(host: SlashHost, *, ctx: Any, model: Any, description: str) -> None:
    """Start the LLM stream on the main UI thread under send cancellation; formula insert also runs on the main thread."""
    # Lazy: UNO-free boundary (selection imports UNO-bound document helpers).
    from plugin.chatbot.selection import create_validated_client, stream_completion

    title = _(FORMULA_UNDO_TITLE)
    client = create_validated_client(ctx, title)
    if client is None:
        assign_send_outcome(host, "error")
        return

    try:
        prompt, target_addr, cell = build_slash_formula_prompt(model, description)
    except SlashFormulaPromptError as exc:
        assign_send_outcome(host, "error")
        host.append_output("\n" + str(exc) + "\n")
        return
    except Exception as exc:
        reraise_if_disposed(exc)
        assign_send_outcome(host, "error")
        log.exception("slash /formula prompt build failed")
        host.append_output("\n" + format_error_message(exc) + "\n")
        return

    system_prompt = _(
        "You write LibreOffice Calc formulas. Output a single formula starting with =, nothing else."
    )
    max_tokens = config.get_config("chatbot.extend_selection_max_tokens")
    chunks: list[str] = []
    cancel = spawn_scope(host)

    def apply_chunk(chunk_text: str, is_thinking: bool = False) -> None:
        if not is_thinking:
            chunks.append(chunk_text)

    def on_done() -> None:
        insert_slash_formula_on_main(
            host,
            model=model,
            cell=cell,
            target_addr=target_addr,
            chunks=chunks,
        )

    def on_error(exc: Any) -> None:
        assign_send_outcome(host, "error")
        host.append_output("\n" + format_error_for_display(exc) + "\n")

    def on_stopped() -> None:
        assign_send_outcome(host, "stopped")
        host.append_output("\n" + _("Stopped.") + "\n")

    try:
        stream_completion(
            ctx,
            client,
            prompt,
            system_prompt,
            max_tokens,
            apply_chunk,
            on_done,
            on_error,
            cancel=cancel,
            on_stopped_fn=on_stopped,
        )
    except Exception:
        assign_send_outcome(host, "error")
        log.exception("slash /formula failed")
        host.append_output("\n" + _("Formula generation failed.") + "\n")
