# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Monaco editor host (spawn, bridge, session launch)."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.async_drain_guard import drain_owner_scope
from plugin.framework.managed_subprocess import _instances, _unregister_instance
from plugin.framework.queue_executor import MainThread, Policy
from plugin.framework.send_cancellation import SendCancelled
from plugin.scripting import editor_host as launch_mod
from plugin.scripting.document_scripts import SCRIPT_PICKER_MESSAGE_TYPES
from plugin.scripting.editor_host import PersistentEditor
from plugin.scripting.editor_ipc import CHILD_TO_PARENT_TYPES


@pytest.fixture(autouse=True)
def _clear_failed_web_editor_start() -> Iterator[None]:
    launch_mod.clear_web_editor_start_failed()
    yield
    launch_mod.clear_web_editor_start_failed()


def test_editor_save_timeout_clears_the_token_and_reports():
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = TimeoutError()
    state = launch_mod.EditorSessionState(session_id="s1", mode="calc_cell", target={"cell": "A1"})
    state.pending_load = {"code": "y = 2"}
    state.pending_on_save = MagicMock()
    state.pending_on_closed = MagicMock()
    pe.register_session(state)
    sent: list[dict] = []

    def _send(message, *, session=None):
        sent.append(message)

    pe.send = _send  # type: ignore[method-assign]
    with patch("plugin.scripting.editor_host.python_exec_timeout", return_value=30):
        pe._dispatch_incoming({"type": "save", "code": "x = 1", "session_id": "s1"})
    assert pe._save_tokens == {}
    assert state.pending_load is None
    assert state.pending_on_save is None
    assert state.pending_on_closed is None
    assert sent and "timed out" in sent[0]["message"]
    assert pe.executor.call.call_args.kwargs["timeout"] == 35.0
    assert pe.executor.call.call_args.kwargs["bound_scope"] is None


def test_editor_script_picker_uses_marshal_timeout():
    """A hung script picker must use the same UI deadline as save and close."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = TimeoutError()
    sent: list[dict] = []

    def _send(message, *, session=None):
        sent.append(message)

    pe.send = _send  # type: ignore[method-assign]
    with patch("plugin.scripting.editor_host.python_exec_timeout", return_value=30):
        pe._dispatch_incoming({"type": "request_scripts"})
    assert pe.executor.call.call_args.kwargs["timeout"] == 35.0
    assert pe.executor.call.call_args.kwargs["bound_scope"] is None
    assert sent and "timed out" in sent[0]["message"]


def test_editor_script_picker_exception_sends_error_frame():
    """A picker failure must be an error frame, not a dead reader."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []

    def _send(message, *, session=None):
        sent.append(dict(message))

    pe.send = _send  # type: ignore[method-assign]
    with patch(
        "plugin.scripting.editor_host.handle_editor_script_message",
        side_effect=ValueError("payload exceeds 16MB"),
    ):
        pe._dispatch_incoming({"type": "request_scripts"})
    assert sent and sent[0]["type"] == "error"
    assert "payload exceeds 16MB" in sent[0]["message"]
    assert "ValueError" in sent[0]["traceback"]


def test_editor_script_picker_error_send_failure_stays_in_dispatch():
    """If the error frame itself cannot be sent, the reader must still survive."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()

    def _send(message, *, session=None):
        raise ValueError("payload exceeds 16MB")

    pe.send = _send  # type: ignore[method-assign]
    with patch(
        "plugin.scripting.editor_host.handle_editor_script_message",
        side_effect=RuntimeError("document disposed"),
    ):
        pe._dispatch_incoming({"type": "request_scripts"})
    assert pe.executor.call.called


def test_editor_save_exception_sends_error_frame():
    """A save failure must still be reported when the error frame can be sent."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    state = launch_mod.EditorSessionState(
        session_id="s1",
        mode="calc_cell",
        target={"cell": "A1"},
        on_save=MagicMock(side_effect=RuntimeError("document disposed")),
    )
    pending_load = {"code": "y = 2"}
    pending_on_save = MagicMock()
    pending_on_closed = MagicMock()
    state.pending_load = pending_load
    state.pending_on_save = pending_on_save
    state.pending_on_closed = pending_on_closed
    pe.register_session(state)
    sent: list[dict] = []

    def _send(message, *, session=None):
        sent.append(dict(message))

    pe.send = _send  # type: ignore[method-assign]
    pe._dispatch_incoming({"type": "save", "code": "x = 1", "session_id": "s1"})
    assert sent and sent[0]["type"] == "error"
    assert "document disposed" in sent[0]["message"]
    assert "RuntimeError" in sent[0]["traceback"]
    assert state.pending_load is None
    assert state.pending_on_save is None
    assert state.pending_on_closed is None


def test_editor_save_error_send_failure_stays_in_dispatch():
    """A failed save error frame must not escape and tear down the reader."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    pe.register_session(
        launch_mod.EditorSessionState(
            session_id="s1",
            mode="calc_cell",
            target={"cell": "A1"},
            on_save=MagicMock(side_effect=RuntimeError("document disposed")),
        )
    )

    def _send(message, *, session=None):
        raise ValueError("payload exceeds 16MB")

    pe.send = _send  # type: ignore[method-assign]
    pe._dispatch_incoming({"type": "save", "code": "x = 1", "session_id": "s1"})
    assert pe.executor.call.called


def test_editor_script_picker_timeout_send_failure_stays_in_dispatch():
    """If the timeout error frame fails to send, do not raise out of dispatch."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = TimeoutError()

    def _send(message, *, session=None):
        raise BrokenPipeError("pipe closed")

    pe.send = _send  # type: ignore[method-assign]
    pe._dispatch_incoming({"type": "request_scripts"})


def test_editor_save_timeout_send_failure_stays_in_dispatch():
    """If the save timeout frame fails to send, do not raise out of dispatch."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = TimeoutError()
    pe.register_session(
        launch_mod.EditorSessionState(
            session_id="s1",
            mode="calc_cell",
            target={"cell": "A1"},
            on_save=MagicMock(),
        )
    )

    def _send(message, *, session=None):
        raise BrokenPipeError("pipe closed")

    pe.send = _send  # type: ignore[method-assign]
    pe._dispatch_incoming({"type": "save", "code": "x = 1", "session_id": "s1"})


def test_editor_save_timeout_prevents_late_save():
    """A save that completes on the UI thread after timeout must not invoke on_save."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    queued_task = []
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: (queued_task.append(fn), (_ for _ in ()).throw(TimeoutError()))[1]
    mock_on_save = MagicMock()
    state = launch_mod.EditorSessionState(
        session_id="s1",
        mode="calc_cell",
        target={"cell": "A1"},
        on_save=mock_on_save,
    )
    state.dirty = True
    pe.register_session(state)
    pe.send = MagicMock()

    pe._dispatch_incoming({"type": "save", "code": "x = 1", "session_id": "s1"})
    assert pe._save_tokens == {}
    assert len(queued_task) == 1

    # Simulate UI thread running the queued task after timeout expired:
    queued_task[0]()
    mock_on_save.assert_not_called()


@pytest.mark.parametrize("kind", ["save_script", "delete_script"])
def test_editor_script_picker_uses_document_from_message_arrival(monkeypatch, kind: str):
    """A queued picker save or delete uses the document from when the message arrived."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    state = launch_mod.EditorSessionState(session_id="s1", mode="run_script", target={"script_name": "S1"})
    pe.register_session(state)
    pe.run_script_doc, pe.run_script_doc_url = "docA", "urlA"
    pe.send = MagicMock()

    def _switch_then_run(fn, *args, **kwargs):
        pe.end_session("s1", call_closed=True)
        pe.run_script_doc, pe.run_script_doc_url = "docB", "urlB"
        fn()

    pe.executor.call.side_effect = _switch_then_run
    handler = MagicMock()
    monkeypatch.setattr(launch_mod, "handle_editor_script_message", handler)

    pe._dispatch_incoming({"type": kind, "session_id": "s1", "name": "S1", "request": 7})
    handler.assert_called_once()
    assert handler.call_args.kwargs["session_doc"] == "docA"
    assert handler.call_args.kwargs["session_doc_url"] == "urlA"


def test_editor_save_leaves_session_dirty_for_page():
    """Save replies leave session.dirty alone so typing after Save is not hidden before the page polls."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    state = launch_mod.EditorSessionState(
        session_id="s1",
        mode="calc_cell",
        target={"cell": "A1"},
        on_save=MagicMock(return_value={"type": "saved", "ok": True}),
    )
    state.dirty = True
    pe.register_session(state)
    sent: list[dict[str, Any]] = []
    pe.send = MagicMock(side_effect=lambda msg, **_kw: sent.append(dict(msg)))

    pe._dispatch_incoming({"type": "save", "code": "x = 1", "session_id": "s1", "request": 4})
    assert state.dirty is True
    assert sent[-1]["reply_to"] == 4


def test_send_save_releases_save_lock_before_terminate():
    _reset_persistent_editor()
    pe = launch_mod._PERSISTENT_EDITOR
    acquired: list[bool] = []

    def on_closed() -> None:
        ok = pe._save_lock.acquire(timeout=0.5)
        acquired.append(ok)
        if ok:
            pe._save_lock.release()

    def on_save(*_args: object, **_kwargs: object) -> dict:
        return {"type": "saved", "ok": True}

    state = launch_mod.EditorSessionState(
        session_id="s1",
        mode="calc_cell",
        target={"cell": "A1"},
        on_save=on_save,
        on_closed=on_closed,
    )
    state.dirty = True
    pe.register_session(state)
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()

    def fake_send(message: dict, *, session=None) -> None:
        launch_mod.terminate_persistent_editor()

    pe.send = fake_send  # type: ignore[method-assign]

    try:
        pe._dispatch_incoming({"type": "save", "code": "x = 1", "session_id": "s1"})
        assert acquired == [True]
    finally:
        _reset_persistent_editor()


def test_launch_monaco_editor_reuses_running_process():
    ctx = MagicMock()
    sent_messages: list[dict] = []
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None

    def fake_send(msg: dict, **_kw: object) -> None:
        sent_messages.append(msg)

    pe.send = fake_send  # type: ignore[method-assign]
    try:
        with patch.object(type(pe), "is_running", new=property(lambda self: True)):
            pe._proc = mock_proc
            ok = launch_mod.launch_monaco_editor(
                ctx,
                exe="/venv/bin/python",
                load_message={"type": "load", "code": "print(1)", "mode": "calc_cell", "cell_address": "A1"},
                on_save=MagicMock(),
            )

        assert ok is True
        assert sent_messages[0]["type"] == "load"
        assert sent_messages[0]["code"] == "print(1)"
        assert sent_messages[0]["session_id"]
        assert sent_messages[0]["mode"] == "calc_cell"
        assert sent_messages[0]["target"]["cell_address"] == "A1"
        assert "theme" in sent_messages[0]
        assert "ui" in sent_messages[0]
        assert sent_messages[0]["ui"]["ready"]
        assert sent_messages[0]["theme"]["monaco"] in ("vs", "vs-dark")
    finally:
        _reset_persistent_editor()


def test_launch_monaco_editor_spawns_when_not_running():
    ctx = MagicMock()
    mock_proc = MagicMock()
    mock_doc = MagicMock()
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    pe.send = MagicMock()

    try:
        with patch.object(type(pe), "is_running", new=property(lambda self: self._proc is mock_proc)):
            with patch.object(launch_mod, "spawn_editor_process", return_value=mock_proc):
                with patch.object(launch_mod, "run_in_background") as mock_bg:
                    with patch.object(pe, "wait_for_ready", return_value=True):
                        with patch.object(pe, "start", side_effect=lambda p: setattr(pe, "_proc", p)) as mock_start:
                            with patch.object(launch_mod, "get_user_scripts", return_value={"demo": "print(1)"}):
                                with patch.object(launch_mod, "build_xdl_script_picker_state", return_value={}):
                                    with patch.object(launch_mod, "resolve_run_script_selection", return_value=("demo", "print(1)")):
                                        load_message = {"type": "load", "mode": "run_script", "run_script_doc": mock_doc, "script_name": "demo"}
                                        ok = launch_mod.launch_monaco_editor(
                                            ctx,
                                            exe="/venv/bin/python",
                                            load_message=load_message,
                                            on_save=MagicMock(),
                                        )

        assert ok is True
        mock_bg.assert_called_once_with(launch_mod.warm_venv_worker, name="warm-venv-worker", dedicated=False)
        assert pe.run_script_doc is mock_doc
        mock_start.assert_called_once_with(mock_proc)
        sent = pe.send.call_args[0][0]
        assert sent["type"] == "load"
        assert sent["mode"] == "run_script"
        assert sent["code"] == "print(1)"
        assert sent["session_id"]
        assert sent["target"]["script_name"] == "demo"
        assert "run_script_doc" not in sent
        assert "theme" in sent
        assert "ui" in sent
        assert sent["ui"]["script_label"]
        assert load_message["run_script_doc"] is mock_doc
    finally:
        _reset_persistent_editor()


def test_monaco_editor_available_false_without_venv():
    with patch.object(launch_mod, "resolve_editor_python", return_value=(None, "missing venv")):
        exe, ok = launch_mod.monaco_editor_available()
    assert exe is None
    assert ok is False


def test_probe_webview_import_timeout_returns_diagnostic():
    """A probe timeout must return the traceback Monaco shows, not raise under deal."""
    exe = "/tmp/writeragent-probe-timeout-python"
    launch_mod.reset_webview_probe_state_for_tests()
    timeout = subprocess.TimeoutExpired(cmd=[exe, "-c", "import webview"], timeout=30)
    try:
        with patch("plugin.framework.managed_subprocess.subprocess.run", side_effect=timeout) as run:
            ok, detail = launch_mod.probe_webview_import(exe, apply_generation=0)
            ok2, detail2 = launch_mod.probe_webview_import(exe, apply_generation=0)
        assert ok is False
        assert ok2 is False
        assert detail2 == detail
        assert "TimeoutExpired" in detail
        assert exe not in launch_mod._PROBE_CACHE
        assert exe in launch_mod._PROBE_FAILURE_CACHE
        assert run.call_count == 1
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_probe_webview_import_oserror_returns_diagnostic():
    exe = "/tmp/writeragent-probe-oserror-python"
    launch_mod.reset_webview_probe_state_for_tests()
    try:
        with patch("plugin.framework.managed_subprocess.subprocess.run", side_effect=OSError("boom")):
            ok, detail = launch_mod.probe_webview_import(exe, apply_generation=0)
        assert ok is False
        assert "OSError" in detail
        assert "boom" in detail
        assert exe not in launch_mod._PROBE_CACHE
        assert exe in launch_mod._PROBE_FAILURE_CACHE
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_probe_webview_import_failure_expires_after_ttl():
    """A cached failure must be re-probed once the short TTL has passed."""
    exe = "/tmp/writeragent-probe-ttl-python"
    launch_mod.reset_webview_probe_state_for_tests()
    calls = {"n": 0}

    def boom(*_args, **_kwargs):
        calls["n"] += 1
        raise OSError("boom")

    try:
        with patch("plugin.framework.managed_subprocess.subprocess.run", side_effect=boom):
            with patch("plugin.scripting.editor_host.time.monotonic", return_value=1000.0):
                first_ok, _first_detail = launch_mod.probe_webview_import(exe, apply_generation=0)
                second_ok, _second_detail = launch_mod.probe_webview_import(exe, apply_generation=0)
            assert first_ok is False
            assert second_ok is False
            assert calls["n"] == 1
            with patch(
                "plugin.scripting.editor_host.time.monotonic",
                return_value=1000.0 + launch_mod._PROBE_FAILURE_TTL_SEC,
            ):
                launch_mod.probe_webview_import(exe, apply_generation=0)
            assert calls["n"] == 2
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_probe_webview_import_nonzero_exit_is_cached_failure():
    exe = "/tmp/writeragent-probe-exit-python"
    launch_mod.reset_webview_probe_state_for_tests()
    completed = subprocess.CompletedProcess(args=[exe], returncode=1, stdout="", stderr="no webview")
    try:
        with patch("plugin.framework.managed_subprocess.subprocess.run", return_value=completed) as run:
            ok, detail = launch_mod.probe_webview_import(exe, apply_generation=0)
            ok2, _detail2 = launch_mod.probe_webview_import(exe, apply_generation=0)
        assert ok is False
        assert ok2 is False
        assert "no webview" in detail
        assert exe not in launch_mod._PROBE_CACHE
        assert run.call_count == 1
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_monaco_editor_available_false_when_webview_missing():
    exe = "/venv/bin/python"
    try:
        launch_mod._PROBE_FAILURE_CACHE[exe] = (time.monotonic() + 30.0, (False, "no webview"))
        with patch.object(launch_mod, "resolve_editor_python", return_value=(exe, "")):
            with patch.object(launch_mod.ManagedSubprocess, "run") as mock_run:
                returned_exe, ok = launch_mod.monaco_editor_available()
                mock_run.assert_not_called()
        assert returned_exe == exe
        assert ok is False
    finally:
        launch_mod._PROBE_FAILURE_CACHE.pop(exe, None)


class _FakeProc:
    """Minimal process stand-in for stderr drain tests (no MagicMock fileno quirks)."""

    def __init__(self, stderr: object) -> None:
        self.stderr = stderr
        self.stdout = None
        self.stdin = None
        self._exit_code: int | None = None

    def poll(self) -> int | None:
        return self._exit_code


def test_stderr_drain_preserves_tail_for_failure_dialogs():
    editor = PersistentEditor()
    read_fd, write_fd = os.pipe()
    stderr = os.fdopen(read_fd, "rb")
    write_handle = os.fdopen(write_fd, "wb")
    proc = _FakeProc(stderr)

    try:
        with patch("plugin.scripting.editor_host.run_in_background", return_value=MagicMock()):
            editor.start(proc)  # type: ignore[arg-type]
            write_handle.write(b"line one\nline two\n")
            write_handle.flush()
            write_handle.write(b"final line\n")
            write_handle.flush()
            write_handle.close()
            proc._exit_code = 0
            assert editor._stderr_tail is not None
            editor._stderr_tail.join(3.0)
            assert not editor._stderr_tail.is_alive, "stderr drain thread did not finish"
    finally:
        if not write_handle.closed:
            write_handle.close()

    tail = editor.read_stderr_tail()
    assert "line one" in tail
    assert "line two" in tail
    assert "final line" in tail


def test_stderr_tail_keeps_end_of_line_longer_than_budget():
    editor = PersistentEditor()
    read_fd, write_fd = os.pipe()
    stderr = os.fdopen(read_fd, "rb")
    write_handle = os.fdopen(write_fd, "wb")
    proc = _FakeProc(stderr)

    try:
        with patch("plugin.scripting.editor_host.run_in_background", return_value=MagicMock()):
            editor.start(proc)  # type: ignore[arg-type]
            write_handle.write(b"line one\n" + b"Z" * 70000 + b"\n")
            write_handle.flush()
            write_handle.close()
            assert editor._stderr_tail is not None
            editor._stderr_tail.join(3.0)
            assert not editor._stderr_tail.is_alive, "stderr drain thread did not finish"
    finally:
        if not write_handle.closed:
            write_handle.close()

    tail = editor.read_stderr_tail()
    assert tail.endswith("Z" * 100)
    assert len(tail) <= launch_mod._EDITOR_STDERR_TAIL_CHARS


def test_save_routes_to_matching_session_only():
    from plugin.scripting.editor_host import EditorSessionState

    editor = PersistentEditor()
    seen: list[str] = []

    def save_a(*_a, **_k):
        seen.append("a")
        return {"type": "saved", "ok": True}

    def save_b(*_a, **_k):
        seen.append("b")
        return {"type": "saved", "ok": True}

    editor.register_session(EditorSessionState("sid-a", "calc_cell", {"cell_address": "A1"}, on_save=save_a))
    editor.register_session(EditorSessionState("sid-b", "calc_cell", {"cell_address": "B1"}, on_save=save_b))
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[tuple] = []

    def fake_send(msg, session=None):
        sent.append((msg, session))

    editor.send = fake_send  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid-b", "code": "x", "save_as_plain": False})
    assert seen == ["b"]
    assert sent[0][0]["type"] == "saved"
    assert sent[0][1] is not None
    assert sent[0][1].session_id == "sid-b"


def test_unknown_session_save_is_ignored():
    from plugin.scripting.editor_host import EditorSessionState

    editor = PersistentEditor()
    called = []
    editor.register_session(
        EditorSessionState("sid-a", "calc_cell", {"cell_address": "A1"}, on_save=lambda *_a, **_k: called.append("a") or {"type": "saved", "ok": True})
    )
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    editor._dispatch_incoming({"type": "save", "session_id": "nope", "code": "x"})
    assert called == []


def test_same_target_reuses_session_id():
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    on_save = MagicMock(return_value={"type": "saved", "ok": True})
    load = {"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "1"}
    a, stamped_a = launch_mod._register_load_session(load, on_save, lambda: None)
    b, stamped_b = launch_mod._register_load_session({"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "2"}, on_save, lambda: None)
    assert a.session_id == b.session_id
    assert stamped_a["session_id"] == stamped_b["session_id"]
    assert len(pe.sessions) == 1
    pe.sessions.clear()
    pe.focused_id = None


@pytest.mark.parametrize(
    ("running", "script_name", "url1", "url2", "same_uid", "expect_reuse"),
    [
        (False, "Alpha", "file:///a.ods", "file:///a.ods", True, True),
        (True, "Alpha", "file:///a.ods", "file:///a.ods", True, True),
        (False, "Beta", "file:///a.ods", "file:///a.ods", True, False),
        (True, "Beta", "file:///a.ods", "file:///a.ods", True, True),
        (True, "Alpha", "", "", False, False),
        (True, "Beta", "", "", False, False),
        (True, "Alpha", "", "file:///a.odt", True, True),
    ],
    ids=[
        "same-doc-same-script-idle",
        "same-doc-same-script-running",
        "same-doc-other-script-idle",
        "same-doc-other-script-running",
        "untitled-other-doc-same-script",
        "untitled-other-doc-other-script",
        "same-doc-saved-midrun",
    ],
)
def test_register_load_session_sets_run_in_flight_from_stop_run(
    running: bool,
    script_name: str,
    url1: str,
    url2: str,
    same_uid: bool,
    expect_reuse: bool,
):
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    pe.set_run_script_document(None)
    on_save = MagicMock(return_value={"type": "saved", "ok": True})
    # PyUNO can hand out a new wrapper for the same document, so only doc_uid tells documents apart.
    doc1, doc2 = object(), object()
    load1: dict[str, Any] = {
        "type": "load",
        "mode": "run_script",
        "script_name": "Alpha",
        "run_script_doc": doc1,
        "doc_uid": "1",
        "code": "1",
    }
    if url1:
        load1["doc_url"] = url1
    load2: dict[str, Any] = {
        "type": "load",
        "mode": "run_script",
        "script_name": script_name,
        "run_script_doc": doc2,
        "doc_uid": "1" if same_uid else "2",
        "code": "2",
    }
    if url2:
        load2["doc_url"] = url2
    try:
        state, stamped = launch_mod._register_load_session(load1, on_save, lambda: None)
        assert stamped["run_in_flight"] is False

        if running:
            state.stop_run = lambda: None
        next_state, stamped_next = launch_mod._register_load_session(load2, on_save, lambda: None)
        assert (next_state is state) is expect_reuse
        assert next_state.target["script_name"] == script_name
        assert stamped_next["run_in_flight"] is (running and expect_reuse)
    finally:
        pe.sessions.clear()
        pe.focused_id = None
        pe.set_run_script_document(None)


def test_load_after_save_keeps_running_session_and_marks_run_in_flight(monkeypatch):
    _reset_persistent_editor()
    pe = launch_mod._PERSISTENT_EDITOR
    pe._proc = MagicMock(poll=lambda: None)
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    monkeypatch.setattr(pe, "send", lambda message, *, session=None: sent.append(dict(message)))
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda kind, msg, **kw: kw["send"]({
            "type": "scripts_list",
            "sections": [],
            "status_ok_text": "Script saved.",
        }),
    )
    monkeypatch.setattr(launch_mod, "get_user_scripts", lambda: {"Alpha": "a = 2"})
    monkeypatch.setattr(launch_mod, "build_xdl_script_picker_state", lambda _doc, _scripts: {})
    monkeypatch.setattr(launch_mod, "resolve_run_script_selection", lambda _doc, _state: ("Alpha", "a = 2"))
    doc = object()
    stop_cb = MagicMock()
    try:
        state, _ = launch_mod._register_load_session(
            {
                "type": "load",
                "mode": "run_script",
                "script_name": "Alpha",
                "doc_url": "file:///a.ods",
                "run_script_doc": doc,
                "code": "a = 1",
            },
            lambda *_a: {"type": "saved", "ok": True},
            lambda: None,
        )
        state.dirty = True
        state.stop_run = stop_cb
        assert launch_mod.queue_save_then_load(
            {
                "type": "load",
                "mode": "run_script",
                "script_name": "Alpha",
                "doc_url": "file:///a.ods",
                "run_script_doc": doc,
                "code": "a = 1",
            },
            lambda *_a: {"type": "saved", "ok": True},
            lambda: None,
        ) is True

        pe._dispatch_incoming({
            "type": "save_script",
            "name": "Alpha",
            "code": "a = 2",
            "origin": "user",
            "requested": True,
            "session_id": state.session_id,
        })
        load_frames = [m for m in sent if m.get("type") == "load"]
        assert len(load_frames) == 1
        assert load_frames[0]["session_id"] == state.session_id
        assert load_frames[0]["run_in_flight"] is True
        assert pe.focused() is state
        assert state.stop_run is stop_cb
    finally:
        _reset_persistent_editor()


def test_same_target_reuse_clears_pending_save_then_load():
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    on_save = MagicMock(return_value={"type": "saved", "ok": True})
    try:
        state, _stamped = launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "1"},
            on_save,
            lambda: None,
        )
        state.dirty = True
        state.extra["replace_confirmed"] = True
        state.pending_load = {"type": "load", "code": "stale"}
        state.pending_on_save = MagicMock()
        state.pending_on_closed = MagicMock()
        reused, _stamped_again = launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "2"},
            on_save,
            lambda: None,
        )
        assert reused is state
        assert reused.dirty is False
        assert reused.pending_load is None
        assert reused.pending_on_save is None
        assert reused.pending_on_closed is None
    finally:
        pe.sessions.clear()
        pe.focused_id = None


def _reset_persistent_editor() -> None:
    pe = launch_mod._PERSISTENT_EDITOR
    pe._save_tokens.clear()
    pe.sessions.clear()
    pe.focused_id = None
    pe._proc = None
    pe._stderr_tail = None
    pe.run_script_doc = None
    pe.run_script_doc_url = None
    pe._flush_event = None
    pe._flush_seq = 0
    pe._answered_flush_seq = 0
    # A leftover MagicMock executor makes process_tagged() return a truthy mock,
    # so handle_waiting_messages would wait out the wall-clock ceiling instead of idling out.
    pe.executor = launch_mod.main
    # Tests assign pe.send. That instance attribute would shadow the real
    # method for every later test that shares this singleton.
    if "send" in pe.__dict__:
        del pe.send
    launch_mod.clear_web_editor_start_failed()


def _answer_flush(pe: PersistentEditor, record: list[dict] | None = None):
    """Fake child: reply flushed so launch does not wait out the idle budget."""

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") == "flush":
            pe._dispatch_incoming({"type": "flushed", "seq": message.get("seq")})
            return
        if record is not None:
            record.append(dict(message))

    return _send


def test_monaco_session_needs_flush_any_mode():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    try:
        for mode in ("calc_cell", "run_script", "init_script", "latex"):
            pe.sessions.clear()
            state = launch_mod.EditorSessionState("sid", mode, {"resource": "buf"})
            state.dirty = True
            pe.register_session(state)
            assert launch_mod.monaco_session_needs_flush() is True
            state.dirty = False
            assert launch_mod.monaco_session_needs_flush() is False
    finally:
        _reset_persistent_editor()


def test_launch_applies_waiting_dirty_before_asking():
    """A dirty flag still in the pipe must land before the unsaved-edit question."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState(
        "sid-cell",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
    )
    pe.register_session(state)

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") == "flush":
            pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid-cell"})
            pe._dispatch_incoming({"type": "flushed", "seq": message.get("seq")})

    pe.send = _send  # type: ignore[method-assign]
    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="cancel") as confirm:
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={"type": "load", "mode": "run_script", "script_name": "Demo", "code": "print(1)"},
                on_save=MagicMock(),
            )
        confirm.assert_called_once()
        assert ok is True
        assert pe.focused() is state
        assert state.dirty is True
    finally:
        _reset_persistent_editor()


def test_launch_applies_waiting_closed_before_new_session():
    """A close still in the pipe must end the old session before the next open."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    pe.executor.pending_work_count.return_value = 0
    closed: list[str] = []
    state = launch_mod.EditorSessionState(
        "sid-old",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("old"),
    )
    pe.register_session(state)
    sent: list[dict] = []

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") == "flush":
            pe._dispatch_incoming({"type": "closed", "session_id": "sid-old"})
            pe._dispatch_incoming({"type": "flushed", "seq": message.get("seq")})
            return
        sent.append(dict(message))

    pe.send = _send  # type: ignore[method-assign]
    try:
        ok = launch_mod.launch_monaco_editor(
            MagicMock(),
            exe="/venv/bin/python",
            load_message={"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "y"},
            on_save=MagicMock(),
        )
        assert ok is True
        assert closed == ["old"]
        assert pe.focused() is not None
        assert pe.focused().session_id != "sid-old"
        assert sent and sent[-1]["type"] == "load"
    finally:
        pe.executor = launch_mod.main
        _reset_persistent_editor()


def _wait_until_marshal_parked(parked: threading.Event) -> None:
    assert parked.wait(5), "reader job never parked in executor.call"


def test_handle_waiting_messages_runs_parked_closed_under_drain_owner():
    """A stream drain owner must not stop the open wait from running a parked close."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    closed: list[str] = []
    state = launch_mod.EditorSessionState(
        "sid-old",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("sid-old"),
    )
    pe.register_session(state)

    parked = threading.Event()
    flush_seen = threading.Event()
    seq_box: dict[str, object] = {}

    def _poke(_mt: MainThread) -> None:
        parked.set()

    MainThread.install(Policy.test_marshal, poke=_poke)

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") == "flush":
            seq_box["seq"] = message.get("seq")
            flush_seen.set()

    pe.send = _send  # type: ignore[method-assign]

    def _reader() -> None:
        pe._dispatch_incoming({"type": "closed", "session_id": "sid-old"})
        flush_seen.wait(5)
        pe._dispatch_incoming({"type": "flushed", "seq": seq_box.get("seq")})

    reader = threading.Thread(target=_reader)
    reader.start()
    try:
        _wait_until_marshal_parked(parked)
        with drain_owner_scope("stream"):
            pe.handle_waiting_messages()
        assert closed == ["sid-old"]
        assert "sid-old" not in pe.sessions
    finally:
        flush_seen.set()
        reader.join(5)
        _reset_persistent_editor()


def test_flush_wait_sees_dirty_after_save_longer_than_idle_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A save that outlasts the idle budget must not hide a dirty flag queued behind it."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.05)

    def _reader(pe: PersistentEditor, flush_seen: threading.Event, seq_box: dict[str, object]) -> None:
        pe._dispatch_incoming({"type": "save", "code": "x", "action": "cell_save", "session_id": "sid"})
        pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid"})
        flush_seen.wait(5)
        pe._dispatch_incoming({"type": "flushed", "seq": seq_box.get("seq")})

    with _parked_slow_save_session(_reader) as (pe, state):
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="cancel") as confirm:
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={"type": "load", "mode": "calc_cell", "cell_address": "B2", "code": "y"},
                on_save=MagicMock(),
            )
        confirm.assert_called_once()
        assert ok is True
        assert state.dirty is True
        assert pe.focused() is state


@contextlib.contextmanager
def _parked_slow_save_session(
    reader_steps: Callable[[PersistentEditor, threading.Event, dict[str, object]], None],
) -> Iterator[tuple[PersistentEditor, launch_mod.EditorSessionState]]:
    """Park a slow save on a fake editor reader and drain/join the reader on exit."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main

    def _slow_save(*_args: object, **_kwargs: object) -> dict[str, object]:
        time.sleep(0.15)
        return {"type": "saved", "ok": True}

    state = launch_mod.EditorSessionState(
        "sid",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=_slow_save,
    )
    pe.register_session(state)

    parked = threading.Event()
    flush_seen = threading.Event()
    seq_box: dict[str, object] = {}
    MainThread.install(Policy.test_marshal, poke=lambda _mt: parked.set())

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") == "flush":
            seq_box["seq"] = message.get("seq")
            flush_seen.set()

    pe.send = _send  # type: ignore[method-assign]

    reader = threading.Thread(target=reader_steps, args=(pe, flush_seen, seq_box))
    reader.start()
    try:
        _wait_until_marshal_parked(parked)
        yield pe, state
    finally:
        flush_seen.set()
        deadline = time.monotonic() + 5.0
        while reader.is_alive() and time.monotonic() < deadline:
            if not pe.executor.process_queue():
                reader.join(0.02)
        reader.join(5)
        _reset_persistent_editor()


def test_flush_wait_sees_dirty_after_save_longer_than_wall_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A save that outlasts _marshal_timeout() must still let the reader deliver a dirty flag behind it."""

    def _reader(pe: PersistentEditor, flush_seen: threading.Event, seq_box: dict[str, object]) -> None:
        pe._dispatch_incoming({"type": "save", "code": "x", "action": "cell_save", "session_id": "sid"})
        time.sleep(0.05)
        pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid"})
        flush_seen.wait(5)
        pe._dispatch_incoming({"type": "flushed", "seq": seq_box.get("seq")})

    with _parked_slow_save_session(_reader) as (pe, state):
        monkeypatch.setattr(pe, "_marshal_timeout", lambda: 0.05)
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="cancel") as confirm:
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={"type": "load", "mode": "calc_cell", "cell_address": "B2", "code": "y"},
                on_save=MagicMock(),
            )
        confirm.assert_called_once()
        assert ok is True
        assert state.dirty is True
        assert pe.focused() is state


def test_unfinished_flush_asks_before_replacing_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unanswered flush past the wall-clock ceiling must ask before replacing the focused buffer."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.2)

    def _reader(pe: PersistentEditor, flush_seen: threading.Event, seq_box: dict[str, object]) -> None:
        pe._dispatch_incoming({"type": "save", "code": "x", "action": "cell_save", "session_id": "sid"})
        pe._dispatch_incoming({"type": "save", "code": "x2", "action": "cell_save", "session_id": "sid"})
        pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid"})
        flush_seen.wait(5)
        pe._dispatch_incoming({"type": "flushed", "seq": seq_box.get("seq")})

    with _parked_slow_save_session(_reader) as (pe, state):
        ui_thread = threading.current_thread()
        real_timeout = pe._marshal_timeout
        monkeypatch.setattr(
            pe,
            "_marshal_timeout",
            lambda: 0.05 if threading.current_thread() is ui_thread else real_timeout(),
        )
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="cancel") as confirm:
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={"type": "load", "mode": "calc_cell", "cell_address": "B2", "code": "y"},
                on_save=MagicMock(),
            )
        confirm.assert_called_once()
        assert ok is True
        assert pe.focused() is state


def test_stale_flushed_seq_does_not_end_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A late flushed from an earlier wait must not hide a dirty flag on the next open."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.2)
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState(
        "sid",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
    )
    pe.register_session(state)
    flush_n = {"n": 0}
    late_threads: list[threading.Thread] = []

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") != "flush":
            return
        flush_n["n"] += 1
        seq = message.get("seq")
        if flush_n["n"] == 1:
            return

        def _late() -> None:
            pe._dispatch_incoming({"type": "flushed", "seq": 1})
            time.sleep(0.05)
            pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid"})
            pe._dispatch_incoming({"type": "flushed", "seq": seq})

        late = threading.Thread(target=_late)
        late_threads.append(late)
        late.start()

    pe.send = _send  # type: ignore[method-assign]
    try:
        pe.handle_waiting_messages()
        pe.handle_waiting_messages()
        assert state.dirty is True
    finally:
        for late in late_threads:
            late.join(5)
        _reset_persistent_editor()


def test_unfinished_flush_ignores_stale_close_after_session_reopen(monkeypatch: pytest.MonkeyPatch) -> None:
    """After the flush ceiling, a close for a session reused since the frame was read must not end that session."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.05)
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    closed: list[str] = []
    state = launch_mod.EditorSessionState(
        "sid",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("old"),
    )
    pe.register_session(state)

    parked = threading.Event()
    seq_box: dict[str, object] = {}
    send_late = threading.Event()
    send_flushed = threading.Event()
    late_done = threading.Event()
    MainThread.install(Policy.test_marshal, poke=lambda _mt: parked.set())

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") == "flush":
            seq_box["seq"] = message.get("seq")

    pe.send = _send  # type: ignore[method-assign]

    def _reader() -> None:
        pe._dispatch_incoming({"type": "closed", "session_id": "sid"})
        send_late.wait(5)
        pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid"})
        pe._dispatch_incoming({"type": "closed", "session_id": "sid"})
        late_done.set()
        send_flushed.wait(5)
        pe._dispatch_incoming({"type": "flushed", "seq": seq_box.get("seq")})

    reader = threading.Thread(target=_reader)
    closer: threading.Thread | None = None
    reader.start()
    try:
        _wait_until_marshal_parked(parked)
        # Ceiling already passed: leave the parked close queued, then reuse the same session.
        real_timeout = pe._marshal_timeout
        monkeypatch.setattr(pe, "_marshal_timeout", lambda: 0.0)
        assert pe.handle_waiting_messages() is False
        monkeypatch.setattr(pe, "_marshal_timeout", real_timeout)
        reused, _stamped = launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "y"},
            MagicMock(),
            lambda: closed.append("new"),
        )
        assert reused is state
        pe.executor.process_queue()
        assert closed == []
        assert pe.lookup("sid") is state

        send_late.set()
        assert late_done.wait(5)
        assert state.dirty is False
        assert closed == []
        assert pe.lookup("sid") is state

        send_flushed.set()
        reader.join(5)
        parked.clear()
        closer = threading.Thread(
            target=pe._dispatch_incoming,
            args=({"type": "closed", "session_id": "sid"},),
        )
        closer.start()
        _wait_until_marshal_parked(parked)
        pe.executor.process_queue()
        closer.join(5)
        assert closed == ["new"]
        assert pe.lookup("sid") is None
    finally:
        send_late.set()
        send_flushed.set()
        reader.join(5)
        if closer is not None:
            closer.join(5)
        while pe.executor.pending_work_count():
            pe.executor.process_queue()
        _reset_persistent_editor()


def test_idle_flush_wait_ignores_pre_flush_close_after_session_reopen(monkeypatch: pytest.MonkeyPatch) -> None:
    """A wait that idles out before flushed must still ignore leftover frames after a reuse."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.05)
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    closed: list[str] = []
    state = launch_mod.EditorSessionState(
        "sid",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("old"),
    )
    pe.register_session(state)
    pe.send = lambda message, session=None: None  # type: ignore[method-assign]
    try:
        assert pe.handle_waiting_messages() is True
        reused, _stamped = launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "y"},
            MagicMock(),
            lambda: closed.append("new"),
        )
        assert reused is state
        pe._dispatch_incoming({"type": "closed", "session_id": "sid"})
        assert closed == []
        assert pe.lookup("sid") is state

        pe._dispatch_incoming({"type": "flushed", "seq": pe._flush_seq})
        pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid"})
        assert state.dirty is True
        pe._dispatch_incoming({"type": "closed", "session_id": "sid"})
        assert closed == ["new"]
        assert pe.lookup("sid") is None
    finally:
        _reset_persistent_editor()


def test_second_open_keeps_flush_guard_while_first_flush_unanswered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later flush must not drop leftover frames from an earlier unanswered flush."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.05)
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    pe.send = lambda message, session=None: None  # type: ignore[method-assign]
    try:
        state, _stamped = launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "x"},
            MagicMock(),
            lambda: None,
        )
        pe.handle_waiting_messages()
        reused, _stamped = launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "y"},
            MagicMock(),
            lambda: None,
        )
        assert reused is state

        def _send(message: dict, session: object = None) -> None:
            del session
            if message.get("type") != "flush":
                return
            pe._dispatch_incoming({"type": "closed", "session_id": state.session_id})
            pe._dispatch_incoming({"type": "flushed", "seq": message["seq"] - 1})
            pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": state.session_id})
            pe._dispatch_incoming({"type": "flushed", "seq": message["seq"]})

        pe.send = _send  # type: ignore[method-assign]
        pe.handle_waiting_messages()
        assert pe.lookup(state.session_id) is state
        assert state.dirty is True
    finally:
        _reset_persistent_editor()


def test_flushed_after_ceiling_miss_records_dirty_on_reused_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """A matching flushed that arrives after the ceiling miss must still let a reused session record dirty."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.05)
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    state = launch_mod.EditorSessionState(
        "sid",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
    )
    pe.register_session(state)
    pe.send = lambda message, session=None: None  # type: ignore[method-assign]
    monkeypatch.setattr(pe, "_marshal_timeout", lambda: 0.0)

    def _warn(*_args: object, **_kwargs: object) -> None:
        pe._dispatch_incoming({"type": "flushed", "seq": pe._flush_seq})

    monkeypatch.setattr(launch_mod.log, "warning", _warn)
    try:
        assert pe.handle_waiting_messages() is False
        reused, _stamped = launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "y"},
            MagicMock(),
            lambda: None,
        )
        assert reused is state
        pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid"})
        assert state.dirty is True
    finally:
        _reset_persistent_editor()


def test_parked_closed_does_not_rerun_on_closed_after_session_ended() -> None:
    """A close parked for the UI thread must not run on_closed again after the session already ended."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    closed: list[str] = []
    state = launch_mod.EditorSessionState(
        "sid",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("closed"),
    )
    pe.register_session(state)
    parked = threading.Event()
    MainThread.install(Policy.test_marshal, poke=lambda _mt: parked.set())
    reader = threading.Thread(
        target=pe._dispatch_incoming,
        args=({"type": "closed", "session_id": "sid"},),
    )
    reader.start()
    try:
        _wait_until_marshal_parked(parked)
        pe.end_session("sid", call_closed=True)
        pe.executor.process_queue()
        reader.join(5)
        assert closed == ["closed"]
        assert pe.lookup("sid") is None
    finally:
        reader.join(5)
        while pe.executor.pending_work_count():
            pe.executor.process_queue()
        _reset_persistent_editor()


def test_reset_restores_executor_so_flush_wait_can_idle_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mock executor left on the singleton must not keep the flush wait spinning."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.05)
    pe = launch_mod._PERSISTENT_EDITOR
    pe.executor = MagicMock()
    _reset_persistent_editor()
    assert pe.executor is launch_mod.main
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.register_session(
        launch_mod.EditorSessionState("sid", "calc_cell", {"cell_address": "A1"}, on_save=MagicMock())
    )
    pe.send = lambda message, session=None: None  # type: ignore[method-assign]
    try:
        pe.handle_waiting_messages()
    finally:
        _reset_persistent_editor()


def test_handle_waiting_messages_drains_editor_work_and_leaves_chat_work_queued() -> None:
    """Warm reopen must drain parked editor work without running unrelated chat work queued alongside it."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    ran: list[str] = []

    def _on_save(*_args: object, **_kwargs: object) -> dict[str, object]:
        ran.append("editor_save")
        return {"type": "saved", "ok": True}

    state = launch_mod.EditorSessionState(
        "sid",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=_on_save,
    )
    pe.register_session(state)

    editor_parked = threading.Event()
    flush_seen = threading.Event()
    seq_box: dict[str, object] = {}

    MainThread.install(Policy.test_marshal, poke=lambda _mt: editor_parked.set())

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") == "flush":
            seq_box["seq"] = message.get("seq")
            flush_seen.set()

    pe.send = _send  # type: ignore[method-assign]

    def _reader() -> None:
        pe._dispatch_incoming({"type": "save", "code": "x = 1", "action": "cell_save", "session_id": "sid"})
        pe._dispatch_incoming({"type": "dirty", "dirty": True, "session_id": "sid"})
        flush_seen.wait(5)
        pe._dispatch_incoming({"type": "flushed", "seq": seq_box.get("seq")})

    pe.executor.post(lambda: ran.append("chat_before"), force_queue=True)
    editor_parked.clear()
    reader = threading.Thread(target=_reader)
    reader.start()
    try:
        _wait_until_marshal_parked(editor_parked)
        pe.executor.post(lambda: ran.append("chat_after"), force_queue=True)
        with drain_owner_scope("stream"):
            pe.handle_waiting_messages()
        assert ran == ["editor_save"]
        assert state.dirty is True
        assert pe.executor.pending_work_count() == 2

        pe.executor.process_queue()
        pe.executor.process_queue()
        assert ran == ["editor_save", "chat_before", "chat_after"]
    finally:
        flush_seen.set()
        while pe.executor.pending_work_count():
            pe.executor.process_queue()
        reader.join(5)
        _reset_persistent_editor()


def test_handle_waiting_messages_preserves_editor_fifo_across_interleaved_work() -> None:
    """Multiple editor-tagged jobs must run in FIFO order while interleaved chat jobs stay queued in order."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    pe.register_session(
        launch_mod.EditorSessionState("sid", "calc_cell", {"cell_address": "A1"}, on_save=MagicMock())
    )

    ran: list[str] = []
    seq_box: dict[str, object] = {}
    parked = threading.Event()
    MainThread.install(Policy.test_marshal, poke=lambda _mt: parked.set())

    def _send(message: dict, session: object = None) -> None:
        del session
        if message.get("type") == "flush":
            seq_box["seq"] = message.get("seq")

    pe.send = _send  # type: ignore[method-assign]

    def _last_editor_job() -> None:
        ran.append("ed_close")
        pe._dispatch_incoming({"type": "flushed", "seq": seq_box.get("seq")})

    started: list[threading.Thread] = []
    try:
        pe.executor.post(lambda: ran.append("chat_1"), force_queue=True)
        parked.clear()
        t1 = threading.Thread(target=pe._run_on_main, args=(lambda: ran.append("ed_save"), "save"))
        t1.start()
        started.append(t1)
        _wait_until_marshal_parked(parked)

        pe.executor.post(lambda: ran.append("chat_2"), force_queue=True)
        parked.clear()
        t2 = threading.Thread(target=pe._run_on_main, args=(lambda: ran.append("ed_picker"), "picker"))
        t2.start()
        started.append(t2)
        _wait_until_marshal_parked(parked)

        pe.executor.post(lambda: ran.append("chat_3"), force_queue=True)
        parked.clear()
        t3 = threading.Thread(target=pe._run_on_main, args=(_last_editor_job, "close"))
        t3.start()
        started.append(t3)
        _wait_until_marshal_parked(parked)

        with drain_owner_scope("stream"):
            pe.handle_waiting_messages()

        assert ran == ["ed_save", "ed_picker", "ed_close"]
        assert pe.executor.pending_work_count() == 3

        for _idx in range(3):
            pe.executor.process_queue()
        assert ran == ["ed_save", "ed_picker", "ed_close", "chat_1", "chat_2", "chat_3"]
    finally:
        while pe.executor.pending_work_count():
            pe.executor.process_queue()
        for t in started:
            t.join(5)
        _reset_persistent_editor()


def test_handle_waiting_messages_stops_at_wall_clock_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Continuous editor work must stop at _marshal_timeout() instead of running unbounded."""
    monkeypatch.setattr(launch_mod, "_FLUSH_IDLE_SEC", 0.2)
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    pe.register_session(
        launch_mod.EditorSessionState("sid", "calc_cell", {"cell_address": "A1"}, on_save=MagicMock())
    )
    pe.send = lambda message, session=None: None  # type: ignore[method-assign]

    ran: list[str] = []
    parked = threading.Event()
    MainThread.install(Policy.test_marshal, poke=lambda _mt: parked.set())

    def _slow_first() -> None:
        time.sleep(0.10)
        ran.append("ed_1")

    started: list[threading.Thread] = []
    try:
        parked.clear()
        t1 = threading.Thread(target=pe._run_on_main, args=(_slow_first, "save-1"))
        t1.start()
        started.append(t1)
        _wait_until_marshal_parked(parked)

        parked.clear()
        t2 = threading.Thread(target=pe._run_on_main, args=(lambda: ran.append("ed_2"), "save-2"))
        t2.start()
        started.append(t2)
        _wait_until_marshal_parked(parked)

        pe.executor.post(lambda: ran.append("chat_1"), force_queue=True)
        # Shorten only the flush wait's ceiling after both reader calls have already taken the real timeout.
        monkeypatch.setattr(pe, "_marshal_timeout", lambda: 0.08)

        assert pe.handle_waiting_messages() is False

        # ed_1 exceeded the wall-clock ceiling so ed_2 and chat_1 must remain queued.
        assert ran == ["ed_1"]
        assert pe.executor.pending_work_count() == 2
    finally:
        while pe.executor.pending_work_count():
            pe.executor.process_queue()
        for t in started:
            t.join(5)
        _reset_persistent_editor()


def test_handle_waiting_messages_answers_queued_ask_unsaved() -> None:
    """A queued ask_unsaved post must be answered inside handle_waiting_messages while chat work stays queued."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.executor = launch_mod.main
    pe.register_session(
        launch_mod.EditorSessionState("sid", "run_script", {"script_name": "A"}, on_save=MagicMock())
    )

    MainThread.install(Policy.test_marshal, poke=lambda _mt: None)
    sent: list[dict[str, object]] = []
    asked: list[str] = []
    ran: list[str] = []
    reply_threads: list[threading.Thread] = []

    def _send(message: dict, session: object = None) -> None:
        del session
        sent.append(dict(message))
        if message.get("type") == "flush":
            reply = threading.Thread(
                target=pe._dispatch_incoming,
                args=({"type": "flushed", "seq": message.get("seq")},),
            )
            reply_threads.append(reply)
            reply.start()

    pe.send = _send  # type: ignore[method-assign]

    try:
        pe.executor.post(lambda: ran.append("chat_1"), force_queue=True)
        reader = threading.Thread(
            target=pe._dispatch_incoming,
            args=({"type": "ask_unsaved", "name": "A", "session_id": "sid"},),
        )
        reader.start()
        reader.join(5)
        assert not reader.is_alive()

        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", side_effect=lambda _ctx, name: asked.append(name) or "discard"):
            pe.handle_waiting_messages()

        assert asked == ["A"]
        assert any(msg.get("type") == "unsaved_choice" and msg.get("choice") == "discard" for msg in sent)
        assert ran == []
        assert pe.executor.pending_work_count() == 1

        pe.executor.process_queue()
        assert ran == ["chat_1"]
    finally:
        for reply in reply_threads:
            reply.join(5)
        while pe.executor.pending_work_count():
            pe.executor.process_queue()
        _reset_persistent_editor()


def test_register_refuses_dirty_buffer_until_discard():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    on_save = MagicMock(return_value={"type": "saved", "ok": True})
    try:
        state, _stamped = launch_mod._register_load_session(
            {"type": "load", "mode": "run_script", "script_name": "Demo"},
            on_save,
            lambda: None,
        )
        state.dirty = True
        state.pending_load = {"type": "load", "code": "keep"}
        try:
            launch_mod._register_load_session(
                {"type": "load", "mode": "calc_cell", "cell_address": "B2", "code": "new"},
                on_save,
                lambda: None,
            )
            raised = False
        except launch_mod.DirtyBufferError:
            raised = True
        assert raised is True
        assert pe.focused() is state
        assert state.dirty is True
        assert state.pending_load == {"type": "load", "code": "keep"}
        assert len(pe.sessions) == 1
    finally:
        _reset_persistent_editor()


def test_launch_cancel_keeps_dirty_run_script_buffer():
    """Opening a cell must not drop unsaved Run Script edits when the user cancels."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState(
        "sid-run",
        "run_script",
        {"script_name": "Demo", "resource": "run_script"},
        on_save=MagicMock(),
    )
    state.dirty = True
    pe.register_session(state)
    sent: list[dict] = []

    pe.send = _answer_flush(pe, sent)  # type: ignore[method-assign]
    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="cancel") as confirm:
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={"type": "load", "mode": "calc_cell", "cell_address": "A1", "code": "x = 1"},
                on_save=MagicMock(),
            )
        confirm.assert_called_once()
        assert "Demo" in confirm.call_args.args[1]
        assert ok is True
        assert sent == []
        assert pe.focused() is state
        assert state.dirty is True
        assert "replace_confirmed" not in state.extra
    finally:
        _reset_persistent_editor()


def test_launch_save_queues_request_save_for_dirty_cell():
    """Run Python Script must flush a dirty cell instead of replacing it."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState(
        "sid-cell",
        "calc_cell",
        {"cell_address": "C3"},
        on_save=MagicMock(),
    )
    state.dirty = True
    pe.register_session(state)
    sent: list[dict] = []

    pe.send = _answer_flush(pe, sent)  # type: ignore[method-assign]
    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="save"):
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={
                    "type": "load",
                    "mode": "run_script",
                    "script_name": "Demo",
                    "code": "print(1)",
                    "run_script_doc": object(),
                },
                on_save=MagicMock(),
            )
        assert ok is True
        assert [msg["type"] for msg in sent] == ["request_save"]
        assert state.pending_load is not None
        assert state.pending_load["mode"] == "run_script"
        assert "run_script_doc" in state.pending_load
        assert state.dirty is True
        assert pe.focused() is state
        assert pe.run_script_doc is None
    finally:
        _reset_persistent_editor()


def test_launch_discard_replaces_dirty_init_script():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    closed: list[str] = []
    state = launch_mod.EditorSessionState(
        "sid-init",
        "init_script",
        {"resource": "init"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("init"),
    )
    state.dirty = True
    pe.register_session(state)
    pe.send = MagicMock(side_effect=_answer_flush(pe))
    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="discard"):
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={"type": "load", "mode": "latex", "resource": "insert", "code": "x"},
                on_save=MagicMock(),
            )
        assert ok is True
        assert closed == ["init"]
        assert "sid-init" not in pe.sessions
        sent = pe.send.call_args[0][0]
        assert sent["mode"] == "latex"
        assert sent["type"] == "load"
    finally:
        _reset_persistent_editor()


def test_launch_keeps_dirty_session_while_child_runs():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc

    def on_save(*_args: object, **_kwargs: object) -> dict:
        return {"type": "saved", "ok": True}

    state = launch_mod.EditorSessionState("sid", "latex", {"resource": "F1"}, on_save=on_save)
    state.dirty = True
    pe.register_session(state)
    pe.send = _answer_flush(pe)  # type: ignore[method-assign]
    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="cancel"):
            launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={"type": "load", "mode": "calc_cell", "cell_address": "B2", "code": "y"},
                on_save=MagicMock(),
            )
        assert pe.lookup("sid") is state
        assert state.dirty is True
    finally:
        _reset_persistent_editor()


def test_launch_while_child_runs_preserves_clean_session_for_same_target():
    """A running child skips the dead-child purge and reuses the existing session for the same target."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc

    closed: list[str] = []
    state = launch_mod.EditorSessionState(
        "sid",
        "latex",
        {"resource": "F1"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("sid"),
    )
    pe.register_session(state)
    sent_messages: list[dict] = []

    pe.send = MagicMock(side_effect=_answer_flush(pe, sent_messages))
    try:
        ok = launch_mod.launch_monaco_editor(
            MagicMock(),
            exe="/venv/bin/python",
            load_message={"type": "load", "mode": "latex", "resource": "F1", "code": "y"},
            on_save=MagicMock(),
        )
        assert ok is True
        assert closed == []
        assert pe.lookup("sid") is state
        assert len(sent_messages) == 1
        assert sent_messages[0]["session_id"] == "sid"
    finally:
        _reset_persistent_editor()


def test_deferred_run_sends_result_later_and_keeps_pending_load():
    """Monaco Run must not block the save handler, and must not consume a queued switch."""
    editor = PersistentEditor()
    delivered: dict = {}

    def on_save(code: str, save_as_plain: bool, data_binding: str | None, action: str):
        del code, save_as_plain, data_binding, action

        def _start(deliver):
            delivered["deliver"] = deliver

        return launch_mod.DeferredEditorResult(_start)

    state = launch_mod.EditorSessionState("sid", "run_script", {"script_name": "Demo"}, on_save=on_save)
    state.dirty = True
    state.pending_load = {"type": "load", "mode": "calc_cell", "code": "next"}
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []

    def _send(message, *, session=None):
        sent.append(dict(message))

    editor.send = _send  # type: ignore[method-assign]
    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "run"})
    assert sent == []
    assert state.dirty is True
    assert state.pending_load is not None
    assert "deliver" in delivered
    delivered["deliver"]({"type": "saved", "ok": True, "status_ok_text": "done"})
    assert sent[0]["type"] == "saved"
    assert sent[0]["status_ok_text"] == "done"
    assert state.dirty is True
    assert state.pending_load is not None
    assert "sid" in editor.sessions


def test_sync_save_with_pending_load_sets_load_follows_and_activates_next(monkeypatch):
    editor = PersistentEditor()
    activated: list[dict] = []
    monkeypatch.setattr(
        launch_mod,
        "_activate_load",
        lambda msg, on_save, on_closed: activated.append(dict(msg)),
    )
    closed_calls: list[str] = []
    state = launch_mod.EditorSessionState(
        "sid1",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=lambda *_a: {"type": "saved", "ok": True},
        on_closed=lambda: closed_calls.append("closed"),
    )
    state.dirty = True
    state.pending_load = {"type": "load", "mode": "calc_cell", "code": "next"}
    state.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    state.pending_on_closed = lambda: None
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, *, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid1", "code": "x = 1"})
    assert sent[0]["type"] == "saved"
    assert sent[0].get("load_follows") is True
    assert closed_calls == ["closed"]
    assert activated == [{"type": "load", "mode": "calc_cell", "code": "next"}]

    # Without pending_load, or with an error result, load_follows is omitted.
    sent.clear()
    state2 = launch_mod.EditorSessionState(
        "sid2",
        "calc_cell",
        {"cell_address": "A2"},
        on_save=lambda *_a: {"type": "saved", "ok": True},
    )
    editor.register_session(state2)
    editor._dispatch_incoming({"type": "save", "session_id": "sid2", "code": "x = 2"})
    assert "load_follows" not in sent[0]

    sent.clear()
    state3 = launch_mod.EditorSessionState(
        "sid3",
        "calc_cell",
        {"cell_address": "A3"},
        on_save=lambda *_a: {"type": "error", "message": "fail"},
    )
    state3.pending_load = {"type": "load", "mode": "calc_cell", "code": "next"}
    editor.register_session(state3)
    editor._dispatch_incoming({"type": "save", "session_id": "sid3", "code": "x = 3"})
    assert sent[0]["type"] == "error"
    assert "load_follows" not in sent[0]
    assert state3.pending_load is None

    # A raising non-run save callback also clears pending_load so a later save does not jump.
    sent.clear()
    activated.clear()
    calls = {"n": 0}

    def _raise_then_ok(*_a):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("save boom")
        return {"type": "saved", "ok": True}

    state4 = launch_mod.EditorSessionState(
        "sid4",
        "calc_cell",
        {"cell_address": "A4"},
        on_save=_raise_then_ok,
    )
    state4.pending_load = {"type": "load", "mode": "calc_cell", "code": "next4"}
    state4.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    editor.register_session(state4)
    editor._dispatch_incoming({"type": "save", "session_id": "sid4", "code": "x = 4", "action": "save"})
    assert sent[0]["type"] == "error"
    assert state4.pending_load is None
    editor._dispatch_incoming({"type": "save", "session_id": "sid4", "code": "x = 5", "action": "save"})
    assert sent[1]["type"] == "saved"
    assert "load_follows" not in sent[1]
    assert activated == []


def test_queued_cell_load_rereads_after_unsaved_save(monkeypatch):
    editor = PersistentEditor()
    activated: list[dict] = []
    monkeypatch.setattr(
        launch_mod,
        "_activate_load",
        lambda msg, on_save, on_closed: activated.append(dict(msg)),
    )
    stored = {"code": "old"}
    state = launch_mod.EditorSessionState(
        "sid-refresh",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=lambda *_a: {"type": "saved", "ok": True},
        on_closed=lambda: None,
    )
    state.dirty = True
    state.pending_load = {
        "type": "load",
        "mode": "calc_cell",
        "code": "old",
        "_refresh": lambda load: {**load, "code": stored["code"]},
    }
    state.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    state.pending_on_closed = lambda: None
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    editor.send = lambda message, *, session=None: None  # type: ignore[method-assign]
    stored["code"] = "saved-edit"
    editor._dispatch_incoming({"type": "save", "session_id": "sid-refresh", "code": "saved-edit"})
    assert len(activated) == 1
    assert activated[0]["code"] == "saved-edit"
    assert activated[0]["mode"] == "calc_cell"


@pytest.mark.parametrize("kind", ["save_script", "delete_script"])
def test_picker_replies_carry_reply_to_including_errors(monkeypatch, kind: str):
    editor = PersistentEditor()
    editor.ctx = MagicMock()
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    state = launch_mod.EditorSessionState("sid1", "run_script", {"script_name": "S1"})
    editor.register_session(state)
    sent: list[dict] = []
    editor.send = lambda message, *, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    # 1. Normal scripts_list reply echoes request as reply_to.
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda *_a, **kw: kw["send"]({"type": "scripts_list", "sections": [], "status_ok_text": "Ok"}),
    )
    editor._dispatch_incoming({"type": kind, "session_id": "sid1", "name": "S1", "request": 4})
    assert sent[-1]["type"] == "scripts_list"
    assert sent[-1]["reply_to"] == 4

    # 2. Exception inside picker handler sends error frame with reply_to.
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("picker boom")),
    )
    editor._dispatch_incoming({"type": kind, "session_id": "sid1", "name": "S1", "request": 5})
    assert sent[-1]["type"] == "error"
    assert sent[-1]["reply_to"] == 5

    # 3. Marshal timeout sends error frame with reply_to.
    editor.executor.call.side_effect = TimeoutError("timed out")
    editor._dispatch_incoming({"type": kind, "session_id": "sid1", "name": "S1", "request": 6})
    assert sent[-1]["type"] == "error"
    assert sent[-1]["reply_to"] == 6


def test_launch_rereads_cell_after_save_still_in_the_pipe():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    stored = {"code": "old"}
    target = {"cell_address": "A1", "doc_uid": "d1"}

    def old_on_save(code, *_a, **_k):
        stored["code"] = code
        return {"type": "saved", "ok": True}

    state = launch_mod.EditorSessionState("sid-a1", "calc_cell", dict(target), on_save=old_on_save, on_closed=lambda: None)
    state.dirty = True
    pe.register_session(state)
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *a, **k: fn()
    sent: list[dict] = []

    def send(msg, **_kw):
        if msg.get("type") == "flush":
            pe._dispatch_incoming({"type": "save", "session_id": "sid-a1", "code": "edit"})
            pe._dispatch_incoming({"type": "dirty", "session_id": "sid-a1", "dirty": False})
            pe._dispatch_incoming({"type": "flushed", "seq": msg.get("seq")})
        else:
            sent.append(dict(msg))

    pe.send = MagicMock(side_effect=send)
    asked: list[object] = []
    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", side_effect=lambda *a: asked.append(a) or "cancel"), patch.object(
            launch_mod, "pump_tagged_work_queue", return_value=False
        ):
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={
                    "type": "load",
                    "mode": "calc_cell",
                    "code": "old",
                    "cell_address": "A1",
                    "doc_uid": "d1",
                    "theme": {},
                    "_refresh": lambda load: {**load, "code": stored["code"]},
                },
                on_save=MagicMock(),
            )
        loads = [m for m in sent if m.get("type") == "load"]
        assert ok is True
        assert asked == []
        assert state.dirty is False
        assert stored["code"] == "edit"
        assert loads[-1]["code"] == "edit"
    finally:
        _reset_persistent_editor()


def test_launch_rereads_run_script_after_unsaved_question(monkeypatch):
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    closed: list[str] = []
    old_state = launch_mod.EditorSessionState(
        "sid-old",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("old"),
    )
    old_state.dirty = True
    pe.register_session(old_state)
    sent: list[dict] = []
    pe.send = MagicMock(side_effect=lambda msg, **_kw: (
        pe._dispatch_incoming({"type": "flushed", "seq": msg.get("seq")})
        if msg.get("type") == "flush"
        else sent.append(dict(msg))
    ))
    monkeypatch.setattr(launch_mod, "get_user_scripts", lambda: {"S1": "new_code"})
    monkeypatch.setattr(launch_mod, "build_xdl_script_picker_state", lambda doc, scripts: {})
    monkeypatch.setattr(launch_mod, "resolve_run_script_selection", lambda doc, st: ("S1", "new_code"))

    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="discard"):
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={
                    "type": "load",
                    "mode": "run_script",
                    "code": "stale_code",
                    "selected_script_name": "S1",
                    "script_name": "S1",
                    "run_script_doc": object(),
                },
                on_save=MagicMock(),
            )
        assert ok is True
        assert closed == ["old"]
        assert sent[-1]["type"] == "load"
        assert sent[-1]["code"] == "new_code"
        assert sent[-1]["selected_script_name"] == "S1"
    finally:
        _reset_persistent_editor()


def test_launch_reread_failure_leaves_existing_session_open(monkeypatch):
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    closed: list[str] = []
    old_state = launch_mod.EditorSessionState(
        "sid-old",
        "calc_cell",
        {"cell_address": "A1"},
        on_save=MagicMock(),
        on_closed=lambda: closed.append("old"),
    )
    old_state.dirty = True
    pe.register_session(old_state)
    pe.send = MagicMock(side_effect=_answer_flush(pe))
    monkeypatch.setattr(launch_mod, "get_user_scripts", lambda: {})
    monkeypatch.setattr(launch_mod, "build_xdl_script_picker_state", lambda doc, scripts: {})
    monkeypatch.setattr(
        launch_mod,
        "resolve_run_script_selection",
        lambda *_a: (_ for _ in ()).throw(RuntimeError("read failed")),
    )

    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="discard"):
            with pytest.raises(RuntimeError, match="read failed"):
                launch_mod.launch_monaco_editor(
                    MagicMock(),
                    exe="/venv/bin/python",
                    load_message={
                        "type": "load",
                        "mode": "run_script",
                        "code": "stale_code",
                        "run_script_doc": object(),
                    },
                    on_save=MagicMock(),
                )
        assert closed == []
        assert pe.focused() is old_state
        assert pe._proc is proc
        assert launch_mod._REPLACE_CONFIRMED not in old_state.extra
    finally:
        _reset_persistent_editor()


@pytest.mark.parametrize("fail_at", ["resolve", "activate"])
def test_sync_save_with_pending_load_sends_error_when_load_fails(monkeypatch, fail_at: str):
    editor = PersistentEditor()
    monkeypatch.setattr(launch_mod, "get_user_scripts", lambda: {})
    monkeypatch.setattr(launch_mod, "build_xdl_script_picker_state", lambda doc, scripts: {})
    if fail_at == "resolve":
        def _fail_resolve(doc, st):
            raise RuntimeError("read failed")
        monkeypatch.setattr(launch_mod, "resolve_run_script_selection", _fail_resolve)
    else:
        monkeypatch.setattr(launch_mod, "resolve_run_script_selection", lambda doc, st: ("S2", "y"))
        def _fail_activate(msg, on_save, on_closed):
            raise RuntimeError("activate failed")
        monkeypatch.setattr(launch_mod, "_activate_load", _fail_activate)

    state = launch_mod.EditorSessionState(
        "sid1",
        "run_script",
        {"script_name": "S1"},
        on_save=lambda *_a: {"type": "saved", "ok": True},
        on_closed=lambda: None,
    )
    state.pending_load = {"type": "load", "mode": "run_script", "code": "stale", "run_script_doc": object()}
    state.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    state.pending_on_closed = lambda: None
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, *, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid1", "code": "x", "action": "save"})
    assert sent[0]["type"] == "saved"
    assert sent[0].get("load_follows") is True
    assert any(frame.get("type") == "error" and frame.get("action") == "save" for frame in sent[1:])


def test_save_script_requested_ok_sends_load_follows_and_rereads_run_script(monkeypatch):
    editor = PersistentEditor()
    activated: list[dict] = []
    closed_calls: list[str] = []
    monkeypatch.setattr(
        launch_mod,
        "_activate_load",
        lambda msg, on_save, on_closed: activated.append(dict(msg)),
    )
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda kind, msg, **kw: kw["send"]({
            "type": "scripts_list",
            "sections": [],
            "status_ok_text": "Saved.",
        }),
    )
    doc_sentinel = object()
    monkeypatch.setattr(launch_mod, "get_user_scripts", lambda: {"S1": "new_code"})
    monkeypatch.setattr(launch_mod, "build_xdl_script_picker_state", lambda doc, scripts: {"doc": doc})
    monkeypatch.setattr(launch_mod, "resolve_run_script_selection", lambda doc, st: ("S1", "re_read_code"))

    state = launch_mod.EditorSessionState(
        "sid1",
        "run_script",
        {"script_name": "S1"},
        on_save=lambda *_a: {"type": "saved", "ok": True},
        on_closed=lambda: closed_calls.append("closed"),
    )
    state.pending_load = {
        "type": "load",
        "mode": "run_script",
        "code": "stale_code",
        "run_script_doc": doc_sentinel,
    }
    state.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    state.pending_on_closed = lambda: None
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, *, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({
        "type": "save_script",
        "session_id": "sid1",
        "name": "S1",
        "code": "new_code",
        "origin": "user",
        "requested": True,
    })
    assert sent[0]["type"] == "scripts_list"
    assert sent[0].get("load_follows") is True
    assert closed_calls == ["closed"]
    assert "sid1" not in editor.sessions
    assert len(activated) == 1
    assert activated[0]["code"] == "re_read_code"
    assert activated[0]["selected_script_name"] == "S1"
    assert activated[0]["script_name"] == "S1"


def test_save_script_requested_refused_drops_pending_load(monkeypatch):
    editor = PersistentEditor()
    activated: list[dict] = []
    monkeypatch.setattr(
        launch_mod,
        "_activate_load",
        lambda msg, on_save, on_closed: activated.append(dict(msg)),
    )
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda kind, msg, **kw: kw["send"]({
            "type": "scripts_list",
            "sections": [],
            "status_error_text": "Read-only",
        }),
    )
    state = launch_mod.EditorSessionState("sid1", "run_script", {"script_name": "S1"})
    state.pending_load = {"type": "load", "mode": "calc_cell", "code": "next"}
    state.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, *, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({
        "type": "save_script",
        "session_id": "sid1",
        "name": "S1",
        "code": "x",
        "origin": "vision",
        "requested": True,
    })
    assert "load_follows" not in sent[0]
    assert activated == []
    assert state.pending_load is None


def test_save_script_without_requested_leaves_pending_load(monkeypatch):
    editor = PersistentEditor()
    activated: list[dict] = []
    monkeypatch.setattr(
        launch_mod,
        "_activate_load",
        lambda msg, on_save, on_closed: activated.append(dict(msg)),
    )
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda kind, msg, **kw: kw["send"]({
            "type": "scripts_list",
            "sections": [],
            "status_ok_text": "Saved.",
        }),
    )
    state = launch_mod.EditorSessionState("sid1", "run_script", {"script_name": "S1"})
    queued = {"type": "load", "mode": "calc_cell", "code": "next"}
    state.pending_load = queued
    state.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, *, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({
        "type": "save_script",
        "session_id": "sid1",
        "name": "S1",
        "code": "x",
        "origin": "user",
    })
    assert "load_follows" not in sent[0]
    assert activated == []
    assert state.pending_load is queued


def test_save_script_requested_marshal_timeout_clears_pending_and_late_handler_activates_nothing(monkeypatch):
    editor = PersistentEditor()
    activated: list[dict] = []
    late_fn: list[Any] = []
    monkeypatch.setattr(
        launch_mod,
        "_activate_load",
        lambda msg, on_save, on_closed: activated.append(dict(msg)),
    )
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda kind, msg, **kw: kw["send"]({
            "type": "scripts_list",
            "sections": [],
            "status_ok_text": "Saved.",
        }),
    )
    state = launch_mod.EditorSessionState("sid1", "run_script", {"script_name": "S1"})
    state.pending_load = {"type": "load", "mode": "calc_cell", "code": "next"}
    state.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    editor.register_session(state)
    editor.executor = MagicMock()

    def _timeout(fn, *args, **kwargs):
        late_fn.append(fn)
        raise TimeoutError("timed out")

    editor.executor.call.side_effect = _timeout
    sent: list[dict] = []
    editor.send = lambda message, *, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({
        "type": "save_script",
        "session_id": "sid1",
        "name": "S1",
        "code": "x",
        "origin": "user",
        "requested": True,
    })
    assert state.pending_load is None
    assert sent[0]["type"] == "error"

    assert len(late_fn) == 1
    late_fn[0]()
    assert activated == []
    assert "load_follows" not in sent[-1]


def test_save_script_requested_reread_exception_keeps_session_and_sends_error(monkeypatch):
    editor = PersistentEditor()
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda kind, msg, **kw: kw["send"]({
            "type": "scripts_list",
            "sections": [],
            "status_ok_text": "Saved.",
        }),
    )
    monkeypatch.setattr(launch_mod, "get_user_scripts", lambda: {})
    monkeypatch.setattr(launch_mod, "build_xdl_script_picker_state", lambda doc, scripts: {})
    monkeypatch.setattr(
        launch_mod,
        "resolve_run_script_selection",
        lambda *_a: (_ for _ in ()).throw(RuntimeError("read failed")),
    )
    state = launch_mod.EditorSessionState("sid1", "run_script", {"script_name": "S1"})
    state.pending_load = {"type": "load", "mode": "run_script", "code": "stale", "run_script_doc": object()}
    state.pending_on_save = lambda *_a: {"type": "saved", "ok": True}
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, *, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({
        "type": "save_script",
        "session_id": "sid1",
        "name": "S1",
        "code": "x",
        "origin": "user",
        "requested": True,
    })
    assert "sid1" in editor.sessions
    assert any(m.get("type") == "error" for m in sent)


def test_deferred_stale_deliver_does_not_clear_dirty():
    """A Run that finishes after a newer save must not mark the buffer clean."""
    editor = PersistentEditor()
    delivered: dict = {}

    def on_save(*_args: object, **_kwargs: object):
        def _start(deliver):
            delivered["deliver"] = deliver

        return launch_mod.DeferredEditorResult(_start)

    state = launch_mod.EditorSessionState("sid", "run_script", {"script_name": "Demo"}, on_save=on_save)
    state.dirty = True
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, session=None: sent.append(dict(message))  # type: ignore[method-assign]
    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "run"})
    # A later save of the same (session_id, action) replaces the token. The late frame must be a no-op.
    editor._save_tokens[("sid", "run")] = object()
    state.dirty = True
    delivered["deliver"]({"type": "saved", "ok": True, "status_ok_text": "late"})
    assert sent == []
    assert state.dirty is True


def test_deferred_run_tokens_are_keyed_by_session():
    """A deferred Run in session B must not supersede session A's in-flight Run token."""
    editor = PersistentEditor()
    delivered: dict[str, Any] = {}

    def make_on_save(sid: str):
        def on_save(*_args: object, **_kwargs: object):
            def _start(deliver):
                delivered[sid] = deliver

            return launch_mod.DeferredEditorResult(_start)

        return on_save

    state_a = launch_mod.EditorSessionState("sid-a", "run_script", {"script_name": "A"}, on_save=make_on_save("sid-a"))
    state_b = launch_mod.EditorSessionState("sid-b", "run_script", {"script_name": "B"}, on_save=make_on_save("sid-b"))
    state_a.dirty = True
    state_b.dirty = True
    editor.register_session(state_a)
    editor.register_session(state_b)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[tuple[str | None, dict]] = []
    editor.send = lambda message, session=None: sent.append((session.session_id if session else None, dict(message)))  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid-a", "code": "print(1)", "action": "run"})
    editor._dispatch_incoming({"type": "save", "session_id": "sid-b", "code": "print(2)", "action": "run"})

    delivered["sid-a"]({"type": "saved", "ok": True, "status_ok_text": "done-a"})
    delivered["sid-b"]({"type": "saved", "ok": True, "status_ok_text": "done-b"})
    assert [(sid, msg["status_ok_text"]) for sid, msg in sent] == [
        ("sid-a", "done-a"),
        ("sid-b", "done-b"),
    ]
    assert state_a.dirty is True
    assert state_b.dirty is True


def test_refused_second_run_keeps_in_flight_token():
    """A refused second Run must not overwrite the in-flight Run's token."""
    editor = PersistentEditor()
    delivered: dict[str, Any] = {}
    calls = 0

    def on_save(*_args: object, **_kwargs: object):
        nonlocal calls
        calls += 1
        if calls == 1:
            def _start(deliver):
                delivered["deliver"] = deliver

            return launch_mod.DeferredEditorResult(_start, stop=lambda: None)
        return {"type": "error", "message": "A script is already running."}

    state = launch_mod.EditorSessionState("sid", "run_script", {"script_name": "Demo"}, on_save=on_save)
    state.dirty = True
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "run"})
    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(2)", "action": "run"})
    assert len(sent) == 1
    assert sent[0]["type"] == "error"
    assert "already running" in sent[0]["message"]

    delivered["deliver"]({"type": "saved", "ok": True, "status_ok_text": "done"})
    assert len(sent) == 2
    assert sent[1]["type"] == "saved"
    assert sent[1]["action"] == "run"
    assert sent[1]["status_ok_text"] == "done"
    assert state.dirty is True


def test_non_persisted_run_reply_keeps_dirty():
    """An execution reply with persisted=False must not clear the host dirty flag."""
    editor = PersistentEditor()
    delivered: dict[str, Any] = {}

    def on_save(*_args: object, **_kwargs: object):
        def _start(deliver):
            delivered["deliver"] = deliver

        return launch_mod.DeferredEditorResult(_start)

    state = launch_mod.EditorSessionState("sid", "run_script", {"script_name": ""}, on_save=on_save)
    state.dirty = True
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "run"})
    delivered["deliver"]({"type": "saved", "ok": True, "persisted": False, "status_ok_text": "done"})
    assert len(sent) == 1
    assert sent[0]["persisted"] is False
    assert state.dirty is True


def test_end_session_drops_pending_run_token():
    """Ending a session drops its pending Run token so a late deliver sends nothing."""
    editor = PersistentEditor()
    delivered: dict[str, Any] = {}

    def on_save(*_args: object, **_kwargs: object):
        def _start(deliver):
            delivered["deliver"] = deliver

        return launch_mod.DeferredEditorResult(_start)

    state = launch_mod.EditorSessionState("sid", "run_script", {"script_name": "Demo"}, on_save=on_save)
    state.dirty = True
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "run"})
    editor.end_session("sid", call_closed=False)
    delivered["deliver"]({"type": "saved", "ok": True, "status_ok_text": "late"})
    assert sent == []
    assert state.dirty is True


def test_marshal_failure_on_second_run_restores_in_flight_token():
    """A failed marshal on a second Run must restore the in-flight Run's token."""
    editor = PersistentEditor()
    delivered: dict[str, Any] = {}

    def on_save(*_args: object, **_kwargs: object):
        def _start(deliver):
            delivered["deliver"] = deliver

        return launch_mod.DeferredEditorResult(_start)

    state = launch_mod.EditorSessionState("sid", "run_script", {"script_name": "Demo"}, on_save=on_save)
    state.dirty = True
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "run"})
    editor.executor.call.side_effect = RuntimeError("marshal failed")
    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(2)", "action": "run"})
    assert len(sent) == 1
    assert sent[0]["type"] == "error"

    delivered["deliver"]({"type": "saved", "ok": True, "status_ok_text": "done"})
    assert len(sent) == 2
    assert sent[1]["type"] == "saved"
    assert sent[1]["action"] == "run"
    assert sent[1]["status_ok_text"] == "done"
    assert state.dirty is True


def test_run_reply_keeps_dirty_after_same_session_load(monkeypatch: pytest.MonkeyPatch):
    """A Run reply must leave the host dirty flag alone after loading another script in the same session."""
    _reset_persistent_editor()
    pe = launch_mod._PERSISTENT_EDITOR
    executor = MagicMock()
    executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    monkeypatch.setattr(pe, "executor", executor)
    sent: list[dict] = []
    monkeypatch.setattr(pe, "send", lambda message, *, session=None: sent.append(dict(message)))
    delivered: dict[str, Any] = {}

    def on_save(*_args: object, **_kwargs: object):
        def _start(deliver):
            delivered["deliver"] = deliver

        return launch_mod.DeferredEditorResult(_start, stop=lambda: None)

    doc = object()
    try:
        state, _ = launch_mod._register_load_session(
            {
                "type": "load",
                "mode": "run_script",
                "script_name": "Alpha",
                "run_script_doc": doc,
                "doc_uid": "1",
                "code": "1",
            },
            on_save,
            lambda: None,
        )
        pe._dispatch_incoming({"type": "save", "session_id": state.session_id, "code": "1", "action": "run"})
        next_state, _ = launch_mod._register_load_session(
            {
                "type": "load",
                "mode": "run_script",
                "script_name": "Beta",
                "run_script_doc": doc,
                "doc_uid": "1",
                "code": "2",
            },
            on_save,
            lambda: None,
        )
        assert next_state is state
        pe._dispatch_incoming({"type": "dirty", "session_id": state.session_id, "dirty": True})
        assert state.dirty is True

        delivered["deliver"]({"type": "saved", "ok": True})
        assert sent == [{"type": "saved", "ok": True, "action": "run"}]
        assert state.dirty is True
    finally:
        _reset_persistent_editor()


def test_save_during_run_does_not_supersede_run_result_and_tags_action():
    """Saving while a deferred run is in flight must not drop the run's result or overwrite its token."""
    editor = PersistentEditor()
    delivered: dict[str, Any] = {}

    def on_save(_code: str, _plain: bool, _binding: str | None, action: str):
        if action == "save":
            return {"type": "saved", "ok": True, "status_ok_text": "Script saved."}

        def _start(deliver):
            delivered["deliver"] = deliver

        return launch_mod.DeferredEditorResult(_start, stop=lambda: None)

    state = launch_mod.EditorSessionState("sid", "run_script", {"script_name": "Demo"}, on_save=on_save)
    state.dirty = True
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, session=None: sent.append(dict(message))  # type: ignore[method-assign]

    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "run"})
    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "save"})
    assert len(sent) == 1
    assert sent[0]["action"] == "save"
    assert sent[0]["status_ok_text"] == "Script saved."

    delivered["deliver"]({"type": "saved", "ok": True, "status_ok_text": "Script executed successfully."})
    assert len(sent) == 2
    assert sent[1]["action"] == "run"
    assert sent[1]["status_ok_text"] == "Script executed successfully."


def test_deferred_start_failure_sends_error_and_keeps_pending_load():
    editor = PersistentEditor()

    def on_save(*_args: object, **_kwargs: object):
        def _start(_deliver):
            raise RuntimeError("venv missing")

        return launch_mod.DeferredEditorResult(_start)

    state = launch_mod.EditorSessionState("sid", "run_script", {"script_name": "Demo"}, on_save=on_save)
    state.dirty = True
    state.pending_load = {"type": "load", "mode": "calc_cell", "code": "next"}
    editor.register_session(state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[dict] = []
    editor.send = lambda message, session=None: sent.append(dict(message))  # type: ignore[method-assign]
    editor._dispatch_incoming({"type": "save", "session_id": "sid", "code": "print(1)", "action": "run"})
    assert sent and sent[0]["type"] == "error"
    assert "venv missing" in sent[0]["message"]
    assert state.dirty is True
    assert state.pending_load is not None


def test_queue_save_send_failure_clears_pending():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState("sid", "calc_cell", {"cell_address": "A1"})
    state.dirty = True
    pe.register_session(state)

    def _send(_message: dict, session: object = None) -> None:
        del session
        raise RuntimeError("pipe closed")

    pe.send = _send  # type: ignore[method-assign]
    try:
        raised = False
        try:
            launch_mod.queue_save_then_load(
                {"type": "load", "mode": "run_script", "script_name": "Demo", "code": "print(1)"},
                MagicMock(),
                lambda: None,
            )
        except RuntimeError:
            raised = True
        assert raised is True
        assert state.pending_load is None
        assert state.pending_on_save is None
        assert state.pending_on_closed is None
        assert state.dirty is True
    finally:
        _reset_persistent_editor()


def test_dead_editor_does_not_block_a_dirty_replace():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = 1
    pe._proc = proc
    try:
        state, _stamped = launch_mod._register_load_session(
            {"type": "load", "mode": "run_script", "script_name": "Demo"},
            MagicMock(),
            lambda: None,
        )
        state.dirty = True
        replacement, _again = launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "B2", "code": "x = 1"},
            MagicMock(),
            lambda: None,
        )
        assert replacement is not state
        assert state.session_id not in pe.sessions
        assert pe.focused() is replacement
        assert replacement.mode == "calc_cell"
    finally:
        _reset_persistent_editor()


def test_different_target_replaces_focused_session():
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    closed: list[str] = []
    launch_mod._register_load_session(
        {"type": "load", "mode": "calc_cell", "cell_address": "A1"},
        MagicMock(),
        lambda: closed.append("a"),
    )
    launch_mod._register_load_session(
        {"type": "load", "mode": "calc_cell", "cell_address": "B1"},
        MagicMock(),
        lambda: None,
    )
    assert closed == ["a"]
    assert len(pe.sessions) == 1
    assert pe.focused().target["cell_address"] == "B1"  # type: ignore[union-attr]
    pe.sessions.clear()
    pe.focused_id = None


def test_target_switch_with_active_session_calls_on_closed():
    """Switching targets via _register_load_session calls on_closed on old session."""
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    closed: list[str] = []

    try:
        launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "A1"},
            MagicMock(),
            lambda: closed.append("session1_closed"),
        )

        launch_mod._register_load_session(
            {"type": "load", "mode": "calc_cell", "cell_address": "B1"},
            MagicMock(),
            lambda: closed.append("session2_closed"),
        )

        assert "session1_closed" in closed
        assert pe.focused().target["cell_address"] == "B1"  # type: ignore[union-attr]
    finally:
        _reset_persistent_editor()


def test_resolve_editor_python_missing_venv_mentions_settings():
    with patch("plugin.scripting.editor_host.get_config", return_value=""):
        exe, err = launch_mod.resolve_editor_python()
    assert exe is None
    assert "Settings → Python" in err
    assert "WriterAgent Settings" not in err


def test_launch_monaco_spawn_oserror_uses_product_display_name():
    ctx = MagicMock()
    with patch.object(launch_mod, "_PERSISTENT_EDITOR") as mock_persistent:
        mock_persistent.is_running = False
        with patch.object(launch_mod, "spawn_editor_process", side_effect=OSError("boom")):
            with patch("plugin.scripting.editor_host.msgbox_with_report") as box:
                with patch("plugin.scripting.editor_host.product_display_name", return_value="LibrePy"):
                    ok = launch_mod.launch_monaco_editor(
                        ctx,
                        exe="/venv/bin/python",
                        load_message={"type": "load", "code": "print(1)"},
                        on_save=MagicMock(),
                    )
    assert ok is False
    box.assert_called_once()
    assert box.call_args[0][1] == "LibrePy"
    assert box.call_args.kwargs.get("report_title") == "Python editor spawn failed"


def test_mode_switch_from_run_script_to_calc_cell_dispatches_save():
    from plugin.scripting.editor_host import EditorSessionState

    editor = PersistentEditor()
    cell_saved: list[dict] = []

    def on_cell_save(code: str, save_as_plain: bool, data_binding: str | None, action: str):
        cell_saved.append({"code": code, "plain": save_as_plain, "binding": data_binding, "action": action})
        return {"type": "saved", "ok": True, "status_ok_text": "Saved."}

    # Simulate run_script session registering then ending (closing)
    run_state = EditorSessionState("sid-run", "run_script", {"resource": "run_script"})
    editor.register_session(run_state)
    editor.end_session("sid-run", call_closed=True)

    # Now open calc_cell session
    cell_state = EditorSessionState("sid-cell", "calc_cell", {"cell_address": "A1"}, on_save=on_cell_save)
    editor.register_session(cell_state)
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()

    sent: list[tuple] = []
    editor.send = lambda msg, session=None: sent.append((msg, session))  # type: ignore[method-assign]

    # Dispatch incoming save from cell editor
    editor._dispatch_incoming({
        "type": "save",
        "session_id": "sid-cell",
        "code": "result = 42",
        "save_as_plain": False,
        "data_binding": "",
        "action": "cell_save",
    })

    assert len(cell_saved) == 1
    assert cell_saved[0]["code"] == "result = 42"
    assert cell_saved[0]["action"] == "cell_save"
    assert len(sent) == 1
    assert sent[0][0]["type"] == "saved"
    assert sent[0][0]["status_ok_text"] == "Saved."


@pytest.mark.parametrize(
    "read_effect",
    [None, ValueError("bad frame")],
    ids=["clean_eof", "read_exception"],
)
def test_reader_end_releases_live_child(monkeypatch: pytest.MonkeyPatch, read_effect: Exception | None) -> None:
    """Stdout EOF or a read error with the child still alive must release the process and end its sessions."""
    editor = PersistentEditor()
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdout = MagicMock()
    editor._proc = proc
    closed_calls = 0

    def _on_closed() -> None:
        nonlocal closed_calls
        closed_calls += 1

    editor.register_session(
        launch_mod.EditorSessionState("sid-1", "calc_cell", {"cell_address": "A1"}, on_closed=_on_closed)
    )
    killed: list[Any] = []
    monkeypatch.setattr(launch_mod, "kill_process_tree", lambda p: killed.append(p))

    read_kw: dict[str, Any] = {"side_effect": read_effect} if read_effect is not None else {"return_value": None}
    with patch.object(editor, "_read_incoming", **read_kw):
        editor._read_loop(proc, None)

    assert killed == [proc]
    proc.wait.assert_called_once()
    proc.stdin.close.assert_called_once()
    proc.stdout.close.assert_called_once()
    assert editor._proc is None
    assert editor.sessions == {}
    assert closed_calls == 1


def test_reader_releases_child_that_exited_by_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child that exited on its own must still have its process tree killed, pipes closed, and sessions ended."""
    editor = PersistentEditor()
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.stdin = MagicMock()
    proc.stdout = MagicMock()
    editor._proc = proc
    closed_calls = 0

    def _on_closed() -> None:
        nonlocal closed_calls
        closed_calls += 1

    editor.register_session(
        launch_mod.EditorSessionState("sid-1", "calc_cell", {"cell_address": "A1"}, on_closed=_on_closed)
    )
    killed: list[Any] = []
    monkeypatch.setattr(launch_mod, "kill_process_tree", lambda p: killed.append(p))

    with patch.object(editor, "_read_incoming", return_value=None):
        editor._read_loop(proc, None)

    assert killed == [proc]
    proc.wait.assert_not_called()
    proc.stdin.close.assert_called_once()
    proc.stdout.close.assert_called_once()
    assert editor._proc is None
    assert editor.sessions == {}
    assert closed_calls == 1


def test_reader_finished_ignores_superseded_process(monkeypatch: pytest.MonkeyPatch) -> None:
    editor = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdout = MagicMock()
    replacement = MagicMock()
    editor._proc = replacement
    killed: list[Any] = []
    monkeypatch.setattr(launch_mod, "kill_process_tree", lambda p: killed.append(p))
    seen_procs: list[Any] = []

    def _record_read(read_proc: Any, _stdout: Any) -> None:
        seen_procs.append(read_proc)

    with patch.object(editor, "_handle_disconnect") as disconnect:
        with patch.object(editor, "_read_incoming", side_effect=_record_read):
            editor._read_loop(proc, None)

    assert seen_procs == [proc]
    assert killed == []
    disconnect.assert_not_called()
    assert editor._proc is replacement
    proc.stdout.close.assert_called_once()
    proc.stdin.close.assert_not_called()


def test_spawn_editor_process_scrubs_env_and_does_not_register(monkeypatch: pytest.MonkeyPatch) -> None:
    import plugin.framework.managed_subprocess as ms

    mock_popen = MagicMock()
    mock_popen.poll.return_value = None
    captured_calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> MagicMock:
        captured_calls.append((cmd, kwargs["env"]))
        return mock_popen

    monkeypatch.setattr(ms.subprocess, "Popen", fake_popen)
    drain_mock = MagicMock(side_effect=AssertionError("drain"))
    monkeypatch.setattr(ms, "start_stderr_drain", drain_mock)
    monkeypatch.setattr("plugin.scripting.sandbox.detect_sandbox", lambda: "flatpak")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/lo/lib")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("PYTHONHOME", "/usr/lib/libreoffice/program")

    instances_before = set(_instances)

    try:
        proc = launch_mod.spawn_editor_process("/venv/bin/python")
        assert proc is mock_popen
        assert len(captured_calls) == 1
        argv, env = captured_calls[0]
        assert argv[:2] == ["flatpak-spawn", "--host"]
        assert argv[-1] == launch_mod._EDITOR_MAIN
        assert env["WRITERAGENT_EDITOR_ASSETS"] == launch_mod._ASSETS_DIR
        assert env["LD_LIBRARY_PATH"] == "/opt/lo/lib"
        assert "OPENAI_API_KEY" not in env
        assert "PYTHONHOME" not in env
        assert _instances == instances_before
        drain_mock.assert_not_called()
    finally:
        for inst in list(_instances):
            if inst not in instances_before:
                _unregister_instance(inst)


def test_spawn_editor_process_oserror_is_not_wrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plugin.framework.managed_subprocess as ms

    monkeypatch.setattr(ms.subprocess, "Popen", MagicMock(side_effect=OSError("exec failed")))
    instances_before = set(_instances)

    with pytest.raises(OSError, match=r"^exec failed$"):
        launch_mod.spawn_editor_process("/venv/bin/python")

    assert _instances == instances_before


def test_persistent_editor_terminate_signals_live_child_without_managed_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editor = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdout = MagicMock()
    proc.stderr = MagicMock()
    editor._proc = proc

    killed_procs: list[Any] = []
    monkeypatch.setattr(launch_mod, "kill_process_tree", lambda p: killed_procs.append(p))
    monkeypatch.setattr(launch_mod.ManagedSubprocess, "close", MagicMock(side_effect=AssertionError("close called")), raising=False)
    monkeypatch.setattr(launch_mod.ManagedSubprocess, "kill_tree", MagicMock(side_effect=AssertionError("kill_tree called")))

    editor.terminate()

    assert killed_procs == [proc]
    proc.wait.assert_called_once()
    proc.kill.assert_not_called()
    assert editor._proc is None


def test_persistent_editor_terminate_hands_unreaped_leader_to_reaper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editor = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdout = MagicMock()
    proc.stderr = MagicMock()
    proc.wait.side_effect = subprocess.TimeoutExpired(cmd="editor", timeout=2)
    editor._proc = proc

    killed_procs: list[Any] = []
    abandoned_procs: list[Any] = []
    monkeypatch.setattr(launch_mod, "kill_process_tree", lambda p: killed_procs.append(p))
    monkeypatch.setattr(launch_mod.ManagedSubprocess, "abandon", lambda self: abandoned_procs.append(self.popen))
    monkeypatch.setattr(launch_mod.ManagedSubprocess, "close", MagicMock(side_effect=AssertionError("close called")), raising=False)
    monkeypatch.setattr(launch_mod.ManagedSubprocess, "kill_tree", MagicMock(side_effect=AssertionError("kill_tree called")))

    editor.terminate()

    assert killed_procs == [proc]
    assert abandoned_procs == [proc]
    proc.wait.assert_called_once()
    proc.kill.assert_not_called()
    assert editor._proc is None


def test_persistent_editor_terminate_kills_tree_when_leader_already_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reaped leader still gets kill_process_tree; wait and proc.kill stay off."""
    editor = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.stdin = MagicMock()
    proc.stdout = MagicMock()
    proc.stderr = MagicMock()
    editor._proc = proc

    killed_procs: list[Any] = []
    monkeypatch.setattr(launch_mod, "kill_process_tree", lambda p: killed_procs.append(p))

    editor.terminate()

    assert killed_procs == [proc]
    proc.wait.assert_not_called()
    proc.kill.assert_not_called()
    assert editor._proc is None


def test_persistent_editor_terminate_swallows_kill_oserror_and_closes_stdin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """terminate closes only stdin; the reader thread and stderr drain own stdout and stderr."""
    editor = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdout = MagicMock()
    proc.stderr = MagicMock()
    editor._proc = proc

    monkeypatch.setattr(launch_mod, "kill_process_tree", MagicMock(side_effect=OSError("gone")))

    editor.terminate()

    proc.stdin.close.assert_called_once()
    proc.stdout.close.assert_not_called()
    proc.stderr.close.assert_not_called()
    assert editor._proc is None


def test_terminate_persistent_editor_resets_run_script_doc():
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    pe.run_script_doc = None
    pe.run_script_doc_url = None
    pe.sessions["sid"] = launch_mod.EditorSessionState("sid", "run_script", {"script_name": "demo"})
    pe.focused_id = "sid"
    pe.run_script_doc = object()
    pe.run_script_doc_url = "file:///demo"
    try:
        with patch.object(pe, "terminate") as term:
            launch_mod.terminate_persistent_editor()
        term.assert_called_once()
        assert pe.sessions == {}
        assert pe.focused_id is None
        assert pe.run_script_doc is None
        assert pe.run_script_doc_url is None
    finally:
        _reset_persistent_editor()


def test_terminate_persistent_editor_calls_on_closed_and_empties_sessions():
    """terminate_persistent_editor must call on_closed on active sessions and empty sessions."""
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    closed: list[str] = []

    try:
        state = launch_mod.EditorSessionState(
            session_id="s1",
            mode="calc_cell",
            target={"cell": "A1"},
            on_closed=lambda: closed.append("state"),
        )
        pe.register_session(state)
        with patch.object(pe, "terminate"):
            launch_mod.terminate_persistent_editor()

        assert "state" in closed
        assert pe.sessions == {}
    finally:
        _reset_persistent_editor()


def test_launch_after_child_death_ends_stale_session_and_keeps_run_script_doc(monkeypatch: pytest.MonkeyPatch):
    """Dead child triggers terminate (purge + tree kill + stdin close) before setting the new run_script_doc."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    dead_proc = MagicMock()
    dead_proc.poll.return_value = 1
    dead_proc.stdin = MagicMock()
    pe._proc = dead_proc

    closed: list[str] = []
    old_state = launch_mod.EditorSessionState(
        "old-sid",
        "run_script",
        {"script_name": "old"},
        on_closed=lambda: closed.append("old"),
    )
    pe.register_session(old_state)
    pe.run_script_doc = object()

    new_proc = MagicMock()
    new_proc.poll.return_value = None
    mock_doc = MagicMock()
    sent_messages: list[dict] = []
    killed: list[Any] = []
    monkeypatch.setattr(launch_mod, "kill_process_tree", lambda p: killed.append(p))

    try:
        with patch.object(launch_mod, "spawn_editor_process", return_value=new_proc):
            with patch.object(pe, "start", side_effect=lambda p: setattr(pe, "_proc", p)):
                with patch.object(pe, "wait_for_ready", return_value=True):
                    with patch.object(launch_mod, "run_in_background"):
                        with patch.object(pe, "send", side_effect=lambda msg, **_kw: sent_messages.append(msg)):
                            ok = launch_mod.launch_monaco_editor(
                                MagicMock(),
                                exe="/venv/bin/python",
                                load_message={
                                    "type": "load",
                                    "mode": "run_script",
                                    "run_script_doc": mock_doc,
                                    "script_name": "new",
                                },
                                on_save=MagicMock(),
                            )
        assert ok is True
        assert killed == [dead_proc]
        dead_proc.stdin.close.assert_called_once()
        assert closed == ["old"]
        assert "old-sid" not in pe.sessions
        assert pe.run_script_doc is mock_doc
        assert len(sent_messages) == 1
        assert sent_messages[0]["session_id"] != "old-sid"
    finally:
        _reset_persistent_editor()


def test_handle_disconnect_clears_run_script_document():
    """Unexpected editor exit must drop the launch document the picker targets."""
    editor = PersistentEditor()
    editor.ctx = MagicMock()
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    closed: list[str] = []
    editor.register_session(
        launch_mod.EditorSessionState(
            "sid",
            "run_script",
            {"script_name": "demo"},
            on_closed=lambda: closed.append("closed"),
        )
    )
    editor.run_script_doc = object()
    editor.run_script_doc_url = "file:///demo"

    editor._handle_disconnect(list(editor.sessions))

    assert closed == ["closed"]
    assert editor.sessions == {}
    assert editor.focused_id is None
    assert editor.run_script_doc is None
    assert editor.run_script_doc_url is None


def test_handle_disconnect_keeps_replacement_launch_document():
    """A session registered from on_closed keeps the launch document it set."""
    editor = PersistentEditor()
    editor.ctx = MagicMock()
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    replacement_doc = object()

    def _closed() -> None:
        editor.register_session(
            launch_mod.EditorSessionState("new", "run_script", {"script_name": "other"})
        )
        editor.run_script_doc = replacement_doc
        editor.run_script_doc_url = "file:///new"

    editor.register_session(
        launch_mod.EditorSessionState(
            "old",
            "run_script",
            {"script_name": "demo"},
            on_closed=_closed,
        )
    )
    editor.run_script_doc = object()
    editor.run_script_doc_url = "file:///old"

    editor._handle_disconnect(list(editor.sessions))

    assert "old" not in editor.sessions
    assert "new" in editor.sessions
    assert editor.focused_id == "new"
    assert editor.run_script_doc is replacement_doc
    assert editor.run_script_doc_url == "file:///new"


def test_handle_disconnect_runs_on_closed_once_after_launch_purge():
    """Ending a session by id in disconnect must not re-run on_closed after end_all_sessions."""
    editor = PersistentEditor()
    editor.executor = MagicMock()
    editor.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    calls = 0

    def _on_closed() -> None:
        nonlocal calls
        calls += 1

    editor.register_session(
        launch_mod.EditorSessionState("sid-1", "calc_cell", {"cell_address": "A1"}, on_closed=_on_closed)
    )
    ids = list(editor.sessions)
    editor.end_all_sessions()
    editor._handle_disconnect(ids)
    assert calls == 1


@pytest.mark.parametrize("failure_mode", ["spawn_oserror", "ready_timeout", "early_exit"])
def test_failed_launch_does_not_pin_run_script_doc(monkeypatch: pytest.MonkeyPatch, failure_mode: str) -> None:
    """Spawn failure, ready timeout, and early exit must never leave run_script_doc pinned."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    doc = MagicMock()
    monkeypatch.setattr(launch_mod, "kill_process_tree", lambda _p: None)
    monkeypatch.setattr(launch_mod, "msgbox_with_report", MagicMock())
    monkeypatch.setattr(launch_mod, "run_in_background", MagicMock())

    proc = MagicMock()
    proc.stdin = MagicMock()
    proc.poll.return_value = 1 if failure_mode == "early_exit" else None

    try:
        if failure_mode == "spawn_oserror":
            spawn_patch = patch.object(launch_mod, "spawn_editor_process", side_effect=OSError("boom"))
            ready_ret = True
        else:
            spawn_patch = patch.object(launch_mod, "spawn_editor_process", return_value=proc)
            ready_ret = failure_mode != "ready_timeout"

        with spawn_patch:
            with patch.object(pe, "start", side_effect=lambda p: setattr(pe, "_proc", p)):
                with patch.object(pe, "wait_for_ready", return_value=ready_ret):
                    ok = launch_mod.launch_monaco_editor(
                        MagicMock(),
                        exe="/venv/bin/python",
                        load_message={
                            "type": "load",
                            "mode": "run_script",
                            "run_script_doc": doc,
                            "script_name": "demo",
                        },
                        on_save=MagicMock(),
                    )
        assert ok is False
        assert pe.run_script_doc is None
        assert pe.run_script_doc_url is None
    finally:
        _reset_persistent_editor()


def test_switch_to_run_script_gives_picker_the_launch_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """Switching from a calc_cell session to run_script must preserve run_script_doc for the picker."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    doc = MagicMock()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe.register_session(launch_mod.EditorSessionState("sid-cell", "calc_cell", {"cell_address": "A1"}))
    pe.send = MagicMock(side_effect=_answer_flush(pe))
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    pe.executor.pending_work_count.return_value = 0

    captured: dict[str, Any] = {}

    def _capture_picker(kind: str, msg: dict[str, Any], **kwargs: Any) -> bool:
        captured["kind"] = kind
        captured["msg"] = msg
        captured.update(kwargs)
        return True

    monkeypatch.setattr(launch_mod, "document_scripts_identity", lambda _d: "file:///sheet.ods")
    monkeypatch.setattr(launch_mod, "handle_editor_script_message", _capture_picker)

    try:
        with patch.object(type(pe), "is_running", new=property(lambda self: True)):
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={
                    "type": "load",
                    "mode": "run_script",
                    "run_script_doc": doc,
                    "script_name": "demo",
                },
                on_save=MagicMock(),
            )
        assert ok is True
        assert pe.focused_id is not None
        pe._dispatch_incoming({"type": "request_scripts", "session_id": pe.focused_id})
        assert captured["session_doc"] is doc
        assert captured["session_doc_url"] == "file:///sheet.ods"
    finally:
        pe.executor = launch_mod.main
        _reset_persistent_editor()


def test_venv_path_change_clears_webview_probe_failure_cache():
    exe = "/tmp/writeragent-probe-config-python"
    launch_mod.reset_webview_probe_state_for_tests()
    launch_mod._PROBE_CACHE[exe] = (True, "ok")
    launch_mod._PROBE_FAILURE_CACHE[exe] = (10**12, (False, "no"))
    try:
        with patch.object(launch_mod, "resolve_editor_python", return_value=(None, "")):
            with patch.object(launch_mod, "terminate_persistent_editor"):
                launch_mod._on_config_changed(key="scripting.python_venv_path")
        assert exe not in launch_mod._PROBE_CACHE
        assert exe not in launch_mod._PROBE_FAILURE_CACHE
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_send_untracked_type_still_writes_frame():
    pe = PersistentEditor()
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    mock_proc.stdin = io.BytesIO()
    pe._proc = mock_proc

    pe.send({"type": "validate_result"})

    initial_len = len(mock_proc.stdin.getvalue())
    assert initial_len > 0

    pe.send({"type": "load", "code": "x"})
    assert len(mock_proc.stdin.getvalue()) > initial_len


def test_send_sees_none_proc_as_runtimeerror():
    pe = PersistentEditor()
    assert pe._proc is None
    with pytest.raises(RuntimeError, match="No editor process is running"):
        pe.send({"type": "load"})


def test_terminate_during_send_does_not_raise_attributeerror():
    pe = PersistentEditor()
    poll_started = threading.Event()
    unblock_poll = threading.Event()

    proc = MagicMock()

    def fake_poll():
        poll_started.set()
        unblock_poll.wait(timeout=5.0)
        return None

    proc.poll.side_effect = fake_poll
    proc.stdin = io.BytesIO()
    pe._proc = proc

    send_exc: list[Exception] = []

    def _do_send():
        try:
            pe.send({"type": "load", "code": "pass"})
        except Exception as e:
            send_exc.append(e)

    def _do_terminate():
        pe.terminate()

    t_send = threading.Thread(target=_do_send)
    t_term = threading.Thread(target=_do_terminate)

    t_send.start()
    assert poll_started.wait(timeout=5.0)
    t_term.start()
    time.sleep(0.05)
    unblock_poll.set()

    t_send.join(timeout=5.0)
    t_term.join(timeout=5.0)

    assert not t_send.is_alive()
    assert not t_term.is_alive()
    assert all(not isinstance(e, AttributeError) for e in send_exc)
    for e in send_exc:
        assert isinstance(e, RuntimeError)
    assert pe._proc is None


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows joins a blocking write thread; closing an in-process pipe while blocked in CRT write crashes",
)
def test_send_unread_pipe_times_out_and_terminates(monkeypatch):
    monkeypatch.setattr(launch_mod, "VENV_IPC_WRITE_TIMEOUT_SEC", 0.2)
    _reset_persistent_editor()
    read_fd, write_fd = os.pipe()
    try:
        import fcntl

        fcntl.fcntl(write_fd, fcntl.F_SETPIPE_SZ, 4096)
    except (ImportError, AttributeError, OSError):
        pass
    writer = os.fdopen(write_fd, "wb", buffering=0)

    try:
        pe = launch_mod._PERSISTENT_EDITOR
        closed_calls: list[str] = []
        state = launch_mod.EditorSessionState(
            session_id="s1",
            mode="calc_cell",
            target={"cell": "A1"},
            on_closed=lambda: closed_calls.append("closed"),
        )
        pe.register_session(state)

        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdin = writer
        proc.stdout = None
        proc.stderr = None
        pe._proc = proc

        captured_exc: list[Exception] = []

        def _do_send():
            try:
                pe.send({"type": "load", "code": "x" * (200 * 1024)})
            except Exception as exc:
                captured_exc.append(exc)

        t = threading.Thread(target=_do_send)
        t.start()
        t.join(5.0)

        assert not t.is_alive()
        assert len(captured_exc) == 1
        exc = captured_exc[0]
        assert isinstance(exc, RuntimeError)
        assert "Editor unresponsive" in str(exc)
        proc.kill.assert_called()
        assert pe._proc is None
        assert pe.sessions == {}
        assert len(closed_calls) == 1
    finally:
        try:
            writer.close()
        except Exception:
            pass
        try:
            os.close(read_fd)
        except OSError:
            pass
        _reset_persistent_editor()


def test_send_oversize_payload_raises_valueerror_and_preserves_proc(monkeypatch):
    pe = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = io.BytesIO()
    pe._proc = proc

    monkeypatch.setattr("plugin.scripting.editor_ipc.DEFAULT_MAX_PAYLOAD_BYTES", 10)
    with pytest.raises(ValueError) as excinfo:
        pe.send({"type": "load", "code": "x" * 100})

    msg = str(excinfo.value)
    assert "exceeds maximum payload size" in msg
    assert any(char.isdigit() for char in msg)
    assert proc.stdin.getvalue() == b""
    assert pe._proc is proc


def test_is_running_captures_proc_once():
    pe = PersistentEditor()
    proc = MagicMock()

    def null_proc():
        pe._proc = None
        return None

    proc.poll.side_effect = null_proc
    pe._proc = proc
    # First access captures proc before poll nulls pe._proc; returns True and does not raise AttributeError.
    assert pe.is_running is True
    # Now that pe._proc is None, subsequent access returns False.
    assert pe.is_running is False

    # Same shape for one wait_for_ready iteration: patch process_events_to_idle
    # and use a timeout so the loop body runs; poll nulls _proc; no AttributeError.
    pe._proc = proc
    with patch("plugin.framework.vcl_pumping.process_events_to_idle"):
        assert pe.wait_for_ready(MagicMock(), timeout_sec=0.1) is False


def test_wait_for_ready_never_ready_live_child_returns_false() -> None:
    pe = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    t0 = time.monotonic()
    assert pe.wait_for_ready(MagicMock(), timeout_sec=0.2) is False
    assert time.monotonic() - t0 >= 0.15


def test_wait_for_ready_event_set_returns_true_immediately() -> None:
    pe = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    pe._ready_event.set()
    t0 = time.monotonic()
    assert pe.wait_for_ready(MagicMock(), timeout_sec=5.0) is True
    assert time.monotonic() - t0 < 1.0


def test_wait_for_ready_under_drain_owner_returns_false_near_deadline() -> None:
    pe = PersistentEditor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    t0 = time.monotonic()
    with drain_owner_scope("test"):
        assert pe.wait_for_ready(MagicMock(), timeout_sec=0.3) is False
    elapsed = time.monotonic() - t0
    assert 0.25 <= elapsed < 1.0


def test_queue_save_then_load_false_without_focused_session():
    _reset_persistent_editor()
    res = launch_mod.queue_save_then_load(
        {"type": "load", "mode": "calc_cell", "code": "x = 1"},
        MagicMock(),
        lambda: None,
    )
    assert res is False
    assert launch_mod._PERSISTENT_EDITOR.sessions == {}


def test_prepare_save_cancel_when_focused_session_disappears():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState(
        "sid-cell",
        "calc_cell",
        {"cell_address": "C3"},
        on_save=MagicMock(),
    )
    state.dirty = True
    pe.register_session(state)
    sent: list[dict] = []

    pe.send = _answer_flush(pe, sent)  # type: ignore[method-assign]

    def _confirm_and_clear(_ctx: object, _label: str) -> str:
        pe.sessions.clear()
        pe.focused_id = None
        return "save"

    try:
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", side_effect=_confirm_and_clear):
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={
                    "type": "load",
                    "mode": "run_script",
                    "script_name": "Demo",
                    "code": "print(1)",
                },
                on_save=MagicMock(),
            )
        assert ok is True
        assert sent == []
        assert state.pending_load is None
    finally:
        _reset_persistent_editor()


def test_queue_save_then_load_true_when_request_sent():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState("sid", "calc_cell", {"cell_address": "A1"})
    state.dirty = True
    pe.register_session(state)
    sent: list[dict] = []

    def _send(message: dict, session: object = None) -> None:
        sent.append(dict(message))

    pe.send = _send  # type: ignore[method-assign]
    try:
        res = launch_mod.queue_save_then_load(
            {"type": "load", "mode": "run_script", "script_name": "Demo", "code": "print(1)"},
            MagicMock(),
            lambda: None,
        )
        assert res is True
        assert state.pending_load is not None
        assert [m["type"] for m in sent] == ["request_save"]
    finally:
        _reset_persistent_editor()


@pytest.mark.parametrize(
    ("kwargs", "expect_terminate"),
    [
        ({"key": "scripting.force_internal_script_editor"}, True),
        ({"key": "", "keys": ("scripting.force_internal_script_editor",)}, True),
        ({"key": "audio.tts_enabled"}, False),
    ],
    ids=["force_internal_key", "force_internal_keys", "unrelated_key"],
)
def test_on_config_changed_force_internal_and_unrelated_preserve_probe_cache(kwargs, expect_terminate):
    exe = "/tmp/writeragent-probe-force-internal"
    launch_mod._PROBE_CACHE[exe] = (True, "ok")
    try:
        with patch.object(launch_mod, "terminate_persistent_editor") as mock_term:
            launch_mod._on_config_changed(**kwargs)
            assert mock_term.call_count == (1 if expect_terminate else 0)
            assert exe in launch_mod._PROBE_CACHE
    finally:
        launch_mod._PROBE_CACHE.pop(exe, None)


def test_launch_enriches_load_when_sent():
    ctx = MagicMock()
    sent_messages: list[dict] = []
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None

    def fake_send(msg: dict, **_kw: object) -> None:
        sent_messages.append(msg)

    pe.send = fake_send  # type: ignore[method-assign]
    try:
        with patch.object(type(pe), "is_running", new=property(lambda self: True)):
            pe._proc = mock_proc
            ok = launch_mod.launch_monaco_editor(
                ctx,
                exe="/venv/bin/python",
                load_message={"type": "load", "code": "print(1)", "mode": "calc_cell", "cell_address": "A1"},
                on_save=MagicMock(),
            )

        assert ok is True
        assert sent_messages[0]["type"] == "load"
        assert "ui" in sent_messages[0]
        assert "theme" in sent_messages[0]
    finally:
        _reset_persistent_editor()


def test_launch_enriches_pending_load_when_save_is_queued():
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState(
        "sid-cell",
        "calc_cell",
        {"cell_address": "C3"},
        on_save=MagicMock(),
    )
    state.dirty = True
    pe.register_session(state)
    sent: list[dict] = []

    pe.send = _answer_flush(pe, sent)  # type: ignore[method-assign]
    try:
        mock_doc = object()
        with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="save"):
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={
                    "type": "load",
                    "mode": "run_script",
                    "script_name": "Demo",
                    "code": "print(1)",
                    "run_script_doc": mock_doc,
                },
                on_save=MagicMock(),
            )
        assert ok is True
        assert [msg["type"] for msg in sent] == ["request_save"]
        assert state.pending_load is not None
        assert "ui" in state.pending_load
        assert state.pending_load["mode"] == "run_script"
        assert state.pending_load["run_script_doc"] is mock_doc
    finally:
        _reset_persistent_editor()


def test_editor_save_marshal_error_reports_and_clears_pending():
    for exc in (RuntimeError("AsyncCallback unavailable"), SendCancelled()):
        pe = PersistentEditor()
        pe.ctx = MagicMock()
        pe.executor = MagicMock()
        pe.executor.call.side_effect = exc
        state = launch_mod.EditorSessionState(session_id="s1", mode="calc_cell", target={"cell": "A1"})
        state.pending_load = {"code": "y = 2"}
        state.pending_on_save = MagicMock()
        state.pending_on_closed = MagicMock()
        state.dirty = True
        pe.register_session(state)
        sent: list[dict] = []

        def _send(message, *, session=None):
            sent.append(message)

        pe.send = _send  # type: ignore[method-assign]
        pe._dispatch_incoming({"type": "save", "code": "x = 1", "session_id": "s1"})
        assert pe._save_tokens == {}
        assert state.pending_load is None
        assert state.pending_on_save is None
        assert state.pending_on_closed is None
        assert state.dirty is True
        assert sent and sent[0]["message"] == "Saving the script failed."
        assert "timed out" not in sent[0]["message"]


def test_editor_script_picker_marshal_error_sends_error_frame():
    for exc in (RuntimeError("AsyncCallback unavailable"), SendCancelled()):
        pe = PersistentEditor()
        pe.ctx = MagicMock()
        pe.executor = MagicMock()
        pe.executor.call.side_effect = exc
        sent: list[dict] = []

        def _send(message, *, session=None):
            sent.append(message)

        pe.send = _send  # type: ignore[method-assign]
        pe._dispatch_incoming({"type": "request_scripts"})
        assert sent and sent[0]["message"] == "The script list update failed."


def test_editor_close_marshal_error_stays_in_dispatch():
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = RuntimeError("AsyncCallback unavailable")
    on_closed_mock = MagicMock()
    state = launch_mod.EditorSessionState(
        session_id="s1",
        mode="calc_cell",
        target={"cell": "A1"},
        on_closed=on_closed_mock,
    )
    pe.register_session(state)
    pe._dispatch_incoming({"type": "closed", "session_id": "s1"})
    on_closed_mock.assert_not_called()
    assert "s1" in pe.sessions
    assert pe.executor.call.call_args.kwargs["bound_scope"] is None


def test_handle_disconnect_marshal_error_stays_in_handler():
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = RuntimeError("AsyncCallback unavailable")
    state = launch_mod.EditorSessionState(
        session_id="s1",
        mode="calc_cell",
        target={"cell": "A1"},
    )
    pe.register_session(state)
    pe._handle_disconnect(list(pe.sessions))
    assert "s1" in pe.sessions


def test_picker_unknown_session_does_not_run_or_stamp_focused():
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.send = MagicMock()
    live_state = launch_mod.EditorSessionState(session_id="sid-live", mode="calc_cell", target={"cell": "A1"})
    pe.register_session(live_state)

    with patch("plugin.scripting.editor_host.handle_editor_script_message") as mock_handler:
        pe._dispatch_incoming({"type": "request_scripts", "session_id": "sid-dead"})
        mock_handler.assert_not_called()
        pe.executor.call.assert_not_called()
        pe.send.assert_not_called()


def test_picker_known_session_still_dispatches():
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    pe.send = MagicMock()
    live_state = launch_mod.EditorSessionState(session_id="sid-live", mode="calc_cell", target={"cell": "A1"})
    pe.register_session(live_state)

    def fake_handler(kind, msg, *, session_doc, session_doc_url, send):
        send({"type": "scripts_list"})
        return True

    with patch("plugin.scripting.editor_host.handle_editor_script_message", side_effect=fake_handler) as mock_handler:
        pe._dispatch_incoming({"type": "request_scripts", "session_id": "sid-live"})
        mock_handler.assert_called_once()
        pe.send.assert_called_once_with({"type": "scripts_list"}, session=live_state)


def test_ask_unsaved_replies_with_native_choice():
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.post.side_effect = lambda fn, *args, **kwargs: fn()
    pe.send = MagicMock()
    live_state = launch_mod.EditorSessionState(session_id="sid-live", mode="run_script", target={})
    pe.register_session(live_state)

    with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="save") as confirm:
        pe._dispatch_incoming({"type": "ask_unsaved", "name": "MyScript", "session_id": "sid-live"})
    confirm.assert_called_once_with(pe.ctx, "MyScript")
    pe.executor.call.assert_not_called()
    pe.send.assert_called_once_with({"type": "unsaved_choice", "choice": "save"}, session=live_state)


def test_error_frame():
    from plugin.scripting.editor_host import error_frame

    frame = error_frame("test error")
    assert frame == {"type": "error", "message": "test error"}

    exc = ValueError("boom")
    frame_with_exc = error_frame("test error with exc", exc)
    assert frame_with_exc["type"] == "error"
    assert frame_with_exc["message"] == "test error with exc"
    assert "ValueError: boom" in frame_with_exc["traceback"]



def test_selected_editor_backend_default_codemirror_garbage():
    with patch("plugin.scripting.editor_host.get_config", return_value=""):
        assert launch_mod.selected_editor_backend() == "codemirror"
    with patch("plugin.scripting.editor_host.get_config", return_value="monaco"):
        assert launch_mod.selected_editor_backend() == "monaco"
    with patch("plugin.scripting.editor_host.get_config", return_value="codemirror"):
        assert launch_mod.selected_editor_backend() == "codemirror"
    with patch("plugin.scripting.editor_host.get_config", return_value="  CodeMirror  "):
        assert launch_mod.selected_editor_backend() == "codemirror"
    with patch("plugin.scripting.editor_host.get_config", return_value="sublime"):
        assert launch_mod.selected_editor_backend() == "codemirror"


def test_build_editor_child_env_sets_backend_env_var():
    with patch.object(launch_mod, "selected_editor_backend", return_value="codemirror"):
        env = launch_mod.build_editor_child_env()
        assert env["WRITERAGENT_EDITOR_BACKEND"] == "codemirror"
    with patch.object(launch_mod, "selected_editor_backend", return_value="monaco"):
        env = launch_mod.build_editor_child_env()
        assert env["WRITERAGENT_EDITOR_BACKEND"] == "monaco"


def test_probe_codemirror_does_not_require_rocher_monaco_does():
    exe = "/tmp/writeragent-probe-backend-test"
    launch_mod._PROBE_CACHE.pop(exe, None)
    launch_mod._PROBE_FAILURE_CACHE.pop(exe, None)
    executed_commands: list[list[str]] = []

    def mock_run(cmd, **kwargs):
        executed_commands.append(cmd)
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = "ok"
        mock_proc.stderr = ""
        return mock_proc

    try:
        with patch.object(launch_mod.ManagedSubprocess, "run", side_effect=mock_run):
            with patch.object(launch_mod, "selected_editor_backend", return_value="codemirror"):
                ok, _ = launch_mod.probe_webview_import(exe, apply_generation=0)
                assert ok is True
                assert len(executed_commands) == 1
                probe_py = executed_commands[0][-1]
                assert "import webview" in probe_py
                assert "import rocher" not in probe_py

            launch_mod.reset_webview_probe_state_for_tests()
            executed_commands.clear()

            with patch.object(launch_mod, "selected_editor_backend", return_value="monaco"):
                ok, _ = launch_mod.probe_webview_import(exe, apply_generation=0)
                assert ok is True
                assert len(executed_commands) == 1
                probe_py = executed_commands[0][-1]
                assert "import webview" in probe_py
                assert "import rocher" in probe_py
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_probe_webview_missing_returns_false_for_both_backends():
    exe = "/tmp/writeragent-probe-webview-missing"
    launch_mod.reset_webview_probe_state_for_tests()

    def mock_fail(cmd, **kwargs):
        mock_proc = MagicMock()
        mock_proc.returncode = 1
        mock_proc.stdout = ""
        mock_proc.stderr = "ModuleNotFoundError: No module named 'webview'"
        return mock_proc

    try:
        with patch.object(launch_mod.ManagedSubprocess, "run", side_effect=mock_fail):
            with patch.object(launch_mod, "selected_editor_backend", return_value="codemirror"):
                ok, detail = launch_mod.probe_webview_import(exe, apply_generation=0)
                assert ok is False
                assert "webview" in detail

            launch_mod.reset_webview_probe_state_for_tests()

            with patch.object(launch_mod, "selected_editor_backend", return_value="monaco"):
                ok, detail = launch_mod.probe_webview_import(exe, apply_generation=0)
                assert ok is False
                assert "webview" in detail
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


@pytest.fixture
def reset_probe_state():
    launch_mod.reset_webview_probe_state_for_tests()
    try:
        yield
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


@pytest.mark.parametrize(
    ("kwargs", "expect_clear_and_terminate"),
    [
        ({"key": "scripting.python_editor"}, True),
        ({"key": "", "keys": ("scripting.python_editor",)}, True),
        ({"key": "", "keys": ("scripting.python_session_mode",)}, False),
    ],
    ids=["python_editor_key", "python_editor_keys", "unrelated_session_mode"],
)
def test_config_change_probe_cache_and_editor_termination(reset_probe_state, kwargs, expect_clear_and_terminate):
    exe = "/tmp/writeragent-probe-python-editor"
    launch_mod._PROBE_CACHE[exe] = (True, "ok")
    launch_mod._PROBE_FAILURE_CACHE[exe] = (999999.0, (False, "err"))
    with patch.object(launch_mod, "resolve_editor_python", return_value=(None, "")):
        with patch.object(launch_mod, "terminate_persistent_editor") as mock_term:
            launch_mod._on_config_changed(**kwargs)
            assert mock_term.call_count == (1 if expect_clear_and_terminate else 0)
            if expect_clear_and_terminate:
                assert exe not in launch_mod._PROBE_CACHE
                assert exe not in launch_mod._PROBE_FAILURE_CACHE
            else:
                assert launch_mod._PROBE_CACHE[exe] == (True, "ok")


def test_monaco_editor_available_pending_does_not_run_subprocess():
    exe = "/venv/bin/python"
    launch_mod.reset_webview_probe_state_for_tests()
    try:
        with patch.object(launch_mod, "run_in_background"):
            launch_mod._ensure_webview_probe(exe)
        with patch.object(launch_mod, "resolve_editor_python", return_value=(exe, "")):
            with patch.object(
                launch_mod.ManagedSubprocess,
                "run",
                side_effect=AssertionError("ManagedSubprocess.run must not be called"),
            ) as mock_run:
                returned_exe, ok = launch_mod.monaco_editor_available()
                mock_run.assert_not_called()
        assert returned_exe == exe
        assert ok is False
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


@pytest.mark.parametrize(
    ("kwargs", "send_twice"),
    [
        ({"key": "scripting.python_venv_path"}, True),
        ({"key": "", "keys": ("scripting.python_venv_path",)}, False),
        ({"key": "scripting.python_editor"}, False),
    ],
    ids=["venv_path_key_dedupes", "venv_path_keys", "python_editor_key"],
)
def test_venv_path_change_schedules_one_webview_probe(reset_probe_state, kwargs, send_twice):
    exe = "/venv/bin/python"
    with (
        patch.object(launch_mod, "resolve_editor_python", return_value=(exe, "")),
        patch.object(launch_mod, "run_in_background") as mock_bg,
        patch.object(launch_mod, "terminate_persistent_editor"),
    ):
        launch_mod._on_config_changed(**kwargs)
        assert mock_bg.call_count == 1
        assert mock_bg.call_args[0][0] == launch_mod._webview_probe_worker
        assert mock_bg.call_args[1].get("name") == "webview-probe"
        assert mock_bg.call_args[1].get("dedicated") is False
        assert launch_mod._probe_running is True

        if send_twice:
            launch_mod._on_config_changed(**kwargs)
            assert mock_bg.call_count == 1


def test_venv_path_change_with_force_internal_does_not_probe():
    """When force_internal_script_editor is True, venv change invalidates cache but skips probe."""
    exe = "/venv/bin/python"
    try:
        launch_mod.reset_webview_probe_state_for_tests()
        launch_mod._PROBE_CACHE[exe] = (True, "ok")
        with (
            patch("plugin.scripting.editor_host.get_config", return_value=True),
            patch.object(launch_mod, "resolve_editor_python", return_value=(exe, "")),
            patch.object(launch_mod, "run_in_background") as mock_bg,
            patch.object(launch_mod, "terminate_persistent_editor"),
        ):
            launch_mod._on_config_changed(key="scripting.python_venv_path")
            mock_bg.assert_not_called()
            assert exe not in launch_mod._PROBE_CACHE
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_monaco_editor_available_cache_miss_arms_once():
    exe = "/venv/bin/python"
    launch_mod.reset_webview_probe_state_for_tests()
    try:
        with (
            patch.object(launch_mod, "resolve_editor_python", return_value=(exe, "")),
            patch.object(launch_mod, "run_in_background") as mock_bg,
            patch.object(
                launch_mod.ManagedSubprocess,
                "run",
                side_effect=AssertionError("ManagedSubprocess.run must not be called on caller"),
            ) as mock_run,
        ):
            returned_exe, ok = launch_mod.monaco_editor_available()
            assert returned_exe == exe
            assert ok is False
            assert mock_bg.call_count == 1
            assert mock_bg.call_args[0][0] == launch_mod._webview_probe_worker
            assert mock_bg.call_args[1].get("name") == "webview-probe"
            mock_run.assert_not_called()
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_probe_webview_import_stale_generation_does_not_store():
    exe = "/venv/bin/python"
    launch_mod.reset_webview_probe_state_for_tests()
    try:
        launch_mod._probe_generation = 5
        mock_res = MagicMock(returncode=0, stdout="ok", stderr="")
        with patch.object(launch_mod.ManagedSubprocess, "run", return_value=mock_res):
            ok, _detail = launch_mod.probe_webview_import(exe, apply_generation=4)
            assert ok is True
            assert exe not in launch_mod._PROBE_CACHE
            assert exe not in launch_mod._PROBE_FAILURE_CACHE

            ok, _detail = launch_mod.probe_webview_import(exe, apply_generation=5)
            assert ok is True
            assert launch_mod._PROBE_CACHE.get(exe) == (True, "ok")
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_webview_probe_worker_picks_up_new_exe_on_config_change():
    """When config changes while a probe runs, stale result is dropped and new exe is probed."""
    launch_mod.reset_webview_probe_state_for_tests()
    with patch.object(launch_mod, "run_in_background"):
        launch_mod._ensure_webview_probe("/old/python")

    calls: list[str] = []

    def fake_run(cmd, **_kwargs):
        exe = cmd[0]
        calls.append(exe)
        if len(calls) == 1:
            # First probe is executing for /old/python. Simulate a config change mid-flight.
            launch_mod._invalidate_webview_probe("/new/python")
        return MagicMock(returncode=0, stdout="ok", stderr="")

    try:
        with patch.object(launch_mod.ManagedSubprocess, "run", side_effect=fake_run):
            launch_mod._webview_probe_worker()

        assert len(calls) == 2
        assert "/old/python" not in launch_mod._PROBE_CACHE
        assert launch_mod._PROBE_CACHE.get("/new/python") == (True, "ok")
        assert launch_mod._probe_running is False
        assert launch_mod._probe_wanted is None
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_arm_webview_probe_at_startup_arms_once():
    """Startup arming schedules probe when venv is valid and force_internal is False."""
    launch_mod.reset_webview_probe_state_for_tests()
    exe = "/configured/python"
    try:
        with (
            patch("plugin.scripting.editor_host.get_config", return_value=False),
            patch.object(launch_mod, "resolve_editor_python", return_value=(exe, "")),
            patch.object(launch_mod, "run_in_background") as mock_bg,
        ):
            launch_mod.arm_webview_probe_at_startup()
            assert mock_bg.call_count == 1
            assert mock_bg.call_args[0][0] == launch_mod._webview_probe_worker
            assert mock_bg.call_args[1].get("name") == "webview-probe"

        launch_mod.reset_webview_probe_state_for_tests()
        with (
            patch("plugin.scripting.editor_host.get_config", return_value=True),
            patch.object(launch_mod, "resolve_editor_python", return_value=(exe, "")),
            patch.object(launch_mod, "run_in_background") as mock_bg,
        ):
            launch_mod.arm_webview_probe_at_startup()
            mock_bg.assert_not_called()

        launch_mod.reset_webview_probe_state_for_tests()
        with (
            patch("plugin.scripting.editor_host.get_config", return_value=False),
            patch.object(launch_mod, "resolve_editor_python", return_value=(None, "no venv")),
            patch.object(launch_mod, "run_in_background") as mock_bg,
        ):
            launch_mod.arm_webview_probe_at_startup()
            mock_bg.assert_not_called()
    finally:
        launch_mod.reset_webview_probe_state_for_tests()


def test_incoming_handlers_cover_child_to_parent_types():
    # Every type the editor child sends to LibreOffice must map to a handler
    # in PersistentEditor._incoming_handlers, and picker messages must stay a subset.
    handlers = PersistentEditor()._incoming_handlers()
    assert set(handlers) == CHILD_TO_PARENT_TYPES
    assert SCRIPT_PICKER_MESSAGE_TYPES <= CHILD_TO_PARENT_TYPES


def test_dispatch_cancel_is_unknown_and_keeps_session():
    # The child sends "closed" upon cancellation, never a literal "cancel" message.
    # An unhandled "cancel" message must be ignored rather than tearing down a live session.
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, **kwargs: fn()
    on_closed_mock = MagicMock()
    state = launch_mod.EditorSessionState(
        session_id="s1",
        mode="calc_cell",
        target={"cell": "A1"},
        on_closed=on_closed_mock,
    )
    pe.register_session(state)
    pe._dispatch_incoming({"type": "cancel", "session_id": "s1"})
    on_closed_mock.assert_not_called()
    assert "s1" in pe.sessions


def test_stop_run_calls_the_deferred_stop_until_delivered():
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, **kwargs: fn()
    sent: list[dict[str, Any]] = []
    pe.send = lambda payload, session=None: sent.append(dict(payload))

    deliver_holder: list[Any] = []
    stop_mock = MagicMock()

    def _on_save(_code, _plain, _binding, _action):
        return launch_mod.DeferredEditorResult(deliver_holder.append, stop=stop_mock)

    state = launch_mod.EditorSessionState(
        session_id="sid",
        mode="run_script",
        target={"resource": "run_script"},
        on_save=_on_save,
    )
    pe.register_session(state)

    pe._dispatch_incoming({"type": "save", "session_id": "sid", "code": "x = 1", "action": "run"})
    assert len(deliver_holder) == 1
    assert state.stop_run is stop_mock

    pe._dispatch_incoming({"type": "stop_run", "session_id": "unknown"})
    stop_mock.assert_not_called()

    pe._dispatch_incoming({"type": "stop_run", "session_id": "sid"})
    stop_mock.assert_called_once()

    deliver_holder[0]({"type": "error", "message": "Script stopped.", "markers": []})
    assert state.stop_run is None
    assert sent == [{"type": "error", "message": "Script stopped.", "markers": [], "action": "run"}]

    pe._dispatch_incoming({"type": "stop_run", "session_id": "sid"})
    stop_mock.assert_called_once()


@pytest.mark.parametrize("stored_name", ["a", ""])
def test_deferred_run_sends_script_stored_only_when_stored_name_set(stored_name: str) -> None:
    """A Run with stored_name sends one script_stored frame before its reply."""
    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *args, **kwargs: fn()
    sent: list[tuple[dict[str, Any], Any]] = []
    pe.send = lambda payload, session=None: sent.append((dict(payload), session))  # type: ignore[method-assign]

    def _on_save(_code, _plain, _binding, _action):
        return launch_mod.DeferredEditorResult(
            lambda deliver: deliver({"type": "saved", "ok": True, "status_ok_text": "done"}),
            stored_name=stored_name,
        )

    state = launch_mod.EditorSessionState(
        session_id="sid",
        mode="run_script",
        target={"resource": "run_script"},
        on_save=_on_save,
    )
    pe.register_session(state)
    pe._dispatch_incoming({"type": "save", "session_id": "sid", "code": "x = 2", "action": "run"})

    if stored_name:
        assert sent == [
            ({"type": "script_stored", "name": "a", "code": "x = 2"}, state),
            ({"type": "saved", "ok": True, "status_ok_text": "done", "action": "run"}, state),
        ]
    else:
        assert sent == [
            ({"type": "saved", "ok": True, "status_ok_text": "done", "action": "run"}, state),
        ]


def test_picker_keeps_focused_monaco_buffer_label_in_step() -> None:
    """select_script and save_script update target['script_name'] for the unsaved-changes label."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    store: dict[str, Any] = {
        "saved_python_scripts": {"a": "a0", "b": "b0"},
        "last_python_script_name_writer": "a",
    }
    sent: list[dict[str, Any]] = []
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *_a, **_k: fn()
    pe.send = lambda msg, session=None: sent.append(dict(msg))  # type: ignore[method-assign]

    def _get(key: str, *_a: object) -> Any:
        return store.get(key)

    def _save(patch_dict: dict[str, Any], *_a: object, **_k: object) -> None:
        store.update(patch_dict)

    try:
        state = launch_mod.EditorSessionState(session_id="sid", mode="run_script", target={"script_name": "a"})
        pe.register_session(state)
        assert launch_mod.focused_monaco_buffer_label() == "a"

        with (
            patch("plugin.framework.config.get_config", side_effect=_get),
            patch("plugin.framework.config.save", side_effect=_save),
        ):
            pe._dispatch_incoming({"type": "select_script", "session_id": "sid", "name": "b"})
            assert launch_mod.focused_monaco_buffer_label() == "b"

            pe._dispatch_incoming({"type": "save_script", "session_id": "sid", "name": "c", "code": "c0", "origin": "user"})
            assert launch_mod.focused_monaco_buffer_label() == "c"
            assert sent[-1]["selected_script_name"] == "c"

            pe._dispatch_incoming({"type": "select_script", "session_id": "sid", "name": ""})
            assert launch_mod.focused_monaco_buffer_label() == ""
    finally:
        _reset_persistent_editor()


def test_on_save_forwards_script_name_only_when_present() -> None:
    """Cell/LaTeX/init callbacks omit script_name; Run Script messages pass it through (even empty)."""
    pe = PersistentEditor()
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *_a, **_k: fn()
    pe.send = MagicMock()  # type: ignore[method-assign]
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _on_save(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"type": "saved", "ok": True}

    state = launch_mod.EditorSessionState(session_id="sid", mode="run_script", target={"script_name": "a"}, on_save=_on_save)
    pe.register_session(state)

    pe._dispatch_incoming({"type": "save", "session_id": "sid", "code": "x", "action": "cell_save"})
    pe._dispatch_incoming({"type": "save", "session_id": "sid", "code": "y", "action": "run", "script_name": ""})
    pe._dispatch_incoming({"type": "save", "session_id": "sid", "code": "z", "action": "run", "script_name": "a"})

    assert [kwargs for _args, kwargs in calls] == [{}, {"script_name": ""}, {"script_name": "a"}]


def test_failed_launch_skips_web_editor_until_venv_or_editor_setting_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    exe = "/venv/bin/python"
    monkeypatch.setattr(launch_mod, "resolve_probeable_editor_python", lambda: exe)
    monkeypatch.setattr(launch_mod, "cached_webview_probe", lambda _exe: (True, "ok"))
    monkeypatch.setattr(launch_mod, "msgbox_with_report", MagicMock())
    monkeypatch.setattr(launch_mod, "spawn_editor_process", MagicMock(side_effect=OSError("no toolkit")))
    monkeypatch.setattr(launch_mod, "run_in_background", MagicMock())
    try:
        ok = launch_mod.launch_monaco_editor(
            MagicMock(),
            exe=exe,
            load_message={"type": "load", "code": "print(1)"},
            on_save=MagicMock(),
        )
        assert ok is False
        _exe, available = launch_mod.monaco_editor_available()
        assert available is False
        launch_mod._on_config_changed(key="scripting.python_venv_path")
        _exe, available = launch_mod.monaco_editor_available()
        assert available is True
    finally:
        _reset_persistent_editor()
        pe._proc = None


def test_launch_fail_box_is_one_sentence_and_keeps_detail_for_report(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_persistent_editor()
    box = MagicMock()
    monkeypatch.setattr(launch_mod, "msgbox_with_report", box)
    monkeypatch.setattr(launch_mod, "spawn_editor_process", MagicMock(side_effect=OSError("libEGL missing")))
    try:
        ok = launch_mod.launch_monaco_editor(
            MagicMock(),
            exe="/venv/bin/python",
            load_message={"type": "load", "code": "print(1)"},
            on_save=MagicMock(),
        )
        assert ok is False
        box.assert_called_once()
        message = box.call_args[0][2]
        assert "\n" not in message
        assert "libEGL missing" not in message
        extra = box.call_args.kwargs.get("report_extra") or ""
        assert "libEGL missing" in extra
    finally:
        _reset_persistent_editor()


def test_reused_window_load_failure_leaves_web_editor_available(monkeypatch: pytest.MonkeyPatch) -> None:
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    exe = "/venv/bin/python"
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    monkeypatch.setattr(launch_mod, "resolve_probeable_editor_python", lambda: exe)
    monkeypatch.setattr(launch_mod, "cached_webview_probe", lambda _exe: (True, "ok"))
    monkeypatch.setattr(launch_mod, "msgbox_with_report", MagicMock())
    monkeypatch.setattr(launch_mod, "_activate_load", MagicMock(side_effect=RuntimeError("Editor process already exited")))
    try:
        with patch.object(type(pe), "is_running", new=property(lambda self: True)):
            pe._proc = mock_proc
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe=exe,
                load_message={"type": "load", "code": "print(1)"},
                on_save=MagicMock(),
            )
        assert ok is False
        _exe, available = launch_mod.monaco_editor_available()
        assert available is True
    finally:
        _reset_persistent_editor()


def test_venv_change_during_start_wait_does_not_keep_web_editor_off(monkeypatch: pytest.MonkeyPatch) -> None:
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    exe = "/venv/bin/python"
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    monkeypatch.setattr(launch_mod, "resolve_probeable_editor_python", lambda: exe)
    monkeypatch.setattr(launch_mod, "cached_webview_probe", lambda _exe: (True, "ok"))
    monkeypatch.setattr(launch_mod, "msgbox_with_report", MagicMock())
    monkeypatch.setattr(launch_mod, "spawn_editor_process", MagicMock(return_value=mock_proc))
    monkeypatch.setattr(launch_mod, "run_in_background", MagicMock())
    monkeypatch.setattr(pe, "start", lambda proc: setattr(pe, "_proc", proc))

    def wait(_ctx: Any, timeout_sec: float = 0) -> bool:
        launch_mod._on_config_changed(key="scripting.python_venv_path")
        return False

    monkeypatch.setattr(pe, "wait_for_ready", wait)
    try:
        ok = launch_mod.launch_monaco_editor(
            MagicMock(),
            exe=exe,
            load_message={"type": "load", "code": "print(1)"},
            on_save=MagicMock(),
        )
        assert ok is False
        _exe, available = launch_mod.monaco_editor_available()
        assert available is True
    finally:
        _reset_persistent_editor()
        pe._proc = None


def test_launch_asks_when_save_in_pipe_has_not_cleared_dirty():
    """A Save processed during flush does not clear dirty until the page reports clean."""
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState(
        "sid-a1",
        "calc_cell",
        {"cell_address": "A1", "doc_uid": "d1"},
        on_save=lambda *_a, **_k: {"type": "saved", "ok": True},
        on_closed=lambda: None,
    )
    state.dirty = True
    pe.register_session(state)
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *a, **k: fn()
    sent: list[dict[str, Any]] = []

    def send(msg, **_kw):
        if msg.get("type") == "flush":
            pe._dispatch_incoming({"type": "save", "session_id": "sid-a1", "code": "edit"})
            pe._dispatch_incoming({"type": "flushed", "seq": msg.get("seq")})
        else:
            sent.append(dict(msg))

    pe.send = MagicMock(side_effect=send)
    asked: list[tuple[Any, ...]] = []
    try:
        with (
            patch.object(launch_mod, "confirm_unsaved_monaco_edit", side_effect=lambda *a: asked.append(a) or "cancel"),
            patch.object(launch_mod, "pump_tagged_work_queue", return_value=False),
        ):
            ok = launch_mod.launch_monaco_editor(
                MagicMock(),
                exe="/venv/bin/python",
                load_message={
                    "type": "load",
                    "mode": "calc_cell",
                    "code": "other",
                    "cell_address": "B2",
                    "doc_uid": "d1",
                    "theme": {},
                },
                on_save=MagicMock(),
            )
        assert ok is True
        assert len(asked) == 1
        assert state.dirty is True
        assert [m for m in sent if m.get("type") == "load"] == []
    finally:
        _reset_persistent_editor()


def test_end_session_clears_pending_load(monkeypatch: pytest.MonkeyPatch):
    """Ending a session clears its pending load so a late picker save cannot activate it."""
    pe = PersistentEditor()
    state = launch_mod.EditorSessionState(
        session_id="sid-1",
        mode="run_script",
        target={"script_name": "A", "doc_uid": "d1"},
        on_save=MagicMock(),
        on_closed=MagicMock(),
    )
    state.pending_load = {"type": "load", "mode": "calc_cell", "code": "next"}
    state.pending_on_save = MagicMock()
    state.pending_on_closed = MagicMock()
    pe.register_session(state)

    queued_fn: list[Any] = []
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *_a, **_k: queued_fn.append(fn)
    sent: list[dict[str, Any]] = []
    pe.send = MagicMock(side_effect=lambda msg, **_kw: sent.append(dict(msg)))
    activated: list[dict[str, Any]] = []
    monkeypatch.setattr(launch_mod, "_activate_load", lambda msg, *_a: activated.append(dict(msg)))
    monkeypatch.setattr(
        launch_mod,
        "handle_editor_script_message",
        lambda _kind, _msg, *, session_doc, session_doc_url, send: send(
            {"type": "scripts_list", "status_ok_text": "Saved."}
        ),
    )

    pe._dispatch_incoming(
        {"type": "save_script", "session_id": "sid-1", "name": "A", "code": "x", "requested": True, "request": 3}
    )
    pe.end_session("sid-1", call_closed=True)

    assert state.pending_load is None
    assert state.pending_on_save is None
    assert state.pending_on_closed is None
    assert pe._take_pending(state) is None

    queued_fn[0]()
    assert activated == []
    assert sent[-1].get("load_follows") is None


def test_save_replies_echo_reply_to_on_error_and_marshal_failure():
    """_on_save echoes request as reply_to on error frames and marshal failures."""
    pe = PersistentEditor()
    state = launch_mod.EditorSessionState(
        session_id="s1",
        mode="calc_cell",
        target={"cell_address": "A1"},
        on_save=MagicMock(return_value={"type": "error", "message": "boom"}),
    )
    pe.register_session(state)
    sent: list[dict[str, Any]] = []
    pe.send = MagicMock(side_effect=lambda msg, **_kw: sent.append(dict(msg)))
    pe.executor = MagicMock()
    pe.executor.call.side_effect = lambda fn, *_a, **_k: fn()

    pe._dispatch_incoming({"type": "save", "code": "x", "session_id": "s1", "request": 9})
    assert sent[-1]["type"] == "error"
    assert sent[-1]["reply_to"] == 9

    pe.executor.call.side_effect = RuntimeError("marshal failed")
    pe._dispatch_incoming({"type": "save", "code": "x", "session_id": "s1", "request": 10})
    assert sent[-1]["type"] == "error"
    assert sent[-1]["reply_to"] == 10


def test_second_launch_during_start_waits_and_falls_back_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    exe = "/venv/bin/python"
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    sent: list[dict[str, Any]] = []
    second_ok: list[bool] = []
    timeouts: list[float] = []
    entered = False
    box = MagicMock()
    monkeypatch.setattr(launch_mod, "resolve_probeable_editor_python", lambda: exe)
    monkeypatch.setattr(launch_mod, "cached_webview_probe", lambda _exe: (True, "ok"))
    monkeypatch.setattr(launch_mod, "msgbox_with_report", box)
    monkeypatch.setattr(launch_mod, "spawn_editor_process", MagicMock(return_value=mock_proc))
    monkeypatch.setattr(launch_mod, "run_in_background", MagicMock())
    monkeypatch.setattr(pe, "start", lambda proc: setattr(pe, "_proc", proc))
    monkeypatch.setattr(pe, "start_wait_remaining", lambda: 7.0)
    monkeypatch.setattr(pe, "send", lambda msg, **_k: sent.append(dict(msg)))
    orig_wait = pe.wait_for_ready

    def wait_with_second_open(wait_ctx: Any, timeout_sec: float = 0) -> bool:
        nonlocal entered
        timeouts.append(timeout_sec)
        if not entered:
            entered = True
            second_ok.append(
                launch_mod.launch_monaco_editor(
                    wait_ctx,
                    exe=exe,
                    load_message={"type": "load", "mode": "init_script", "code": "second = 2", "resource": "init", "doc_uid": "d1", "theme": {}},
                    on_save=MagicMock(),
                )
            )
        else:
            mock_proc.poll.return_value = 1
        return orig_wait(wait_ctx, timeout_sec=min(timeout_sec, 0.2))

    monkeypatch.setattr(pe, "wait_for_ready", wait_with_second_open)
    try:
        first_ok = launch_mod.launch_monaco_editor(
            MagicMock(),
            exe=exe,
            load_message={"type": "load", "mode": "calc_cell", "code": "first = 1", "cell_address": "A1", "doc_uid": "d1", "theme": {}},
            on_save=MagicMock(),
        )
        assert first_ok is False
        assert second_ok == [False]
        assert timeouts == [7.0, 7.0]
        assert [m for m in sent if m.get("type") == "load"] == []
        assert box.call_count == 1
        assert launch_mod.monaco_editor_available()[1] is False
    finally:
        _reset_persistent_editor()
        pe._proc = None


def test_second_launch_during_start_succeeds_without_overwrite(monkeypatch: pytest.MonkeyPatch) -> None:
    pe = launch_mod._PERSISTENT_EDITOR
    _reset_persistent_editor()
    exe = "/venv/bin/python"
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    sent: list[dict[str, Any]] = []
    second_ok: list[bool] = []
    entered = False
    warm = MagicMock()
    monkeypatch.setattr(launch_mod, "spawn_editor_process", MagicMock(return_value=mock_proc))
    monkeypatch.setattr(launch_mod, "run_in_background", warm)
    monkeypatch.setattr(launch_mod, "msgbox_with_report", MagicMock())
    monkeypatch.setattr(pe, "start", lambda proc: (setattr(pe, "_proc", proc), pe._ready_event.clear()))
    monkeypatch.setattr(pe, "send", lambda msg, **_k: sent.append(dict(msg)))
    orig_wait = pe.wait_for_ready

    def wait_with_second_open(wait_ctx: Any, timeout_sec: float = 0) -> bool:
        nonlocal entered
        if not entered:
            entered = True
            second_ok.append(
                launch_mod.launch_monaco_editor(
                    wait_ctx,
                    exe=exe,
                    load_message={"type": "load", "mode": "init_script", "code": "second = 2", "resource": "init", "doc_uid": "d1", "theme": {}},
                    on_save=MagicMock(),
                )
            )
        else:
            pe._on_ready({"type": "ready"})
        return orig_wait(wait_ctx, timeout_sec=min(timeout_sec, 0.2))

    monkeypatch.setattr(pe, "wait_for_ready", wait_with_second_open)
    try:
        first_ok = launch_mod.launch_monaco_editor(
            MagicMock(),
            exe=exe,
            load_message={"type": "load", "mode": "calc_cell", "code": "first = 1", "cell_address": "A1", "doc_uid": "d1", "theme": {}},
            on_save=MagicMock(),
        )
        assert first_ok is True
        assert second_ok == [True]
        loads = [m for m in sent if m.get("type") == "load"]
        assert [m["code"] for m in loads] == ["second = 2"]
        assert warm.call_count == 1
    finally:
        _reset_persistent_editor()
        pe._proc = None
