# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP/MCP bind: single attempt, clear failure — no LibreOffice required."""
import errno
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from plugin.framework.http_server import is_port_in_use_error
from plugin.mcp_server import PORT_IN_USE_GUIDANCE, format_bind_failure
from plugin.mcp_server.server import HttpServer, SseRegistry


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _EmptyRoutes:
    def list_routes(self) -> list[tuple[str, str]]:
        return []


def test_start_binds_on_free_port():
    last_error = None
    for attempt in range(3):
        port = _free_port()
        srv = HttpServer(route_registry=_EmptyRoutes(), port=port, host="127.0.0.1")
        try:
            srv.start()
            assert srv.is_running()
            return
        except OSError as exc:
            if not is_port_in_use_error(exc):
                raise
            last_error = exc
        finally:
            srv.stop()
    pytest.fail(
        f"Failed to start HttpServer after {attempt + 1} attempts due to port in use: {last_error}"
    )


def test_start_raises_immediately_when_port_busy(monkeypatch):
    # A busy port must fail immediately with no sleep/retry so LibreOffice bootstrap is not blocked.
    occupier = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupier.bind(("127.0.0.1", 0))
    occupier.listen(1)
    port = occupier.getsockname()[1]

    sleeps = {"n": 0}
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: sleeps.__setitem__("n", sleeps["n"] + 1))

    try:
        srv = HttpServer(route_registry=_EmptyRoutes(), port=port, host="127.0.0.1")
        with pytest.raises(OSError):
            srv.start()
        assert sleeps["n"] == 0
    finally:
        occupier.close()

def test_is_port_in_use_error_by_errno():
    assert is_port_in_use_error(OSError(98, "Address already in use"))
    assert is_port_in_use_error(OSError(48, "Address already in use"))
    assert is_port_in_use_error(OSError(10048, "busy"))
    assert not is_port_in_use_error(OSError(13, "Permission denied"))
    assert not is_port_in_use_error(RuntimeError("boom"))


def test_format_mcp_start_failure_port_in_use():
    msg = format_bind_failure("localhost", 18765, OSError(98, "Address already in use"))
    assert "localhost:18765" in msg
    assert "OSError" in msg
    assert PORT_IN_USE_GUIDANCE in msg
    assert "mcp.mcp_port" in msg


def test_format_mcp_start_failure_other_oserror():
    msg = format_bind_failure("127.0.0.1", 9000, OSError(13, "Permission denied"))
    assert "127.0.0.1:9000" in msg
    assert "Permission denied" in msg
    assert PORT_IN_USE_GUIDANCE not in msg


def test_start_server_stashes_last_start_error(monkeypatch):
    """Failed HttpServer.start must leave a reason for Toggle/Status (#379)."""
    from unittest.mock import MagicMock

    import plugin.mcp_server as mcp_mod

    monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)

    services = MagicMock()
    monkeypatch.setattr(
        mcp_mod,
        "get_config",
        lambda k: {
            "mcp.mcp_port": 18765,
            "mcp.host": "localhost",
            "mcp.use_ssl": False,
            "mcp.ssl_cert": "",
            "mcp.ssl_key": "",
        }.get(k),
    )
    services.events = MagicMock()

    mod = mcp_mod.McpModule.__new__(mcp_mod.McpModule)
    mod._registry = MagicMock()
    mod.name = "mcp"

    boom = OSError(98, "Address already in use")

    class _FailingServer:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise boom

        def stop(self):
            pass

    mod.server = None
    mod._last_start_failure = None
    monkeypatch.setattr("plugin.mcp_server.server.HttpServer", _FailingServer)
    monkeypatch.setattr("plugin.mcp_server.reload_cors_policy_from_config", lambda *_a, **_k: None)

    assert mod._start_server(services) is False
    assert mod._last_start_failure is not None and mod._last_start_failure[2] is boom
    detail = mod._formatted_start_failure()
    assert "localhost:18765" in detail
    assert PORT_IN_USE_GUIDANCE in detail
    assert mod._start_failure_reportable() is False



def test_mcp_module_registers_health_route(monkeypatch):
    """McpModule.initialize() registers the /health route on an HttpRouteRegistry."""
    from unittest.mock import MagicMock

    import plugin.mcp_server as mcp_mod
    from plugin.mcp_server.routes import HttpRouteRegistry

    # McpModule.initialize() publishes the instance to global _current_module.
    # initialize() publishes _current_module; tests must restore it and call shutdown()
    # so a half-built McpModule does not leak into later cases.
    monkeypatch.setattr(mcp_mod, "_current_module", None)

    services = MagicMock()
    services.config.proxy_for.return_value = {
        "mcp_enabled": False,
        "mcp_port": 18765,
        "host": "127.0.0.1",
        "use_ssl": False,
    }
    services.events = MagicMock()
    services.get.side_effect = lambda name: getattr(services, name, None)

    monkeypatch.setattr("plugin.mcp_server.reload_cors_policy_from_config", lambda *_a, **_k: None)

    mod = mcp_mod.McpModule()
    mod.name = "mcp"
    try:
        mod.initialize(services)

        routes = set(mod._registry.list_routes())
        assert ("GET", "/health") in routes
        assert isinstance(mod._registry, HttpRouteRegistry)
    finally:
        mod.shutdown()


class _Cfg:
    def __init__(self, values: dict):
        self.values = dict(values)

    def get(self, key, default=None):
        return self.values.get(key, default)


class _Listener:
    """Stand-in for HttpServer: records the port it was asked to bind."""

    def __init__(self, port: int, fail: BaseException | None = None):
        self.port = port
        self._fail = fail
        self.running = False
        self.stop_count = 0

    def start(self) -> None:
        if self._fail is not None:
            raise self._fail
        self.running = True

    def stop(self) -> None:
        self.stop_count += 1
        self.running = False

    def is_running(self) -> bool:
        return self.running

    def get_status(self) -> dict:
        return {"port": self.port, "host": "127.0.0.1", "url": "http://127.0.0.1:%s" % self.port}


def _module_with_listener(monkeypatch, listener, cfg_values, *, fail_start: BaseException | None = None):
    """McpModule wired to a fake listener and config, without a live socket."""
    from unittest.mock import MagicMock

    import plugin.mcp_server as mcp_mod

    monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)
    created: list[_Listener] = []

    def _factory(**kwargs):
        srv = _Listener(kwargs["port"], fail=fail_start)
        created.append(srv)
        return srv

    services = MagicMock()
    cfg = _Cfg(cfg_values)
    monkeypatch.setattr(mcp_mod, "get_config", lambda k: cfg.values.get(k.removeprefix("mcp."), cfg.values.get(k)))
    services.events = MagicMock()

    mod = mcp_mod.McpModule.__new__(mcp_mod.McpModule)
    mod.name = "mcp"
    mod._services = services
    mod._registry = MagicMock()
    mod._mcp_protocol = None
    mod.server = listener
    mod.tunnel = None
    mod._last_start_failure = None
    dialogs: list = []
    mod._show_start_failure_dialog = lambda ctx=None: dialogs.append(ctx)

    monkeypatch.setattr(mcp_mod, "_current_module", mod)
    monkeypatch.setattr("plugin.mcp_server.server.HttpServer", _factory)
    monkeypatch.setattr("plugin.mcp_server.reload_cors_policy_from_config", lambda *_a, **_k: None)
    return mod, cfg, created, dialogs


def test_mcp_port_only_change_rebinds_running_server(monkeypatch):
    """Settings port-only save emits key=mcp.mcp_port, not bulk \"\"."""
    old = _Listener(18765)
    old.running = True
    mod, cfg, created, dialogs = _module_with_listener(
        monkeypatch,
        old,
        {"mcp_enabled": True, "mcp_port": 19000, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
    )
    mod._on_config_changed(key="mcp.mcp_port", value=19000)
    assert old.stop_count == 1
    assert old.is_running() is False
    assert len(created) == 1
    assert created[0].port == 19000
    assert created[0].is_running()

    assert mod.server is created[0]
    assert dialogs == []
    assert cfg.get("mcp_port") == 19000


def test_mcp_port_change_in_bulk_save_rebinds_running_server(monkeypatch):
    """Settings OK that changes the port plus other keys emits key=\"\"."""
    old = _Listener(18765)
    old.running = True
    mod, _cfg, created, dialogs = _module_with_listener(
        monkeypatch,
        old,
        {
            "mcp_enabled": True,
            "mcp_port": 20000,
            "host": "127.0.0.1",
            "use_ssl": False,
            "tunnel_enabled": True,
            "tunnel_provider": "cloudflare",
        },
    )
    mod._on_config_changed(key="", keys=("mcp.mcp_port", "mcp.tunnel_provider"))
    assert old.stop_count == 1
    assert len(created) == 1
    assert created[0].port == 20000
    assert created[0].is_running()
    assert dialogs == []


def test_mcp_port_unchanged_does_not_restart_listener(monkeypatch):
    old = _Listener(18765)
    old.running = True
    mod, _cfg, created, _dialogs = _module_with_listener(
        monkeypatch,
        old,
        {"mcp_enabled": True, "mcp_port": 18765, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
    )
    mod._on_config_changed(key="mcp.mcp_port", value=18765)
    assert old.stop_count == 0
    assert old.is_running()
    assert created == []


def test_unrelated_config_key_does_not_rebind_mcp_port(monkeypatch):
    old = _Listener(18765)
    old.running = True
    mod, _cfg, created, _dialogs = _module_with_listener(
        monkeypatch,
        old,
        {"mcp_enabled": True, "mcp_port": 19000, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
    )
    # Port in config already differs, but this key is not a lifecycle key.
    mod._on_config_changed(key="mcp.host", value="127.0.0.1")
    mod._on_config_changed(key="chatbot.max_tool_rounds", value=15)
    assert old.stop_count == 0
    assert old.is_running()
    assert created == []


def test_mcp_port_change_while_disabled_does_not_start(monkeypatch):
    mod, _cfg, created, dialogs = _module_with_listener(
        monkeypatch,
        None,
        {"mcp_enabled": False, "mcp_port": 19000, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
    )
    mod._on_config_changed(key="mcp.mcp_port", value=19000)
    assert created == []
    assert dialogs == []

    assert mod.server is None


def test_mcp_port_change_starts_when_enabled_but_stopped(monkeypatch):
    mod, _cfg, created, dialogs = _module_with_listener(
        monkeypatch,
        None,
        {"mcp_enabled": True, "mcp_port": 19000, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
    )
    mod._on_config_changed(key="mcp.mcp_port", value=19000)
    assert len(created) == 1
    assert created[0].port == 19000
    assert created[0].is_running()
    assert dialogs == []


def test_mcp_port_rebind_failure_stops_old_listener_and_reports(monkeypatch):
    old = _Listener(18765)
    old.running = True
    boom = OSError(98, "Address already in use")
    mod, _cfg, created, dialogs = _module_with_listener(
        monkeypatch,
        old,
        {"mcp_enabled": True, "mcp_port": 19000, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
        fail_start=boom,
    )
    mod._on_config_changed(key="mcp.mcp_port", value=19000, ctx="settings-ctx")
    assert old.stop_count == 1
    assert old.is_running() is False
    assert len(created) == 1
    assert created[0].is_running() is False

    assert mod.server is None
    assert dialogs == ["settings-ctx"]
    assert mod._last_start_failure is not None and mod._last_start_failure[2] is boom


def _open_listener():
    """Real bound HTTPServer whose server_close is the stdlib one, counted."""
    httpd = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    httpd.sse_registry = SseRegistry()
    httpd.server_closes = 0
    httpd.shutdowns = 0
    real_close = httpd.server_close

    def server_close():
        httpd.server_closes += 1
        real_close()

    httpd.server_close = server_close
    httpd._real_close = real_close
    return httpd


def _http_server_on(httpd):
    host, port = httpd.server_address
    server = HttpServer(route_registry=_EmptyRoutes(), port=port, host=host)
    server._server = httpd
    server._running = True
    return server


def _release_listener(httpd):
    sock = getattr(httpd, "socket", None)
    if sock is not None and sock.fileno() != -1:
        httpd._real_close()


def test_accept_loop_exit_closes_listen_socket():
    """serve_forever ending on its own must release the listen socket.

    stop() returns as soon as _running is false, so it never reaches
    server_close(). A later stop() must not close the socket again.
    """
    httpd = _open_listener()
    httpd.serve_forever = lambda poll_interval=0.5: None
    server = _http_server_on(httpd)
    thread = threading.Thread(target=server._run, name="http-accept-exit", daemon=True)
    try:
        thread.start()
        thread.join(2)
        assert not thread.is_alive()
        assert not server.is_running()
        assert httpd.server_closes == 1
        assert httpd.socket.fileno() == -1
        assert httpd.sse_registry.stop_event.is_set()
        # If stop() called shutdown() after the loop had already returned,
        # the real shutdown() would wait forever on an unset event.
        stop_thread = threading.Thread(target=server.stop, name="http-stop-after-exit", daemon=True)
        stop_thread.start()
        stop_thread.join(2)
        assert not stop_thread.is_alive()
        assert httpd.server_closes == 1
        assert httpd.shutdowns == 0
    finally:
        if thread.is_alive():
            thread.join(1)
        _release_listener(httpd)


def test_stop_closes_listen_socket_once():
    """The normal stop() path closes the listener once, with no second close from _run."""
    httpd = _open_listener()
    release = threading.Event()
    entered = threading.Event()

    def serve_forever(poll_interval=0.5):
        entered.set()
        assert release.wait(2)

    def shutdown():
        httpd.shutdowns += 1
        release.set()

    httpd.serve_forever = serve_forever
    httpd.shutdown = shutdown
    server = _http_server_on(httpd)
    thread = threading.Thread(target=server._run, name="http-stop-once", daemon=True)
    try:
        thread.start()
        assert entered.wait(2)
        server.stop()
        thread.join(2)
        assert not thread.is_alive()
        assert not server.is_running()
        assert httpd.shutdowns == 1
        assert httpd.server_closes == 1
        assert httpd.socket.fileno() == -1
        server.stop()
        assert httpd.server_closes == 1
        assert httpd.shutdowns == 1
    finally:
        release.set()
        if thread.is_alive():
            thread.join(1)
        _release_listener(httpd)


def test_tls_bad_cert_fails_before_bind():
    from unittest.mock import MagicMock

    registry = MagicMock()
    # pass invalid certs to cause an exception
    server = HttpServer(registry, port=0, use_ssl=True, ssl_cert="does-not-exist.pem", ssl_key="does-not-exist.pem")

    with pytest.raises(FileNotFoundError):
        server.start()

    assert not server.is_running()
    # The cert is loaded before bind, so a missing file never takes the port.
    assert server._server is None


def test_tool_exposure_mode_change_advances_catalog_without_rebind(monkeypatch):
    import plugin.mcp_server.mcp_session as mcp_session

    old = _Listener(18765)
    old.running = True
    mod, _cfg, created, _dialogs = _module_with_listener(
        monkeypatch,
        old,
        {"mcp_enabled": True, "mcp_port": 18765, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
    )
    mcp_session.reset_tool_catalog_for_tests()
    try:
        assert mcp_session.tool_catalog_generation() == 0
        mod._on_config_changed(key="mcp.tool_exposure_mode", keys=("mcp.tool_exposure_mode",))
        assert mcp_session.tool_catalog_generation() == 1
        assert old.stop_count == 0
        assert created == []

        mod._on_config_changed(key="", keys=("mcp.tool_exposure_mode", "mcp.mcp_port"))
        assert mcp_session.tool_catalog_generation() == 2

        mod._on_config_changed(key="mcp.host", keys=("mcp.host",))
        assert mcp_session.tool_catalog_generation() == 2
    finally:
        mcp_session.reset_tool_catalog_for_tests()


def test_start_server_emits_events_after_assign_and_outside_lock(monkeypatch):
    import plugin.mcp_server as mcp_mod

    mod, _cfg, _created, _dialogs = _module_with_listener(
        monkeypatch,
        None,
        {"mcp_enabled": True, "mcp_port": 18765, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
    )
    seen: list[tuple[str, bool, bool]] = []

    def _on_emit(event: str, **_kwargs):
        acquired = mcp_mod._srv_lock.acquire(blocking=False)
        if acquired:
            mcp_mod._srv_lock.release()
        seen.append((event, mcp_mod.is_mcp_server_running(), acquired))

    mod._services.events.emit.side_effect = _on_emit
    assert mod._start_server(mod._services) is True
    assert seen == [
        ("http:server_started", True, True),
        ("menu:update", True, True),
    ]


def test_mcp_start_failure_messages(monkeypatch):
    import plugin.mcp_server as mcp_mod

    assert mcp_mod.mcp_trouble() == ""

    mod = mcp_mod.McpModule.__new__(mcp_mod.McpModule)
    monkeypatch.setattr(mcp_mod, "_current_module", mod)
    mod._last_start_failure = None
    mod.tunnel = None
    assert mcp_mod.mcp_trouble() == ""

    mod._last_start_failure = ("localhost", 18765, OSError(errno.EADDRINUSE, "Address already in use"))
    assert mcp_mod.mcp_trouble() == "MCP server is off: port 18765 is in use"

    mod._last_start_failure = ("localhost", 18765, OSError(errno.EACCES, "Permission denied"))
    assert mcp_mod.mcp_trouble() == "MCP server failed to start"


def test_mcp_trouble_tunnel_failed_uses_status_first_line(monkeypatch):
    import plugin.mcp_server as mcp_mod
    from plugin.mcp_server.tunnel import TunnelManager

    mgr = TunnelManager()
    monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)
    monkeypatch.setattr("plugin.mcp_server.tunnel.binary_available", lambda _p: "bore binary not found on PATH")
    assert mgr.start(18765, "bore") is False

    mod = mcp_mod.McpModule.__new__(mcp_mod.McpModule)
    monkeypatch.setattr(mcp_mod, "_current_module", mod)
    monkeypatch.setattr(
        mcp_mod,
        "get_config",
        lambda k: {"mcp.tunnel_provider": "bore", "mcp.tunnel_enabled": True}.get(k),
    )
    mod._last_start_failure = None
    mod.tunnel = mgr
    text = mcp_mod.mcp_trouble()
    assert text.startswith("Public tunnel via Bore failed:")
    mgr.stop()
    assert mcp_mod.mcp_trouble() == ""


def test_failed_start_emits_server_failed_once_outside_lock(monkeypatch):
    import plugin.mcp_server as mcp_mod

    boom = OSError(errno.EADDRINUSE, "Address already in use")
    mod, _cfg, _created, _dialogs = _module_with_listener(
        monkeypatch,
        None,
        {"mcp_enabled": True, "mcp_port": 18765, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
        fail_start=boom,
    )
    seen: list[tuple[str, bool]] = []

    def _on_emit(event: str, **_kwargs):
        acquired = mcp_mod._srv_lock.acquire(blocking=False)
        if acquired:
            mcp_mod._srv_lock.release()
        seen.append((event, acquired))

    mod._services.events.emit.side_effect = _on_emit
    assert mod._start_server(mod._services) is False
    assert seen == [("http:server_failed", True)]
    assert mcp_mod.mcp_trouble() == "MCP server is off: port 18765 is in use"


def test_good_start_does_not_emit_server_failed(monkeypatch):
    import plugin.mcp_server as mcp_mod

    mod, _cfg, _created, _dialogs = _module_with_listener(
        monkeypatch,
        None,
        {"mcp_enabled": True, "mcp_port": 18765, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
    )
    emitted: list[str] = []
    mod._services.events.emit.side_effect = lambda event, **_kwargs: emitted.append(event)
    assert mod._start_server(mod._services) is True
    assert "http:server_failed" not in emitted
    assert mcp_mod.mcp_trouble() == ""


def test_mcp_disable_clears_start_failure(monkeypatch):
    import plugin.mcp_server as mcp_mod

    boom = OSError(errno.EADDRINUSE, "Address already in use")
    mod, cfg, _created, _dialogs = _module_with_listener(
        monkeypatch,
        None,
        {"mcp_enabled": True, "mcp_port": 18765, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": False},
        fail_start=boom,
    )
    assert mod._start_server(mod._services) is False
    assert mcp_mod.mcp_trouble() == "MCP server is off: port 18765 is in use"
    cfg.values["mcp_enabled"] = False
    mod._on_config_changed(key="mcp.mcp_enabled", value=False)
    assert mcp_mod.mcp_trouble() == ""


def test_on_config_changed_enable_syncs_tunnel_once(monkeypatch):
    mod, _cfg, _created, _dialogs = _module_with_listener(
        monkeypatch,
        None,
        {"mcp_enabled": True, "mcp_port": 18765, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": True},
    )
    sync_calls = 0

    def _count_sync():
        nonlocal sync_calls
        sync_calls += 1

    monkeypatch.setattr(mod, "_sync_tunnel", _count_sync)
    mod._on_config_changed(key="mcp.mcp_enabled", value=True)
    assert sync_calls == 1


def test_on_config_changed_failed_enable_still_syncs_tunnel_to_stop(monkeypatch):
    mod, _cfg, _created, _dialogs = _module_with_listener(
        monkeypatch,
        None,
        {"mcp_enabled": True, "mcp_port": 18765, "host": "127.0.0.1", "use_ssl": False, "tunnel_enabled": True},
        fail_start=OSError(errno.EADDRINUSE, "Address already in use"),
    )
    sync_calls = 0

    def _count_sync():
        nonlocal sync_calls
        sync_calls += 1

    monkeypatch.setattr(mod, "_sync_tunnel", _count_sync)
    mod._on_config_changed(key="mcp.mcp_enabled", value=True)
    assert sync_calls == 1


def test_format_bind_failure_translates_guidance_and_bind_line(monkeypatch):
    import plugin.mcp_server as mcp_mod

    monkeypatch.setattr(mcp_mod, "_", lambda s: f"TR:{s}")
    exc = OSError(errno.EADDRINUSE, "Address already in use")
    msg = mcp_mod.format_bind_failure("127.0.0.1", 18765, exc)
    assert f"TR:Could not bind 127.0.0.1:18765 — {type(exc).__name__}: {exc}" in msg
    assert f"TR:{mcp_mod.PORT_IN_USE_GUIDANCE}" in msg
