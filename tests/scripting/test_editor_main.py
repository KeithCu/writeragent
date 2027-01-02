# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for editor child lifecycle, reader loop, and WSGI static server."""

from __future__ import annotations

import builtins
import io
import queue
import struct
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest

from plugin.scripting.editor_ipc import PARENT_TO_CHILD_TYPES, write_message
from plugin.scripting.venv import editor_main as em


def _reset_state() -> None:
    em.session = em.EditorSession()
    while True:
        try:
            em._ui_queue.get_nowait()
        except queue.Empty:
            break


def test_reader_eof_before_gui_loop_skips_destroy_and_claim():
    _reset_state()
    mock_window = MagicMock()
    em.session.window = mock_window
    em.session.gui_loop_entered = False
    em._pipe_reader_loop(io.BytesIO())
    mock_window.destroy.assert_not_called()
    assert em.session.shutting_down is True
    assert em.session.claim_gui_loop() is False
    mock_window.destroy.assert_not_called()


def test_reader_eof_after_claim_destroys_the_window():
    _reset_state()
    mock_window = MagicMock()
    em.session.window = mock_window
    assert em.session.claim_gui_loop() is True
    em._pipe_reader_loop(io.BytesIO())
    mock_window.destroy.assert_called_once()


def test_reader_queues_parent_types_and_drops_unknown():
    _reset_state()
    for name in PARENT_TO_CHILD_TYPES:
        if name == "load":
            continue
        _reset_state()
        buf = io.BytesIO()
        write_message(buf, {"type": name})
        buf.seek(0)
        em._pipe_reader_loop(buf)
        items = []
        while True:
            try:
                items.append(em._ui_queue.get_nowait())
            except queue.Empty:
                break
        assert len(items) == 1
        assert items[0]["type"] == name

    # One buffer with {"type": "validate_result"} followed by {"type": "saved"}
    _reset_state()
    buf = io.BytesIO()
    write_message(buf, {"type": "validate_result"})
    write_message(buf, {"type": "saved"})
    buf.seek(0)
    em._pipe_reader_loop(buf)
    items = []
    while True:
        try:
            items.append(em._ui_queue.get_nowait())
        except queue.Empty:
            break
    assert len(items) == 1
    assert items[0]["type"] == "saved"
    assert em.session.shutting_down is True

    # Buffer with {"type": "closed"} followed by {"type": "saved"}
    _reset_state()
    buf = io.BytesIO()
    write_message(buf, {"type": "closed"})
    write_message(buf, {"type": "saved"})
    buf.seek(0)
    em._pipe_reader_loop(buf)
    items = []
    while True:
        try:
            items.append(em._ui_queue.get_nowait())
        except queue.Empty:
            break
    assert len(items) == 0


def test_reader_load_publishes_identity_and_clears_closed():
    _reset_state()
    em.session.closed_for = "old"
    em.session.session_id = "old"

    buf = io.BytesIO()
    write_message(buf, {
        "type": "load",
        "session_id": "s9",
        "mode": "calc_cell",
        "target": {"cell_address": "C3"},
    })
    buf.seek(0)
    em._pipe_reader_loop(buf)

    items = []
    while True:
        try:
            items.append(em._ui_queue.get_nowait())
        except queue.Empty:
            break

    assert len(items) == 1
    assert items[0]["type"] == "load"
    assert em.session.session_id == "s9"
    assert em.session.mode == "calc_cell"
    assert em.session.target["cell_address"] == "C3"
    assert em.session.closed_for is None


def test_closed_between_load_steps_is_not_sent_twice():
    _reset_state()
    em.session.session_id = "old"
    em.session.closed_for = "old"
    frames: list[dict[str, Any] | None] = []
    real_lock = em.session.lock

    class _HookLock:
        def __init__(self) -> None:
            self._fired = False

        def __enter__(self) -> None:
            real_lock.acquire()

        def __exit__(self, *_exc: object) -> None:
            real_lock.release()
            if not self._fired:
                self._fired = True
                frames.append(em.session.closed())

    hook_lock = _HookLock()
    em.session.lock = hook_lock  # type: ignore[assignment]
    try:
        em.session.load({"session_id": "new", "mode": "calc_cell", "target": {"cell_address": "B2"}})
        frames.append(em.session.closed())
    finally:
        _reset_state()

    assert hook_lock._fired is True
    assert len(frames) == 2
    sent_ids = [frame["session_id"] for frame in frames if frame is not None]
    assert sent_ids == ["new"]


def test_reader_bad_pickle_finishes_and_destroys_only_after_claim():
    _reset_state()
    bad_bytes = struct.pack("!I", 8) + b"notpickl"

    mock_window = MagicMock()
    em.session.window = mock_window
    em.session.gui_loop_entered = False
    em._pipe_reader_loop(io.BytesIO(bad_bytes))
    mock_window.destroy.assert_not_called()
    assert em.session.claim_gui_loop() is False

    _reset_state()
    mock_window2 = MagicMock()
    em.session.window = mock_window2
    assert em.session.claim_gui_loop() is True
    em._pipe_reader_loop(io.BytesIO(bad_bytes))
    mock_window2.destroy.assert_called_once()
    assert em.session.shutting_down is True


def test_wsgi_index_200_missing_404_and_read_500(tmp_path, monkeypatch):
    _reset_state()
    index_file = tmp_path / "index.html"
    index_file.write_bytes(b"hi")
    monkeypatch.setenv("WRITERAGENT_EDITOR_ASSETS", str(tmp_path))

    recorded: dict[str, str | dict[str, str]] = {}

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        recorded["status"] = status
        recorded["headers"] = dict(headers)

    # PATH_INFO / -> 200 OK, body [b"hi"], Content-Type text/html*
    body = em.wsgi_app({"PATH_INFO": "/"}, start_response)
    assert recorded["status"] == "200 OK"
    assert body == [b"hi"]
    headers = recorded["headers"]
    assert isinstance(headers, dict)
    assert headers["Content-Type"].startswith("text/html")

    # PATH_INFO /nope -> 404 Not Found, body [b"Not Found"]
    recorded.clear()
    body = em.wsgi_app({"PATH_INFO": "/nope"}, start_response)
    assert recorded["status"] == "404 Not Found"
    assert body == [b"Not Found"]

    # Patch builtins.open so index.html rb open raises OSError("disk")
    orig_open = builtins.open

    def fake_open(file, mode="r", *args, **kwargs):
        if str(file) == str(index_file) and "rb" in mode:
            raise OSError("disk")
        return orig_open(file, mode, *args, **kwargs)

    recorded.clear()
    monkeypatch.setattr(builtins, "open", fake_open)
    body = em.wsgi_app({"PATH_INFO": "/"}, start_response)
    status = recorded["status"]
    assert isinstance(status, str)
    assert status.startswith("500")
    assert b"disk" in b"".join(body)


def test_main_fails_fast_when_monaco_loader_is_missing(tmp_path, monkeypatch, capsys):
    (tmp_path / "index.html").write_text("x", encoding="utf-8")
    monkeypatch.setenv("WRITERAGENT_EDITOR_ASSETS", str(tmp_path))
    monkeypatch.setenv("WRITERAGENT_EDITOR_BACKEND", "monaco")
    monkeypatch.setattr(em, "_ROCHER_ROOT", "")
    # Keep main() from claiming the real stdout fd when pytest runs with -s.
    monkeypatch.setattr(em, "claim_ipc_channel", lambda: io.BytesIO())
    with pytest.raises(SystemExit) as exc_info:
        em.main()
    assert exc_info.value.code == 1
    assert "Monaco assets not found" in capsys.readouterr().err


def test_wsgi_traversal_and_vs_root_are_404(tmp_path, monkeypatch):
    _reset_state()
    rocher_dir = tmp_path / "rocher"
    rocher_dir.mkdir()
    (rocher_dir / "loader.js").write_text("loader", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")

    monkeypatch.setattr(em, "_ROCHER_ROOT", str(rocher_dir))

    recorded: dict[str, str | dict[str, str]] = {}

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        recorded["status"] = status
        recorded["headers"] = dict(headers)

    body = em.wsgi_app({"PATH_INFO": "/vs/../../secret.txt"}, start_response)
    assert recorded["status"] == "404 Not Found"
    assert body == [b"Not Found"]

    recorded.clear()
    body = em.wsgi_app({"PATH_INFO": "/vs/"}, start_response)
    assert recorded["status"] == "404 Not Found"
    assert body == [b"Not Found"]


def test_wsgi_editor_config_output_per_env(monkeypatch):
    _reset_state()

    def call_config(env_val: str | None) -> tuple[str, dict[str, str], bytes]:
        if env_val is None:
            monkeypatch.delenv("WRITERAGENT_EDITOR_BACKEND", raising=False)
        else:
            monkeypatch.setenv("WRITERAGENT_EDITOR_BACKEND", env_val)
        recorded: dict[str, Any] = {}

        def start_response(status: str, headers: list[tuple[str, str]]) -> None:
            recorded["status"] = status
            recorded["headers"] = dict(headers)

        body = b"".join(em.wsgi_app({"PATH_INFO": "/editor_config.js"}, start_response))
        return recorded["status"], recorded["headers"], body

    # Default / unset -> codemirror
    status, headers, body = call_config(None)
    assert status == "200 OK"
    assert headers["Content-Type"] == "application/javascript"
    assert b'window.WA_EDITOR_BACKEND = "codemirror";' in body

    # monaco -> monaco
    status, headers, body = call_config("monaco")
    assert status == "200 OK"
    assert headers["Content-Type"] == "application/javascript"
    assert b'window.WA_EDITOR_BACKEND = "monaco";' in body

    # codemirror -> codemirror
    status, headers, body = call_config("codemirror")
    assert status == "200 OK"
    assert headers["Content-Type"] == "application/javascript"
    assert b'window.WA_EDITOR_BACKEND = "codemirror";' in body

    # Garbage -> codemirror
    status, headers, body = call_config("sublime_text")
    assert status == "200 OK"
    assert b'window.WA_EDITOR_BACKEND = "codemirror";' in body


def test_static_asset_path_serves_cm6_files(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    cm6_dir = assets / "cm6"
    cm6_dir.mkdir()
    (assets / "backend_cm6.js").write_text("// cm6", encoding="utf-8")
    (cm6_dir / "cm6.bundle.js").write_text("// bundle", encoding="utf-8")

    served_backend = em.static_asset_path("/backend_cm6.js", str(assets), "")
    assert served_backend == str(assets / "backend_cm6.js")

    served_bundle = em.static_asset_path("/cm6/cm6.bundle.js", str(assets), "")
    assert served_bundle == str(cm6_dir / "cm6.bundle.js")


def test_main_codemirror_backend_does_not_fatal_on_missing_rocher(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text("x", encoding="utf-8")
    (assets / "backend_cm6.js").write_text("x", encoding="utf-8")
    cm6_dir = assets / "cm6"
    cm6_dir.mkdir()
    (cm6_dir / "cm6.bundle.js").write_text("x", encoding="utf-8")

    monkeypatch.setenv("WRITERAGENT_EDITOR_ASSETS", str(assets))
    monkeypatch.setenv("WRITERAGENT_EDITOR_BACKEND", "codemirror")
    monkeypatch.setattr(em, "_ROCHER_ROOT", "")
    monkeypatch.setattr(em, "claim_ipc_channel", lambda: io.BytesIO())

    mock_webview = MagicMock()
    mock_webview.create_window.return_value = MagicMock()
    mock_webview.start.side_effect = lambda **kw: None
    monkeypatch.setitem(sys.modules, "webview", mock_webview)

    # Should not raise SystemExit on missing rocher
    em.main()
    mock_webview.create_window.assert_called_once()


def test_main_default_backend_does_not_need_rocher(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text("x", encoding="utf-8")
    (assets / "backend_cm6.js").write_text("x", encoding="utf-8")
    cm6_dir = assets / "cm6"
    cm6_dir.mkdir()
    (cm6_dir / "cm6.bundle.js").write_text("x", encoding="utf-8")

    monkeypatch.setenv("WRITERAGENT_EDITOR_ASSETS", str(assets))
    monkeypatch.delenv("WRITERAGENT_EDITOR_BACKEND", raising=False)
    monkeypatch.setattr(em, "_ROCHER_ROOT", "")
    monkeypatch.setattr(em, "claim_ipc_channel", lambda: io.BytesIO())

    mock_webview = MagicMock()
    mock_webview.create_window.return_value = MagicMock()
    mock_webview.start.side_effect = lambda **kw: None
    monkeypatch.setitem(sys.modules, "webview", mock_webview)

    em.main()
    mock_webview.create_window.assert_called_once()


def test_main_codemirror_backend_fatals_when_cm6_assets_missing(tmp_path, monkeypatch, capsys):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text("x", encoding="utf-8")
    # Missing backend_cm6.js and cm6.bundle.js

    monkeypatch.setenv("WRITERAGENT_EDITOR_ASSETS", str(assets))
    monkeypatch.setenv("WRITERAGENT_EDITOR_BACKEND", "codemirror")
    monkeypatch.setattr(em, "claim_ipc_channel", lambda: io.BytesIO())

    with pytest.raises(SystemExit) as exc_info:
        em.main()
    assert exc_info.value.code == 1
    assert "CodeMirror" in capsys.readouterr().err


def test_poll_messages_load_restores_shows_and_focuses_window():
    _reset_state()
    api = em.EditorApi()
    mock_window = MagicMock()
    mock_window.on_top = False
    em.session.window = mock_window

    em._ui_queue.put({"type": "load", "title": "Editor Window"})
    batch = api.poll_messages()

    assert len(batch) == 1
    assert batch[0]["type"] == "load"
    assert mock_window.title == "Editor Window"
    mock_window.restore.assert_called_once()
    mock_window.show.assert_called_once()
    mock_window.focus.assert_called_once()
    assert mock_window.on_top is False


def test_poll_messages_load_handles_missing_window_methods():
    _reset_state()
    api = em.EditorApi()

    class BareWindow:
        def __init__(self):
            self.title = ""
            self.shown = False

        def show(self):
            self.shown = True

    bare = BareWindow()
    em.session.window = bare

    em._ui_queue.put({"type": "load", "title": "Bare Window"})
    batch = api.poll_messages()

    assert len(batch) == 1
    assert bare.title == "Bare Window"
    assert bare.shown is True


def test_save_script_sends_requested_flag(monkeypatch):
    _reset_state()
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(em, "_write_parent", lambda msg, **_kw: written.append(dict(msg)))
    api = em.EditorApi()

    api.save_script("MyScript", "x = 1", "user", True, "", 7)
    api.save_script("MyScript", "x = 2")
    api.delete_script("MyScript", "user", "", 8)

    assert written == [
        {"type": "save_script", "name": "MyScript", "code": "x = 1", "origin": "user", "requested": True, "request": 7},
        {"type": "save_script", "name": "MyScript", "code": "x = 2", "origin": "user", "requested": False, "request": None},
        {"type": "delete_script", "name": "MyScript", "origin": "user", "request": 8},
    ]


def test_notify_stop_run_writes_stamped_stop_run(monkeypatch):
    _reset_state()
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(em, "write_message", lambda _stream, msg: written.append(dict(msg)))
    api = em.EditorApi()

    api.notify_stop_run("sid-42", "run_script", {"resource": "run_script"})

    assert written == [
        {
            "type": "stop_run",
            "session_id": "sid-42",
            "mode": "run_script",
            "target": {"resource": "run_script"},
        }
    ]


def test_reader_flush_replies_flushed_and_does_not_queue(monkeypatch):
    _reset_state()
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(em, "write_message", lambda _stream, msg: written.append(dict(msg)))

    buf = io.BytesIO()
    write_message(buf, {"type": "load", "session_id": "b", "mode": "calc_cell", "target": {"cell_address": "B2"}})
    write_message(buf, {"type": "flush", "session_id": "b", "seq": 7})
    buf.seek(0)
    em._pipe_reader_loop(buf)

    items = []
    while True:
        try:
            items.append(em._ui_queue.get_nowait())
        except queue.Empty:
            break
    assert [(msg["type"], msg.get("seq"), msg.get("session_id")) for msg in written] == [("flushed", 7, "b")]
    assert [item["type"] for item in items] == ["load"]


def test_notify_dirty_keeps_child_session_after_later_load(monkeypatch):
    _reset_state()
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(em, "write_message", lambda _stream, msg: written.append(dict(msg)))
    api = em.EditorApi()

    buf = io.BytesIO()
    write_message(buf, {"type": "load", "session_id": "b", "mode": "calc_cell", "target": {"cell_address": "B2"}})
    buf.seek(0)
    em._pipe_reader_loop(buf)

    api.notify_dirty(False, "a", "calc_cell", {"cell_address": "A1"})

    assert written[0]["type"] == "dirty"
    assert written[0]["session_id"] == "a"
    assert em.session.session_id == "b"


def test_notify_cancel_ignores_stale_session_and_closes_current(monkeypatch):
    _reset_state()
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(em, "write_message", lambda _stream, msg: written.append(dict(msg)))
    api = em.EditorApi()
    mock_window = MagicMock()
    em.session.window = mock_window

    buf = io.BytesIO()
    write_message(buf, {"type": "load", "session_id": "b", "mode": "run_script", "target": {"script_name": "n"}})
    buf.seek(0)
    em._pipe_reader_loop(buf)

    api.notify_cancel("a")
    assert written == []
    mock_window.hide.assert_not_called()

    api.notify_cancel("b")
    assert written[0]["type"] == "closed"
    assert written[0]["session_id"] == "b"
    mock_window.hide.assert_called()

    _reset_state()
    written.clear()
    mock_window.reset_mock()
    em.session.window = mock_window
    em.session.load({"session_id": "b", "mode": "calc_cell", "target": {"cell_address": "B2"}})
    real_closed = em.session.closed

    def closed_after_load(expected_id: str = "") -> dict[str, Any] | None:
        em.session.load({"session_id": "c", "mode": "calc_cell", "target": {"cell_address": "C3"}})
        return real_closed(expected_id)

    em.session.closed = closed_after_load  # type: ignore[method-assign]
    api.notify_cancel("b")
    assert written == []
    mock_window.hide.assert_not_called()
    assert em.session.session_id == "c"


def test_notify_dirty_drops_out_of_order_seq(monkeypatch):
    _reset_state()
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(em, "write_message", lambda _stream, msg: written.append(dict(msg)))
    api = em.EditorApi()

    api.notify_dirty(True, "s1", "run_script", {"script_name": "a"}, seq=2)
    api.notify_dirty(False, "s1", "run_script", {"script_name": "a"}, seq=1)
    api.notify_dirty(False, "s1", "run_script", {"script_name": "a"}, seq=2)
    api.notify_dirty(False, "s1", "run_script", {"script_name": "a"}, seq=3)

    assert [m["dirty"] for m in written] == [True, False]


def test_notify_save_forwards_request_id(monkeypatch):
    _reset_state()
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(em, "write_message", lambda _stream, msg: written.append(dict(msg)))
    api = em.EditorApi()

    api.notify_save("x = 1", False, "", "cell_save", "s1", "calc_cell", {"cell_address": "A1"}, None, 7)
    api.notify_save_script("x = 2", "s2", "run_script", {"script_name": ""}, "", 8)
    api.notify_save("x = 3", False, "", "cell_save", "s1", "calc_cell", {"cell_address": "A1"})

    assert written[0]["request"] == 7
    assert "script_name" not in written[0]
    assert written[1]["request"] == 8
    assert "request" not in written[2]
