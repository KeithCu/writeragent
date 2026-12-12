# WriterAgent - tests for notebook run button wiring

from __future__ import annotations

from unittest.mock import MagicMock, patch


import plugin.notebook.notebook_controls as notebook_controls
import plugin.framework.thread_guard as tg
from plugin.notebook.notebook_controls import (
    NotebookFormContainerListener,
    NotebookFormRunListener,
    ensure_form_design_mode_off,
    form_run_listeners,
    prune_dead_listeners,
    wire_all_notebook_run_buttons,
)


def setup_function() -> None:
    notebook_controls._listener_refs = []
    notebook_controls._warned_no_container = set()
    notebook_controls._doc_listener = None


def test_wire_all_ok_off_main_thread(monkeypatch):
    """File Open XFilter is Dummy-2, not threading.main_thread()."""
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setenv("WRITERAGENT_TESTING", "1")
    was = tg.GUARD_ON
    tg.GUARD_ON = True
    try:
        with patch("plugin.notebook.notebook_controls.load_registry", return_value=None):
            result = wire_all_notebook_run_buttons(MagicMock(), MagicMock())
        assert result == 0

        doc = MagicMock()
        doc.getCurrentController.return_value = None
        ensure_form_design_mode_off(doc)
        assert doc.ApplyFormDesignMode is False
    finally:
        tg.GUARD_ON = was


def test_wire_all_with_registry_off_main_thread_does_not_raise(monkeypatch):
    """Saved registry + Dummy-2 must not call guarded get_runtime_uid.

    File Open reaches wire_all after save_registry. get_runtime_uid raises
    when the guard is on and the caller is not the main thread; filter()
    then returns False and loadComponentFromURL returns None.
    """
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setenv("WRITERAGENT_TESTING", "1")
    was = tg.GUARD_ON
    tg.GUARD_ON = True
    doc = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = "uid-dummy-2"
    state = MagicMock()
    state.code_cells = [MagicMock(), MagicMock(), MagicMock()]
    try:
        with (
            patch("plugin.notebook.notebook_controls.load_registry", return_value=state),
            patch("plugin.notebook.notebook_controls._form_and_container", return_value=None),
        ):
            result = wire_all_notebook_run_buttons(MagicMock(), doc)
        assert result == 0
        assert notebook_controls.doc_key(doc) == "uid:uid-dummy-2"
        assert len(form_run_listeners(doc)) == 0
    finally:
        tg.GUARD_ON = was


def test_wire_all_returns_0_no_container():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = "uid-form-no-container"

    state = MagicMock()
    state.code_cells = [MagicMock()]

    with (
        patch("plugin.notebook.notebook_controls.load_registry", return_value=state),
        patch("plugin.notebook.notebook_controls._form_and_container", return_value=None)
    ):
        result = wire_all_notebook_run_buttons(ctx, doc)

    assert result == 0
    assert len(form_run_listeners(doc)) == 0


def test_ensure_form_design_mode_off_no_controller():
    doc = MagicMock()
    doc.getCurrentController.return_value = None
    ensure_form_design_mode_off(doc)
    assert doc.ApplyFormDesignMode is False

def test_ensure_form_design_mode_off_with_controller():
    doc = MagicMock()
    controller = MagicMock()
    doc.getCurrentController.return_value = controller
    ensure_form_design_mode_off(doc)
    assert doc.ApplyFormDesignMode is False
    controller.setFormDesignMode.assert_called_once_with(False)


def test_notebook_run_button_listener_resolves_by_runtime_uid():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getRuntimeUID.return_value = "uid-resolve-order"
    listener = NotebookFormRunListener(ctx, doc)

    resolved_doc = MagicMock()
    with patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(resolved_doc, "writer")) as resolve_url:
        assert listener._resolve_doc() is resolved_doc
        resolve_url.assert_called_once_with(ctx, "uid-resolve-order")

    # When resolution returns None
    with patch("plugin.framework.uno_context.resolve_document_by_url", return_value=None) as resolve_url:
        assert listener._resolve_doc() is None

    # When runtime_uid is empty
    doc_no_uid = MagicMock()
    doc_no_uid.getRuntimeUID.return_value = ""
    listener_no_uid = NotebookFormRunListener(ctx, doc_no_uid)
    with patch("plugin.framework.uno_context.resolve_document_by_url") as resolve_url:
        assert listener_no_uid._resolve_doc() is None
        resolve_url.assert_not_called()


def test_listener_init_when_get_url_raises():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getRuntimeUID.return_value = "uid-runtime-works"
    doc.getURL.side_effect = RuntimeError("broken getURL")
    listener = NotebookFormRunListener(ctx, doc)
    assert listener._doc_key_val == "uid:uid-runtime-works"
    assert notebook_controls.doc_key(doc) == "uid:uid-runtime-works"


def test_notebook_run_button_listener_calls_runner():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getRuntimeUID.return_value = "uid-run-button"
    listener = NotebookFormRunListener(ctx, doc)
    event = MagicMock(ActionCommand="nb_run_deadbeef", Source=None)
    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(doc, "writer")),
        patch("plugin.notebook.notebook_runner.run_cell_for_doc_hex") as run,
    ):
        listener.on_action_performed(event)
    run.assert_called_once_with(ctx, doc, "deadbeef")


def test_notebook_run_button_listener_untitled_resolves_by_runtime_uid():
    """Hidden / non-current untitled docs are not getCurrentComponent; URL is empty."""
    ctx = MagicMock()
    doc = MagicMock()
    found = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = "uid-hidden-nb"
    listener = NotebookFormRunListener(ctx, doc)
    event = MagicMock(ActionCommand="nb_run_cafebabecafebabecafebabecafebabe", Source=None)
    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(found, "writer")) as resolve,
        patch("plugin.notebook.notebook_runner.run_cell_for_doc_hex") as run,
    ):
        listener.on_action_performed(event)
    resolve.assert_called_with(ctx, "uid-hidden-nb")
    run.assert_called_once_with(ctx, found, "cafebabecafebabecafebabecafebabe")


def test_form_run_listener_dispatches_nb_run_name():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getRuntimeUID.return_value = "uid-form-run"
    listener = NotebookFormRunListener(ctx, doc)
    model = MagicMock()
    model.Name = "nb_run_deadbeefdeadbeefdeadbeefdeadbeef"
    control = MagicMock()
    control.getModel.return_value = model
    ev = MagicMock()
    ev.Source = control
    ev.ActionCommand = ""
    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(doc, "writer")),
        patch("plugin.notebook.notebook_runner.run_cell_for_doc_hex") as run,
    ):
        listener.on_action_performed(ev)
    run.assert_called_once_with(ctx, doc, "deadbeefdeadbeefdeadbeefdeadbeef")


def test_form_run_listener_ignores_non_run_controls():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""
    listener = NotebookFormRunListener(ctx, doc)
    model = MagicMock()
    model.Name = "nb_cell_0_code"
    control = MagicMock()
    control.getModel.return_value = model
    ev = MagicMock()
    ev.Source = control
    ev.ActionCommand = ""
    with patch("plugin.notebook.notebook_runner.run_cell_for_doc_hex") as run:
        listener.on_action_performed(ev)
    run.assert_not_called()


def test_wire_all_attaches_one_form_listener_without_getcontrol():
    """Import wiring must not call getControl once per ▶ button."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = "uid-form-1"

    run_ctrl = MagicMock()
    run_model = MagicMock()
    run_model.Name = "nb_run_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    run_ctrl.getModel.return_value = run_model
    run_ctrl.queryInterface.return_value = run_ctrl

    code_ctrl = MagicMock()
    code_model = MagicMock()
    code_model.Name = "nb_cell_0_code"
    code_ctrl.getModel.return_value = code_model
    code_ctrl.queryInterface.return_value = None
    code_ctrl.addActionListener.side_effect = RuntimeError("not a button")

    container = MagicMock()
    container.getControls.return_value = (code_ctrl, run_ctrl)
    fc = MagicMock()
    fc.getContainer.return_value = container
    controller = MagicMock()
    controller.getFormController.return_value = fc
    doc.getCurrentController.return_value = controller
    forms = MagicMock()
    forms.getCount.return_value = 1
    forms.getByIndex.return_value = MagicMock()
    doc.getDrawPage.return_value.getForms.return_value = forms

    cell = MagicMock()
    cell.cell_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    state = MagicMock()
    state.code_cells = [cell, cell]

    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(doc, "writer")),
        patch("plugin.notebook.notebook_controls.load_registry", return_value=state),
        patch("plugin.notebook.notebook_runner.flush_ui_idle") as flush_idle,
    ):
        first = wire_all_notebook_run_buttons(ctx, doc)
        second = wire_all_notebook_run_buttons(ctx, doc)
    assert first == 1
    assert second == 1
    flush_idle.assert_not_called()
    run_ctrl.addActionListener.assert_called_once()
    container.addContainerListener.assert_called_once()
    form_lis = [lis for lis in notebook_controls._listener_refs if isinstance(lis, NotebookFormRunListener)]
    assert len(form_lis) == 1


def _play_button_doc(uid: str):
    doc = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = uid
    run_ctrl = MagicMock()
    run_model = MagicMock()
    run_model.Name = "nb_run_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    run_ctrl.getModel.return_value = run_model
    run_ctrl.queryInterface.return_value = run_ctrl
    container = MagicMock()
    container.getControls.return_value = (run_ctrl,)
    state = MagicMock()
    state.code_cells = [MagicMock()]
    return doc, run_ctrl, container, state


def _fire_doc_event(listener, doc, name: str) -> None:
    event = MagicMock()
    event.EventName = name
    event.ViewController.getModel.return_value = doc
    listener.on_document_event(event)


def test_doc_event_does_not_attach_a_second_form_listener():
    """A later load event must not add another ▶ listener on an already-wired doc."""
    ctx = MagicMock()
    doc, run_ctrl, container, state = _play_button_doc("uid-wire-once")
    notebook_controls._install_doc_event_listener(ctx)
    listener = notebook_controls._doc_listener
    assert listener is not None

    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(doc, "writer")),
        patch("plugin.notebook.notebook_controls.load_registry", return_value=state) as mock_load,
        patch("plugin.notebook.notebook_controls._form_and_container", side_effect=lambda _d: container) as mock_fc,
        patch("plugin.notebook.notebook_controls.ensure_form_design_mode_off") as mock_off,
    ):
        assert wire_all_notebook_run_buttons(ctx, doc) == 1
        _fire_doc_event(listener, doc, "OnViewCreated")

        mock_load.reset_mock()
        mock_fc.reset_mock()
        mock_off.reset_mock()

        _fire_doc_event(listener, doc, "OnLoad")
        _fire_doc_event(listener, doc, "OnLoadFinished")
        _fire_doc_event(listener, doc, "OnNew")

        mock_load.assert_not_called()
        mock_fc.assert_not_called()
        assert mock_off.call_count == 3

    run_ctrl.addActionListener.assert_called_once()
    container.addContainerListener.assert_called_once()
    assert len(form_run_listeners(doc)) == 1


def test_doc_event_retries_wire_when_file_open_had_no_container():
    """A failed File Open wire discards the key so the view event can attach once."""
    ctx = MagicMock()
    doc, run_ctrl, container, state = _play_button_doc("uid-retry-container")
    notebook_controls._install_doc_event_listener(ctx)
    listener = notebook_controls._doc_listener
    holder: dict[str, object] = {"container": None}

    def _forms(_doc):
        return holder["container"]

    with (
        patch("plugin.notebook.notebook_controls.load_registry", return_value=state),
        patch("plugin.notebook.notebook_controls._form_and_container", side_effect=_forms),
    ):
        assert wire_all_notebook_run_buttons(ctx, doc) == 0
        assert len(form_run_listeners(doc)) == 0
        holder["container"] = container
        _fire_doc_event(listener, doc, "OnLoad")
        _fire_doc_event(listener, doc, "OnLoadFinished")

    run_ctrl.addActionListener.assert_called_once()
    container.addContainerListener.assert_called_once()
    assert len(form_run_listeners(doc)) == 1


def test_listener_counts_exclude_leftover_docs():
    """GHA 34643210006: leftover import-filter listeners inflated global counts."""
    leftover = NotebookFormRunListener(MagicMock(), MagicMock())
    leftover._doc_key_val = "uid:41"
    current = NotebookFormRunListener(MagicMock(), MagicMock())
    current._doc_key_val = "uid:99"
    notebook_controls._listener_refs = [leftover, current]
    doc = MagicMock()
    with patch("plugin.notebook.notebook_controls.doc_key", return_value="uid:99"):
        assert len(form_run_listeners(doc)) == 1
        assert len(form_run_listeners()) == 2


def test_prune_keeps_container_listener():
    """Container listener prune must keep it and not raise."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = "file:///tmp/nb.odt"
    doc.getRuntimeUID.return_value = "uid-prune-container"

    form = NotebookFormRunListener(ctx, doc)
    container = NotebookFormContainerListener(form, MagicMock())

    notebook_controls._listener_refs = [form, container]

    with patch(
        "plugin.framework.uno_context.resolve_document_by_url",
        return_value=(doc, "writer"),
    ):
        prune_dead_listeners()

    assert form in notebook_controls._listener_refs
    assert container in notebook_controls._listener_refs


def test_doc_listener_retry_off_main_thread_does_not_raise(monkeypatch):
    """doc listener retry must not call guarded get_runtime_uid."""
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setenv("WRITERAGENT_TESTING", "1")
    was = tg.GUARD_ON
    tg.GUARD_ON = True

    doc = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = "uid-dummy-3"

    ctx = MagicMock()
    notebook_controls._install_doc_event_listener(ctx)
    lis = notebook_controls._doc_listener
    assert lis is not None

    event = MagicMock()
    event.EventName = "OnViewCreated"
    event.ViewController.getModel.return_value = doc

    state = MagicMock()
    state.code_cells = [MagicMock()]
    container = MagicMock()
    monkeypatch.setattr(notebook_controls, "_listener_refs", [])

    try:
        with (
            patch("plugin.notebook.notebook_controls.load_registry", return_value=state),
            patch("plugin.notebook.notebook_controls._form_and_container", return_value=container),
        ):
            lis.on_document_event(event)
        container.addContainerListener.assert_called_once()
        assert notebook_controls.form_run_listeners(doc)
    finally:
        tg.GUARD_ON = was


def test_prune_does_not_restore_listener_unregistered_during_resolve():
    """OnUnload / on_disposing during resolve must not be written back."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.getRuntimeUID.return_value = "uid-prune-race"
    kept = NotebookFormRunListener(ctx, doc)
    removed = NotebookFormRunListener(ctx, doc)
    added = NotebookFormRunListener(ctx, doc)
    id_doc = MagicMock()
    id_doc.getRuntimeUID.return_value = ""
    id_lis = NotebookFormRunListener(ctx, id_doc)
    assert id_lis._doc_key_val.startswith("id:")
    notebook_controls._listener_refs = [kept, removed, id_lis]

    def _resolve(self):
        if self is removed:
            with notebook_controls._lock:
                notebook_controls._listener_refs[:] = [
                    lis for lis in notebook_controls._listener_refs if lis is not removed and lis is not id_lis
                ]
                notebook_controls._listener_refs.append(added)
        return doc

    with patch.object(NotebookFormRunListener, "_resolve_doc", _resolve):
        prune_dead_listeners()

    assert removed not in notebook_controls._listener_refs
    assert id_lis not in notebook_controls._listener_refs
    assert kept in notebook_controls._listener_refs
    assert added in notebook_controls._listener_refs


def test_prune_keeps_registered_id_key_and_drops_closed_uid():
    """An id: listener stays while registered; a closed RuntimeUID document does not."""
    ctx = MagicMock()
    live = MagicMock()
    live.getRuntimeUID.return_value = ""
    id_run = NotebookFormRunListener(ctx, live)
    id_cont = NotebookFormContainerListener(id_run, MagicMock())
    assert id_run._doc_key_val.startswith("id:")
    assert id_run._runtime_uid == ""

    gone_doc = MagicMock()
    gone_doc.getRuntimeUID.return_value = "uid-gone"
    gone_run = NotebookFormRunListener(ctx, gone_doc)
    gone_cont = NotebookFormContainerListener(gone_run, MagicMock())

    notebook_controls._listener_refs = [id_run, id_cont, gone_run, gone_cont]
    with patch("plugin.framework.uno_context.resolve_document_by_url", return_value=None):
        prune_dead_listeners()

    assert id_run in notebook_controls._listener_refs
    assert id_cont in notebook_controls._listener_refs
    assert gone_run not in notebook_controls._listener_refs
    assert gone_cont not in notebook_controls._listener_refs


def test_form_run_listeners_reads_listener_list_under_lock():
    """form_run_listeners copies _listener_refs while _lock is held."""

    class _LockedRefs(list):
        def __iter__(self):
            if not notebook_controls._lock.locked():
                raise RuntimeError("unlocked _listener_refs read")
            return super().__iter__()

    ctx = MagicMock()
    doc = MagicMock()
    doc.getRuntimeUID.return_value = "uid-lock-read"
    lis = NotebookFormRunListener(ctx, doc)
    notebook_controls._listener_refs = _LockedRefs([lis])
    assert form_run_listeners() == [lis]
    assert form_run_listeners(doc) == [lis]


def test_detach_removes_xbutton_when_control_has_no_remove_attr():
    """Detach uses the XButton query when the view has no removeActionListener attribute."""

    class _ButtonView:
        def __init__(self, button):
            self._button = button

        def queryInterface(self, _type):
            return self._button

    button = MagicMock()
    view = _ButtonView(button)
    assert hasattr(view, "removeActionListener") is False
    later = MagicMock()
    later.queryInterface.return_value = later
    container = MagicMock()
    container.getControls.return_value = (view, later)
    listener = MagicMock()
    notebook_controls._detach_wiring(container, listener, MagicMock())
    button.removeActionListener.assert_called_once_with(listener)
    later.removeActionListener.assert_called_once_with(listener)


def test_detach_continues_after_disposed_control():
    """One disposed control does not skip removeActionListener on the next control."""
    disposed = MagicMock()
    disposed.queryInterface.return_value = disposed
    disposed.removeActionListener.side_effect = RuntimeError("disposed")
    later = MagicMock()
    later.queryInterface.return_value = later
    container = MagicMock()
    container.getControls.return_value = (disposed, later)
    notebook_controls._detach_wiring(container, MagicMock(), MagicMock())
    later.removeActionListener.assert_called_once()


def test_install_doc_event_listener_second_caller_does_not_register():
    """A re-entrant install while the broadcaster call is in progress does not add a second listener."""
    ctx = MagicMock()
    broadcaster = ctx.getServiceManager.return_value.createInstanceWithContext.return_value
    calls = {"n": 0}

    def _add(_listener):
        calls["n"] += 1
        if calls["n"] == 1:
            notebook_controls._install_doc_event_listener(ctx)

    broadcaster.addDocumentEventListener.side_effect = _add
    notebook_controls._install_doc_event_listener(ctx)
    assert calls["n"] == 1
    assert notebook_controls._doc_listener is not notebook_controls._DOC_LISTENER_PENDING
    assert notebook_controls._doc_listener is not None
    broadcaster.removeDocumentEventListener.assert_not_called()


def test_prune_dead_listeners_off_main_thread_keeps_listeners(monkeypatch):
    """prune_dead_listeners off-main thread (e.g., File Open filter) must not drop listeners just because get_active_document raises RuntimeError."""
    # Simulate off main thread
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)

    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = "uid-prune-off-main"

    lis = NotebookFormRunListener(ctx, doc)

    notebook_controls._listener_refs = [lis]

    # Off main thread returns early, so it should be kept
    prune_dead_listeners()

    assert lis in notebook_controls._listener_refs

def test_form_and_container_multiple_forms():
    """_form_and_container should find the correct form controller even if it's not at index 0."""
    doc = MagicMock()
    controller = MagicMock()
    doc.getCurrentController.return_value = controller

    forms = MagicMock()
    forms.getCount.return_value = 2

    form0 = MagicMock()
    form0.getCount.return_value = 0

    form1 = MagicMock()
    form1.getCount.return_value = 1
    elem = MagicMock()
    elem.Name = "nb_run_abc"
    form1.getByIndex.return_value = elem

    def get_by_index(idx):
        return form0 if idx == 0 else form1
    forms.getByIndex.side_effect = get_by_index

    doc.getDrawPage.return_value.getForms.return_value = forms

    # Form0 has no controller
    # Form1 has a controller
    fc1 = MagicMock()
    container1 = MagicMock()
    fc1.getContainer.return_value = container1

    def get_form_controller(form):
        return fc1 if form is form1 else None

    controller.getFormController.side_effect = get_form_controller
    access = MagicMock()
    access.getFormController.side_effect = get_form_controller
    controller.queryInterface.return_value = access

    container = notebook_controls._form_and_container(doc)
    assert container is container1


def test_recreated_view_rewires_when_container_changes():
    """If a view is recreated, the container changes, and wire_all should rewire."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = "file:///fake.odt"
    doc.RuntimeUID = "fake_uid"

    # Old container
    old_container = MagicMock()
    # New container
    new_container = MagicMock()

    # uno_same takes two arguments (a, b)
    def mock_uno_same(a, b):
        return a is b

    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(doc, "writer")),
        patch("plugin.notebook.notebook_controls.load_registry", return_value=MagicMock(code_cells=[1])),
        patch("plugin.framework.uno_context.uno_same", side_effect=mock_uno_same)
    ):
        notebook_controls._listener_refs.clear()

        # 1. Wire with old container
        with patch("plugin.notebook.notebook_controls._form_and_container", return_value=old_container):
            res1 = notebook_controls.wire_all_notebook_run_buttons(ctx, doc)
            assert res1 == 1
            assert len(notebook_controls._listener_refs) == 2  # RunListener + ContainerListener

        # 2. Wire again with same container (should dedup)
        with patch("plugin.notebook.notebook_controls._form_and_container", return_value=old_container):
            res2 = notebook_controls.wire_all_notebook_run_buttons(ctx, doc)
            assert res2 == 1
            assert len(notebook_controls._listener_refs) == 2  # Still 2

        # 3. Wire with NEW container (should rewire!)
        with patch("plugin.notebook.notebook_controls._form_and_container", return_value=new_container):
            res3 = notebook_controls.wire_all_notebook_run_buttons(ctx, doc)
            assert res3 == 1
            # We added 2 new listeners
            assert len(notebook_controls._listener_refs) == 4


def test_attach_form_listener_fails_when_add_container_listener_raises():
    """If addContainerListener throws, do not keep the run listener and do not mark doc wired."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = "file:///fake.odt"
    doc.RuntimeUID = "fake_uid"

    container = MagicMock()
    container.addContainerListener.side_effect = RuntimeError("Container listener failed")
    control = MagicMock()
    control.queryInterface.return_value = control
    container.getControls.return_value = [control]

    with (
        patch("plugin.notebook.notebook_controls.load_registry", return_value=MagicMock(code_cells=[1])),
        patch("plugin.notebook.notebook_controls._form_and_container", return_value=container),
    ):
        notebook_controls._listener_refs.clear()

        res = notebook_controls.wire_all_notebook_run_buttons(ctx, doc)
        assert res == 0
        assert len(notebook_controls._listener_refs) == 0
        control.removeActionListener.assert_called_once()


def test_wire_all_lost_race_detaches_its_duplicate_listener():
    """Two callers past the first check: the loser takes its listeners back off."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.RuntimeUID = "race_uid"
    container = MagicMock()
    control = MagicMock()
    control.queryInterface.return_value = control
    container.getControls.return_value = [control]

    def _racer_wins(_our_container_listener):
        # The other caller registered its pair while we were attaching.
        racer = notebook_controls.NotebookFormContainerListener(
            notebook_controls.NotebookFormRunListener(ctx, doc), container
        )
        notebook_controls._listener_refs.append(racer)

    container.addContainerListener.side_effect = _racer_wins

    def mock_uno_same(a, b):
        assert not notebook_controls._lock.locked()
        return a is b

    with (
        patch("plugin.notebook.notebook_controls.load_registry", return_value=MagicMock(code_cells=[1])),
        patch("plugin.notebook.notebook_controls._form_and_container", return_value=container),
        patch("plugin.framework.uno_context.uno_same", side_effect=mock_uno_same),
    ):
        notebook_controls._listener_refs.clear()
        try:
            assert notebook_controls.wire_all_notebook_run_buttons(ctx, doc) == 1
            ours = container.addContainerListener.call_args.args[0]
            container.removeContainerListener.assert_called_once_with(ours)
            assert control.removeActionListener.call_count == 1
            assert ours not in notebook_controls._listener_refs
            assert len(notebook_controls._listener_refs) == 1
        finally:
            notebook_controls._listener_refs.clear()


def test_uno_same_compares_containers_outside_lock():
    """Container comparisons with uno_same must happen outside _lock."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.RuntimeUID = "lock_test_uid"
    container = MagicMock()
    control = MagicMock()
    container.getControls.return_value = [control]

    calls = 0

    def mock_uno_same(a, b):
        nonlocal calls
        assert not notebook_controls._lock.locked()
        calls += 1
        return a is b

    state = MagicMock(code_cells=[1])

    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(doc, "writer")),
        patch("plugin.notebook.notebook_controls.load_registry", return_value=state),
        patch("plugin.notebook.notebook_controls._form_and_container", return_value=container),
        patch("plugin.framework.uno_context.uno_same", side_effect=mock_uno_same),
    ):
        notebook_controls._listener_refs.clear()
        try:
            # First wire: empty snapshot attaches listener pair without calling uno_same.
            assert notebook_controls.wire_all_notebook_run_buttons(ctx, doc) == 1
            assert calls == 0
            assert len(notebook_controls._listener_refs) == 2
            assert container.addContainerListener.call_count == 1

            # Second wire: already wired for this container; uno_same compares outside _lock.
            prev_calls = calls
            assert notebook_controls.wire_all_notebook_run_buttons(ctx, doc) == 1
            assert calls > prev_calls
            assert len(notebook_controls._listener_refs) == 2
            assert container.addContainerListener.call_count == 1
        finally:
            notebook_controls._listener_refs.clear()


def test_claim_container_retries_when_racer_appends_during_compare():
    """If another caller appends while comparing outside lock, _claim_container retries."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.RuntimeUID = "race_uid"
    container = MagicMock()
    control = MagicMock()
    container.getControls.return_value = [control]

    racer = notebook_controls.NotebookFormContainerListener(
        notebook_controls.NotebookFormRunListener(ctx, doc), container
    )

    racer_appended = False
    orig_matches = notebook_controls._container_matches

    def mock_matches(refs, key, cont=None):
        nonlocal racer_appended
        if container.addContainerListener.called and not racer_appended:
            notebook_controls._listener_refs.append(racer)
            racer_appended = True
        return orig_matches(refs, key, cont)

    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(doc, "writer")),
        patch("plugin.notebook.notebook_controls.load_registry", return_value=MagicMock(code_cells=[1])),
        patch("plugin.notebook.notebook_controls._form_and_container", return_value=container),
        patch("plugin.notebook.notebook_controls._container_matches", side_effect=mock_matches),
        patch("plugin.framework.uno_context.uno_same", side_effect=lambda a, b: a is b),
    ):
        notebook_controls._listener_refs.clear()
        try:
            assert notebook_controls.wire_all_notebook_run_buttons(ctx, doc) == 1
            ours = container.addContainerListener.call_args.args[0]
            container.removeContainerListener.assert_called_once_with(ours)
            assert ours not in notebook_controls._listener_refs
            assert notebook_controls._listener_refs == [racer]
        finally:
            notebook_controls._listener_refs.clear()


def test_claim_container_rewires_when_matching_listener_disposed_during_compare():
    """If a matching listener is disposed mid-compare, wire_all must re-wire."""
    ctx = MagicMock()
    doc = MagicMock()
    doc.RuntimeUID = "dispose_uid"
    container = MagicMock()
    control = MagicMock()
    container.getControls.return_value = [control]

    old_run_lis = notebook_controls.NotebookFormRunListener(ctx, doc)
    old_cont_lis = notebook_controls.NotebookFormContainerListener(old_run_lis, container)

    disposed = False

    def mock_uno_same(a, b):
        nonlocal disposed
        assert not notebook_controls._lock.locked()
        if not disposed:
            old_cont_lis.on_disposing(None)
            disposed = True
        return a is b

    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", return_value=(doc, "writer")),
        patch("plugin.notebook.notebook_controls.load_registry", return_value=MagicMock(code_cells=[1])),
        patch("plugin.notebook.notebook_controls._form_and_container", return_value=container),
        patch("plugin.framework.uno_context.uno_same", side_effect=mock_uno_same),
    ):
        notebook_controls._listener_refs = [old_run_lis, old_cont_lis]
        try:
            assert notebook_controls.wire_all_notebook_run_buttons(ctx, doc) == 1
            container.addContainerListener.assert_called_once()
            assert len(notebook_controls._listener_refs) == 2
            assert old_cont_lis not in notebook_controls._listener_refs
            assert old_run_lis not in notebook_controls._listener_refs
            our_run = [lis for lis in notebook_controls._listener_refs if isinstance(lis, notebook_controls.NotebookFormRunListener)]
            our_cont = [lis for lis in notebook_controls._listener_refs if isinstance(lis, notebook_controls.NotebookFormContainerListener)]
            assert len(our_run) == 1
            assert len(our_cont) == 1
        finally:
            notebook_controls._listener_refs.clear()


def test_doc_event_on_unload_removes_listeners_and_preserves_other_docs():
    ctx = MagicMock()
    doc1, run_ctrl1, container1, state1 = _play_button_doc("uid-doc-1")
    doc2, run_ctrl2, container2, state2 = _play_button_doc("uid-doc-2")

    notebook_controls._install_doc_event_listener(ctx)
    listener = notebook_controls._doc_listener
    assert listener is not None

    def _forms(d):
        if d is doc1:
            return container1
        return container2

    with (
        patch("plugin.framework.uno_context.resolve_document_by_url", side_effect=lambda ctx, uid: (doc1 if uid == "uid-doc-1" else doc2, "writer")),
        patch("plugin.notebook.notebook_controls.load_registry", side_effect=lambda d: state1 if d is doc1 else state2),
        patch("plugin.notebook.notebook_controls._form_and_container", side_effect=_forms),
    ):
        assert wire_all_notebook_run_buttons(ctx, doc1) == 1
        assert wire_all_notebook_run_buttons(ctx, doc2) == 1
        assert len(notebook_controls._listener_refs) == 4

        # OnUnload for doc1
        event = MagicMock()
        event.EventName = "OnUnload"
        event.ViewController = None
        event.Source = doc1
        listener.on_document_event(event)

    doc2_key = notebook_controls.doc_key(doc2)
    assert len(form_run_listeners(doc1)) == 0
    assert len(form_run_listeners(doc2)) == 1
    assert len(notebook_controls._listener_refs) == 2
    for lis in notebook_controls._listener_refs:
        assert getattr(lis, "_doc_key_val", None) == doc2_key


def test_wire_again_after_unload_creates_one_new_pair():
    ctx = MagicMock()
    doc, run_ctrl, container, state = _play_button_doc("uid-wire-again")

    notebook_controls._install_doc_event_listener(ctx)
    listener = notebook_controls._doc_listener
    assert listener is not None

    with (
        patch("plugin.notebook.notebook_controls.load_registry", return_value=state),
        patch("plugin.notebook.notebook_controls._form_and_container", return_value=container),
    ):
        assert wire_all_notebook_run_buttons(ctx, doc) == 1
        assert len(notebook_controls._listener_refs) == 2

        # Fire OnUnload
        event = MagicMock()
        event.EventName = "OnUnload"
        event.ViewController = None
        event.Source = doc
        listener.on_document_event(event)

        assert len(notebook_controls._listener_refs) == 0

        # Wire again on a new view
        new_container = MagicMock()
        new_run_ctrl = MagicMock()
        new_run_ctrl.getModel.return_value = MagicMock(Name="nb_run_new")
        new_run_ctrl.queryInterface.return_value = new_run_ctrl
        new_container.getControls.return_value = (new_run_ctrl,)

        with patch("plugin.notebook.notebook_controls._form_and_container", return_value=new_container):
            assert wire_all_notebook_run_buttons(ctx, doc) == 1
            assert len(notebook_controls._listener_refs) == 2


def test_container_on_disposing_removes_pair_and_leaves_second_container():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = "uid-disposing-test"

    run_lis1 = NotebookFormRunListener(ctx, doc)
    container1 = MagicMock()
    cont_lis1 = NotebookFormContainerListener(run_lis1, container1)

    run_lis2 = NotebookFormRunListener(ctx, doc)
    container2 = MagicMock()
    cont_lis2 = NotebookFormContainerListener(run_lis2, container2)

    notebook_controls._listener_refs = [run_lis1, cont_lis1, run_lis2, cont_lis2]

    cont_lis1.on_disposing(MagicMock())

    assert run_lis1 not in notebook_controls._listener_refs
    assert cont_lis1 not in notebook_controls._listener_refs
    assert run_lis2 in notebook_controls._listener_refs
    assert cont_lis2 in notebook_controls._listener_refs
    assert len(notebook_controls._listener_refs) == 2
    assert len(form_run_listeners(doc)) == 1


def test_wire_all_continues_when_one_control_get_model_raises():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = ""
    doc.getRuntimeUID.return_value = "uid-broken-control"

    bad_control = MagicMock()
    bad_control.getModel.side_effect = Exception("disposed control")

    good_btn_model = MagicMock()
    good_btn_model.Name = "nb_run_abcdef0123456789abcdef0123456789"
    good_control = MagicMock()
    good_control.getModel.return_value = good_btn_model
    good_control.queryInterface.return_value = good_control

    container = MagicMock()
    container.getControls.return_value = [bad_control, good_control]

    state = MagicMock()
    state.code_cells = [MagicMock()]

    with (
        patch("plugin.notebook.notebook_controls.load_registry", return_value=state),
        patch("plugin.notebook.notebook_controls._form_and_container", return_value=container),
    ):
        result = wire_all_notebook_run_buttons(ctx, doc)

    assert result == 1
    good_control.addActionListener.assert_called_once()


def test_container_listener_element_removed_drops_name():
    ctx = MagicMock()
    doc = MagicMock()
    form_listener = NotebookFormRunListener(ctx, doc)
    container = MagicMock()
    lis = NotebookFormContainerListener(form_listener, container)

    name = "nb_run_0123456789abcdef0123456789abcdef"
    ctrl1_model = MagicMock()
    ctrl1_model.Name = name
    ctrl1 = MagicMock()
    ctrl1.getModel.return_value = ctrl1_model
    ctrl1.queryInterface.return_value = ctrl1

    # Initial insert adds listener and records name
    ev1 = MagicMock()
    ev1.Element = ctrl1
    lis.on_element_inserted(ev1)
    assert name in form_listener._attached_names
    assert ctrl1.addActionListener.call_count == 1

    # Insert again with same name is a no-op
    lis.on_element_inserted(ev1)
    assert ctrl1.addActionListener.call_count == 1

    # Removed drops name from _attached_names
    ev_rem = MagicMock()
    ev_rem.Element = ctrl1
    lis.on_element_removed(ev_rem)
    assert name not in form_listener._attached_names

    # Insert new control with that name calls addActionListener again
    ctrl2 = MagicMock()
    ctrl2.getModel.return_value = ctrl1_model
    ctrl2.queryInterface.return_value = ctrl2
    ev2 = MagicMock()
    ev2.Element = ctrl2
    lis.on_element_inserted(ev2)
    assert name in form_listener._attached_names
    assert ctrl2.addActionListener.call_count == 1


def test_container_listener_element_replaced_drops_old_and_attaches_new():
    ctx = MagicMock()
    doc = MagicMock()
    form_listener = NotebookFormRunListener(ctx, doc)
    container = MagicMock()
    lis = NotebookFormContainerListener(form_listener, container)

    old_name = "nb_run_11111111111111111111111111111111"
    new_name = "nb_run_22222222222222222222222222222222"

    old_ctrl_model = MagicMock()
    old_ctrl_model.Name = old_name
    old_ctrl = MagicMock()
    old_ctrl.getModel.return_value = old_ctrl_model

    new_ctrl_model = MagicMock()
    new_ctrl_model.Name = new_name
    new_ctrl = MagicMock()
    new_ctrl.getModel.return_value = new_ctrl_model
    new_ctrl.queryInterface.return_value = new_ctrl

    # Pretend old control was already attached
    form_listener._attached_names.add(old_name)

    ev = MagicMock()
    ev.ReplacedElement = old_ctrl
    ev.Element = new_ctrl

    lis.on_element_replaced(ev)
    assert old_name not in form_listener._attached_names
    assert new_name in form_listener._attached_names
    new_ctrl.addActionListener.assert_called_once()


def test_doc_event_skips_non_writer_doc():
    ctx = MagicMock()
    notebook_controls._install_doc_event_listener(ctx)
    lis = notebook_controls._doc_listener
    assert lis is not None

    non_writer_doc = MagicMock()
    non_writer_doc.supportsService.return_value = False

    event = MagicMock()
    event.EventName = "OnViewCreated"
    event.ViewController.getModel.return_value = non_writer_doc

    with patch("plugin.notebook.notebook_controls.load_registry") as mock_load:
        lis.on_document_event(event)
        mock_load.assert_not_called()
