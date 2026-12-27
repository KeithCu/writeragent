from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.i18n import _
from plugin.tests.testing_utils import CalcDocStub


@pytest.fixture(autouse=True)
def _restore_drain_idle_callbacks():
    """Drop the next-task hooks ``stream_completion_tasks`` registers here.

    Each test's on_done posts ``run_next_task`` onto the process-wide drain-idle
    list, which is never cleared; stale hooks on the same xdist worker poison
    unrelated drain tests. After each test, remove only hooks from
    ``plugin.chatbot.selection``. A blanket restore could drop the persistent
    ``peer_message`` callback if that module first imports here.
    """
    from plugin.framework import async_drain_guard as guard

    saved = list(guard._drain_idle_callbacks)
    try:
        yield
    finally:
        with guard._drain_lock:
            guard._drain_idle_callbacks[:] = [
                cb for cb in guard._drain_idle_callbacks
                if cb in saved or getattr(cb, "__module__", None) != "plugin.chatbot.selection"
            ]


def _model_for_data(data):
    """Build a CalcDocStub with selection covering the full seeded data rectangle."""
    end_col = max(0, len(data[0]) - 1) if data and data[0] else 0
    end_row = max(0, len(data) - 1) if data else 0
    doc = CalcDocStub(data=data)
    sheet = doc.getSheets().getByIndex(0)
    doc.CurrentController.Selection = sheet.getCellRangeByPosition(0, 0, end_col, end_row)

    # Mock createCursor for used area bounds
    cursor = MagicMock()
    cursor.getRangeAddress.return_value = MagicMock(StartColumn=0, StartRow=0, EndColumn=end_col, EndRow=end_row)
    sheet.createCursor = MagicMock(return_value=cursor)

    return doc, sheet


def _config(key):
    return {
        "extend_selection_system_prompt": "extend system",
        "edit_selection_system_prompt": "edit system",
        "chatbot.extend_selection_system_prompt": "extend system",
        "chatbot.edit_selection_system_prompt": "edit system",
        "chatbot.extend_selection_max_tokens": 50,
        "chatbot.edit_selection_max_new_tokens": 7,
    }.get(key, 0 if "max" in key else "")


def test_calc_extend_streams_each_non_empty_cell():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("=1+1", ""),))
    stream_calls = []

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        stream_calls.append((prompt, system_prompt, max_tokens))
        apply_chunk_fn("+2", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=False)

    assert stream_calls == [("=1+1", "extend system", 50)]
    assert sheet.getCellByPosition(0, 0).getFormula() == "=1+1+2"
    assert sheet.getCellByPosition(1, 0).getFormula() == ""


def test_calc_edit_skips_empty_cells():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("Original", ""),))
    input_box = MagicMock(return_value=("shorten", "extra system"))
    stream_calls = []

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        stream_calls.append((prompt, system_prompt, max_tokens))
        apply_chunk_fn("Edited", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.chatbot.selection.input_box", new=input_box), \
         patch("plugin.chatbot.selection.save"), \
         patch("plugin.chatbot.selection.update_lru_history"), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True)

    assert len(stream_calls) == 1
    assert "Original" in stream_calls[0][0]


def test_calc_edit_uses_extra_prompt_and_restores_original_on_error():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("hello",),))
    input_box = MagicMock(return_value=("shorten", "extra system"))
    error = RuntimeError("provider failed")
    stream_calls = []

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        stream_calls.append((prompt, system_prompt, max_tokens))
        apply_chunk_fn("world", False)
        on_error_fn(error)

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.msgbox") as msgbox, \
         patch("plugin.chatbot.selection.input_box", new=input_box), \
         patch("plugin.chatbot.selection.save"), \
         patch("plugin.chatbot.selection.update_lru_history"), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True)

    assert stream_calls[0][1] == "extra system"
    assert stream_calls[0][2] == len("hello") + 7
    assert "Text to rewrite:\nhello" in stream_calls[0][0]
    assert "ORIGINAL VERSION" not in stream_calls[0][0]
    assert sheet.getCellByPosition(0, 0).getString() == "hello"
    msgbox.assert_called_once()


def test_calc_extend_text_cell():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("Hello",),))

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        apply_chunk_fn(" world", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=False)

    cell = sheet.getCellByPosition(0, 0)
    assert cell.getString() == "Hello world"
    assert cell.getFormula() == ""


def test_calc_edit_text_cell_with_formula_looking_output():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("Original",),))
    input_box = MagicMock(return_value=("change", "extra system"))

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        apply_chunk_fn("=2", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.chatbot.selection.input_box", new=input_box), \
         patch("plugin.chatbot.selection.save"), \
         patch("plugin.chatbot.selection.update_lru_history"), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True)

    cell = sheet.getCellByPosition(0, 0)
    assert cell.getString() == "=2"
    assert cell.getFormula() == ""


def test_calc_edit_formula_cell_is_left_unchanged():
    from plugin.calc.calc_utils import FORMULA
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("=1+1",),))
    input_box = MagicMock(return_value=("change", "extra system"))

    def fake_run_stream(*_args, **_kwargs):
        pytest.fail("formula cells must not be edited")

    formula_cell = sheet.getCellByPosition(0, 0)
    formula_cell.getType = MagicMock(return_value=FORMULA)

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.chatbot.selection.input_box", new=input_box), \
         patch("plugin.chatbot.selection.save"), \
         patch("plugin.chatbot.selection.update_lru_history"), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True)

    assert formula_cell.getFormula() == "=1+1"


def test_calc_edit_number_cell_stays_numeric():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data(((42,),))
    # Calc's getFormulaArray returns "42" for a number cell; the stub returns "".
    sheet.getCellRangeByPosition = MagicMock(return_value=MagicMock(getFormulaArray=MagicMock(return_value=(("42",),))))
    input_box = MagicMock(return_value=("change", "extra system"))

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        apply_chunk_fn("43", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.chatbot.selection.input_box", new=input_box), \
         patch("plugin.chatbot.selection.save"), \
         patch("plugin.chatbot.selection.update_lru_history"), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True)

    cell = sheet.getCellByPosition(0, 0)
    assert cell.getFormula() == "43"
    assert cell.getString() == ""


def test_calc_edit_text_cell_restores_original_on_error():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("123",),))
    input_box = MagicMock(return_value=("change", "extra system"))

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        apply_chunk_fn("x", False)
        on_error_fn(RuntimeError("provider failed"))

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.msgbox"), \
         patch("plugin.chatbot.selection.input_box", new=input_box), \
         patch("plugin.chatbot.selection.save"), \
         patch("plugin.chatbot.selection.update_lru_history"), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True)

    cell = sheet.getCellByPosition(0, 0)
    assert cell.getString() == "123"
    assert cell.getFormula() == ""


def test_calc_edit_selection_caps_at_max_cells():
    from plugin.calc.editselection import do_calc_extend_edit

    rows = tuple(("x",) for _ in range(251))
    model, sheet = _model_for_data(rows)

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.stream_completion_tasks", new=MagicMock()) as run, \
         patch("plugin.calc.editselection.msgbox") as msgbox:
        do_calc_extend_edit(MagicMock(), model, is_edit=False)

    assert len(run.call_args.args[2]) == 250
    msgbox.assert_called_once()
    assert "250" in msgbox.call_args.args[2]


def test_calc_empty_selection_shows_message():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("", ""),))

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.msgbox") as msgbox, \
         patch("plugin.calc.editselection.stream_completion_tasks") as run:
        do_calc_extend_edit(MagicMock(), model, is_edit=False)

    msgbox.assert_called_once()
    run.assert_not_called()


def test_calc_selection_outside_used_area_shows_message():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("x",),))
    model.CurrentController.Selection = sheet.getCellRangeByPosition(5, 5, 5, 5)

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.msgbox") as msgbox, \
         patch("plugin.calc.editselection.stream_completion_tasks") as run:
        do_calc_extend_edit(MagicMock(), model, is_edit=False)

    msgbox.assert_called_once()
    run.assert_not_called()


def test_calc_edit_outside_used_area_with_whole_document_edits_used_range():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("hello",),))
    model.CurrentController.Selection = sheet.getCellRangeByPosition(5, 5, 5, 5)

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.stream_completion_tasks", new=MagicMock()) as run, \
         patch("plugin.calc.editselection.msgbox") as msgbox:
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="proofread",
            allow_whole_document=True,
        )

    msgbox.assert_not_called()
    tasks = run.call_args.args[2]
    assert len(tasks) == 1
    assert "hello" in tasks[0].prompt


def test_calc_extend_ignores_whole_document_flag_outside_used_area():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("hello",),))
    model.CurrentController.Selection = sheet.getCellRangeByPosition(5, 5, 5, 5)

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.msgbox") as msgbox, \
         patch("plugin.calc.editselection.stream_completion_tasks") as run:
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=False,
            allow_whole_document=True,
        )

    msgbox.assert_called_once()
    run.assert_not_called()


def test_calc_edit_blank_cell_in_used_area_does_not_whole_sheet_jump():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("hello", ""),))
    model.CurrentController.Selection = sheet.getCellRangeByPosition(1, 0, 1, 0)
    sidebar_lines: list[str] = []

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.stream_completion_tasks") as run, \
         patch("plugin.calc.editselection.msgbox") as msgbox:
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="proofread",
            sidebar_notify=sidebar_lines.append,
            allow_whole_document=True,
        )

    assert len(sidebar_lines) == 1
    msgbox.assert_not_called()
    run.assert_not_called()


class _UndoManager:
    def __init__(self, events: list | None = None) -> None:
        self.open = False
        self.enters: list[str] = []
        self.leaves = 0
        self.events = events
        self._titles: list[str] = []

    def getAllUndoActionTitles(self) -> list[str]:
        return list(self._titles)

    def isLocked(self) -> bool:
        return False

    def enterUndoContext(self, title: str) -> None:
        assert not self.open
        self.open = True
        self.enters.append(title)
        self._titles.insert(0, title)
        if self.events is not None:
            self.events.append(("enter", title))

    def leaveUndoContext(self) -> None:
        assert self.open
        self.open = False
        self.leaves += 1
        if self.events is not None:
            self.events.append(("leave",))


def _attach_undo(doc, events: list) -> _UndoManager:
    um = _UndoManager(events)
    doc.getUndoManager = lambda: um
    for row in range(3):
        cell = doc.getSheets().getByIndex(0).getCellByPosition(0, row)
        orig = cell.setFormula

        def _set(value, row=row, orig=orig, um=um):
            events.append(("setFormula", row, value, um.open))
            orig(value)

        cell.setFormula = _set
    return um


def _pump_idle() -> None:
    from plugin.framework.async_drain_guard import _notify_drain_idle
    for _pass in range(6):
        _notify_drain_idle()


def test_calc_extend_multi_cell_is_one_undo_context():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("=A1",), ("=B1",), ("=C1",)))
    events = []
    um = _attach_undo(model, events)

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        apply_chunk_fn("+1", False)
        apply_chunk_fn("+2", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=False)
        _pump_idle()

    assert um.enters == [_("WriterAgent: Extend Selection (Calc)")]
    assert um.leaves == 1
    assert all(ev[3] is True for ev in events if ev[0] == "setFormula")
    assert sheet.getCellByPosition(0, 0).getFormula() == "=A1+1+2"
    assert sheet.getCellByPosition(0, 1).getFormula() == "=B1+1+2"
    assert sheet.getCellByPosition(0, 2).getFormula() == "=C1+1+2"


def test_calc_edit_error_closes_undo_after_cell_restore():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("one",), ("two",), ("three",)))
    input_box = MagicMock(return_value=("change", "extra system"))
    events = []
    um = _attach_undo(model, events)
    stream_calls = [0]

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        idx = stream_calls[0]
        stream_calls[0] += 1
        if idx == 0:
            apply_chunk_fn("ONE", False)
            on_done_fn()
        elif idx == 1:
            apply_chunk_fn("TWO", False)
            on_error_fn(RuntimeError("provider failed"))
        else:
            pytest.fail("third stream should not start")

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.msgbox") as msgbox, \
         patch("plugin.chatbot.selection.input_box", new=input_box), \
         patch("plugin.chatbot.selection.save"), \
         patch("plugin.chatbot.selection.update_lru_history"), \
         patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True)
        _pump_idle()

    assert um.enters == [_("WriterAgent: Edit Selection (Calc)")]
    assert um.leaves == 1
    assert sheet.getCellByPosition(0, 0).getString() == "ONE"
    assert sheet.getCellByPosition(0, 1).getString() == "two"
    assert sheet.getCellByPosition(0, 2).getString() == "three"
    msgbox.assert_called_once()


def test_calc_edit_skips_formula_cells():
    from plugin.calc.calc_utils import FORMULA
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("=1+1", "note"),))
    formula_cell = sheet.getCellByPosition(0, 0)
    formula_cell.getType = MagicMock(return_value=FORMULA)
    stream_calls = []

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        stream_calls.append(prompt)
        apply_chunk_fn("Edited note", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True, preset_instruction="proofread")

    assert len(stream_calls) == 1
    assert "note" in stream_calls[0]
    assert formula_cell.getFormula() == "=1+1"


def test_calc_slash_preset_formula_only_notifies_sidebar():
    from plugin.calc.calc_utils import FORMULA
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("=1+1",),))
    sheet.getCellByPosition(0, 0).getType = MagicMock(return_value=FORMULA)
    sidebar_lines: list[str] = []

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.msgbox") as msgbox:
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="tone casual",
            sidebar_notify=sidebar_lines.append,
        )

    assert sidebar_lines == ["Formula cells are skipped."]
    msgbox.assert_not_called()


def test_calc_edit_strips_echoed_scaffolding_from_cell():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("Original line",),))

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        apply_chunk_fn("Fixed line\nEND OF DOCUMENT", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=True, preset_instruction="proofread")

    assert sheet.getCellByPosition(0, 0).getString() == "Fixed line"


def test_calc_preset_length_empty_notifies_sidebar():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("hello wrld",),))
    sidebar_lines: list[str] = []

    def fake_stream_completion_tasks(
        ctx,
        client,
        tasks,
        prepare_task,
        on_finished,
        *,
        completion_out=None,
        **_unused,
    ):
        assert completion_out is not None
        completion_out["finish_reason"] = "length"
        on_finished()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.stream_completion_tasks", side_effect=fake_stream_completion_tasks):
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="expand",
            sidebar_notify=sidebar_lines.append,
        )

    assert sidebar_lines
    assert "tokens" in sidebar_lines[0].lower()
    assert sheet.getCellByPosition(0, 0).getString() == "hello wrld"


def test_calc_slash_preset_empty_selection_notifies_sidebar():
    from plugin.calc.editselection import do_calc_extend_edit

    model, _sheet = _model_for_data((("",),))
    sidebar_lines: list[str] = []

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.msgbox") as msgbox:
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="proofread",
            sidebar_notify=sidebar_lines.append,
        )

    assert len(sidebar_lines) == 1
    msgbox.assert_not_called()


def test_calc_preset_stop_empty_notifies_sidebar():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("hello wrld",),))
    sidebar_lines: list[str] = []

    def fake_stream_completion_tasks(
        ctx,
        client,
        tasks,
        prepare_task,
        on_finished,
        *,
        completion_out=None,
        **_unused,
    ):
        assert completion_out is not None
        completion_out["finish_reason"] = "stop"
        on_finished()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.stream_completion_tasks", side_effect=fake_stream_completion_tasks):
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="proofread",
            sidebar_notify=sidebar_lines.append,
        )

    assert sidebar_lines
    assert sheet.getCellByPosition(0, 0).getString() == "hello wrld"


def test_calc_slash_selection_outside_used_area_notifies_sidebar():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("x",),))
    model.CurrentController.Selection = sheet.getCellRangeByPosition(5, 5, 5, 5)
    sidebar_lines: list[str] = []

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.msgbox") as msgbox, \
         patch("plugin.calc.editselection.stream_completion_tasks") as run:
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="proofread",
            sidebar_notify=sidebar_lines.append,
            allow_whole_document=False,
        )

    assert len(sidebar_lines) == 1
    msgbox.assert_not_called()
    run.assert_not_called()


def test_calc_extend_translates_formula_via_to_api():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("=SUM(A1", ""),))

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        apply_chunk_fn(",B1)", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.to_api", return_value="=SUM(A1;B1)") as mock_to_api, \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(MagicMock(), model, is_edit=False)

    mock_to_api.assert_called_once()
    assert mock_to_api.call_args[0][0] is model
    assert mock_to_api.call_args[0][1] == "=SUM(A1,B1)"
    assert sheet.getCellByPosition(0, 0).getFormula() == "=SUM(A1;B1)"


def test_calc_edit_refuses_readonly_before_prompt():
    from plugin.calc.editselection import do_calc_extend_edit

    model, sheet = _model_for_data((("hello",),))
    model.isReadonly = lambda: True

    with patch("plugin.calc.editselection.prompt_for_edit_instructions") as prompt, \
         patch("plugin.calc.editselection.create_validated_client") as make_client, \
         patch("plugin.calc.editselection.stream_completion_tasks") as run, \
         patch("plugin.calc.editselection.msgbox") as box:
        do_calc_extend_edit(MagicMock(), model, is_edit=True)

    prompt.assert_not_called()
    make_client.assert_not_called()
    run.assert_not_called()
    box.assert_called_once()
    assert "read-only" in box.call_args.args[2].lower()
    assert sheet.getCellByPosition(0, 0).getString() == "hello"


def test_calc_extend_refuses_protected_range_before_client():
    from plugin.calc.editselection import do_calc_extend_edit
    from tests.doc_stubs import set_stub_locked

    model, sheet = _model_for_data((("hello",),))
    sheet.isProtected = lambda: True
    set_stub_locked(sheet.getCellByPosition(0, 0), True)

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client") as make_client, \
         patch("plugin.calc.editselection.stream_completion_tasks") as run, \
         patch("plugin.calc.editselection.msgbox") as box:
        do_calc_extend_edit(MagicMock(), model, is_edit=False)

    make_client.assert_not_called()
    run.assert_not_called()
    box.assert_called_once()
    assert "protected" in box.call_args.args[2].lower()
    assert sheet.getCellByPosition(0, 0).getString() == "hello"


def test_calc_slash_edit_refuses_protected_range_via_sidebar():
    from plugin.calc.editselection import do_calc_extend_edit
    from tests.doc_stubs import set_stub_locked

    model, sheet = _model_for_data((("hello",),))
    sheet.isProtected = lambda: True
    set_stub_locked(sheet.getCellByPosition(0, 0), True)
    sidebar_lines: list[str] = []

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client") as make_client, \
         patch("plugin.calc.editselection.stream_completion_tasks") as run, \
         patch("plugin.calc.editselection.msgbox") as box:
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="proofread",
            sidebar_notify=sidebar_lines.append,
        )

    make_client.assert_not_called()
    run.assert_not_called()
    box.assert_not_called()
    assert len(sidebar_lines) == 1
    assert "protected" in sidebar_lines[0].lower()


def test_calc_edit_mixed_protected_selection_edits_only_unlocked_cells():
    from plugin.calc.editselection import do_calc_extend_edit
    from tests.doc_stubs import set_stub_locked

    model, sheet = _model_for_data((("teh cat", ""), ("=COUNTA(A1:A1)", "ok")))
    sheet.isProtected = lambda: True
    set_stub_locked(sheet.getCellByPosition(0, 0), False)
    set_stub_locked(sheet.getCellByPosition(1, 0), True)  # empty, locked by default
    set_stub_locked(sheet.getCellByPosition(0, 1), True)  # skipped formula
    set_stub_locked(sheet.getCellByPosition(1, 1), False)
    sidebar_lines: list[str] = []

    def fake_run_stream(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, stop_checker=None, **_unused):
        apply_chunk_fn("EDITED", False)
        on_done_fn()

    with patch("plugin.calc.editselection.get_config", side_effect=_config), \
         patch("plugin.calc.editselection.create_validated_client", return_value=object()), \
         patch("plugin.calc.editselection.msgbox") as box, \
         patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()), \
         patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=fake_run_stream):
        do_calc_extend_edit(
            MagicMock(),
            model,
            is_edit=True,
            preset_instruction="proofread",
            sidebar_notify=sidebar_lines.append,
        )
        _pump_idle()

    box.assert_not_called()
    assert sidebar_lines == []
    assert sheet.getCellByPosition(0, 0).getString() == "EDITED"
    assert sheet.getCellByPosition(1, 1).getString() == "EDITED"
    assert sheet.getCellByPosition(0, 1).getFormula() == "=COUNTA(A1:A1)"
    assert sheet.getCellByPosition(1, 0).getString() == ""
