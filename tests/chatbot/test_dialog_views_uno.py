# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Speech STT controls must stay on their dialog step.

Settings opens on General (step 1). Audio Model lives on the Speech step at
the same Y as API Key. Each Settings open builds a new dialog and used to
call setVisible(True) after the peer existed and before execute(); that
paints Audio Model on General every time. Image then General re-filters.
Enable/disable must not paint it there.
"""

from __future__ import annotations

from plugin.testing_runner import native_test


def _add_fixed(model, name, step, y, label):
    ctrl = model.createInstance("com.sun.star.awt.UnoControlFixedTextModel")
    ctrl.Name = name
    ctrl.PositionX = 8
    ctrl.PositionY = y
    ctrl.Width = 150
    ctrl.Height = 10
    ctrl.Label = label
    ctrl.Step = step
    model.insertByName(name, ctrl)


def _add_combo(model, name, step, y):
    ctrl = model.createInstance("com.sun.star.awt.UnoControlComboBoxModel")
    ctrl.Name = name
    ctrl.PositionX = 110
    ctrl.PositionY = y
    ctrl.Width = 144
    ctrl.Height = 14
    ctrl.Dropdown = True
    ctrl.Step = step
    model.insertByName(name, ctrl)


def _set_dialog_visible(dlg, visible: bool) -> None:
    # Drive VCLXWindow::setVisible on the peer instead of UnoControlContainer::setVisible
    # (toolkit/source/controls/unocontrolcontainer.cxx), which holds UnoDialogControl::GetMutex()
    # across Window::Show. On Windows URP, WinSalFrame::SetInputContext ->
    # WinSalInstance::SendWndMessage_impl (vcl/win/app/salinst.cxx) releases SolarMutex while
    # blocking in SendMessageW; a deferred main-thread SAL_MSG_POSTMOVE / SAL_MSG_POSTCALLSIZE
    # callback into UnoDialogControl::windowMoved / windowResized (dialogcontrol.cxx) then
    # deadlocks on GetMutex().
    dlg.getPeer().setVisible(visible)


def _dispose_dialog(dlg) -> None:
    # Hide and dispose the peer before dlg.dispose() so WinSalInstance::DestroyFrame's
    # SendComWndMessage(SAL_MSG_DESTROYFRAME) does not run under UnoControlContainer::dispose's
    # GetMutex() guard (toolkit/source/controls/unocontrolcontainer.cxx).
    peer = dlg.getPeer()
    if peer is not None:
        peer.setVisible(False)
        peer.dispose()
    dlg.dispose()


def _build(ctx, *, shown=True):
    smgr = ctx.getServiceManager()
    model = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlDialogModel", ctx)
    model.PositionX = 20
    model.PositionY = 20
    model.Width = 400
    model.Height = 200
    model.Title = "stt-step-guard"
    model.Step = 1
    _add_fixed(model, "label_api_key", 1, 42, "API Key:")
    _add_fixed(model, "label_audio__stt_model", 3, 44, "Audio Model:")
    _add_combo(model, "audio__stt_model", 3, 42)
    _add_fixed(model, "label_audio__stt_local_model", 3, 60, "Local Model")
    _add_combo(model, "audio__stt_local_model", 3, 58)
    prov = model.createInstance("com.sun.star.awt.UnoControlComboBoxModel")
    prov.Name = "audio__stt_provider"
    prov.PositionX = 110
    prov.PositionY = 26
    prov.Width = 144
    prov.Height = 14
    prov.Dropdown = True
    prov.Step = 3
    prov.Text = "LLM Endpoint"
    model.insertByName("audio__stt_provider", prov)
    dlg = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlDialog", ctx)
    dlg.setModel(model)
    toolkit = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", ctx)
    dlg.createPeer(toolkit, None)
    # SettingsDialog.show calls sync_ui after createDialog (peer exists) and
    # before execute(). shown=False is that window.
    if shown:
        _set_dialog_visible(dlg, True)
    return dlg, model


@native_test
def test_stt_enable_does_not_paint_audio_model_on_general(ctx):
    """First Settings paint is General. Audio Model must not become visible there."""
    from plugin.chatbot.dialog_views import sync_stt_ui, _apply_stt_model_visibility

    dlg, model = _build(ctx)
    try:
        # Dialog is already showing step 1, which is when a stray Audio Model would paint.
        _apply_stt_model_visibility(dlg, "LLM Endpoint")
        audio = dlg.getControl("audio__stt_model")
        audio_label = dlg.getControl("label_audio__stt_model")
        assert int(audio.getModel().Step) == 3
        assert audio.isVisible() is False
        assert audio_label.isVisible() is False
        assert dlg.getControl("label_api_key").isVisible() is True

        model.Step = 3
        assert audio.isVisible() is True
        assert audio_label.isVisible() is True
        local = dlg.getControl("audio__stt_local_model")
        assert local.isVisible() is True
        assert local.isEnabled() is False
        assert audio.isEnabled() is True

        dlg.getControl("audio__stt_provider").setText("Local Whisper (faster-whisper)")
        sync_stt_ui(dlg)
        assert audio.isVisible() is True
        assert audio.isEnabled() is False
        assert local.isEnabled() is True
        assert int(audio.getModel().Step) == 3

        model.Step = 1
        assert audio.isVisible() is False
        assert audio_label.isVisible() is False
        assert local.isVisible() is False
        assert dlg.getControl("label_api_key").isVisible() is True
    finally:
        _dispose_dialog(dlg)


@native_test
def test_image_then_general_hides_audio_model_leaked_by_setvisible(ctx):
    """Keith: Image then General clears the first-paint overlap.

    Tab buttons only assign dialog Step (General=1, Image=2). They do not
    refresh STT visibility. setVisible while General is already showing
    paints Audio Model there. Assigning Step to 1 again, while already on
    General, does not re-filter. Leaving for Image and coming back does.
    """
    dlg, model = _build(ctx)
    try:
        audio = dlg.getControl("audio__stt_model")
        api_key = dlg.getControl("label_api_key")
        assert int(model.Step) == 1
        assert audio.isVisible() is False

        # A setVisible(True) on the STT control while General is showing.
        audio.setVisible(True)
        assert audio.isVisible() is True
        assert int(audio.getModel().Step) == 3
        assert api_key.isVisible() is True

        # Clicking General while already there does not repair the paint.
        model.Step = 1
        assert int(model.Step) == 1
        assert audio.isVisible() is True

        # Image (step 2) then General (step 1): the round trip re-filters.
        model.Step = 2
        assert audio.isVisible() is False
        model.Step = 1
        assert audio.isVisible() is False
        assert api_key.isVisible() is True
        assert int(audio.getModel().Step) == 3
    finally:
        _dispose_dialog(dlg)


@native_test
def test_setvisible_before_show_leaks_on_every_new_dialog(ctx):
    """Each Settings open builds a new dialog and calls setVisible before execute.

    The peer already exists (DialogProvider.createDialog). setVisible(True)
    then, before the dialog is shown, still paints Audio Model on General.
    Closing and reopening builds another dialog, so the overlap returns.
    """
    dlg, model = _build(ctx, shown=False)
    try:
        audio = dlg.getControl("audio__stt_model")
        label = dlg.getControl("label_audio__stt_model")
        assert audio.isVisible() is False
        audio.setVisible(True)
        label.setVisible(True)
        _set_dialog_visible(dlg, True)
        assert int(model.Step) == 1
        assert int(audio.getModel().Step) == 3
        assert audio.isVisible() is True
        assert label.isVisible() is True
        assert dlg.getControl("label_api_key").isVisible() is True
    finally:
        _dispose_dialog(dlg)


@native_test
def test_enable_before_show_stays_off_general(ctx):
    """The replacement for that pre-execute sync must not paint Audio Model."""
    from plugin.chatbot.dialog_views import _apply_stt_model_visibility

    dlg, model = _build(ctx, shown=False)
    try:
        _apply_stt_model_visibility(dlg, "LLM Endpoint")
        _set_dialog_visible(dlg, True)
        audio = dlg.getControl("audio__stt_model")
        label = dlg.getControl("label_audio__stt_model")
        assert int(model.Step) == 1
        assert audio.isVisible() is False
        assert label.isVisible() is False
        assert audio.isEnabled() is True
        assert dlg.getControl("label_api_key").isVisible() is True
        # A second show of a new dialog is the same sequence; do it again.
        _set_dialog_visible(dlg, False)
        _apply_stt_model_visibility(dlg, "LLM Endpoint")
        _set_dialog_visible(dlg, True)
        assert audio.isVisible() is False
        assert label.isVisible() is False
    finally:
        _dispose_dialog(dlg)


@native_test
def test_acp_model_disabled_for_builtin_keeps_its_step(ctx):
    """ACP Model is disabled for Built-in and stays on step 4 without leaking onto General."""
    from plugin.chatbot.dialog_views import sync_acp_model_ui

    smgr = ctx.getServiceManager()
    model = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlDialogModel", ctx)
    model.PositionX = 20
    model.PositionY = 20
    model.Width = 400
    model.Height = 200
    model.Title = "acp-model-step-guard"
    model.Step = 1
    _add_fixed(model, "label_api_key", 1, 42, "API Key:")
    _add_combo(model, "agent_backend__backend_id", 4, 26)
    _add_fixed(model, "label_agent_backend__model", 4, 44, "Model:")
    edit = model.createInstance("com.sun.star.awt.UnoControlEditModel")
    edit.Name = "agent_backend__model"
    edit.PositionX = 110
    edit.PositionY = 42
    edit.Width = 144
    edit.Height = 14
    edit.Step = 4
    model.insertByName("agent_backend__model", edit)
    dlg = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlDialog", ctx)
    dlg.setModel(model)
    toolkit = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", ctx)
    dlg.createPeer(toolkit, None)
    try:
        _set_dialog_visible(dlg, True)
        backend_ctrl = dlg.getControl("agent_backend__backend_id")
        acp_model = dlg.getControl("agent_backend__model")
        acp_label = dlg.getControl("label_agent_backend__model")

        backend_ctrl.setText("Built-in")
        sync_acp_model_ui(dlg)
        assert acp_model.isEnabled() is False
        assert acp_label.isEnabled() is False
        assert acp_model.isVisible() is False

        model.Step = 4
        assert acp_model.isVisible() is True
        assert acp_model.isEnabled() is False
        assert acp_label.isEnabled() is False

        backend_ctrl.setText("Hermes")
        sync_acp_model_ui(dlg)
        assert acp_model.isEnabled() is True
        assert acp_label.isEnabled() is True
    finally:
        _dispose_dialog(dlg)
