# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from unittest.mock import MagicMock, patch


from plugin.scripting.editor_ipc import target_from_load, target_identity_key
from plugin.writer.math.latex_dialog import insert_latex_math_dialog, show_latex_input_dialog  # noqa: E402


class _EmptyMessageError(Exception):
    Message = ""

    def __str__(self) -> str:
        return ""


def test_show_latex_input_dialog_failure_disposes_and_reports() -> None:
    dlg = MagicMock()
    dlg.getControl.side_effect = RuntimeError("boom")
    with patch("plugin.writer.math.latex_dialog.load_writeragent_dialog", return_value=dlg), \
         patch("plugin.writer.math.latex_dialog.msgbox") as mock_msgbox:
        res = show_latex_input_dialog(object())
    assert res is None
    dlg.dispose.assert_called_once()
    mock_msgbox.assert_called_once()


def test_show_latex_input_dialog_missing_dialog_reports() -> None:
    with patch("plugin.writer.math.latex_dialog.load_writeragent_dialog", return_value=None), \
         patch("plugin.writer.math.latex_dialog.msgbox") as mock_msgbox:
        res = show_latex_input_dialog(object())
    assert res is None
    mock_msgbox.assert_called_once()


def test_selection_latex_prefill_unreadable_formula_reports() -> None:
    from plugin.writer.math.latex_dialog import _selection_latex_prefill

    embed = MagicMock()
    embed.getEmbeddedObject.side_effect = RuntimeError("gone")
    embed.Formula = ""
    doc = MagicMock()
    ctx = MagicMock()

    with patch("plugin.writer.math.math_mml_export.selected_math_embeds", return_value=[embed]), \
         patch("plugin.writer.math.math_mml_export.resolve_math_embed_name", return_value="Object1"), \
         patch("plugin.writer.math.latex_dialog.msgbox") as mock_msgbox:
        res = _selection_latex_prefill(ctx, doc, "last_latex_value")

    assert isinstance(res, tuple)
    name, latex = res
    assert name == "Object1"
    assert latex == ""
    mock_msgbox.assert_called_once()


def test_apply_latex_replace_failure_reports_exception_type() -> None:
    from plugin.writer.math.latex_dialog import _apply_latex_to_writer
    from plugin.writer.math.math_mml_convert import MathConversionResult

    with patch(
        "plugin.writer.math.latex_dialog.convert_latex_to_starmath",
        return_value=MathConversionResult(True, "x", None),
    ), patch(
        "plugin.writer.math.math_mml_export.lookup_math_embed",
        return_value=object(),
    ), patch(
        "plugin.writer.math.latex_dialog.replace_writer_math_formula",
        side_effect=_EmptyMessageError(),
    ):
        ok, message = _apply_latex_to_writer(object(), MagicMock(), "x", False, "Object1")

    assert ok is False
    assert message == "_EmptyMessageError"


def test_apply_latex_insert_failure_returns_exception_message() -> None:
    from plugin.writer.math.latex_dialog import _apply_latex_to_writer
    from plugin.writer.math.math_mml_convert import MathConversionResult

    with patch(
        "plugin.writer.math.latex_dialog.convert_latex_to_starmath",
        return_value=MathConversionResult(True, "x", None),
    ), patch(
        "plugin.writer.math.latex_dialog.run_writer_mutation_with_optional_review",
        side_effect=_EmptyMessageError(),
    ):
        ok, message = _apply_latex_to_writer(object(), MagicMock(), "x", False, None)

    assert ok is False
    assert message == "_EmptyMessageError"


def test_native_dialog_reopens_with_typed_formula_after_apply_failure() -> None:
    base = "plugin.writer.math.latex_dialog."
    doc = MagicMock(RuntimeUID="1")
    typed = r"\frac{"
    with patch(base + "get_active_document", return_value=doc), \
         patch(base + "is_writer", return_value=True), \
         patch(base + "get_config", return_value=""), \
         patch(base + "_selection_latex_prefill", return_value=(None, "old_saved")), \
         patch(base + "monaco_editor_available", return_value=(None, False)), \
         patch(base + "show_latex_input_dialog", side_effect=[(typed, True), None]) as native, \
         patch(base + "_apply_latex_to_writer", return_value=(False, "bad convert")) as apply, \
         patch(base + "msgbox") as mock_msgbox:
        insert_latex_math_dialog(MagicMock())

    assert native.call_count == 2
    reopen = native.call_args_list[1]
    assert reopen.kwargs["initial_text"] == typed
    assert reopen.kwargs["initial_display"] is True
    apply.assert_called_once()
    mock_msgbox.assert_called_once()


def test_native_dialog_retry_after_failure_can_insert() -> None:
    base = "plugin.writer.math.latex_dialog."
    doc = MagicMock(RuntimeUID="1")
    typed = r"\frac{"
    with patch(base + "get_active_document", return_value=doc), \
         patch(base + "is_writer", return_value=True), \
         patch(base + "get_config", return_value=""), \
         patch(base + "_selection_latex_prefill", return_value=(None, "old_saved")), \
         patch(base + "monaco_editor_available", return_value=(None, False)), \
         patch(base + "show_latex_input_dialog", side_effect=[(typed, True), (r"x^2", False)]) as native, \
         patch(base + "_apply_latex_to_writer", side_effect=[(False, "bad convert"), (True, "inserted")]) as apply, \
         patch(base + "msgbox"):
        insert_latex_math_dialog(MagicMock())

    assert native.call_count == 2
    assert native.call_args_list[1].kwargs["initial_text"] == typed
    assert native.call_args_list[1].kwargs["initial_display"] is True
    assert apply.call_count == 2
    assert apply.call_args_list[1].args[2] == r"x^2"
    assert apply.call_args_list[1].args[3] is False


def test_monaco_apply_failure_does_not_open_native_dialog() -> None:
    base = "plugin.writer.math.latex_dialog."
    doc = MagicMock(RuntimeUID="1")
    with patch(base + "get_active_document", return_value=doc), \
         patch(base + "is_writer", return_value=True), \
         patch(base + "get_config", return_value=""), \
         patch(base + "_selection_latex_prefill", return_value=(None, "old_saved")), \
         patch(base + "monaco_editor_available", return_value=("/bin/python", True)), \
         patch(base + "launch_monaco_editor", return_value=True) as launch, \
         patch(base + "show_latex_input_dialog") as native, \
         patch(base + "_apply_latex_to_writer", return_value=(False, "bad convert")):
        insert_latex_math_dialog(MagicMock())
        on_save = launch.call_args.kwargs["on_save"]
        result = on_save(r"\frac{", True)

    assert result == {"type": "error", "message": "bad convert"}
    native.assert_not_called()


def test_apply_latex_insert_undo_unavailable_returns_user_message() -> None:
    from plugin.doc.compound_undo import undo_unavailable_error
    from plugin.writer.math.latex_dialog import _apply_latex_to_writer
    from plugin.writer.math.math_mml_convert import MathConversionResult

    with patch(
        "plugin.writer.math.latex_dialog.convert_latex_to_starmath",
        return_value=MathConversionResult(True, "x", None),
    ), patch(
        "plugin.writer.math.latex_dialog.run_writer_mutation_with_optional_review",
        side_effect=undo_unavailable_error("this edit"),
    ):
        ok, message = _apply_latex_to_writer(object(), MagicMock(), "x", False, None)

    assert ok is False
    assert "not recording undo" in message
    assert "Tell the user" not in message
    assert "Do not repeat the call" not in message


def test_same_formula_name_in_two_documents_gets_different_target_keys() -> None:
    base = "plugin.writer.math.latex_dialog."
    keys = []
    for uid in ("1", "2", "1"):
        doc = MagicMock(RuntimeUID=uid)
        with patch(base + "get_active_document", return_value=doc), \
             patch(base + "is_writer", return_value=True), \
             patch(base + "get_config", return_value=""), \
             patch(base + "_selection_latex_prefill", return_value=("Object1", "x")), \
             patch(base + "monaco_editor_available", return_value=("/bin/python", True)), \
             patch(base + "launch_monaco_editor") as launch:
            insert_latex_math_dialog(MagicMock())
        keys.append(target_identity_key("latex", target_from_load(launch.call_args.kwargs["load_message"])))
    assert keys[0] != keys[1]
    assert keys[0] == keys[2]


def test_failed_latex_launch_opens_native_dialog() -> None:
    base = "plugin.writer.math.latex_dialog."
    doc = MagicMock(RuntimeUID="1")
    with patch(base + "get_active_document", return_value=doc), \
         patch(base + "is_writer", return_value=True), \
         patch(base + "get_config", return_value=""), \
         patch(base + "_selection_latex_prefill", return_value=(None, "x^2")), \
         patch(base + "monaco_editor_available", return_value=("/bin/python", True)), \
         patch(base + "launch_monaco_editor", return_value=False) as launch, \
         patch(base + "show_latex_input_dialog", return_value=None) as native:
        insert_latex_math_dialog(MagicMock())
    launch.assert_called_once()
    native.assert_called_once()


def test_second_latex_edit_after_failed_start_opens_native_dialog() -> None:
    from plugin.scripting import editor_host as eh

    eh.clear_web_editor_start_failed()
    eh.terminate_persistent_editor()
    base = "plugin.writer.math.latex_dialog."
    doc = MagicMock(RuntimeUID="1")
    spawn = MagicMock(side_effect=OSError("no toolkit"))
    try:
        with patch(base + "get_active_document", return_value=doc), \
             patch(base + "is_writer", return_value=True), \
             patch(base + "get_config", return_value=""), \
             patch(base + "_selection_latex_prefill", return_value=(None, "x^2")), \
             patch.object(eh, "resolve_probeable_editor_python", return_value="/bin/python"), \
             patch.object(eh, "cached_webview_probe", return_value=(True, "ok")), \
             patch.object(eh, "spawn_editor_process", spawn), \
             patch.object(eh, "msgbox_with_report"), \
             patch(base + "show_latex_input_dialog", return_value=None) as native:
            insert_latex_math_dialog(MagicMock())
            insert_latex_math_dialog(MagicMock())
        assert spawn.call_count == 1
        assert native.call_count == 2
    finally:
        eh.terminate_persistent_editor()
        eh.clear_web_editor_start_failed()
