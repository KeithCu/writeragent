"""Unit tests for plugin.main: bootstrap lifecycle, dispatch, listeners, and icon caching."""

from __future__ import annotations

import gc
import logging
import os
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.queue_executor import main as main_thread
from tests.harness.strip_bundle import is_release_build

import plugin.app as app
import plugin.bootstrap as bootstrap
import plugin.main as main
from plugin.framework.doc_type import DocumentType
from plugin.framework.errors import WriterAgentException
from plugin.framework.event_bus import EventBus
from plugin.framework.main_shared import (
    _ACTION_HANDLERS,
    get_action_handler,
    register_action_handler,
    report_action_failure,
)


@pytest.fixture(autouse=True)
def _isolate_main_menu_state():
    """Isolate menu_status / menu_icons across tests (bootstrap state: tests/conftest.py)."""
    prev_listeners = list(main.menu_status.listeners)
    prev_stamp = main.menu_icons._icon_apply_stamp
    try:
        yield
    finally:
        main.menu_status.listeners[:] = prev_listeners
        main.menu_icons._icon_apply_stamp = prev_stamp


# --- Bug 1 tests: bootstrap error handling and retry ---


def test_bootstrap_same_thread_reentry_returns(monkeypatch):
    """Re-entrant bootstrap() call on the same thread returns without deadlocking."""
    monkeypatch.setattr(main_thread, "is_current", lambda: True)
    fake_ctx = MagicMock()
    monkeypatch.setattr("plugin.bootstrap.get_ctx", lambda: fake_ctx)

    called_reentrant = False

    def mock_init_config(ctx=None):
        nonlocal called_reentrant
        if not called_reentrant:
            called_reentrant = True
            app.bootstrap(ctx)
        return ""

    monkeypatch.setattr("plugin.framework.config.init_config", mock_init_config)
    monkeypatch.setattr("plugin.framework.i18n.init_i18n", lambda ctx: None)
    monkeypatch.setattr("plugin.main.register_core_handlers", lambda: None)
    monkeypatch.setattr("plugin.bootstrap.set_package_extension_id", lambda extension_id: None)
    monkeypatch.setattr("plugin.framework.module_base.ModuleLoader.load_modules", lambda services: [])

    bootstrap.mark_uninitialized()
    app._modules = []
    bootstrap.clear_bootstrap_error()

    app.bootstrap(fake_ctx)
    assert called_reentrant is True
    assert bootstrap.bootstrap_initialized()
    assert gc.isenabled(), "bootstrap tests must not leave gc_policy installed in pytest"


def test_bootstrap_load_modules_failure_resets_initialized(monkeypatch):
    """When load_modules raises, _bootstrap_state resets to UNINITIALIZED so bootstrap can be retried."""
    monkeypatch.setattr(main_thread, "is_current", lambda: True)
    monkeypatch.setattr("plugin.bootstrap.get_ctx", lambda: MagicMock())
    monkeypatch.setattr("plugin.framework.config.init_config", lambda ctx=None: "")
    monkeypatch.setattr("plugin.framework.i18n.init_i18n", lambda ctx: None)
    monkeypatch.setattr("plugin.main.register_core_handlers", lambda: None)
    monkeypatch.setattr("plugin.bootstrap.set_package_extension_id", lambda extension_id: None)

    bootstrap.mark_uninitialized()
    app._modules = []
    bootstrap.clear_bootstrap_error()

    fail = True

    def mock_load_modules(services: Any) -> list[Any]:
        nonlocal fail
        if fail:
            raise RuntimeError("load_modules failed")
        return []

    monkeypatch.setattr("plugin.framework.module_base.ModuleLoader.load_modules", mock_load_modules)

    # First call: load_modules raises
    app.bootstrap(MagicMock())
    assert not bootstrap.bootstrap_initialized()
    assert isinstance(bootstrap.bootstrap_error(), RuntimeError)

    # Second call: retry succeeds
    fail = False
    app.bootstrap(MagicMock())
    assert bootstrap.bootstrap_initialized()
    assert bootstrap.bootstrap_error() is None


def test_bootstrap_start_background_failure_keeps_initialized(monkeypatch):
    """When start_background raises after modules are loaded, _bootstrap_state stays INITIALIZED."""
    monkeypatch.setattr(main_thread, "is_current", lambda: True)
    monkeypatch.setattr("plugin.bootstrap.get_ctx", lambda: MagicMock())
    monkeypatch.setattr("plugin.framework.config.init_config", lambda ctx=None: "")
    monkeypatch.setattr("plugin.framework.i18n.init_i18n", lambda ctx: None)
    core_handlers_mock = MagicMock()
    monkeypatch.setattr("plugin.main.register_core_handlers", core_handlers_mock)
    monkeypatch.setattr("plugin.bootstrap.set_package_extension_id", lambda extension_id: None)

    bootstrap.mark_uninitialized()
    app._modules = []
    bootstrap.clear_bootstrap_error()

    mock_mod = MagicMock()
    mock_mod.start_background.side_effect = RuntimeError("bg error")
    monkeypatch.setattr("plugin.framework.module_base.ModuleLoader.load_modules", lambda services: [mock_mod])

    app.bootstrap(MagicMock())
    assert bootstrap.bootstrap_initialized()
    assert isinstance(bootstrap.bootstrap_error(), RuntimeError)
    core_handlers_mock.assert_called_once()

    # Next call returns early because _bootstrap_state is INITIALIZED
    with patch("plugin.framework.module_base.ModuleLoader.load_modules") as mock_load:
        app.bootstrap(MagicMock())
        mock_load.assert_not_called()


def test_bootstrap_start_background_failure_isolates_modules(monkeypatch):
    """When one module's start_background raises, later modules still start their background work."""
    monkeypatch.setattr("plugin.framework.queue_executor.MainThread.on_python_main_thread", lambda: True)
    monkeypatch.setattr("plugin.bootstrap.get_ctx", lambda: MagicMock())
    monkeypatch.setattr("plugin.framework.config.init_config", lambda ctx=None: "")
    monkeypatch.setattr("plugin.framework.i18n.init_i18n", lambda ctx: None)
    monkeypatch.setattr("plugin.bootstrap.set_package_extension_id", lambda extension_id: None)
    core_handlers_mock = MagicMock()
    monkeypatch.setattr("plugin.main.register_core_handlers", core_handlers_mock)
    monkeypatch.setattr("plugin.framework.worker_pool.run_in_background", lambda fn: None)

    first_mod = MagicMock()
    first_mod.name = "first"
    first_mod.start_background.side_effect = RuntimeError("bg error")

    second_mod = MagicMock()
    second_mod.name = "second"

    monkeypatch.setattr(
        "plugin.framework.module_base.ModuleLoader.load_modules",
        lambda services: [first_mod, second_mod],
    )

    bootstrap.mark_uninitialized()
    app._modules = []
    bootstrap.clear_bootstrap_error()

    app.bootstrap(MagicMock())

    first_mod.start_background.assert_called_once()
    second_mod.start_background.assert_called_once()
    assert bootstrap.bootstrap_initialized()
    assert isinstance(bootstrap.bootstrap_error(), RuntimeError)
    core_handlers_mock.assert_called_once()


def test_bootstrap_eval_harness_skips_terminate_listener(monkeypatch):
    """When WRITERAGENT_EVAL_HARNESS=1, bootstrap skips _install_terminate_listener."""
    monkeypatch.setattr(main_thread, "is_current", lambda: True)
    fake_ctx = MagicMock()
    monkeypatch.setattr("plugin.bootstrap.get_ctx", lambda: fake_ctx)
    monkeypatch.setattr("plugin.framework.config.init_config", lambda ctx=None: "")
    monkeypatch.setattr("plugin.framework.i18n.init_i18n", lambda ctx: None)
    monkeypatch.setattr("plugin.main.register_core_handlers", lambda: None)
    monkeypatch.setattr("plugin.bootstrap.set_package_extension_id", lambda extension_id: None)
    monkeypatch.setattr("plugin.framework.module_base.ModuleLoader.load_modules", lambda services: [])

    orig_env = os.environ.get("WRITERAGENT_EVAL_HARNESS")
    try:
        os.environ["WRITERAGENT_EVAL_HARNESS"] = "1"
        for target in ("plugin.framework.uno_context.get_desktop", "plugin.main.get_desktop"):
            monkeypatch.setattr(target, MagicMock(side_effect=AssertionError("get_desktop must not be called")))
        bootstrap.mark_uninitialized()
        app._modules = []
        bootstrap.clear_bootstrap_error()
        app.bootstrap(fake_ctx)
        assert bootstrap.bootstrap_initialized()

        # Without eval harness, _install_terminate_listener is called
        os.environ.pop("WRITERAGENT_EVAL_HARNESS", None)
        mock_install = MagicMock()
        monkeypatch.setattr(main, "_install_terminate_listener", mock_install)
        bootstrap.mark_uninitialized()
        app._modules = []
        bootstrap.clear_bootstrap_error()
        app.bootstrap(fake_ctx)
        mock_install.assert_called_once_with(fake_ctx)
    finally:
        if orig_env is not None:
            os.environ["WRITERAGENT_EVAL_HARNESS"] = orig_env
        else:
            os.environ.pop("WRITERAGENT_EVAL_HARNESS", None)


def test_terminate_listener_runs_only_quit_hooks(monkeypatch):
    from plugin.framework import quit_hooks
    from plugin.framework.warm_child import Supervisor

    monkeypatch.setattr(quit_hooks, "_hooks", [])
    local_supervisor = Supervisor()
    monkeypatch.setattr("plugin.framework.warm_child.supervisor", local_supervisor)

    calls: list[str] = []
    inside_run: list[bool] = [False]

    real_run = quit_hooks.run_quit_hooks

    def tracked_run() -> None:
        calls.append("quit_hooks")
        inside_run[0] = True
        try:
            real_run()
        finally:
            inside_run[0] = False

    monkeypatch.setattr(quit_hooks, "run_quit_hooks", tracked_run)

    real_ms = __import__(
        "plugin.framework.managed_subprocess", fromlist=["shutdown_all"]
    ).shutdown_all

    def tracked_ms() -> None:
        if not inside_run[0]:
            calls.append("managed_direct")
        real_ms()

    monkeypatch.setattr("plugin.framework.managed_subprocess.shutdown_all", tracked_ms)

    real_sup_shutdown = local_supervisor.shutdown_all

    def tracked_sup_shutdown() -> None:
        if not inside_run[0]:
            calls.append("supervisor_direct")
        real_sup_shutdown()

    monkeypatch.setattr(local_supervisor, "shutdown_all", tracked_sup_shutdown)

    listeners: list = []
    fake_desktop = MagicMock()
    fake_desktop.addTerminateListener = listeners.append
    monkeypatch.setattr("plugin.main.get_desktop", lambda ctx: fake_desktop)

    app._terminate_listener = None
    main._install_terminate_listener(MagicMock())
    assert len(listeners) == 1
    listeners[0].notifyTermination(MagicMock())
    assert calls == ["quit_hooks"]


def test_terminate_listener_cooperative_hook_before_supervisor_sweep(monkeypatch):
    from plugin.framework import quit_hooks
    from plugin.framework.warm_child import Supervisor

    monkeypatch.setattr(quit_hooks, "_hooks", [])
    local_supervisor = Supervisor()
    monkeypatch.setattr("plugin.framework.warm_child.supervisor", local_supervisor)

    order: list[str] = []

    def cooperative() -> None:
        order.append("cooperative")

    quit_hooks.register_quit_hook(cooperative)

    monkeypatch.setattr(
        "plugin.framework.managed_subprocess.shutdown_all",
        lambda: order.append("sweep"),
    )

    real_sup_shutdown = local_supervisor.shutdown_all

    def tracked_sup_shutdown() -> None:
        order.append("supervisor")
        real_sup_shutdown()

    monkeypatch.setattr(local_supervisor, "shutdown_all", tracked_sup_shutdown)

    listeners: list = []
    fake_desktop = MagicMock()
    fake_desktop.addTerminateListener = listeners.append
    monkeypatch.setattr("plugin.main.get_desktop", lambda ctx: fake_desktop)

    app._terminate_listener = None
    main._install_terminate_listener(MagicMock())
    listeners[0].notifyTermination(MagicMock())
    assert order == ["cooperative", "supervisor", "sweep"]


def test_dispatch_command_unhandled_raises_when_bootstrap_failed():
    """dispatch_command raises BOOTSTRAP_FAILED only when a command is unhandled."""
    bootstrap.mark_initialized()
    bootstrap.set_bootstrap_error(RuntimeError("fatal startup error"))

    # Handled command does not raise WriterAgentException
    handled_ran = False

    def handler(_frame: Any = None):
        nonlocal handled_ran
        handled_ran = True

    register_action_handler("test", "handled_action", handler)
    try:
        app.dispatch_command("test.handled_action", MagicMock())
        assert handled_ran is True

        # Unhandled command raises BOOTSTRAP_FAILED
        with pytest.raises(WriterAgentException) as exc_info:
            app.dispatch_command("test.unhandled_command", MagicMock())
        assert exc_info.value.code == "BOOTSTRAP_FAILED"
    finally:
        _ACTION_HANDLERS.pop("test.handled_action", None)


# --- Bug 2 tests: off-thread bootstrap guards ---


def test_bootstrap_off_main_thread_raises_bootstrap_off_thread():
    """Calling bootstrap off-thread when uninitialized raises BOOTSTRAP_OFF_THREAD."""
    bootstrap.mark_uninitialized()
    caught: list[Exception] = []

    def run_boot():
        try:
            app.bootstrap(MagicMock())
        except Exception as exc:
            caught.append(exc)

    t = threading.Thread(target=run_boot)
    t.start()
    t.join()

    assert len(caught) == 1
    assert isinstance(caught[0], WriterAgentException)
    assert caught[0].code == "BOOTSTRAP_OFF_THREAD"
    assert not bootstrap.bootstrap_initialized()


def test_get_tools_off_main_thread_when_initialized():
    """get_tools off-thread succeeds when bootstrap is already initialized."""
    bootstrap.mark_initialized()
    mock_tools = MagicMock()
    app._tools = mock_tools

    result: list[Any] = []

    def fetch_tools():
        result.append(app.get_tools())

    t = threading.Thread(target=fetch_tools)
    t.start()
    t.join()

    assert result == [mock_tools]


def test_get_tools_and_get_services_raise_bootstrap_failed_when_registry_none(monkeypatch):
    """get_tools and get_services raise BOOTSTRAP_FAILED if bootstrap leaves them None."""
    monkeypatch.setattr(main_thread, "is_current", lambda: True)
    bootstrap.mark_uninitialized()
    app._tools = None
    app._services = None

    monkeypatch.setattr(app, "bootstrap", lambda ctx=None: None)

    with pytest.raises(WriterAgentException) as exc1:
        app.get_tools()
    assert exc1.value.code == "BOOTSTRAP_FAILED"

    with pytest.raises(WriterAgentException) as exc2:
        app.get_services()
    assert exc2.value.code == "BOOTSTRAP_FAILED"


# --- Bug 3 tests: menu:update event triggers background worker ---


def test_menu_update_subscriber_runs_in_background(monkeypatch):
    """menu:update subscriber must use run_in_background, not main.call."""
    monkeypatch.setattr(main_thread, "is_current", lambda: True)
    monkeypatch.setattr("plugin.bootstrap.get_ctx", lambda: MagicMock())
    monkeypatch.setattr("plugin.framework.config.init_config", lambda ctx=None: "")
    monkeypatch.setattr("plugin.framework.i18n.init_i18n", lambda ctx: None)
    monkeypatch.setattr("plugin.framework.module_base.ModuleLoader.load_modules", lambda services: [])
    monkeypatch.setattr("plugin.main.register_core_handlers", lambda: None)
    monkeypatch.setattr("plugin.bootstrap.set_package_extension_id", lambda extension_id: None)

    bus = EventBus()
    monkeypatch.setattr("plugin.framework.event_bus.get_event_bus", lambda: bus)

    bg_calls: list[Any] = []
    main_calls: list[Any] = []

    monkeypatch.setattr("plugin.framework.worker_pool.run_in_background", lambda fn, *a, **kw: bg_calls.append(fn))
    monkeypatch.setattr(main_thread, "call", lambda fn, *a, **kw: main_calls.append(fn))

    bootstrap.mark_uninitialized()
    bootstrap.clear_bootstrap_error()
    app.bootstrap(MagicMock())

    bus.emit("menu:update")

    assert main.menu_status.publish in bg_calls
    assert main.menu_status.publish not in main_calls


# --- Bug 4 tests: handler failures reported safely without raising ---


def test_dispatch_command_handler_exception_reported_safely(monkeypatch):
    """Handler exceptions in dispatch_command are caught and reported; command does not raise."""
    reported: list[tuple[str, BaseException]] = []
    monkeypatch.setattr("plugin.app.report_action_failure", lambda cmd, exc: reported.append((cmd, exc)))

    def faulty_handler(_frame: Any = None):
        raise ValueError("broken handler")

    register_action_handler("test", "failing", faulty_handler)
    try:
        app.dispatch_command("test.failing", MagicMock())
        assert len(reported) == 1
        assert reported[0][0] == "test.failing"
        assert isinstance(reported[0][1], ValueError)
    finally:
        _ACTION_HANDLERS.pop("test.failing", None)


def test_dispatch_command_module_on_action_propagates():
    """Module on_action exceptions are not caught in dispatch_command and propagate."""
    bootstrap.mark_initialized()
    mock_mod = MagicMock()
    mock_mod.name = "mod_prefix"
    mock_mod.on_action.side_effect = RuntimeError("module on_action exploded")

    app._modules = [mock_mod]
    with pytest.raises(RuntimeError, match="module on_action exploded"):
        app.dispatch_command("mod_prefix.run", MagicMock())


def test_report_action_failure_survives_dialog_exceptions(monkeypatch):
    """report_action_failure survives both msgbox_with_report and msgbox raising."""
    monkeypatch.setattr(
        "plugin.chatbot.dialogs.msgbox_with_report",
        MagicMock(side_effect=RuntimeError("msgbox_with_report failed")),
    )
    monkeypatch.setattr(
        "plugin.chatbot.dialogs.msgbox",
        MagicMock(side_effect=RuntimeError("msgbox fallback failed")),
    )

    # Must log both and not propagate
    report_action_failure("test.action", ValueError("original problem"))


def test_report_action_failure_survives_unregistered_ui(monkeypatch, caplog):
    """report_action_failure logs warning with detail and does not raise when action error UI is unregistered."""
    import plugin.framework.main_shared as main_shared

    monkeypatch.setattr(main_shared, "_action_error_ui", None)
    with caplog.at_level(logging.WARNING):
        report_action_failure("test.action", ValueError("original problem"))
    assert any(
        "action error UI is not registered" in record.message and "original problem" in record.message
        for record in caplog.records
    )


# --- Bug 5 tests: DispatchHandler.dispatch catches dialog failures ---


def test_dispatch_handler_shows_error_report(monkeypatch):
    """DispatchHandler.dispatch shows error report when command fails."""
    monkeypatch.setattr(
        "plugin.app.dispatch_command",
        MagicMock(side_effect=RuntimeError("command dispatch failure")),
    )
    mock_report = MagicMock()
    monkeypatch.setattr(
        "plugin.chatbot.dialogs.msgbox_with_report",
        mock_report,
    )

    handler = main.DispatchHandler(MagicMock())
    url = MagicMock()
    url.Path = "test.command"
    url.Query = ""

    handler.dispatch(url, ())
    mock_report.assert_called_once()


def test_dispatch_off_dummy_thread_before_bootstrap_posts_to_main(monkeypatch):
    """Uninitialized dispatch on a Dummy thread posts to main instead of bootstrapping there."""
    from plugin.framework.queue_executor import MainThread
    from plugin.framework.queue_executor import main as queue_main
    from tests.testing_utils import run_in_dummy_thread

    bootstrap.mark_uninitialized()
    ctx = MagicMock()
    handler = main.DispatchHandler(ctx)
    url = MagicMock()
    url.Path = "main.settings"
    url.Query = ""
    url.Complete = "org.extension.writeragent:main.settings"

    dispatched: list[str] = []
    monkeypatch.setattr(app, "dispatch_command", lambda cmd, _ctx: dispatched.append(cmd))
    monkeypatch.setattr(main, "init_logging", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.worker_pool.run_in_background", lambda _fn: None)
    monkeypatch.setattr(MainThread, "poke", lambda _executor: None)

    run_in_dummy_thread(lambda: handler.dispatch(url, ()))
    assert dispatched == []
    assert queue_main.pending_work_count() == 1

    queue_main.process_queue()
    assert dispatched == ["main.settings"]


def test_deferred_dispatch_reports_command_failure(monkeypatch):
    """A deferred dispatch that raises on the main thread still shows the Dispatch Error report."""
    from plugin.framework.queue_executor import main as queue_main
    from tests.testing_utils import run_in_dummy_thread

    bootstrap.mark_uninitialized()
    monkeypatch.setattr(
        "plugin.app.dispatch_command",
        MagicMock(side_effect=RuntimeError("deferred command failure")),
    )
    mock_report = MagicMock()
    monkeypatch.setattr("plugin.chatbot.dialogs.msgbox_with_report", mock_report)
    monkeypatch.setattr(main, "init_logging", lambda _ctx: None)

    posted: list[Any] = []
    monkeypatch.setattr(queue_main, "has_async_callback", lambda: True)
    monkeypatch.setattr(queue_main, "post", lambda fn, *args, **kwargs: posted.append(fn))

    handler = main.DispatchHandler(MagicMock())
    url = MagicMock()
    url.Path = "test.command"
    url.Query = ""

    run_in_dummy_thread(lambda: handler.dispatch(url, ()))
    mock_report.assert_not_called()
    posted[0]()
    mock_report.assert_called_once()


def test_dispatch_post_failure_reports_error(monkeypatch):
    """If AsyncCallback cannot be created, dispatch reports the error instead of parking the command."""
    from tests.testing_utils import run_in_dummy_thread

    bootstrap.mark_uninitialized()
    dispatched: list[str] = []
    monkeypatch.setattr(app, "dispatch_command", lambda cmd, _ctx: dispatched.append(cmd))
    mock_report = MagicMock()
    monkeypatch.setattr("plugin.chatbot.dialogs.msgbox_with_report", mock_report)

    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = None
    ctx.getServiceManager.return_value.createInstanceWithContext.return_value = None

    handler = main.DispatchHandler(ctx)
    url = MagicMock()
    url.Path = "test.command"
    url.Query = ""

    run_in_dummy_thread(lambda: handler.dispatch(url, ()))
    mock_report.assert_called_once()
    assert dispatched == []


def _helper_dispatch_ctx() -> tuple[Any, MagicMock]:
    """Context whose Toolkit records createMessageBox; Desktop supplies a parent window."""
    ctx = MagicMock()
    desktop = MagicMock()
    frame = MagicMock()
    window = MagicMock()
    toolkit = MagicMock()
    box = MagicMock()
    desktop.getCurrentFrame.return_value = frame
    frame.getContainerWindow.return_value = window
    toolkit.createMessageBox.return_value = box

    def create(name: str, _ctx: Any) -> Any:
        if name == "com.sun.star.frame.Desktop":
            return desktop
        if name == "com.sun.star.awt.Toolkit":
            return toolkit
        return MagicMock()

    ctx.ServiceManager.createInstanceWithContext.side_effect = create
    ctx.getServiceManager.return_value.createInstanceWithContext.side_effect = create
    return ctx, toolkit


@pytest.mark.parametrize("from_dummy", [False, True], ids=["main", "dummy"])
def test_dispatch_in_uno_helper_shows_restart_and_does_not_run(monkeypatch, from_dummy):
    """In the uno helper, uninitialized dispatch shows a restart box and does not post or run."""
    from plugin.framework.queue_executor import main as queue_main
    from tests.testing_utils import run_in_dummy_thread

    bootstrap.mark_uninitialized()
    monkeypatch.setattr("plugin.framework.uno_context.desktop_create_is_unsafe", lambda: True)
    ctx, toolkit = _helper_dispatch_ctx()
    dispatched: list[str] = []
    monkeypatch.setattr(app, "dispatch_command", lambda cmd, _ctx: dispatched.append(cmd))
    monkeypatch.setattr(main, "init_logging", lambda _ctx: None)
    posted: list[Any] = []
    monkeypatch.setattr(queue_main, "post", lambda *args, **kwargs: posted.append(args))

    handler = main.DispatchHandler(ctx)
    url = MagicMock()
    url.Path = "main.settings"
    url.Query = ""
    url.Complete = "org.extension.writeragent:main.settings"

    if from_dummy:
        run_in_dummy_thread(lambda: handler.dispatch(url, ()))
    else:
        handler.dispatch(url, ())

    toolkit.createMessageBox.assert_called_once()
    assert posted == []
    assert dispatched == []
    assert queue_main.pending_work_count() == 0


# --- Bug 6 tests: removeStatusListener drops proxy with uno_same ---


def test_remove_status_listener_drops_proxy_with_uno_same():
    """removeStatusListener compares listeners with uno_same rather than identity."""
    handler = main.DispatchHandler(MagicMock())

    class ListenerProxy:
        def __init__(self, val: int):
            self.val = val

        def __eq__(self, other: object) -> bool:
            return isinstance(other, ListenerProxy) and self.val == other.val

    l1 = ListenerProxy(42)
    l2 = ListenerProxy(42)
    assert l1 is not l2
    assert l1 == l2

    u1 = MagicMock()
    u1.Complete = ".uno:WriterAgentAction"
    u1.Path = "test.action"
    u1.Query = ""

    handler.addStatusListener(l1, u1)
    assert len(main.menu_status.listeners) == 1

    # Different URL Complete does not drop listener
    u_diff = MagicMock()
    u_diff.Complete = ".uno:OtherAction"
    u_diff.Path = "test.action"
    u_diff.Query = ""
    handler.removeStatusListener(l2, u_diff)
    assert len(main.menu_status.listeners) == 1

    # Same Complete with equivalent proxy drops listener
    handler.removeStatusListener(l2, u1)
    assert len(main.menu_status.listeners) == 0


def test_add_status_listener_replaces_same_url():
    """addStatusListener replaces existing listener for the same Complete URL if uno_same."""
    handler = main.DispatchHandler(MagicMock())

    class ListenerProxy:
        def __init__(self, val: int):
            self.val = val

        def __eq__(self, other: object) -> bool:
            return isinstance(other, ListenerProxy) and self.val == other.val

    l1 = ListenerProxy(42)
    l2 = ListenerProxy(42)
    assert l1 is not l2
    assert l1 == l2

    u1 = MagicMock()
    u1.Complete = ".uno:WriterAgentAction"
    u1.Path = "test.action"
    u1.Query = ""

    handler.addStatusListener(l1, u1)
    assert len(main.menu_status.listeners) == 1
    assert main.menu_status.listeners[0][0] is l1

    # Adding equal proxy for same Complete replaces the entry
    handler.addStatusListener(l2, u1)
    assert len(main.menu_status.listeners) == 1
    assert main.menu_status.listeners[0][0] is l2

    # A different Complete appends
    u2 = MagicMock()
    u2.Complete = ".uno:OtherAction"
    u2.Path = "test.action"
    u2.Query = ""
    handler.addStatusListener(l2, u2)
    assert len(main.menu_status.listeners) == 2


@pytest.mark.parametrize("on_worker", [True, False], ids=["worker", "main"])
def test_notify_menu_update_posts_prune_to_main_thread(monkeypatch, on_worker):
    """Dead listeners are always posted to the main thread, where uno_same prunes both equal entries."""
    class ListenerProxy:
        def __init__(self, val: int):
            self.val = val

        def __eq__(self, other: object) -> bool:
            return isinstance(other, ListenerProxy) and self.val == other.val

        def statusChanged(self, ev: object) -> None:
            raise RuntimeError("dead listener")

    l1 = ListenerProxy(10)
    l2 = ListenerProxy(10)
    assert l1 is not l2
    assert l1 == l2

    u1 = MagicMock()
    u1.Complete = ".uno:WriterAgentAction"
    u1.Path = "test.action"

    main.menu_status.listeners.clear()
    try:
        main.menu_status.listeners.append((l1, u1))
        main.menu_status.listeners.append((l2, u1))
        assert len(main.menu_status.listeners) == 2

        monkeypatch.setattr(app, "get_menu_text", lambda cmd: "Test Label")
        monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)
        monkeypatch.delenv("WRITERAGENT_EVAL_HARNESS", raising=False)

        monkeypatch.setattr(
            "plugin.framework.worker_pool.run_in_background",
            lambda fn, *args, **kwargs: None,
        )

        posted: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []

        def mock_post(fn: Any, *args: Any, **kwargs: Any) -> None:
            posted.append((fn, args, kwargs))

        monkeypatch.setattr(main_thread, "post", mock_post)

        uno_same_threads: list[threading.Thread] = []
        from plugin.framework.uno_context import uno_same as real_uno_same

        def wrapped_uno_same(a: Any, b: Any) -> bool:
            uno_same_threads.append(threading.current_thread())
            return real_uno_same(a, b)

        monkeypatch.setattr("plugin.menu_state.uno_same", wrapped_uno_same)

        if on_worker:
            worker = threading.Thread(target=main.menu_status.publish)
            worker.start()
            worker.join()
        else:
            main.menu_status.publish()

        assert len(main.menu_status.listeners) == 2
        assert len(uno_same_threads) == 0
        assert len(posted) == 1

        # On the test thread, call that posted function with the posted args.
        posted[0][0](*posted[0][1])
        assert len(main.menu_status.listeners) == 0
        assert len(uno_same_threads) > 0
        test_thread = threading.current_thread()
        assert all(t == test_thread for t in uno_same_threads)
    finally:
        main.menu_status.listeners.clear()


def test_notify_menu_update_text_failure_does_not_prune_or_stop(monkeypatch):
    """Failure in get_menu_text skips that listener without pruning or stopping icon updates."""
    l1 = MagicMock()
    l2 = MagicMock()
    u1 = MagicMock()
    u1.Complete = "org.extension.writeragent:cmd.fail"
    u1.Path = "cmd.fail"
    u1.Query = ""
    u2 = MagicMock()
    u2.Complete = "org.extension.writeragent:cmd.ok"
    u2.Path = "cmd.ok"
    u2.Query = ""

    main.menu_status.listeners.clear()
    try:
        main.menu_status.listeners.append((l1, u1))
        main.menu_status.listeners.append((l2, u2))
        assert len(main.menu_status.listeners) == 2

        def fake_get_menu_text(cmd: str) -> str:
            if cmd == "cmd.fail":
                raise RuntimeError("menu text boom")
            return "OK Label"

        monkeypatch.setattr(app, "get_menu_text", fake_get_menu_text)
        monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)
        monkeypatch.delenv("WRITERAGENT_EVAL_HARNESS", raising=False)

        bg_calls: list[Any] = []
        monkeypatch.setattr(
            "plugin.framework.worker_pool.run_in_background",
            lambda fn, *args, **kwargs: bg_calls.append(fn),
        )

        main.menu_status.publish()

        l1.statusChanged.assert_not_called()
        l2.statusChanged.assert_called_once()
        assert len(main.menu_status.listeners) == 2
        assert main.menu_icons.post_apply in bg_calls
    finally:
        main.menu_status.listeners.clear()


def test_update_menu_icons_posts_unscoped(monkeypatch):
    posted = []

    def mock_post(fn: Any, *args: Any, **kwargs: Any) -> None:
        posted.append((fn, args, kwargs))

    monkeypatch.setattr(main_thread, "post", mock_post)
    main.menu_icons.post_apply()

    assert len(posted) == 1
    assert posted[0][0] == main.menu_icons.apply
    assert posted[0][2].get("bound_scope") is None



# --- Bug 7 tests: menu icon apply stamp and graphic caching ---


def test_icon_apply_signature_and_icons_unchanged():
    """_icon_apply_signature and _icons_unchanged track prefix and pixel size."""
    cmds: dict[str, tuple[str, str]] = {
        ".uno:Cmd1": ("writer", "prefix_a"),
        ".uno:Cmd2": ("calc", "prefix_b"),
    }
    stamp = main.menu_icons._icon_apply_signature(cmds, 16)

    assert (main.menu_icons._icon_apply_signature(cmds, 16) == stamp) is True

    # Changed prefix -> False
    cmds_changed_prefix = {
        ".uno:Cmd1": ("writer", "prefix_c"),
        ".uno:Cmd2": ("calc", "prefix_b"),
    }
    assert (main.menu_icons._icon_apply_signature(cmds_changed_prefix, 16) == stamp) is False

    # Changed pixel size -> False
    assert (main.menu_icons._icon_apply_signature(cmds, 24) == stamp) is False


def test_menu_icons_apply_skips_reload_on_same_stamp(monkeypatch):
    """MenuIcons.apply skips reload when stamp matches and reloads on prefix change."""
    loader_calls: list[tuple[str, int]] = []
    fake_graphic = MagicMock()

    def mock_loader(ctx: Any, filename: str) -> Any:
        loader_calls.append((filename, 16))
        return fake_graphic

    monkeypatch.setattr("plugin.menu_state.load_menu_graphic", mock_loader)

    mock_img_mgr = MagicMock()
    mock_img_mgr.hasImage.return_value = False

    mock_module_mgr = MagicMock()
    mock_module_mgr.getByName.return_value = mock_img_mgr

    mock_sm = MagicMock()
    mock_sm.createInstanceWithContext.return_value = mock_module_mgr

    mock_ctx = MagicMock()
    mock_ctx.ServiceManager = mock_sm
    monkeypatch.setattr("plugin.menu_state.get_ctx", lambda: mock_ctx)

    monkeypatch.setattr(main.menu_icons, "_collect_icon_commands", lambda: {".uno:CmdA": ("writer", "prefix_1")})
    monkeypatch.setattr("plugin.framework.menu_icon_dpi.resolve_menu_icon_pixel_size", lambda doc: 16)
    monkeypatch.setattr("plugin.framework.menu_icon_dpi.menu_icon_filename", lambda prefix, px, ctx=None: f"{prefix}_{px}.png")
    monkeypatch.setattr("plugin.framework.appearance.get_style_window", lambda ctx=None: None)

    main.menu_icons._icon_apply_stamp = None

    # First call: loads graphic and sets stamp
    main.menu_icons.apply()
    assert len(loader_calls) == 1
    assert main.menu_icons._icon_apply_stamp is not None

    # Second call: stamp matches -> early return, loader not called again
    main.menu_icons.apply()
    assert len(loader_calls) == 1

    # Third call: new prefix -> loader called again
    monkeypatch.setattr(main.menu_icons, "_collect_icon_commands", lambda: {".uno:CmdA": ("writer", "prefix_2")})
    main.menu_icons.apply()
    assert len(loader_calls) == 2


# --- Bug 8 tests: icon context uses get_ctx() only ---


def test_update_menu_icons_impl_uses_get_ctx_not_get_component_context(monkeypatch):
    """_update_menu_icons_impl uses get_ctx() and never uno.getComponentContext()."""
    import uno

    sentinel_ctx = MagicMock()
    monkeypatch.setattr("plugin.menu_state.get_ctx", lambda: sentinel_ctx)
    monkeypatch.setattr("plugin.framework.menu_icon_dpi.resolve_menu_icon_pixel_size", lambda doc: 16)
    monkeypatch.setattr("plugin.framework.appearance.get_style_window", lambda ctx=None: None)
    monkeypatch.setattr(main.menu_icons, "_collect_icon_commands", lambda: {})
    app._services = None

    # patch.object, not monkeypatch: pytest 9.2's undo deletes an auto-created
    # MagicMock attribute, which leaves the shared uno mock without it.
    with patch.object(uno, "getComponentContext", MagicMock(side_effect=AssertionError("uno.getComponentContext must not be called"))):
        # _update_menu_icons_impl should retrieve sentinel_ctx from get_ctx() and not call uno.getComponentContext()
        main.menu_icons.apply()
        uno.getComponentContext.assert_not_called()


# --- Bug 9 tests: MainBootstrapJob exception handling ---


def test_main_bootstrap_job_execute_logging_failure():
    """MainBootstrapJob.execute logs init_logging error and proceeds with bootstrap."""
    job = main.MainBootstrapJob(MagicMock())
    with (
        patch("plugin.main.init_logging", side_effect=RuntimeError("logging failed")),
        patch("plugin.app.bootstrap") as mock_boot,
        patch("plugin.writer.locale.ai_grammar_proofreader.ensure_writeragent_proofreader_configured"),
    ):
        res = job.execute(())
        assert res == ()
        mock_boot.assert_called_once()


def test_main_bootstrap_job_trigger_logging_failure():
    """MainBootstrapJob.trigger logs init_logging error and proceeds with dispatch."""
    job = main.MainBootstrapJob(MagicMock())
    with (
        patch("plugin.main.init_logging", side_effect=RuntimeError("logging failed")),
        patch("plugin.app.dispatch_command") as mock_disp,
    ):
        job.trigger("main.settings")
        mock_disp.assert_called_once_with("main.settings", job.ctx)


def test_main_bootstrap_job_trigger_extend_selection_none_model():
    """MainBootstrapJob.trigger with ExtendSelection on None document does not raise or handle."""
    job = main.MainBootstrapJob(MagicMock())
    with (
        patch("plugin.main.get_active_document", return_value=None),
        patch("plugin.chatbot.selection.do_selection_action_for_document") as mock_action,
    ):
        job.trigger("ExtendSelection")
        mock_action.assert_not_called()


def test_trigger_body_exception_is_reported(monkeypatch):
    """MainBootstrapJob.trigger shows the Dispatch Error box when the command body fails."""
    from plugin.framework import main_shared

    monkeypatch.setattr(main_shared, "_action_error_ui", None)
    mock_report = MagicMock()
    job = main.MainBootstrapJob(MagicMock())
    err = RuntimeError("dispatch exploded")
    with (
        patch("plugin.app.dispatch_command", side_effect=err),
        patch("plugin.chatbot.dialogs.msgbox_with_report", mock_report),
    ):
        job.trigger("main.settings")
        mock_report.assert_called_once()


def test_trigger_extend_selection_bootstraps():
    """Triggering ExtendSelection on a Writer document bootstraps before dispatching."""
    fake_ctx = MagicMock()
    job = main.MainBootstrapJob(fake_ctx)
    fake_doc = MagicMock()

    with (
        patch("plugin.main.get_active_document", return_value=fake_doc),
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.app.bootstrap") as mock_boot,
        patch("plugin.chatbot.selection.do_selection_action_for_document") as mock_do,
    ):
        job.trigger("ExtendSelection")
        mock_boot.assert_called_once_with(fake_ctx)
        mock_do.assert_called_once()


def test_dispatch_command_bootstraps_with_extension_ctx(monkeypatch):
    """dispatch_command bootstraps with the extension context it was given."""
    bootstrap.mark_initialized()
    ctx = MagicMock()
    seen: list[Any] = []
    real_bootstrap = app.bootstrap

    def spy(c: Any = None) -> None:
        seen.append(c)
        real_bootstrap(c)

    monkeypatch.setattr(app, "bootstrap", spy)

    def handler(_frame: Any = None) -> None:
        return None

    register_action_handler("test", "ctx_boot", handler)
    try:
        app.dispatch_command("test.ctx_boot", ctx)
        assert seen == [ctx]
    finally:
        _ACTION_HANDLERS.pop("test.ctx_boot", None)


def test_trigger_extend_selection_off_dummy_thread_before_bootstrap_posts_to_main(monkeypatch):
    """Uninitialized ExtendSelection on a Dummy thread posts to main instead of bootstrapping there."""
    from plugin.framework.queue_executor import MainThread
    from plugin.framework.queue_executor import main as queue_main
    from tests.testing_utils import run_in_dummy_thread

    bootstrap.mark_uninitialized()
    fake_ctx = MagicMock()
    job = main.MainBootstrapJob(fake_ctx)
    fake_doc = MagicMock()
    booted: list[Any] = []
    acted: list[Any] = []

    monkeypatch.setattr(main, "get_active_document", lambda _ctx: fake_doc)
    monkeypatch.setattr("plugin.framework.doc_type.get_document_type", lambda _doc: DocumentType.WRITER)
    monkeypatch.setattr(app, "bootstrap", lambda ctx: booted.append(ctx))
    monkeypatch.setattr(main, "init_logging", lambda _ctx: None)
    monkeypatch.setattr(
        "plugin.chatbot.selection.do_selection_action_for_document",
        lambda ctx, _doc, _edit: acted.append(ctx),
    )
    monkeypatch.setattr(MainThread, "poke", lambda _executor: None)

    run_in_dummy_thread(lambda: job.trigger("ExtendSelection"))
    assert booted == []
    assert acted == []
    assert queue_main.pending_work_count() == 1

    queue_main.process_queue()
    assert booted == [fake_ctx]
    assert acted == [fake_ctx]


@pytest.mark.parametrize("from_dummy", [False, True], ids=["main", "dummy"])
def test_trigger_extend_selection_in_uno_helper_shows_restart_and_does_not_run(monkeypatch, from_dummy):
    """In the uno helper, ExtendSelection shows a restart box and does not bootstrap."""
    from plugin.framework.queue_executor import main as queue_main
    from tests.testing_utils import run_in_dummy_thread

    bootstrap.mark_uninitialized()
    monkeypatch.setattr("plugin.framework.uno_context.desktop_create_is_unsafe", lambda: True)
    ctx, toolkit = _helper_dispatch_ctx()
    job = main.MainBootstrapJob(ctx)
    booted: list[Any] = []
    acted: list[Any] = []
    posted: list[Any] = []

    monkeypatch.setattr(main, "get_active_document", lambda _ctx: MagicMock())
    monkeypatch.setattr("plugin.framework.doc_type.get_document_type", lambda _doc: DocumentType.WRITER)
    monkeypatch.setattr(app, "bootstrap", lambda c: booted.append(c))
    monkeypatch.setattr(main, "init_logging", lambda _ctx: None)
    monkeypatch.setattr(
        "plugin.chatbot.selection.do_selection_action_for_document",
        lambda *_args: acted.append(True),
    )
    monkeypatch.setattr(queue_main, "post", lambda *args, **kwargs: posted.append(args))

    if from_dummy:
        run_in_dummy_thread(lambda: job.trigger("ExtendSelection"))
    else:
        job.trigger("ExtendSelection")

    toolkit.createMessageBox.assert_called_once()
    assert posted == []
    assert booted == []
    assert acted == []
    assert queue_main.pending_work_count() == 0


def test_trigger_post_failure_reports_error(monkeypatch):
    """If AsyncCallback cannot be created, ExtendSelection reports the error instead of parking the command."""
    from plugin.framework import main_shared
    from tests.testing_utils import run_in_dummy_thread

    bootstrap.mark_uninitialized()
    monkeypatch.setattr(main_shared, "_action_error_ui", None)
    mock_report = MagicMock()
    monkeypatch.setattr("plugin.chatbot.dialogs.msgbox_with_report", mock_report)
    monkeypatch.setattr(main, "init_logging", lambda _ctx: None)

    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = None
    ctx.getServiceManager.return_value.createInstanceWithContext.return_value = None

    job = main.MainBootstrapJob(ctx)
    run_in_dummy_thread(lambda: job.trigger("ExtendSelection"))
    mock_report.assert_called_once()


def test_deferred_trigger_reports_bootstrap_failure(monkeypatch):
    """A deferred ExtendSelection whose bootstrap raises still shows the Dispatch Error box."""
    from plugin.framework import main_shared
    from plugin.framework.queue_executor import main as queue_main
    from tests.testing_utils import run_in_dummy_thread

    bootstrap.mark_uninitialized()
    monkeypatch.setattr(main_shared, "_action_error_ui", None)
    mock_report = MagicMock()
    monkeypatch.setattr("plugin.chatbot.dialogs.msgbox_with_report", mock_report)
    monkeypatch.setattr(main, "init_logging", lambda _ctx: None)
    monkeypatch.setattr(main, "get_active_document", lambda _ctx: MagicMock())
    monkeypatch.setattr("plugin.framework.doc_type.get_document_type", lambda _doc: DocumentType.WRITER)
    monkeypatch.setattr(app, "bootstrap", MagicMock(side_effect=RuntimeError("boot boom")))

    posted: list[Any] = []
    monkeypatch.setattr(queue_main, "has_async_callback", lambda: True)
    monkeypatch.setattr(queue_main, "post", lambda fn, *args, **kwargs: posted.append(fn))

    job = main.MainBootstrapJob(MagicMock())
    run_in_dummy_thread(lambda: job.trigger("ExtendSelection"))
    mock_report.assert_not_called()
    posted[0]()
    mock_report.assert_called_once()


def test_bootstrap_finish_arms_webview_probe():
    """_writeragent_bootstrap_finish arms exactly one webview probe on background pool."""
    from plugin.scripting import editor_host

    editor_host.reset_webview_probe_state_for_tests()
    ctx = MagicMock()
    try:
        with (
            patch("plugin.scripting.editor_host.get_config", return_value=False),
            patch("plugin.scripting.editor_host.resolve_editor_python", return_value=("/fake/python", "")),
            patch("plugin.scripting.editor_host.run_in_background") as mock_bg,
        ):
            main._writeragent_bootstrap_finish(ctx)
            probe_calls = [c for c in mock_bg.call_args_list if c[1].get("name") == "webview-probe"]
            assert len(probe_calls) == 1
            assert probe_calls[0][0][0] == editor_host._webview_probe_worker
    finally:
        editor_host.reset_webview_probe_state_for_tests()


def test_bootstrap_finish_skips_webview_probe_under_eval_harness(monkeypatch):
    """_writeragent_bootstrap_finish does not arm webview probe under Policy.eval_harness."""
    from plugin.framework.queue_executor import MainThread, Policy
    from plugin.scripting import editor_host

    editor_host.reset_webview_probe_state_for_tests()
    ctx = MagicMock()
    monkeypatch.setattr(MainThread, "_policy", Policy.eval_harness)
    try:
        with (
            patch("plugin.scripting.editor_host.get_config", return_value=False),
            patch("plugin.scripting.editor_host.resolve_editor_python", return_value=("/fake/python", "")),
            patch("plugin.scripting.editor_host.run_in_background") as mock_bg,
        ):
            main._writeragent_bootstrap_finish(ctx)
            mock_bg.assert_not_called()
    finally:
        editor_host.reset_webview_probe_state_for_tests()


def test_command_from_dispatch_url_and_dispatch(monkeypatch):
    class _Url:
        def __init__(self, path="", query="", complete="", protocol=""):
            self.Path = path
            self.Query = query
            self.Complete = complete
            self.Protocol = protocol

    # Path="main.settings", Query="" -> main.settings; dispatch passes to dispatch_command
    dispatched = []
    monkeypatch.setattr(app, "dispatch_command", lambda cmd, _ctx: dispatched.append(cmd))
    monkeypatch.setattr(main, "init_logging", lambda _ctx: None)
    monkeypatch.setattr("plugin.framework.worker_pool.run_in_background", lambda _fn: None)

    from plugin.menu_state import command_from_dispatch_url

    handler = main.DispatchHandler(MagicMock())
    u1 = _Url(path="main.settings", query="")
    assert command_from_dispatch_url(u1) == "main.settings"
    handler.dispatch(u1, ())
    assert dispatched == ["main.settings"]

    # Path="", Protocol="", Complete="org.extension.writeragent:main.settings" -> main.settings. queryDispatch returns the handler.
    u2 = _Url(complete="org.extension.writeragent:main.settings")
    assert command_from_dispatch_url(u2) == "main.settings"
    assert handler.queryDispatch(u2, "", 0) is handler

    # Path="chatbot.debug_sidebar", Query="RECORD_CLICKED" -> chatbot.debug_sidebar.RECORD_CLICKED
    u3 = _Url(path="chatbot.debug_sidebar", query="RECORD_CLICKED")
    assert command_from_dispatch_url(u3) == "chatbot.debug_sidebar.RECORD_CLICKED"

    # Path="chatbot.debug_sidebar?OPEN_CALC", Query="" -> that path unchanged
    u4 = _Url(path="chatbot.debug_sidebar?OPEN_CALC", query="")
    assert command_from_dispatch_url(u4) == "chatbot.debug_sidebar?OPEN_CALC"

    # Path="", Complete="org.extension.writeragent:chatbot.debug_sidebar?OPEN_CALC", Query="OPEN_CALC" -> chatbot.debug_sidebar?OPEN_CALC (no second append)
    u5 = _Url(complete="org.extension.writeragent:chatbot.debug_sidebar?OPEN_CALC", query="OPEN_CALC")
    assert command_from_dispatch_url(u5) == "chatbot.debug_sidebar?OPEN_CALC"

    # Path="", Query="RECORD_CLICKED", Complete="" -> .RECORD_CLICKED
    u6 = _Url(query="RECORD_CLICKED")
    assert command_from_dispatch_url(u6) == ".RECORD_CLICKED"

    # queryDispatch with Protocol="org.extension.librepy:" returns the null dispatch
    u7 = _Url(protocol="org.extension.librepy:")
    assert handler.queryDispatch(u7, "", 0) is None


def test_module_for_command_splits_on_first_dot():
    app._modules = []
    assert app._module_for_command("noperiod") == (None, "", "")
    assert app._module_for_command(".leading") == (None, "", "")
    assert app._module_for_command("") == (None, "", "")
    assert app._module_for_command("main.settings") == (None, "main", "settings")
    assert app._module_for_command("chatbot.debug_sidebar.RECORD_CLICKED") == (
        None,
        "chatbot",
        "debug_sidebar.RECORD_CLICKED",
    )


def test_register_core_handlers_continues_after_optional_import_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    orig_handlers = dict(_ACTION_HANDLERS)

    def _raise(_ctx: Any) -> None:
        raise RuntimeError("listener install failed")

    recorded: list[str] = []
    try:
        monkeypatch.setattr(
            "plugin.calc.python.workbook_lifecycle.install_global_document_event_listener",
            _raise,
        )
        monkeypatch.setattr(
            "plugin.calc.python.editor_context_menu.install_calc_cell_context_menu",
            lambda _ctx: None,
        )
        monkeypatch.setattr(
            "plugin.notebook.notebook_controls.install_notebook_run_button_wiring",
            lambda _ctx: None,
        )
        monkeypatch.setattr(
            "plugin.calc.python.geometric_recalc.install_geometric_recalc",
            lambda: recorded.append("geo"),
        )
        monkeypatch.setattr(
            "plugin.writer.review_view_attachment.install",
            lambda _ctx: recorded.append("review"),
        )
        monkeypatch.setattr("plugin.framework.uno_context.get_ctx", lambda: MagicMock())

        # Menu handler registration logs under "writeragent.menu_handlers", not
        # "plugin.main"; caplog must target the logger that actually emits here.
        caplog.set_level(logging.DEBUG, logger="writeragent.menu_handlers")
        from plugin.main import register_core_handlers

        register_core_handlers()

        # Release strip removes log.debug; continue asserting handlers still registered.
        if not is_release_build():
            assert "Document event listener install failed" in caplog.text
        assert recorded == ["geo", "review"]
        assert get_action_handler("embeddings.search_dialog") is not None
        assert get_action_handler("writer.accept_change") is not None
        assert get_action_handler("writer.reject_change") is not None
        assert get_action_handler("writer.review_accept_all") is not None
        assert get_action_handler("writer.review_reject_all") is not None
        assert get_action_handler("writer.review_next") is not None
        assert get_action_handler("writer.review_prev") is not None
    finally:
        _ACTION_HANDLERS.clear()
        _ACTION_HANDLERS.update(orig_handlers)


def test_run_test_suite_invokes_run_module_suite_on_main() -> None:
    """``run_module_suite`` must run on the UI thread so UNO tools pass ``execute_safe``."""
    threads_seen: list[threading.Thread] = []
    sentinel_module = object()
    modules_seen: list[Any] = []

    def fake_run_module_suite(ctx, module, name):
        threads_seen.append(threading.current_thread())
        modules_seen.append(module)
        return (0, 0, [])

    fake_ctx = MagicMock()
    with (
        patch("plugin.app.tests_bundled", return_value=True),
        patch("plugin.framework.uno_context.get_ctx", return_value=fake_ctx),
        patch("plugin.chatbot.dialogs.msgbox"),
        patch("plugin.testing_runner.run_module_suite", side_effect=fake_run_module_suite),
        patch("importlib.import_module", return_value=sentinel_module) as mock_import,
    ):
        main._run_test_suite("plugin.tests.writer.test_format_uno", "writer.format_tests")

    assert len(threads_seen) == 1
    assert threads_seen[0] is threading.main_thread()
    assert modules_seen == [sentinel_module]
    mock_import.assert_called_once_with("plugin.tests.writer.test_format_uno")


def test_menu_text_translates_vision_ocr_and_debug(monkeypatch) -> None:
    """Vision OCR and Debug menubar titles resolve via gettext in both get_menu_text and get_static_menu_text."""
    monkeypatch.setattr(app, "bootstrap", lambda: None)

    def fake_gettext(message: str) -> str:
        return {
            "OCR settings...": "OCR 設定...",
            "Debug": "デバッグ",
        }.get(message, message)

    monkeypatch.setattr("plugin.framework.i18n._", fake_gettext)
    assert app.get_menu_text("vision.open_settings") == "OCR 設定..."
    assert app.get_menu_text("main.NoOp") == "デバッグ"
    assert app.get_menu_text("unknown.missing_command") is None
    assert app.get_menu_text("nodot") is None

    from plugin.framework.main_shared import get_static_menu_text

    assert get_static_menu_text("vision.open_settings") == "OCR 設定..."
    assert get_static_menu_text("main.NoOp") == "デバッグ"
    assert get_static_menu_text("unknown.missing_command") is None
    assert get_static_menu_text("nodot") is None


def test_run_test_suite_unavailable_does_not_print_or_import() -> None:
    """When tests are not bundled, _run_test_suite shows a dialog and does not print or import."""
    fake_ctx = MagicMock()
    printed: list[str] = []
    with (
        patch("plugin.app.tests_bundled", return_value=False),
        patch("plugin.main.get_ctx", return_value=fake_ctx),
        patch("plugin.chatbot.dialogs.msgbox") as mock_msgbox,
        patch("builtins.print", side_effect=lambda *args, **kw: printed.append(" ".join(map(str, args)))),
        patch("importlib.import_module", side_effect=ModuleNotFoundError("unbundled")) as mock_import,
    ):
        main._run_test_suite("plugin.tests.writer.test_format_uno", "writer.format_tests")

    assert printed == []
    mock_msgbox.assert_called_once()
    assert mock_msgbox.call_args[0][:2] == (fake_ctx, "writer.format_tests")
    mock_import.assert_not_called()


def test_run_test_suite_failure_shows_dialog() -> None:
    """When run_module_suite raises, _run_test_suite catches the error and shows a dialog."""
    fake_ctx = MagicMock()
    sentinel_module = object()
    with (
        patch("plugin.app.tests_bundled", return_value=True),
        patch("plugin.framework.uno_context.get_ctx", return_value=fake_ctx),
        patch("plugin.chatbot.dialogs.msgbox") as mock_msgbox,
        patch("plugin.testing_runner.run_module_suite", side_effect=RuntimeError("suite crash")),
        patch("importlib.import_module", return_value=sentinel_module),
    ):
        main._run_test_suite("plugin.tests.writer.test_format_uno", "writer.format_tests")
        mock_msgbox.assert_called_once()
