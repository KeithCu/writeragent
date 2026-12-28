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
"""Operations for Calc (Extend/Edit Selection)."""

from __future__ import annotations

from typing import Any, Callable

from plugin.calc.bridge import used_range_address
from plugin.calc.calc_utils import FORMULA, TEXT
from plugin.calc.formula_dialect import to_api
from plugin.calc.manipulator import check_editable, not_editable_user_text
from plugin.chatbot.dialogs import msgbox
from plugin.chatbot.selection import (
    ApplyChunkFn,
    ErrorFn,
    StreamCompletionTask,
    bind_selection_cancel,
    create_validated_client,
    end_selection_cancel,
    prompt_for_edit_instructions,
    stream_completion_tasks,
)
from plugin.chatbot.selection_prompts import build_rewrite_prompt, strip_echoed_edit_scaffolding
from plugin.doc.agent_undo import record_agent_turn_after, record_agent_turn_before
from plugin.doc.compound_undo import WriterCompoundUndo
from plugin.framework.config import get_config
from plugin.framework.errors import CalcError, format_error_for_display
from plugin.framework.i18n import _

# Caps queued LLM tasks so a huge selection cannot queue minutes of requests.
_MAX_CELLS = 250


def _cells_to_edit(
    sheet: Any,
    start_col: int,
    start_row: int,
    formula_array: Any,
    *,
    skip_formulas: bool,
) -> tuple[list[tuple[int, int, str]], bool]:
    """Non-empty cells in reading order, at most ``_MAX_CELLS``.

    Text comes from the formula array so formulas are not replaced by their
    displayed result. When ``skip_formulas`` is True (Edit), formula cells are
    left out and the returned boolean reports whether any were skipped.
    """
    cells: list[tuple[int, int, str]] = []
    skipped_formula = False
    for r_i, row_vals in enumerate(formula_array):
        for c_i, cell_text in enumerate(row_vals):
            if len(cells) >= _MAX_CELLS:
                return cells, skipped_formula
            if not cell_text:
                continue
            col_abs = start_col + c_i
            row_abs = start_row + r_i
            if skip_formulas and sheet.getCellByPosition(col_abs, row_abs).getType() == FORMULA:
                skipped_formula = True
                continue
            cells.append((col_abs, row_abs, cell_text))
    return cells, skipped_formula


def do_calc_extend_edit(
    ctx: Any,
    model: Any,
    is_edit: bool,
    *,
    preset_instruction: str | None = None,
    sidebar_notify: Callable[[str], None] | None = None,
    allow_whole_document: bool = False,
    host: Any | None = None,
) -> None:
    sheet = model.CurrentController.ActiveSheet
    selection = model.CurrentController.Selection

    user_input = ""
    extra_instructions = ""
    title = _("WriterAgent: Edit Selection (Calc)") if is_edit else _("WriterAgent: Extend Selection (Calc)")
    sidebar = sidebar_notify if is_edit and preset_instruction is not None else None

    def _tell(message: str) -> None:
        """Sidebar slash edits report in the chat; menu actions show a message box."""
        if sidebar is not None:
            sidebar(message)
        else:
            msgbox(ctx, title, message)

    def _is_editable(target_range: Any = None) -> bool:
        try:
            check_editable(model, cell_range=target_range)
        except CalcError as exc:
            msg = not_editable_user_text(exc)
            if msg is not None:
                _tell(msg)
                return False
            raise
        return True

    if not _is_editable():
        return

    if is_edit:
        if preset_instruction is not None:
            user_input = preset_instruction
        else:
            edit_request = prompt_for_edit_instructions(ctx, title)
            if edit_request is None:
                return
            user_input, extra_instructions = edit_request

    area = selection.getRangeAddress()

    extend_sys = get_config("extend_selection_system_prompt")
    extend_max = get_config("chatbot.extend_selection_max_tokens")
    edit_sys = extra_instructions or get_config("edit_selection_system_prompt")
    edit_max = get_config("chatbot.edit_selection_max_new_tokens")

    # Intersect selection with used area to prevent evaluating 1M empty rows
    used_area = used_range_address(sheet)

    start_col = max(area.StartColumn, used_area.StartColumn)
    end_col = min(area.EndColumn, used_area.EndColumn)
    start_row = max(area.StartRow, used_area.StartRow)
    end_row = min(area.EndRow, used_area.EndRow)

    if start_col > end_col or start_row > end_row:
        # Calc always has an active cell; slash edit with allow_whole_document uses the used
        # range when the selection misses the data rectangle (same flag as Writer whole-body edit).
        # The edit is one compound undo step (same as other Calc cell edits) and still capped at
        # _MAX_CELLS non-empty cells below. A cursor's used area is never inverted, so the
        # swapped-in range needs no second test.
        if not (is_edit and allow_whole_document):
            _tell(_("Select one or more non-empty cells."))
            return
        start_col, end_col, start_row, end_row = used_area.StartColumn, used_area.EndColumn, used_area.StartRow, used_area.EndRow

    cell_range = sheet.getCellRangeByPosition(start_col, start_row, end_col, end_row)
    formula_array = cell_range.getFormulaArray()

    cells, skipped_formula = _cells_to_edit(sheet, start_col, start_row, formula_array, skip_formulas=is_edit)
    tasks = [
        StreamCompletionTask(
            build_rewrite_prompt(cell_text, user_input) if is_edit else cell_text,
            edit_sys if is_edit else extend_sys,
            len(cell_text) + edit_max if is_edit else extend_max,
            (col_abs, row_abs, cell_text if is_edit else None),
        )
        for col_abs, row_abs, cell_text in cells
    ]

    if not tasks:
        _tell(_("Formula cells are skipped.") if sidebar is not None and skipped_formula else _("Select one or more non-empty cells."))
        return

    # Check each cell that will be written: skipped formula cells and empty cells
    # are usually locked on a protected sheet and are not written.
    if not all(_is_editable(sheet.getCellByPosition(col, row)) for col, row, _text in cells):
        return

    if len(tasks) >= _MAX_CELLS:
        msgbox(ctx, title, _("Only the first {0} non-empty cells are edited.").format(_MAX_CELLS))

    client = create_validated_client(ctx, title)
    if client is None:
        return

    record_agent_turn_before(model)

    completion_meta: dict[str, Any] = {}
    produced_text = [False]

    def prepare_task(task: StreamCompletionTask) -> tuple[ApplyChunkFn, ErrorFn]:
        col, row, original = task.payload
        cell = sheet.getCellByPosition(col, row)
        cell_kind = cell.getType()

        # Keep Calc writes local to the cell adapter; the shared code only drives the stream.
        accumulated_text = [task.prompt if not is_edit else ""]

        # Only a text cell stays text; numbers and formulas go through setFormula
        # so an edited 42 -> 43 stays numeric.
        def _write_cell(text: str) -> None:
            if cell_kind == TEXT:
                cell.setString(text)
            else:
                if text.startswith("="):
                    text = to_api(model, text, cell.getCellAddress())
                cell.setFormula(text)

        def apply_chunk(chunk_text: str, is_thinking: bool = False) -> None:
            if not is_thinking:
                if chunk_text.strip():
                    produced_text[0] = True
                accumulated_text[0] += chunk_text
                _write_cell(strip_echoed_edit_scaffolding(accumulated_text[0]))

        def on_error(e: BaseException) -> None:
            if original is not None:
                _write_cell(original)
            msgbox(ctx, title, format_error_for_display(e))

        return apply_chunk, on_error

    # The runner returns before later cells are written. One context covers
    # every chunk until the run stops. A user edit during the stream joins
    # this step (WriterCompoundUndo).
    undo = WriterCompoundUndo(model, title)

    def on_finished() -> None:
        try:
            undo.close()
            record_agent_turn_after(model)
            if sidebar is not None and not produced_text[0]:
                finish = completion_meta.get("finish_reason")
                if finish == "length":
                    sidebar(
                        _("The rewrite ran out of tokens before producing text. Try again or shorten the selection.")
                    )
                elif finish == "stop":
                    sidebar(_("The model returned no text. Try again."))
        finally:
            end_selection_cancel(arm)

    arm = bind_selection_cancel(host, model)
    try:
        stream_completion_tasks(
            ctx,
            client,
            tasks,
            prepare_task,
            on_finished,
            cancel=arm.scope,
            completion_out=completion_meta,
        )
    except BaseException:
        try:
            undo.close()
            record_agent_turn_after(model)
        finally:
            end_selection_cancel(arm)
        raise
