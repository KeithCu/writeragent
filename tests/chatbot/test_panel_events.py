from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from plugin.chatbot.panel_events import APPROVAL_CLICK_GUARD_SEC, PanelEventsController, relabel_button
from plugin.chatbot.send_state import ButtonAction
from plugin.chatbot.tool_loop_actions import TurnController


class _ButtonModel:
    def __init__(self, label: str = "", enabled: bool = True) -> None:
        self.Label = label
        self.Enabled = enabled


class _ButtonPeer:
    def __init__(self, label: str = "") -> None:
        self.label = label

    def getProperty(self, name: str) -> Any:
        return self.label

    def setProperty(self, name: str, value: Any) -> None:
        self.label = value


class _MockButton:
    def __init__(self, label: str = "", enabled: bool = True) -> None:
        self.model = _ButtonModel(label, enabled)
        self.peer = _ButtonPeer(label)
        self.rect = (0, 0, 100, 30)

    def getModel(self) -> Any:
        return self.model

    def getPeer(self) -> Any:
        return self.peer

    def getPosSize(self) -> Any:
        x, y, w, h = self.rect
        return SimpleNamespace(X=x, Y=y, Width=w, Height=h)

    def setPosSize(self, x: int, y: int, w: int, h: int, flags: int) -> None:
        self.rect = (x, y, w, h)


class _MockStatusControl:
    def __init__(self, text: str = "") -> None:
        self.text = text

    def getText(self) -> str:
        return self.text

    def setText(self, text: str) -> None:
        self.text = text


class DummyEventsPanel:
    def __init__(self) -> None:
        self.ctx: Any = MagicMock()
        self.frame: Any = MagicMock()
        self._panel_teardown = False
        self._send_busy = False
        self._mcp_turn_lock = threading.Lock()
        self._last_mcp_turn: dict[str, Any] = {}
        self._approval_event: Any = None
        self._approval_on_done: Any = None
        self._approval_query_for_engine: str | None = None
        self._approval_ui_backup: dict[str, Any] | None = None

        self.send_control = _MockButton("Send", True)
        self.stop_control = _MockButton("Stop", False)
        self.clear_control = _MockButton("Clear", True)
        self.status_control = _MockStatusControl("Ready")
        self._button_action = ButtonAction.RECORD
        self._stop_button_action = ButtonAction.IGNORE
        self._clear_button_action = ButtonAction.IGNORE
        self._button_mnemonics: dict[str, str] = {}

        self._set_status_calls: list[str] = []
        self._append_response_calls: list[str] = []
        self._events: Any = None
        self._subscriptions: list[Any] = []

    def _mnemonic_cache(self) -> dict[str, str]:
        return self._button_mnemonics

    def _set_status(self, text: str) -> None:
        self._set_status_calls.append(text)
        self.status_control.setText(text)

    def _append_response(self, text: str) -> None:
        self._append_response_calls.append(text)

    def _subscribe(self, bus: Any, event_name: str, handler: Any) -> None:
        bus.subscribe(event_name, handler, weak=True)
        if not hasattr(self, "_subscriptions"):
            self._subscriptions = []
        self._subscriptions.append((bus, event_name, handler))

    def finish_inline_web_approval(self, approved: bool, query_override: str | None = None) -> None:
        if hasattr(self, "_events"):
            self._events.finish_inline_web_approval(approved, query_override=query_override)

    def _on_mcp_request(self, *args: Any, **kwargs: Any) -> None:
        if hasattr(self, "_events"):
            self._events._on_mcp_request(*args, **kwargs)

    def _on_mcp_result(self, *args: Any, **kwargs: Any) -> None:
        if hasattr(self, "_events"):
            self._events._on_mcp_result(*args, **kwargs)

    def _on_http_server_started(self, *args: Any, **kwargs: Any) -> None:
        if hasattr(self, "_events"):
            self._events._on_http_server_started(*args, **kwargs)

    def _on_http_server_stopped(self, *args: Any, **kwargs: Any) -> None:
        if hasattr(self, "_events"):
            self._events._on_http_server_stopped(*args, **kwargs)

    def _post_server_status(self, text: str) -> None:
        if hasattr(self, "_events"):
            self._events._post_server_status(text)


def test_relabel_button_preserves_rect():
    btn = _MockButton("Old", True)
    cache: dict[str, str] = {}
    relabel_button(btn, "New", cache)
    assert btn.model.Label == "New"
    assert btn.rect == (0, 0, 100, 30)


def test_mcp_subscribe_must_defer():
    with patch("plugin.framework.queue_executor.MainThread.on_python_main_thread", return_value=True):
        with patch("plugin.bootstrap.bootstrap_initialized", return_value=True):
            assert PanelEventsController.mcp_subscribe_must_defer() is False

    with patch("plugin.framework.queue_executor.MainThread.on_python_main_thread", return_value=False):
        with patch("plugin.bootstrap.bootstrap_initialized", return_value=False):
            assert PanelEventsController.mcp_subscribe_must_defer() is True


def test_subscribe_mcp_events():
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller

    bus = MagicMock()
    tools = MagicMock()
    tools.services = SimpleNamespace(events=bus)

    with patch("plugin.app.get_tools", return_value=tools):
        controller.subscribe_mcp_events()

    bus.subscribe.assert_any_call("mcp:request", controller._on_mcp_request, weak=True)
    bus.subscribe.assert_any_call("mcp:result", controller._on_mcp_result, weak=True)
    bus.subscribe.assert_any_call("http:server_failed", controller._on_mcp_trouble, weak=True)
    bus.subscribe.assert_any_call("mcp:tunnel_failed", controller._on_mcp_trouble, weak=True)
    bus.subscribe.assert_any_call("mcp:tunnel_synced", controller._on_mcp_trouble, weak=True)


def test_independent_ui_restore_for_clear():
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller
    panel.clear_control.model.Label = "Reject"
    panel._approval_event = threading.Event()
    panel._approval_ui_backup = {
        "actions": (ButtonAction.RECORD, ButtonAction.IGNORE, ButtonAction.IGNORE),
        "controls": {"clear": ("Clear", True)},
    }
    controller.finish_inline_web_approval(False)
    assert panel.clear_control.model.Label == "Clear"


def test_inline_web_approval_lifecycle():
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller

    ev = threading.Event()
    controller.begin_inline_web_approval("python tutorial", ev)

    assert panel._approval_event is ev
    assert panel._approval_query_for_engine == "python tutorial"
    assert panel.send_control.model.Label == "Accept"
    assert panel.stop_control.model.Label == "Change"
    assert panel.clear_control.model.Label == "Reject"

    controller.finish_inline_web_approval(True, query_override="python 3 tutorial")
    assert getattr(ev, "approved", None) is True
    assert getattr(ev, "query_override", None) == "python 3 tutorial"
    assert ev.is_set()
    assert panel._approval_event is None
    assert panel.send_control.model.Label == "Send"
    assert panel.stop_control.model.Label == "Stop"
    assert panel.clear_control.model.Label == "Clear"


def test_inline_approval_card_keeps_waiting_status_past_watchdog():
    import time
    import plugin.framework.logging as logging_mod

    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller
    shared = logging_mod._shared()
    saved = shared["hung_shown"]
    ev = threading.Event()
    try:
        shared["hung_shown"] = False
        logging_mod.update_activity_state("tool_execute", 1, "delegate_to_subagent", status_control=panel.status_control, owner=id(panel))
        controller.begin_inline_web_approval("python tutorial", ev)
        with shared["activity_lock"]:
            shared["activity"]["last_activity"] = time.monotonic() - 40
        with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            logging_mod._watchdog_check(panel.status_control)
            assert panel.status_control.text == "Waiting for approval…"
            controller.finish_inline_web_approval(True)
            with shared["activity_lock"]:
                shared["activity"]["last_activity"] = time.monotonic() - 40
            logging_mod._watchdog_check(panel.status_control)
            assert panel.status_control.text.startswith("Hung:")
    finally:
        shared["hung_shown"] = saved
        logging_mod.update_activity_state("")


def test_inline_approval_does_not_restore_hung_label():
    import time
    import plugin.framework.logging as logging_mod

    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller
    shared = logging_mod._shared()
    saved = shared["hung_shown"]
    ev = threading.Event()
    try:
        shared["hung_shown"] = False
        logging_mod.update_activity_state("tool_execute", 1, "delegate_to_subagent", status_control=panel.status_control, owner=id(panel))
        with shared["activity_lock"]:
            shared["activity"]["last_activity"] = time.monotonic() - 40
        with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            logging_mod._watchdog_check(panel.status_control)
            assert panel.status_control.text.startswith("Hung:")
            controller.begin_inline_web_approval("python tutorial", ev)
            assert panel.status_control.text == "Waiting for approval…"
            controller.finish_inline_web_approval(True)
            assert panel.status_control.text == ""
            logging_mod._watchdog_check(panel.status_control)
            assert panel.status_control.text == ""
    finally:
        shared["hung_shown"] = saved
        logging_mod.update_activity_state("")


def test_two_panels_inline_approval_waiting_isolated():
    import time
    import plugin.framework.logging as logging_mod

    panel1 = DummyEventsPanel()
    panel2 = DummyEventsPanel()
    controller1 = PanelEventsController(panel1)
    controller2 = PanelEventsController(panel2)
    panel1._events = controller1
    panel2._events = controller2
    shared = logging_mod._shared()
    saved = shared["hung_shown"]
    ev1 = threading.Event()
    ev2 = threading.Event()
    try:
        shared["hung_shown"] = False
        logging_mod.update_activity_state(
            "tool_execute", 1, "web_search", status_control=panel2.status_control, owner=id(panel2)
        )
        controller1.begin_inline_web_approval("query 1", ev1)
        controller2.begin_inline_web_approval("query 2", ev2)

        controller1.finish_inline_web_approval(True)
        with shared["activity_lock"]:
            shared["activity"]["last_activity"] = time.monotonic() - 40
        with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            logging_mod._watchdog_check(panel2.status_control)
            assert panel2.status_control.text == "Waiting for approval…"

            # A phase advance on panel1 must not clear panel2's waiting state
            # and must report Hung on panel1's control only.
            logging_mod.update_activity_state(
                "tool_loop", 2, status_control=panel1.status_control, owner=id(panel1)
            )
            assert id(panel2) in shared["activity"]["waiting_for_user"]
            with shared["activity_lock"]:
                shared["activity"]["last_activity"] = time.monotonic() - 40
            logging_mod._watchdog_check(panel1.status_control)
            assert panel1.status_control.text.startswith("Hung:")
            assert panel2.status_control.text == "Waiting for approval…"
    finally:
        controller1.finish_inline_web_approval(False)
        controller2.finish_inline_web_approval(False)
        shared["hung_shown"] = saved
        logging_mod.update_activity_state("")


def test_inline_approval_without_change_keeps_stop_and_runs_on_done():
    panel = DummyEventsPanel()
    panel.stop_control.model.Enabled = True
    panel._stop_button_action = ButtonAction.IGNORE
    controller = PanelEventsController(panel)
    panel._events = controller

    done_calls: list[tuple[bool, Any, str]] = []
    ev = threading.Event()
    controller.begin_inline_web_approval(
        "run shell command",
        ev,
        allow_change=False,
        on_done=lambda approved: done_calls.append((approved, panel._approval_event, panel.send_control.model.Label)),
    )

    assert panel._approval_event is ev
    assert panel.send_control.model.Label == "Accept"
    assert panel.stop_control.model.Label == "Stop"
    assert panel._stop_button_action == ButtonAction.IGNORE
    assert panel.clear_control.model.Label == "Reject"

    controller.finish_inline_web_approval(True)
    assert done_calls == [(True, None, "Send")]
    assert panel._approval_on_done is None
    assert panel.stop_control.model.Label == "Stop"
    assert panel.clear_control.model.Label == "Clear"


def test_inline_approval_finish_preserves_terminal_status():
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller

    ev = threading.Event()
    controller.begin_inline_web_approval("run shell command", ev, allow_change=False)
    panel.status_control.setText("Ready")

    controller.finish_inline_web_approval(False)
    assert panel.status_control.text == "Ready"
    assert panel._approval_event is None
    assert panel.send_control.model.Label == "Send"


def test_accept_click_guard_ignores_quick_mouse_click_and_allows_keyboard():
    now = [10.0]
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller

    ev1 = threading.Event()
    ev2 = threading.Event()

    def on_done_1(_approved: bool) -> None:
        controller.begin_inline_web_approval("cmd 2", ev2, allow_change=False)

    with patch("plugin.chatbot.panel_events.time.monotonic", side_effect=lambda: now[0]):
        controller.begin_inline_web_approval("cmd 1", ev1, allow_change=False, on_done=on_done_1)
        # Immediate keyboard activation (no mouse event) is not delayed.
        assert controller.accept_click_ignored() is False

        # After reading card 1, a mouse click approves it and opens card 2.
        now[0] += APPROVAL_CLICK_GUARD_SEC + 0.1
        controller.note_accept_mouse_event()
        assert controller.accept_click_ignored() is False
        controller.finish_inline_web_approval(True)
        assert panel._approval_event is ev2

        # A quick second mouse click on card 2 is ignored.
        now[0] += 0.1
        controller.note_accept_mouse_event()
        assert controller.accept_click_ignored() is True

        # Once the guard window elapses, clicking Accept approves card 2.
        now[0] += APPROVAL_CLICK_GUARD_SEC
        assert controller.accept_click_ignored() is False
        controller.finish_inline_web_approval(True)
        assert panel._approval_event is None


def test_open_web_search_change_dialog():
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller

    ev = threading.Event()
    panel._approval_event = ev
    panel._approval_query_for_engine = "original"
    panel._approval_ui_backup = {
        "actions": (ButtonAction.RECORD, ButtonAction.IGNORE, ButtonAction.IGNORE),
        "controls": {"send": ("Send", True)},
    }

    with patch("plugin.chatbot.dialogs.show_web_search_query_edit_dialog", return_value="edited"):
        controller.open_web_search_change_dialog()

    assert getattr(ev, "approved", None) is True
    assert getattr(ev, "query_override", None) == "edited"
    assert ev.is_set()


def test_http_server_status():
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller

    with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()):
        controller._on_http_server_started("http://localhost:8000")
        assert any("MCP server started http://localhost:8000" in s for s in panel._set_status_calls)

        controller._on_http_server_stopped()
        assert any("MCP server stopped" in s for s in panel._set_status_calls)


def _subscribe_with_mcp_module(monkeypatch, last_start_failure):
    import plugin.mcp_server as mcp_mod

    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller
    bus = MagicMock()
    tools = MagicMock()
    tools.services = SimpleNamespace(events=bus)
    mod = mcp_mod.McpModule.__new__(mcp_mod.McpModule)
    mod._last_start_failure = last_start_failure
    mod.tunnel = None
    monkeypatch.setattr(mcp_mod, "_current_module", mod)
    with (
        patch("plugin.app.get_tools", return_value=tools),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()),
    ):
        controller.subscribe_mcp_events()
    return panel


def test_subscribe_after_mcp_start_failure_shows_port(monkeypatch):
    panel = _subscribe_with_mcp_module(
        monkeypatch,
        ("localhost", 18765, OSError(98, "Address already in use")),
    )
    assert panel.status_control.text == "MCP server is off: port 18765 is in use"


def test_subscribe_with_running_mcp_server_shows_nothing(monkeypatch):
    panel = _subscribe_with_mcp_module(monkeypatch, None)
    assert panel._set_status_calls == []
    assert panel.status_control.text == "Ready"


def test_mcp_switched_off_after_failure_updates_open_and_new_sidebars(monkeypatch):
    import plugin.mcp_server as mcp_mod
    from plugin.framework.event_bus import EventBus

    bus = EventBus()
    tools = SimpleNamespace(services=SimpleNamespace(events=bus))
    mod = mcp_mod.McpModule.__new__(mcp_mod.McpModule)
    mod.name = "mcp"
    mod._services = tools.services
    mod._registry = mcp_mod.HttpRouteRegistry()
    mod._last_start_failure = ("localhost", 18765, OSError(98, "Address already in use"))
    mod.tunnel = None
    monkeypatch.setattr(mcp_mod, "_current_module", mod)
    monkeypatch.setattr(mcp_mod, "get_config", lambda k: False if k == "mcp.mcp_enabled" else None)
    monkeypatch.setattr(mcp_mod, "reload_cors_policy_from_config", lambda: None)

    def subscribed():
        panel = DummyEventsPanel()
        panel._events = PanelEventsController(panel)
        panel._events.subscribe_mcp_events()
        return panel

    with (
        patch("plugin.app.get_tools", return_value=tools),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()),
    ):
        open_panel = subscribed()
        assert "18765" in open_panel.status_control.text
        mod._on_config_changed(key="mcp.mcp_enabled")
        assert open_panel.status_control.text == "MCP server stopped"
        assert subscribed()._set_status_calls == []
        # Nothing is stored any more, so another save with MCP off must stay silent.
        open_panel._set_status_calls.clear()
        mod._on_config_changed(key="mcp.mcp_enabled")
        assert open_panel._set_status_calls == []


def test_subscribe_after_tunnel_failure_shows_bore_failed(monkeypatch):
    import plugin.mcp_server as mcp_mod
    from plugin.mcp_server.tunnel import TunnelManager

    mgr = TunnelManager()
    with patch("plugin.mcp_server.tunnel.binary_available", return_value="bore binary not found on PATH"):
        monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)
        assert mgr.start(18765, "bore") is False

    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller
    bus = MagicMock()
    tools = MagicMock()
    tools.services = SimpleNamespace(events=bus)
    mod = mcp_mod.McpModule.__new__(mcp_mod.McpModule)
    mod._last_start_failure = None
    mod.tunnel = mgr
    monkeypatch.setattr(mcp_mod, "_current_module", mod)
    monkeypatch.setattr(
        mcp_mod,
        "get_config",
        lambda k: {"mcp.tunnel_provider": "bore", "mcp.tunnel_enabled": True}.get(k),
    )
    with (
        patch("plugin.app.get_tools", return_value=tools),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()),
    ):
        controller.subscribe_mcp_events()
    assert panel.status_control.text.startswith("Public tunnel via Bore failed:")

    mgr.stop()
    later = DummyEventsPanel()
    later._events = PanelEventsController(later)
    with (
        patch("plugin.app.get_tools", return_value=tools),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()),
    ):
        later._events.subscribe_mcp_events()
    assert later._set_status_calls == []
    assert later.status_control.text == "Ready"


def test_open_sidebar_follows_tunnel_fail_recover_and_disable(monkeypatch):
    """The manager's on_failed, wired in initialize, must reach an open sidebar."""
    import plugin.mcp_server as mcp_mod
    from plugin.framework.event_bus import EventBus
    from plugin.mcp_server.tunnel_state import TunnelStatus

    monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)
    bus = EventBus()
    services = SimpleNamespace(events=bus, document=MagicMock())
    cfg = {
        "mcp.mcp_enabled": False,
        "mcp.tunnel_enabled": True,
        "mcp.mcp_port": 18765,
        "mcp.tunnel_provider": "bore",
        "mcp.tunnel_provider_token": "",
    }
    monkeypatch.setattr(mcp_mod, "get_config", lambda k: cfg.get(k))
    monkeypatch.setattr(mcp_mod, "get_secret_config", lambda k: str(cfg.get(k) or ""))
    monkeypatch.setattr(mcp_mod, "reload_cors_policy_from_config", lambda: None)
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)

    def _fake_process(cmd, stdout_cb=None, stderr_cb=None, on_exit_cb=None, **kwargs):
        proc = MagicMock()
        proc.is_running = True
        proc.terminate = MagicMock()
        proc.start = lambda: stdout_cb and stdout_cb("listening at bore.pub:1111")
        return proc

    mod = mcp_mod.McpModule()
    mod.name = "mcp"
    try:
        mod.initialize(services)
        cfg["mcp.mcp_enabled"] = True
        bound = MagicMock()
        bound.is_running.return_value = True
        bound.port = 18765
        mod.server = bound

        panel = DummyEventsPanel()
        panel._events = PanelEventsController(panel)
        with (
            patch("plugin.app.get_tools", return_value=SimpleNamespace(services=services)),
            patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()),
        ):
            panel._events.subscribe_mcp_events()
            with patch("plugin.mcp_server.tunnel.binary_available", return_value="bore binary not found on PATH"):
                mod._sync_tunnel()
            assert panel.status_control.text.startswith("Public tunnel via Bore failed:")
            assert mod.tunnel is not None and mod.tunnel.status == TunnelStatus.FAILED

            with (
                patch("plugin.mcp_server.tunnel.binary_available", return_value=None),
                patch("plugin.framework.worker_pool.AsyncProcess", side_effect=_fake_process),
            ):
                mod._sync_tunnel()
                assert panel.status_control.text == "Ready"

            # start() keeps a live process, so stop first; otherwise the next
            # missing-binary start would not run.
            mod.tunnel.stop()
            with patch("plugin.mcp_server.tunnel.binary_available", return_value="bore binary not found on PATH"):
                mod._sync_tunnel()
            assert panel.status_control.text.startswith("Public tunnel via Bore failed:")
            panel._set_status("Working")
            cfg["mcp.tunnel_enabled"] = False
            mod._sync_tunnel()
            assert panel.status_control.text == "Working"

            cfg["mcp.tunnel_enabled"] = True
            with patch("plugin.mcp_server.tunnel.binary_available", return_value="bore binary not found on PATH"):
                mod._sync_tunnel()
            assert panel.status_control.text.startswith("Public tunnel via Bore failed:")
            cfg["mcp.tunnel_enabled"] = False
            mod._sync_tunnel()
            assert panel.status_control.text == "Ready"

            # Tailscale pre-start runs with the lock released. A disable
            # that lands in that window must still clear the failure line.
            from plugin.framework import worker_pool
            from plugin.mcp_server.tunnel import FunnelReset

            cfg["mcp.tunnel_enabled"] = True
            cfg["mcp.tunnel_provider"] = "tailscale"
            monkeypatch.setattr(FunnelReset, "after_stop", lambda self, port, timeout=5: True)
            monkeypatch.setattr(FunnelReset, "mark_armed", lambda self: None)
            monkeypatch.setattr(FunnelReset, "clear_armed", lambda self: None)
            with patch("plugin.mcp_server.tunnel.binary_available", return_value="tailscale binary not found on PATH"):
                mod._sync_tunnel()
            assert panel.status_control.text.startswith("Public tunnel via Tailscale failed:")
            assert mod.tunnel is not None and mod.tunnel.status == TunnelStatus.FAILED

            handles: list[Any] = []
            real_bg = worker_pool.run_in_background

            def _track_bg(*args: Any, **kwargs: Any) -> Any:
                handle = real_bg(*args, **kwargs)
                handles.append(handle)
                return handle

            def _disable_during_pre_start(self: FunnelReset, port: int) -> None:
                cfg["mcp.tunnel_enabled"] = False
                mod._sync_tunnel()

            monkeypatch.setattr(FunnelReset, "before_spawn", _disable_during_pre_start)
            with (
                patch("plugin.mcp_server.tunnel.binary_available", return_value=None),
                patch("plugin.framework.worker_pool.run_in_background", side_effect=_track_bg),
            ):
                mod._sync_tunnel()
            for handle in handles:
                handle.join()
            assert panel.status_control.text == "Ready"
            assert mod.tunnel.status == TunnelStatus.STOPPED
    finally:
        if mod.tunnel is not None:
            mod.tunnel.stop()
        mcp_mod._current_module = None


def test_posted_mcp_status_matches_tunnel_when_written(monkeypatch):
    """The sidebar write runs later on the main thread, so it must read the tunnel then."""
    import plugin.mcp_server as mcp_mod
    from plugin.framework.event_bus import EventBus
    from plugin.mcp_server.tunnel_state import TunnelStatus

    monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)
    bus = EventBus()
    services = SimpleNamespace(events=bus, document=MagicMock())
    cfg = {
        "mcp.mcp_enabled": False,
        "mcp.tunnel_enabled": True,
        "mcp.mcp_port": 18765,
        "mcp.tunnel_provider": "bore",
        "mcp.tunnel_provider_token": "",
    }
    monkeypatch.setattr(mcp_mod, "get_config", lambda k: cfg.get(k))
    monkeypatch.setattr(mcp_mod, "get_secret_config", lambda k: str(cfg.get(k) or ""))
    monkeypatch.setattr(mcp_mod, "reload_cors_policy_from_config", lambda: None)
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)

    posted: list[Any] = []
    mod = mcp_mod.McpModule()
    mod.name = "mcp"
    try:
        mod.initialize(services)
        cfg["mcp.mcp_enabled"] = True
        bound = MagicMock()
        bound.is_running.return_value = True
        bound.port = 18765
        mod.server = bound

        panel = DummyEventsPanel()
        panel._events = PanelEventsController(panel)
        with (
            patch("plugin.app.get_tools", return_value=SimpleNamespace(services=services)),
            patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()),
        ):
            panel._events.subscribe_mcp_events()

        with (
            patch("plugin.app.get_tools", return_value=SimpleNamespace(services=services)),
            patch("plugin.framework.queue_executor.main.post", side_effect=posted.append),
        ):
            with patch("plugin.mcp_server.tunnel.binary_available", return_value="bore binary not found on PATH"):
                mod._sync_tunnel()
            assert mod.tunnel is not None and mod.tunnel.status == TunnelStatus.FAILED
            assert panel.status_control.text == "Ready"
            mod.tunnel.stop()
            for write in posted:
                write()
        assert panel.status_control.text == "Ready"
    finally:
        if mod.tunnel is not None:
            mod.tunnel.stop()
        mcp_mod._current_module = None


def test_mcp_start_failure_does_not_overwrite_running_send(monkeypatch):
    import plugin.mcp_server as mcp_mod

    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller
    panel._send_busy = True
    panel.status_control.setText("Sending…")
    mod = mcp_mod.McpModule.__new__(mcp_mod.McpModule)
    mod._last_start_failure = ("localhost", 18765, OSError(98, "Address already in use"))
    mod.tunnel = None
    monkeypatch.setattr(mcp_mod, "_current_module", mod)
    with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()):
        controller._on_mcp_trouble()
    assert panel._set_status_calls == []
    assert panel.status_control.text == "Sending…"


def test_mcp_request_and_result():
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)

    turn = TurnController(session=MagicMock())
    turn.alive = True

    with patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=turn):
        controller._on_mcp_request(tool="calculator", args={"expr": "2+2"}, req_id="req1")

    assert "req1" in panel._last_mcp_turn
    assert panel._last_mcp_turn["req1"] is turn

    with (
        patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=turn),
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.framework.thread_guard.get_background_task_name", return_value=None),
    ):
        controller._on_mcp_result(tool="calculator", result_snippet="4", req_id="req1")

    assert "req1" not in panel._last_mcp_turn
    assert len(panel._append_response_calls) == 1
    assert "[MCP Result]" in panel._append_response_calls[0]


def test_on_mcp_result_translates_prefix(monkeypatch):
    monkeypatch.setattr("plugin.framework.i18n._", lambda s: f"T:{s}")
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    turn = TurnController(MagicMock(), MagicMock())
    turn.alive = True
    panel._turn = turn
    panel._last_mcp_turn["req1"] = turn

    with patch("plugin.framework.thread_guard.get_background_task_name", return_value=None):
        controller._on_mcp_result(tool="calculator", result_snippet="4", req_id="req1")

    assert len(panel._append_response_calls) == 1
    assert panel._append_response_calls[0].startswith("T:[MCP Result] ")


def test_mcp_result_preserves_concurrent_requests():
    """Verify that earlier concurrent MCP requests are not dropped by later request IDs."""
    from tests.conftest import make_mock_send_button_listener

    listener = make_mock_send_button_listener()

    turn_mock = MagicMock(spec=TurnController)
    turn_mock.alive = True

    append_mock = MagicMock()
    listener._append_response = append_mock

    with patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=turn_mock):
        # Two requests arrive concurrently
        listener._events._on_mcp_request(tool="test1", req_id="request_1")
        listener._events._on_mcp_request(tool="test2", req_id="request_2")

        # Result for request_1 arrives after request_2 was registered
        listener._events._on_mcp_result(tool="test1", result_snippet="snip1", req_id="request_1")
        # Result for request_2 arrives
        listener._events._on_mcp_result(tool="test2", result_snippet="snip2", req_id="request_2")

    # Both results must be appended
    assert append_mock.call_count == 2
    assert "test1" in append_mock.call_args_list[0][0][0]
    assert "test2" in append_mock.call_args_list[1][0][0]


def _get_dummy_mcp_listener():
    from tests.conftest import make_mock_send_button_listener

    listener = make_mock_send_button_listener()
    listener._append_response = MagicMock()
    return listener


def test_on_mcp_result_drops_stale_turn():
    listener = _get_dummy_mcp_listener()

    current_turn = TurnController(MagicMock(), MagicMock())
    current_turn.alive = True

    old_turn = TurnController(MagicMock(), MagicMock())
    listener._last_mcp_turn = {"": old_turn}

    with patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=current_turn):
        with patch("plugin.framework.queue_executor.main.post") as post_mock:
            listener._events._on_mcp_result(tool="test_tool", result_snippet="success")
            post_mock.assert_not_called()
            assert listener._last_mcp_turn == {}


def test_on_mcp_result_drops_dead_turn():
    listener = _get_dummy_mcp_listener()

    current_turn = TurnController(MagicMock(), MagicMock())
    current_turn.alive = False

    listener._last_mcp_turn = {"": current_turn}

    with patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=current_turn):
        with patch("plugin.framework.queue_executor.main.post") as post_mock:
            listener._events._on_mcp_result(tool="test_tool", result_snippet="success")
            post_mock.assert_not_called()
            assert listener._last_mcp_turn == {}


def test_open_web_search_change_dialog_skips_finish_when_torn_down():
    """Pin the _torn_down() backstop after the modal dialog returns."""
    panel = DummyEventsPanel()
    controller = PanelEventsController(panel)
    panel._events = controller

    ev = threading.Event()
    panel._approval_event = ev
    panel._approval_query_for_engine = "original"
    panel._approval_ui_backup = {
        "actions": (ButtonAction.RECORD, ButtonAction.IGNORE, ButtonAction.IGNORE),
        "controls": {"send": ("Send", True)},
    }

    def _edit_and_teardown(_ctx, _initial):
        panel._panel_teardown = True
        return "edited"

    with patch("plugin.chatbot.dialogs.show_web_search_query_edit_dialog", side_effect=_edit_and_teardown):
        controller.open_web_search_change_dialog()

    assert not ev.is_set()
    assert not hasattr(ev, "approved")
