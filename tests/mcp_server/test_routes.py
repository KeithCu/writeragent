# WriterAgent - HTTP route registry tests
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Route table reads stay consistent while register/unregister mutates it."""

from __future__ import annotations

import os
import threading

import pytest

from plugin.mcp_server.routes import HttpRouteRegistry

_SAMPLE_ROUTES = (
    ("POST", "/mcp"),
    ("GET", "/mcp"),
    ("DELETE", "/mcp"),
    ("POST", "/sse"),
    ("POST", "/messages"),
    ("GET", "/sse"),
    ("GET", "/debug"),
    ("POST", "/debug"),
)


def _handler(body, headers, query):
    del body, headers, query
    return (200, {})


def test_list_routes_snapshot_ignores_later_adds() -> None:
    registry = HttpRouteRegistry()
    registry.add("GET", "/health", _handler)
    snapshot = registry.list_routes()
    registry.add("GET", "/", _handler)
    assert snapshot == [("GET", "/health")]
    assert ("GET", "/") in registry.list_routes()


def test_list_routes_waits_for_the_whole_register_batch() -> None:
    """A reader blocked on the batch lock must see every route added inside it."""
    registry = HttpRouteRegistry()
    started = threading.Event()
    result: dict[str, list[tuple[str, str]]] = {}

    def reader() -> None:
        started.set()
        result["routes"] = registry.list_routes()

    worker = threading.Thread(target=reader)
    try:
        with registry.lock:
            registry.add("GET", "/health", _handler)
            worker.start()
            assert started.wait(2)
            # started fires just before list_routes. With the lock held, the
            # reader cannot finish until this batch releases.
            worker.join(0.2)
            assert worker.is_alive()
            for method, path in _SAMPLE_ROUTES:
                registry.add(method, path, _handler)
    finally:
        worker.join(2)
    assert not worker.is_alive()
    assert set(result["routes"]) == {("GET", "/health"), *_SAMPLE_ROUTES}


def test_concurrent_get_during_toggle_does_not_raise() -> None:
    """GET / lists routes while toggle registers and unregisters the MCP set."""
    registry = HttpRouteRegistry()
    registry.add("GET", "/health", _handler)
    registry.add("GET", "/", _handler)
    base = {("GET", "/health"), ("GET", "/")}
    full = base | set(_SAMPLE_ROUTES)
    stop = threading.Event()
    errors: list[BaseException] = []
    partial: list[set[tuple[str, str]]] = []

    def reader() -> None:
        while not stop.is_set():
            try:
                snapshot = set(registry.list_routes())
                route = registry.match("GET", "/")
            except BaseException as exc:
                errors.append(exc)
                return
            if snapshot != base and snapshot != full:
                partial.append(snapshot)
                return
            if route is None:
                errors.append(RuntimeError("GET / missing during toggle"))
                return

    worker = threading.Thread(target=reader)
    worker.start()
    try:
        for _unused in range(40):
            with registry.lock:
                for method, path in _SAMPLE_ROUTES:
                    registry.add(method, path, _handler)
            with registry.lock:
                for method, path in _SAMPLE_ROUTES:
                    registry.remove(method, path)
    finally:
        stop.set()
        worker.join(2)
    assert not worker.is_alive()
    assert errors == []
    assert partial == []
    assert set(registry.list_routes()) == base


def test_mcp_module_toggle_keeps_route_snapshots_consistent(monkeypatch) -> None:
    """Register/unregister on McpModule is one locked batch, same as GET / sees."""
    from unittest.mock import MagicMock

    from plugin.mcp_server import McpModule

    services = MagicMock()
    services.config.proxy_for.return_value = {
        "mcp_enabled": False,
        "mcp_port": 18765,
        "host": "127.0.0.1",
        "use_ssl": False,
    }
    monkeypatch.setattr("plugin.mcp_server.reload_cors_policy_from_config", lambda *_a, **_k: None)

    mod = McpModule()
    mod.name = "mcp"
    try:
        mod.initialize(services)
        base = set(mod._registry.list_routes())
        mod._register_mcp_routes(services)
        full = set(mod._registry.list_routes())
        assert ("POST", "/mcp") in full
        assert ("GET", "/") in full

        stop = threading.Event()
        errors: list[BaseException] = []
        partial: list[set[tuple[str, str]]] = []

        def reader() -> None:
            while not stop.is_set():
                try:
                    snapshot = set(mod._registry.list_routes())
                except BaseException as exc:
                    errors.append(exc)
                    return
                if snapshot != base and snapshot != full:
                    partial.append(snapshot)
                    return

        worker = threading.Thread(target=reader)
        worker.start()
        try:
            for _unused in range(20):
                mod._unregister_mcp_routes()
                mod._register_mcp_routes(services)
        finally:
            stop.set()
            worker.join(2)
        assert not worker.is_alive()
        assert errors == []
        assert partial == []
        assert set(mod._registry.list_routes()) == full
    finally:
        try:
            mod.shutdown()
        except Exception:
            pass


def test_register_mcp_routes_watches_open_document_types(monkeypatch):
    from unittest.mock import MagicMock

    import plugin.mcp_server.mcp_session as mcp_session
    from plugin.mcp_server import McpModule

    services = MagicMock()
    monkeypatch.setattr("plugin.mcp_server.get_config", lambda key: {
        "mcp.mcp_enabled": False,
        "mcp.mcp_port": 18765,
        "mcp.host": "127.0.0.1",
        "mcp.use_ssl": False,
        "mcp.tunnel_enabled": False,
    }.get(key))
    monkeypatch.setattr("plugin.mcp_server.reload_cors_policy_from_config", lambda *_a, **_k: None)

    mod = McpModule()
    mod.name = "mcp"
    try:
        mod.initialize(services)
        mod._register_mcp_routes(services)
        services.document.watch_open_doc_types.assert_called_once_with(mcp_session.record_open_doc_types)
    finally:
        try:
            mod.shutdown()
        except Exception:
            pass


def test_get_debug_route_reads_client_address(monkeypatch):
    """GET /debug is the raw handler: a non-loopback peer is refused from client_address."""
    import json
    from unittest.mock import MagicMock

    import plugin.mcp_server as mcp_mod
    from plugin.mcp_server import McpModule
    from tests.mcp_server.conftest import MockHandler

    assert ("GET", "/debug", "handle_debug_info") in mcp_mod.MCP_ROUTE_TABLE

    monkeypatch.setattr("plugin.mcp_server.mcp_protocol.secrets.token_urlsafe", lambda _n: "known-token")
    monkeypatch.setattr("plugin.mcp_server.reload_cors_policy_from_config", lambda *_a, **_k: None)
    monkeypatch.setattr("plugin.mcp_server.get_config", lambda key: {
        "mcp.mcp_enabled": False,
        "mcp.mcp_port": 18765,
        "mcp.host": "127.0.0.1",
        "mcp.use_ssl": False,
        "mcp.tunnel_enabled": False,
    }.get(key))

    services = MagicMock()
    mod = McpModule()
    mod.name = "mcp"
    try:
        mod.initialize(services)
        mod._register_mcp_routes(services)
        route = mod._registry.match("GET", "/debug")
        assert route is not None

        remote = MockHandler({"X-WriterAgent-Debug-Token": "known-token"})
        remote.client_address = ("10.1.2.3", 9)
        route.handler(remote)
        assert remote.sent_responses == [403]

        local = MockHandler({"X-WriterAgent-Debug-Token": "known-token"})
        local.client_address = ("127.0.0.1", 9)
        route.handler(local)
        assert local.sent_responses == [200]
        assert json.loads(local.wfile.getvalue().decode("utf-8"))["debug"] is True
    finally:
        try:
            mod.shutdown()
        except Exception:
            pass


def test_write_debug_token_file_writes_token(tmp_path, monkeypatch):
    """The token file receives the token on every platform, including Windows."""
    from plugin.framework.queue_executor import MainThread, Policy
    import plugin.mcp_server as mcp_mod

    monkeypatch.setattr(MainThread, "_policy", Policy.production)

    path = tmp_path / "writeragent_mcp_debug_token"
    monkeypatch.setattr(mcp_mod, "_debug_token_path", lambda: str(path))
    mcp_mod._write_debug_token_file("fresh-token")
    assert path.read_text(encoding="utf-8") == "fresh-token"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes and O_NOFOLLOW")
def test_write_debug_token_file_tightens_mode_and_refuses_symlink(tmp_path, monkeypatch):
    """An existing 0644 token file becomes 0600, and a symlink is not followed."""
    import stat

    from plugin.framework.queue_executor import MainThread, Policy
    import plugin.mcp_server as mcp_mod

    monkeypatch.setattr(MainThread, "_policy", Policy.production)

    path = tmp_path / "writeragent_mcp_debug_token"
    path.write_text("old", encoding="utf-8")
    path.chmod(0o644)
    monkeypatch.setattr(mcp_mod, "_debug_token_path", lambda: str(path))
    mcp_mod._write_debug_token_file("fresh-token")
    assert path.read_text(encoding="utf-8") == "fresh-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    sink = tmp_path / "sink"
    sink.write_text("keep", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(sink)
    monkeypatch.setattr(mcp_mod, "_debug_token_path", lambda: str(link))
    mcp_mod._write_debug_token_file("leaked")
    assert sink.read_text(encoding="utf-8") == "keep"
    assert link.is_symlink()
