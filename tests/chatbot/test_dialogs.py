import pytest
from unittest.mock import MagicMock, patch

# Important: We need to mock `_` inside `plugin.chatbot.dialogs` directly,
# since it uses `from plugin.framework.i18n import _` inside some functions.
# A simpler way is to mock `plugin.framework.i18n._` and `plugin.chatbot.dialogs._`.

from plugin.chatbot.dialogs import (
    _uno_impl_to_control_type,
    _xcc,
    close_modeless_dialog,
    show_text_input_dialog,
    translate_dialog,
    format_exception_detail,
    _collect_xdl_load_diagnostics,
)
from plugin.tests.testing_utils import DisposedException
from tests.harness.strip_bundle import skip_if_release_build


def test_show_approval_dialog_disposes_without_flipping_yes():
    from plugin.chatbot.dialogs import show_approval_dialog

    ctx = MagicMock()
    frame = MagicMock()
    box = MagicMock()
    box.execute.return_value = 2
    box.dispose.side_effect = RuntimeError("dispose failed")
    ctx.getServiceManager.return_value.createInstanceWithContext.return_value.createMessageBox.return_value = box

    assert show_approval_dialog(ctx, "do it", tool_name="web_search", parent_frame=frame) is True
    box.execute.assert_called_once()
    box.dispose.assert_called_once()


def test_ask_yes_no_returns_true_only_for_yes():
    from plugin.chatbot.dialogs import ask_yes_no

    ctx = MagicMock()
    desktop = MagicMock()
    box = MagicMock()
    ctx.getServiceManager.return_value.createInstanceWithContext.return_value.createMessageBox.return_value = box

    with patch("plugin.chatbot.dialogs.get_desktop", return_value=desktop):
        box.execute.return_value = 2
        assert ask_yes_no(ctx, "LibrePy", "Delete the script Mine?") is True
        box.execute.return_value = 3
        assert ask_yes_no(ctx, "LibrePy", "Delete the script Mine?") is False
        box.execute.return_value = 1
        assert ask_yes_no(ctx, "LibrePy", "Delete the script Mine?") is False

    title = ctx.getServiceManager.return_value.createInstanceWithContext.return_value.createMessageBox.call_args[0][3]
    assert title == "LibrePy"


def test_dialog_labels_have_no_backslash_n():
    from pathlib import Path
    import xml.etree.ElementTree as ET

    dialogs = Path(__file__).resolve().parents[2] / "extension" / "Dialogs"
    for path in sorted(dialogs.glob("*.xdl*")):
        root = ET.parse(path).getroot()
        for elem in root.iter():
            for attr, value in elem.attrib.items():
                if attr.endswith("}value") or attr.endswith("}label") or attr.endswith("}title") or attr in ("value", "label", "title"):
                    assert "\\n" not in value, f"{path.name} {elem.attrib} holds a backslash followed by n"


def test_show_approval_dialog_reject_still_disposes():
    from plugin.chatbot.dialogs import show_approval_dialog

    ctx = MagicMock()
    frame = MagicMock()
    box = MagicMock()
    box.execute.return_value = 3
    ctx.getServiceManager.return_value.createInstanceWithContext.return_value.createMessageBox.return_value = box

    assert show_approval_dialog(ctx, "do it", parent_frame=frame) is False
    box.dispose.assert_called_once()


def test_show_approval_dialog_is_not_reported_hung():
    import time
    import plugin.framework.logging as logging_mod
    from plugin.chatbot.dialogs import show_approval_dialog

    class Ctrl:
        def __init__(self) -> None:
            self.text = ""

        def getText(self) -> str:
            return self.text

        def setText(self, value: str) -> None:
            self.text = value

    ctrl = Ctrl()
    shared = logging_mod._shared()
    saved = shared["hung_shown"]
    recorded: list[str] = []

    def fake_execute(*_args, **_kwargs):
        with shared["activity_lock"]:
            shared["activity"]["last_activity"] = time.monotonic() - 40
        logging_mod._watchdog_check(ctrl)
        recorded.append(ctrl.text)
        return 2

    ctx = MagicMock()
    frame = MagicMock()
    box = MagicMock()
    box.execute.side_effect = fake_execute
    ctx.getServiceManager.return_value.createInstanceWithContext.return_value.createMessageBox.return_value = box

    try:
        shared["hung_shown"] = False
        logging_mod.update_activity_state("tool_execute", 1, "agent_tool", status_control=ctrl)
        with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            assert show_approval_dialog(ctx, "do it", parent_frame=frame) is True
            assert recorded == [""]
            with shared["activity_lock"]:
                shared["activity"]["last_activity"] = time.monotonic() - 40
            logging_mod._watchdog_check(ctrl)
            assert ctrl.text.startswith("Hung:")

        ctrl.text = ""
        box.execute.side_effect = RuntimeError("dialog boom")
        with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            assert show_approval_dialog(ctx, "do it", parent_frame=frame) is False
            with shared["activity_lock"]:
                shared["activity"]["last_activity"] = time.monotonic() - 40
            logging_mod._watchdog_check(ctrl)
            assert ctrl.text.startswith("Hung:")
    finally:
        shared["hung_shown"] = saved
        logging_mod.update_activity_state("")


def test_uno_impl_to_control_type():
    assert _uno_impl_to_control_type("stardiv.Toolkit.UnoButtonControl") == "Button"
    assert _uno_impl_to_control_type("stardiv.Toolkit.UnoFixedTextControl") == "FixedText"
    assert _uno_impl_to_control_type("UnoControlButton") == "Button"
    assert _uno_impl_to_control_type("UnoControlFixedText") == "FixedText"
    assert _uno_impl_to_control_type("stardiv.Toolkit.UnoComboBoxControl") == "ComboBox"
    # stardiv.Toolkit.UnoControlDialog doesn't match len(seg) > 10 in _uno_impl_to_control_type,
    # UnoControlDialog -> Dialog
    assert _uno_impl_to_control_type("stardiv.Toolkit.UnoControlDialog") == "Dialog"

def test_xcc():
    mock_ctrl = MagicMock()
    mock_xcc = MagicMock()
    mock_ctrl.queryInterface.return_value = mock_xcc

    # Should return what queryInterface returns
    assert _xcc(mock_ctrl) == mock_xcc

    # Should handle queryInterface returning None
    mock_ctrl.queryInterface.side_effect = None
    mock_ctrl.queryInterface.return_value = None
    assert _xcc(mock_ctrl) is None


def test_xcc_passes_uno_type_not_interface_class():
    """pyuno raises "Couldn't convert ... to a UNO type" for an imported IDL class."""
    mock_ctrl = MagicMock()
    with patch("uno.getTypeByName") as get_type:
        _xcc(mock_ctrl)
    get_type.assert_called_once_with("com.sun.star.awt.XControlContainer")
    mock_ctrl.queryInterface.assert_called_once_with(get_type.return_value)

@patch("plugin.chatbot.dialogs._")

def test_translate_dialog_xcc(mock_i18n_translate):
    mock_i18n_translate.side_effect = lambda x: f"T_{x}"

    # Setup a fake dialog with an XControlContainer that returns a child control
    mock_dlg = MagicMock()
    mock_xcc = MagicMock()
    mock_dlg.queryInterface.return_value = mock_xcc
    # Realistic impl name: Dialog is not in control_types, so translate_one reaches _xcc + children.
    mock_dlg.getImplementationName.return_value = "stardiv.Toolkit.UnoControlDialog"

    mock_child = MagicMock()
    mock_child.getImplementationName.return_value = "stardiv.Toolkit.UnoButtonControl"
    mock_child_model = MagicMock()
    mock_child_model.Name = "Btn1"
    mock_child_model.Label = "Old Label"
    mock_child.getModel.return_value = mock_child_model
    # Child doesn't have an XControlContainer itself
    mock_child.queryInterface.return_value = None

    mock_xcc.getControls.return_value = [mock_child]

    # In Python 3, translate_dialog does `from plugin.framework.i18n import _` inside
    # the function.  Patching `plugin.framework.i18n._` is sufficient for this case
    # if it's imported at runtime. Let's see if this works!
    translate_dialog(mock_dlg)

    # Label should be updated
    assert mock_child_model.Label == "T_Old Label"

@patch("plugin.chatbot.dialogs._")

def test_translate_dialog_element_names(mock_i18n_translate):
    mock_i18n_translate.side_effect = lambda x: f"T_{x}"

    # Setup a fake dialog without XControlContainer, but with ElementNames
    mock_dlg = MagicMock()
    mock_dlg.queryInterface.return_value = None

    mock_dlg_model = MagicMock()
    mock_dlg_model.ElementNames = ["Btn2"]
    mock_dlg.getModel.return_value = mock_dlg_model

    mock_child = MagicMock()
    mock_child.getImplementationName.return_value = "stardiv.Toolkit.UnoButtonControl"
    mock_child_model = MagicMock()
    mock_child_model.Name = "Btn2"
    mock_child_model.Label = "Another Label"
    mock_child.getModel.return_value = mock_child_model
    mock_child.queryInterface.return_value = None

    mock_dlg.getControl.return_value = mock_child

    translate_dialog(mock_dlg)

    mock_dlg.getControl.assert_called_once_with("Btn2")
    assert mock_child_model.Label == "T_Another Label"

@patch("plugin.chatbot.dialogs._")

def test_translate_dialog_listbox(mock_i18n_translate):
    mock_i18n_translate.side_effect = lambda x: f"T_{x}" if x else x

    mock_dlg = MagicMock()
    mock_dlg.queryInterface.return_value = None

    mock_dlg_model = MagicMock()
    mock_dlg_model.ElementNames = ["List1"]
    mock_dlg.getModel.return_value = mock_dlg_model

    mock_child = MagicMock()
    mock_child.getImplementationName.return_value = "stardiv.Toolkit.UnoListBoxControl"
    mock_child_model = MagicMock()
    mock_child_model.Name = "List1"
    mock_child.getModel.return_value = mock_child_model

    mock_child.getStringItemList.return_value = ("Item1", "", "Item2")

    mock_dlg.getControl.return_value = mock_child

    translate_dialog(mock_dlg)

    mock_child.getStringItemList.assert_called_once()
    mock_child.setStringItemList.assert_called_once_with(("T_Item1", "", "T_Item2"))


@patch("plugin.chatbot.dialogs._")
def test_translate_dialog_combobox_stringitemlist_on_model(mock_i18n_translate):
    """ComboBox controls often only expose StringItemList on the model, not getStringItemList."""
    mock_i18n_translate.side_effect = lambda x: f"T_{x}" if x else x

    class ComboCtrl:
        def getImplementationName(self):
            return "stardiv.Toolkit.UnoComboBoxControl"

        def getModel(self):
            return self.model

        def queryInterface(self, _iface):
            return None

        def __init__(self):
            class M:
                Name = "cb1"
                StringItemList = ("aa", "bb")

            self.model = M()

    mock_dlg = MagicMock()
    mock_dlg.queryInterface.return_value = None
    mock_dlg_model = MagicMock()
    mock_dlg_model.ElementNames = ["cb1"]
    mock_dlg.getModel.return_value = mock_dlg_model
    combo = ComboCtrl()
    mock_dlg.getControl.return_value = combo

    translate_dialog(mock_dlg)

    assert combo.model.StringItemList == ("T_aa", "T_bb")


@patch("plugin.chatbot.dialogs._")
def test_translate_dialog_help_text(mock_i18n_translate):
    """HelpText is gettext'd, including Edit which has no caption in the type map."""
    mock_i18n_translate.side_effect = lambda x: f"T_{x}" if x else x

    class EditCtrl:
        def getImplementationName(self):
            return "stardiv.Toolkit.UnoEditControl"

        def getModel(self):
            return self.model

        def queryInterface(self, _iface):
            return None

        def __init__(self):
            class M:
                Name = "audio__stt_model"
                HelpText = "Speech-to-text model"

            self.model = M()

    class ButtonCtrl:
        def getImplementationName(self):
            return "stardiv.Toolkit.UnoButtonControl"

        def getModel(self):
            return self.model

        def queryInterface(self, _iface):
            return None

        def __init__(self):
            class M:
                Name = "doc__grammar_proofreader_recheck"
                Label = "Recheck"
                HelpText = "Clears cached grammar results"

            self.model = M()

    class EmptyTipCtrl:
        def getImplementationName(self):
            return "stardiv.Toolkit.UnoCheckBoxControl"

        def getModel(self):
            return self.model

        def queryInterface(self, _iface):
            return None

        def __init__(self):
            class M:
                Name = "silent"
                Label = "No tip"
                HelpText = ""

            self.model = M()

    edit = EditCtrl()
    button = ButtonCtrl()
    silent = EmptyTipCtrl()
    controls = {
        "audio__stt_model": edit,
        "doc__grammar_proofreader_recheck": button,
        "silent": silent,
    }

    mock_dlg = MagicMock()
    mock_dlg.queryInterface.return_value = None
    mock_dlg_model = MagicMock()
    mock_dlg_model.ElementNames = list(controls)
    mock_dlg.getModel.return_value = mock_dlg_model
    mock_dlg.getControl.side_effect = lambda name: controls[name]

    translate_dialog(mock_dlg)

    assert edit.model.HelpText == "T_Speech-to-text model"
    assert button.model.Label == "T_Recheck"
    assert button.model.HelpText == "T_Clears cached grammar results"
    assert silent.model.Label == "T_No tip"
    assert silent.model.HelpText == ""


def _mock_text_input_dialog_uno(text_on_ok: str):
    """Build ctx/desktop/smgr/dlg mocks for show_text_input_dialog tests."""
    ctx = MagicMock()
    desktop = MagicMock()
    frame = MagicMock()
    parent_window = MagicMock()
    desktop.getCurrentFrame.return_value = frame
    frame.getContainerWindow.return_value = parent_window

    smgr = MagicMock()
    dlg_model = MagicMock()
    dlg = MagicMock()
    toolkit = MagicMock()

    ctx.getServiceManager.return_value = smgr

    def fake_create(service, _ctx):
        if "UnoControlDialogModel" in service:
            return dlg_model
        if "UnoControlDialog" in service:
            return dlg
        if "DialogProvider" in service:
            dp = MagicMock()
            dp.createDialog.return_value = dlg
            return dp
        if "Toolkit" in service:
            return toolkit
        return MagicMock()

    smgr.createInstanceWithContext.side_effect = fake_create

    text_edit_model = MagicMock()
    text_edit_model.Text = text_on_ok
    text_edit = MagicMock()
    text_edit.getModel.return_value = text_edit_model

    ok_listeners = []
    cancel_listeners = []

    def fake_get_control(name):
        if name == "TextEdit":
            return text_edit
        if name == "BtnOK":
            btn = MagicMock()
            btn.addActionListener.side_effect = lambda listener: ok_listeners.append(listener)
            return btn
        if name == "BtnCancel":
            btn = MagicMock()
            btn.addActionListener.side_effect = lambda listener: cancel_listeners.append(listener)
            return btn
        return MagicMock()

    dlg.getControl.side_effect = fake_get_control
    return ctx, desktop, dlg, ok_listeners, cancel_listeners, text_edit


@patch("plugin.chatbot.dialogs.get_desktop")
def test_show_text_input_dialog_ok_returns_stripped_text(mock_get_desktop):
    ctx, desktop, dlg, ok_listeners, _cancel_listeners, _text_edit = _mock_text_input_dialog_uno("  myname  ")
    mock_get_desktop.return_value = desktop

    def fake_execute():
        for listener in ok_listeners:
            listener.actionPerformed(MagicMock())

    dlg.execute.side_effect = fake_execute

    result = show_text_input_dialog(ctx, "Enter name:", "Title", "default")
    assert result == "myname"


@patch("plugin.chatbot.dialogs.get_desktop")
def test_show_text_input_dialog_cancel_returns_none(mock_get_desktop):
    ctx, desktop, dlg, _ok_listeners, cancel_listeners, _text_edit = _mock_text_input_dialog_uno("ignored")
    mock_get_desktop.return_value = desktop

    def fake_execute():
        for listener in cancel_listeners:
            listener.actionPerformed(MagicMock())

    dlg.execute.side_effect = fake_execute

    result = show_text_input_dialog(ctx, "Enter name:", "Title", "")
    assert result is None


def test_format_exception_detail_includes_message_and_nested_context():
    class InnerError(RuntimeError):
        Message = "inner message"

    inner = InnerError("inner text")
    outer = RuntimeError("outer text")
    outer.Context = inner  # type: ignore[attr-defined]

    detail = format_exception_detail(outer)
    assert "RuntimeError" in detail
    assert "outer text" in detail
    assert "inner message" in detail or "InnerError" in detail


def test_collect_xdl_load_diagnostics_reports_missing_file(tmp_path):
    ctx = MagicMock()
    missing = tmp_path / "Dialogs" / "PythonScriptDialog.xdl"
    parent = missing.parent
    parent.mkdir()
    (parent / "OtherDialog.xdl").write_text("<x/>", encoding="utf-8")
    file_url = missing.as_uri()

    with patch("plugin.framework.uno_context.resolve_package_extension_id", return_value="org.extension.librepy"):
        with patch("plugin.framework.uno_context.get_extension_url", return_value="file:///tmp/LibrePy.oxt"):
            with patch("plugin.framework.uno_context.get_extension_path", return_value="/tmp/LibrePy.oxt"):
                with patch("uno.fileUrlToSystemPath", return_value=str(missing)):
                    detail = _collect_xdl_load_diagnostics(ctx, file_url, "PythonScriptDialog")

    assert "PythonScriptDialog" in detail
    assert "xdl_file_exists: no" in detail
    assert "OtherDialog.xdl" in detail


def test_get_optional_reraises_disposed_and_returns_none_when_missing():
    from plugin.chatbot.dialogs import get_optional

    class RuntimeException(Exception):
        pass

    disposed = MagicMock()
    disposed.getControl.side_effect = DisposedException("gone")
    with pytest.raises(DisposedException):
        get_optional(disposed, "send")

    missing = MagicMock()
    missing.getControl.side_effect = RuntimeException("no such control")
    assert get_optional(missing, "send") is None

def test_msgbox_with_report_long_message_does_not_raise():
    from plugin.chatbot.dialogs import msgbox_with_report
    ctx = MagicMock()
    dlg = MagicMock()
    msg_ctrl = MagicMock()
    msg_model = MagicMock()
    msg_ctrl.getModel.return_value = msg_model
    dlg.getControl.side_effect = lambda name: msg_ctrl if name == "Msg" else None

    with patch("plugin.chatbot.dialogs.load_writeragent_dialog", return_value=dlg):
        # We also need to mock build_github_issue_url because we aren't testing that.
        with patch("plugin.chatbot.bug_report.build_github_issue_url", return_value="url"):
            # Exceeds DEAL_MAX_MSGID so calling `_(long_msg)` would raise deal.PreContractError.
            long_msg = "x" * 2000
            msgbox_with_report(ctx, "Test Title", long_msg, reportable=True)
            assert long_msg in msg_model.Label

def test_msgbox_long_message_does_not_raise():
    from plugin.chatbot.dialogs import msgbox
    ctx = MagicMock()
    toolkit = MagicMock()
    ctx.getServiceManager().createInstanceWithContext.return_value = toolkit
    box = MagicMock()
    toolkit.createMessageBox.return_value = box

    long_msg = "x" * 2000
    with patch("plugin.chatbot.dialogs.get_desktop") as mock_desktop:
        mock_desktop.return_value = MagicMock()
        msgbox(ctx, "Test Title", long_msg)

    # Verify createMessageBox was called with the raw long message
    args = toolkit.createMessageBox.call_args[0]
    assert args[4] == long_msg


def test_msgbox_parent_window_skips_frame_lookup():
    from plugin.chatbot.dialogs import msgbox

    ctx = MagicMock()
    toolkit = MagicMock()
    ctx.getServiceManager().createInstanceWithContext.return_value = toolkit
    box = MagicMock()
    toolkit.createMessageBox.return_value = box
    parent = MagicMock()

    with patch("plugin.chatbot.dialogs.get_desktop") as mock_desktop:
        msgbox(ctx, "Error", "nope", parent_window=parent)
        mock_desktop.assert_not_called()

    args = toolkit.createMessageBox.call_args[0]
    assert args[0] is parent


def test_show_text_input_dialog_disposes_when_prepare_raises():
    ctx = MagicMock()
    dlg = MagicMock()
    dlg.getModel.side_effect = RuntimeError("no model")

    with patch("plugin.chatbot.dialogs.load_writeragent_dialog", return_value=dlg):
        res = show_text_input_dialog(ctx, "msg", "Title")

    assert res is None
    dlg.dispose.assert_called_once()


def test_copy_to_clipboard_log_does_not_include_payload(caplog):
    skip_if_release_build("log.info stripped in release bundle")
    import logging
    from plugin.chatbot.dialogs import copy_to_clipboard

    with caplog.at_level(logging.INFO, logger="plugin.chatbot.dialogs"):
        assert copy_to_clipboard(MagicMock(), "SECRET_PAYLOAD") is True
    assert caplog.records
    assert "SECRET_PAYLOAD" not in caplog.text


def test_copy_to_clipboard_reuses_transferable_class():
    from plugin.chatbot.dialogs import copy_to_clipboard

    ctx = MagicMock()
    clip = ctx.ServiceManager.createInstanceWithContext.return_value
    assert copy_to_clipboard(ctx, "one") is True
    assert copy_to_clipboard(ctx, "two") is True
    t1 = clip.setContents.call_args_list[0].args[0]
    t2 = clip.setContents.call_args_list[1].args[0]
    assert type(t1) is type(t2)
    assert t1.getTransferData(None) == "one"
    assert t2.getTransferData(None) == "two"


@pytest.mark.parametrize("case", ["no_ctx", "no_frame", "exception", "report_no_ctx"])
def test_msgbox_fallback_logs_redact_urls(caplog, case):
    import logging
    from plugin.chatbot.dialogs import msgbox, msgbox_with_report

    # Only the exception arm logs above INFO.
    if case != "exception":
        skip_if_release_build("log.info stripped in release bundle")

    message = "Public URL: https://xyz.trycloudflare.com/mcp"
    with caplog.at_level(logging.INFO, logger="plugin.chatbot.dialogs"):
        if case == "no_ctx":
            msgbox(None, "MCP Status", message)
        elif case == "no_frame":
            ctx = MagicMock()
            with patch("plugin.chatbot.dialogs.get_desktop") as mock_desktop:
                mock_desktop.return_value.getCurrentFrame.return_value = None
                msgbox(ctx, "MCP Status", message)
        elif case == "exception":
            ctx = MagicMock()
            toolkit = ctx.getServiceManager.return_value.createInstanceWithContext.return_value
            toolkit.createMessageBox.side_effect = RuntimeError("boom")
            msgbox(ctx, "MCP Status", message, parent_window=MagicMock())
        else:
            msgbox_with_report(None, "MCP Status", message, reportable=True)

    assert caplog.records
    assert "xyz.trycloudflare.com" not in caplog.text
    assert "Public" in caplog.text


def test_msgbox_shows_unmasked_url_in_dialog():
    from plugin.chatbot.dialogs import msgbox

    ctx = MagicMock()
    toolkit = ctx.getServiceManager.return_value.createInstanceWithContext.return_value
    message = "Public URL: https://xyz.trycloudflare.com/mcp"
    with patch("plugin.chatbot.dialogs.get_desktop") as mock_desktop:
        mock_desktop.return_value = MagicMock()
        msgbox(ctx, "MCP Status", message)

    assert toolkit.createMessageBox.call_args[0][4] == message


@patch("plugin.chatbot.dialogs.load_writeragent_dialog", return_value=None)
@patch("plugin.chatbot.dialogs.msgbox")
def test_msgbox_with_report_falls_back_without_dialog(mock_msgbox, mock_load):
    from plugin.chatbot.dialogs import msgbox_with_report

    ctx = MagicMock()
    msgbox_with_report(ctx, "T", "M", reportable=True)
    mock_msgbox.assert_called_once()


@patch("plugin.chatbot.bug_report.open_url_in_browser")
@patch("plugin.chatbot.dialogs.load_writeragent_dialog")
@patch("plugin.chatbot.dialogs.copy_to_clipboard", return_value=True)
def test_msgbox_with_report_report_button(mock_copy, mock_load, mock_open_url):
    from plugin.chatbot.bug_report import build_github_issue_url
    from plugin.chatbot.dialogs import msgbox_with_report

    dlg = MagicMock()
    mock_load.return_value = dlg
    report_btn = MagicMock()
    ok_btn = MagicMock()
    msg_ctrl = MagicMock()

    def get_control(name):
        return {"ReportBtn": report_btn, "OKBtn": ok_btn, "Msg": msg_ctrl, "CopyBtn": MagicMock()}.get(name)

    dlg.getControl.side_effect = get_control

    listeners = {}
    report_btn.addActionListener.side_effect = lambda lst: listeners.setdefault("report", lst)
    ok_btn.addActionListener.side_effect = lambda lst: listeners.setdefault("ok", lst)

    ctx = MagicMock()
    msgbox_with_report(ctx, "Err", "details", reportable=True, report_title="Err", report_extra="trace")

    listeners["report"].on_action_performed(MagicMock())
    expected_url = build_github_issue_url(title="Err", extra_body="details\n\ntrace", ctx=ctx)
    mock_open_url.assert_called_once_with(ctx, expected_url)


@patch("plugin.chatbot.bug_report.build_github_issue_url", return_value="https://github.com/issue")
@patch("plugin.chatbot.dialogs.load_writeragent_dialog")
@patch("plugin.chatbot.dialogs.copy_to_clipboard", return_value=True)
def test_msgbox_with_report_includes_message_when_no_report_extra(mock_copy, mock_load, mock_build_url):
    from plugin.chatbot.dialogs import msgbox_with_report

    dlg = MagicMock()
    mock_load.return_value = dlg
    dlg.getControl.side_effect = lambda name: MagicMock()

    ctx = MagicMock()
    msgbox_with_report(ctx, "Err", "visible error text", reportable=True, report_title="Err")

    mock_build_url.assert_called_once_with(title="Err", extra_body="visible error text", ctx=ctx)


@patch("plugin.chatbot.bug_report.build_github_issue_url", return_value="https://github.com/issue")
@patch("plugin.chatbot.dialogs.load_writeragent_dialog")
@patch("plugin.chatbot.dialogs.copy_to_clipboard", return_value=True)
def test_msgbox_with_report_dedupes_identical_message_and_extra(mock_copy, mock_load, mock_build_url):
    from plugin.chatbot.dialogs import msgbox_with_report

    dlg = MagicMock()
    mock_load.return_value = dlg
    dlg.getControl.side_effect = lambda name: MagicMock()

    ctx = MagicMock()
    msgbox_with_report(ctx, "T", "same text", reportable=True, report_extra="same text")

    mock_build_url.assert_called_once_with(title="T", extra_body="same text", ctx=ctx)


class TestSetProp:
    def test_set_model_property_swallows_unknown(self):
        from plugin.chatbot.dialogs import set_prop

        class _Model:
            __slots__ = ()

            def setPropertyValue(self, name, value):
                raise RuntimeError("UnknownPropertyException")

        assert set_prop(_Model(), "BackgroundColor", 0xFFFFFF) is False

    def test_set_model_property_on_plain_object(self):
        from plugin.chatbot.dialogs import set_prop

        class _Model:
            pass

        model = _Model()
        set_prop(model, "PositionX", 42)
        assert getattr(model, "PositionX") == 42

    def test_set_model_property_falls_back_to_setPropertyValue(self):
        from plugin.chatbot.dialogs import set_prop

        class _Model:
            def setPropertyValue(self, name, value):
                self.last = (name, value)

            def __setattr__(self, name, value):
                if name not in ("last",):
                    raise AttributeError(name)
                object.__setattr__(self, name, value)

        model = _Model()
        set_prop(model, "PositionX", 42)
        assert model.last == ("PositionX", 42)


def _translate_sentinel(_msgid):
    return "TRANSLATED-AGAIN"


@patch("plugin.chatbot.dialogs._", side_effect=_translate_sentinel)
def test_dialog_helpers_show_caller_title_as_given(_mock_gettext):
    """Callers translate titles; a second ``_()`` lookup inside the helpers would look a translated string up as a msgid."""
    from plugin.chatbot.dialogs import msgbox, msgbox_with_report

    ctx = MagicMock()
    toolkit = MagicMock()
    ctx.getServiceManager().createInstanceWithContext.return_value = toolkit
    with patch("plugin.chatbot.dialogs.get_desktop"):
        msgbox(ctx, "Fehler", "nope")
    assert toolkit.createMessageBox.call_args[0][3] == "Fehler"

    ctx, desktop, dlg, ok_listeners, _cancel_listeners, _text_edit = _mock_text_input_dialog_uno("name")
    with patch("plugin.chatbot.dialogs.get_desktop", return_value=desktop):
        show_text_input_dialog(ctx, "Name:", "Speichern unter", "")
    assert dlg.getModel().Title == "Speichern unter"

    report_dlg = MagicMock()
    with (
        patch("plugin.chatbot.dialogs.load_writeragent_dialog", return_value=report_dlg),
        patch("plugin.chatbot.bug_report.build_github_issue_url", return_value="https://github.com/issue"),
    ):
        msgbox_with_report(MagicMock(), "Fehler", "details", reportable=True)
    assert report_dlg.getModel().Title == "Fehler"


def test_ask_save_discard_cancel_without_frame_window_cancels():
    from plugin.chatbot.dialogs import ask_save_discard_cancel

    ctx = MagicMock()
    with patch("plugin.chatbot.dialogs.get_desktop") as mock_desktop:
        mock_desktop.return_value.getCurrentFrame.return_value = None
        assert ask_save_discard_cancel(ctx, title="T", message="M", log_label="probe") == "cancel"
    ctx.getServiceManager.assert_not_called()


def test_set_model_enabled_disposed_control_does_not_raise():
    from plugin.chatbot.dialogs import set_model_enabled

    control = MagicMock()
    control.getModel.side_effect = DisposedException("gone")
    set_model_enabled(control, True, "test_disposed")
    control.getModel.assert_called_once()


@pytest.mark.parametrize(
    ("toolkit_teardown", "hide_error", "use_none", "expect_dispose"),
    [
        pytest.param(True, None, False, False, id="window_closing"),
        pytest.param(False, None, False, True, id="close_button"),
        pytest.param(False, DisposedException("gone"), False, True, id="hide_disposed"),
        pytest.param(False, None, True, False, id="none"),
    ],
)
def test_close_modeless_dialog(toolkit_teardown: bool, hide_error: Exception | None, use_none: bool, expect_dispose: bool):
    if use_none:
        close_modeless_dialog(None, toolkit_teardown=toolkit_teardown, log_label="test")
        return

    dlg = MagicMock()
    if hide_error is not None:
        dlg.setVisible.side_effect = hide_error

    close_modeless_dialog(dlg, toolkit_teardown=toolkit_teardown, log_label="test")

    dlg.setVisible.assert_called_once_with(False)
    if expect_dispose:
        dlg.dispose.assert_called_once_with()
    else:
        dlg.dispose.assert_not_called()
