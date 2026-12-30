# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Contract tests for worker_harness run_trusted_action dispatch."""

from __future__ import annotations

import contextlib
from io import BytesIO
import os
from unittest.mock import patch

import pytest

from plugin.framework.ipc import EXEC_STARTED, read_pickle_frame, write_pickle_frame
from plugin.scripting.host_tool_call import set_process_role
from plugin.scripting.venv import worker_harness
from plugin.scripting.venv.worker_harness import _handle_request


def test_handle_request_run_trusted_action_unknown_domain() -> None:
    res = _handle_request(
        {
            "action": "run_trusted_action",
            "data": {"domain": "missing_domain", "helper": "demo"},
        }
    )
    assert res is not None
    assert res["status"] == "error"
    assert "Unknown trusted action domain" in res["message"]


@patch("plugin.scripting.venv.trusted_dispatch.dispatch_spec_domain", return_value={"status": "ok", "helper": "describe_data"})
def test_handle_request_run_trusted_action_analysis(mock_dispatch) -> None:
    res = _handle_request(
        {
            "action": "run_trusted_action",
            "data": {
                "domain": "analysis",
                "helper": "describe_data",
                "params": {},
                "data_range": "A1:B2",
                "context": {},
            },
        }
    )
    assert res == {"status": "ok", "result": {"status": "ok", "helper": "describe_data"}}
    mock_dispatch.assert_called_once()


@patch(
    "plugin.embeddings.venv.embeddings_index_dispatch.dispatch_trusted",
    return_value={"mode": "cold", "indexed_paragraphs": 1},
)
def test_handle_request_maintain_heartbeat_without_stub_code(mock_dispatch) -> None:
    stdout = BytesIO()
    res = _handle_request(
        {
            "id": "hb-1",
            "action": "run_trusted_action",
            "allow_heartbeat": True,
            "data": {
                "domain": "embeddings_index",
                "helper": "maintain_folder_index",
                "params": {
                    "listing_root": "/tmp/folder",
                    "model": "demo-model",
                    "mode": "auto",
                    "search_mode": "hybrid",
                },
            },
        },
        stdout=stdout,
    )
    assert res is None
    mock_dispatch.assert_called_once()
    assert mock_dispatch.call_args.kwargs.get("heartbeat_fn") is not None
    out = stdout.getvalue()
    assert len(out) > 0


def _run_heartbeat_frame_request(req_id: str, data: dict) -> tuple[dict, BytesIO]:
    from plugin.framework.ipc import DEFAULT_MAX_PAYLOAD_BYTES, read_frame_payload
    from plugin.scripting.venv_worker import parse_worker_stdout_frame

    stdout = BytesIO()
    res = _handle_request(
        {
            "id": req_id,
            "action": "run_trusted_action",
            "allow_heartbeat": True,
            "data": data,
        },
        stdout=stdout,
    )
    assert res is None
    stdout.seek(0)
    raw = read_frame_payload(stdout, max_payload_bytes=DEFAULT_MAX_PAYLOAD_BYTES)
    assert raw is not None
    return parse_worker_stdout_frame(raw), stdout


@pytest.mark.parametrize(
    ("bad_result", "expected_msg_substr"),
    [
        ({"large": "x" * 17_000_000}, "maximum payload size"),
        ({"bad": lambda: None}, None),
    ],
    ids=["oversized", "unpicklable"],
)
def test_main_trusted_action_heartbeat_bad_result_writes_error_frame_and_continues(
    monkeypatch,
    bad_result: dict,
    expected_msg_substr: str | None,
) -> None:
    def _fail_exit(_code: int) -> None:
        raise AssertionError("os._exit should not be called")

    stdin = BytesIO()
    for req_id in ("r1", "r2"):
        write_pickle_frame(
            stdin,
            {
                "id": req_id,
                "action": "run_trusted_action",
                "allow_heartbeat": True,
                "data": {"domain": "embeddings_index", "helper": "maintain_folder_index", "params": {}},
            },
        )
    stdin.seek(0)
    stdout = BytesIO()

    monkeypatch.setattr(worker_harness, "die_with_parent", lambda: None)
    monkeypatch.setattr(worker_harness, "_init_logging", lambda: None)
    monkeypatch.setattr(worker_harness, "claim_ipc_stdin", lambda: stdin)
    monkeypatch.setattr(worker_harness, "claim_ipc_channel", lambda: stdout)
    monkeypatch.setattr(os, "_exit", _fail_exit)

    try:
        with patch(
            "plugin.embeddings.venv.embeddings_index_dispatch.dispatch_trusted",
            side_effect=[bad_result, {"ok": 1}],
        ):
            worker_harness.main()
    finally:
        set_process_role(None)

    stdout.seek(0)
    ready = read_pickle_frame(stdout, require_dict=True)
    assert ready is not None and ready.get("status") == "ready"
    assert read_pickle_frame(stdout, require_dict=True) == {"type": EXEC_STARTED, "id": "r1"}
    r1_terminal = read_pickle_frame(stdout, require_dict=True)
    assert r1_terminal is not None
    assert r1_terminal["id"] == "r1"
    assert r1_terminal["status"] == "error"
    if expected_msg_substr is not None:
        assert expected_msg_substr in r1_terminal["message"]
    assert read_pickle_frame(stdout, require_dict=True) == {"type": EXEC_STARTED, "id": "r2"}
    r2_terminal = read_pickle_frame(stdout, require_dict=True)
    assert r2_terminal is not None
    assert r2_terminal["id"] == "r2"
    assert r2_terminal["status"] == "ok"
    assert r2_terminal["result"] == {"ok": 1}


@patch(
    "plugin.embeddings.venv.embeddings_index_dispatch.dispatch_trusted",
    side_effect=RuntimeError("Index corrupt"),
)
def test_handle_request_trusted_action_heartbeat_exception_writes_error_frame(mock_dispatch) -> None:
    frame, _stdout = _run_heartbeat_frame_request(
        "hb-err",
        {"domain": "embeddings_index", "helper": "maintain_folder_index", "params": {}},
    )
    assert frame["id"] == "hb-err"
    assert frame["frame_type"] == "result"
    assert frame["status"] == "error"
    assert "Index corrupt" in frame["message"]
    assert "traceback" in frame


@patch(
    "plugin.scripting.venv.trusted_dispatch.dispatch_spec_domain",
    side_effect=MemoryError(),
)
def test_handle_request_trusted_action_empty_exception_uses_type_name(mock_dispatch) -> None:
    res = _handle_request(
        {
            "action": "run_trusted_action",
            "data": {"domain": "analysis", "helper": "describe_data", "params": {}},
        }
    )
    assert res is not None
    assert res["status"] == "error"
    assert "MemoryError" in res["message"]


@pytest.mark.parametrize(
    ("target_path", "engine", "helper", "extra_patch"),
    [
        ("plugin.vision.venv.vision._run_backend", "docling", "extract_structure", None),
        ("plugin.vision.venv.vision_docling._run_docling_conversion", "docling", "extract_structure", None),
        ("plugin.vision.venv.vision_paddle._get_pp_structure", "paddle", "extract_structure", None),
        (
            "plugin.vision.venv.vision_paddle._decode_image",
            "paddle",
            "extract_structure",
            "plugin.vision.venv.vision_paddle._get_pp_structure",
        ),
        (
            "plugin.vision.venv.vision_paddle._decode_image",
            "paddle",
            "extract_text",
            "plugin.vision.venv.vision_paddle._get_paddle_ocr",
        ),
    ],
    ids=["dispatcher", "docling", "paddle_ctor", "paddle_structure_run", "paddle_text_run"],
)
def test_vision_empty_exception_uses_type_name(
    target_path: str,
    engine: str,
    helper: str,
    extra_patch: str | None,
) -> None:
    req = {
        "action": "run_trusted_action",
        "data": {
            "domain": "vision",
            "helper": helper,
            "params": {"engine": engine},
            "image": b"\x89PNG\r\n\x1a\n",
        },
    }
    with contextlib.ExitStack() as stack:
        if extra_patch is not None:
            stack.enter_context(patch(extra_patch, return_value=object()))
        stack.enter_context(patch(target_path, side_effect=MemoryError()))
        res = _handle_request(req)
    assert res is not None
    assert res["result"]["status"] == "error"
    assert "MemoryError" in res["result"]["message"]


@patch("plugin.scripting.venv.worker_harness._action_execute", return_value={"status": "ok", "result": 1})
def test_handle_request_unknown_action_does_not_execute(mock_execute) -> None:
    res = _handle_request({"action": "not_a_real_action", "code": "result = 1"})
    assert res is not None
    assert res["status"] == "error"
    assert "Unknown action" in res["message"]
    mock_execute.assert_not_called()

    ok = _handle_request({"action": "execute", "code": "result = 1"})
    assert ok is not None
    assert ok["status"] == "ok"
    assert ok["result"] == 1

    missing = _handle_request({"code": "result = 1"})
    assert missing is not None
    assert missing["status"] == "ok"

    blank = _handle_request({"action": "", "code": "result = 1"})
    assert blank is not None
    assert blank["status"] == "ok"

    bad_type = _handle_request({"action": 1, "code": "result = 1"})
    assert bad_type is not None
    assert bad_type["status"] == "error"
    assert "Unknown action" in bad_type["message"]
    assert mock_execute.call_count == 3


def test_system_exit_during_request_writes_terminal_frame(monkeypatch) -> None:
    """SystemExit after EXEC_STARTED must become a terminal error frame.

    SystemExit is BaseException. The harness must catch it, emit a terminal
    error frame after EXEC_STARTED, and leave the host able to replay.
    """
    from plugin.framework.ipc import EXEC_STARTED, read_pickle_frame, write_pickle_frame
    from plugin.scripting.venv import worker_harness

    stdin = BytesIO()
    write_pickle_frame(stdin, {"id": "req-1", "action": "execute", "code": "raise SystemExit(3)"})
    stdin.seek(0)
    stdout = BytesIO()

    def boom(request: dict, stdout: object = None) -> None:
        del request, stdout
        raise SystemExit(3)

    monkeypatch.setattr(worker_harness, "die_with_parent", lambda: None)
    monkeypatch.setattr(worker_harness, "_init_logging", lambda: None)
    def _fail_exit(code: int) -> None:
        raise AssertionError(f"Unexpected os._exit({code})")

    monkeypatch.setattr(worker_harness.os, "_exit", _fail_exit)
    monkeypatch.setattr(worker_harness, "claim_ipc_channel", lambda: stdout)
    monkeypatch.setattr(worker_harness, "_handle_request", boom)
    monkeypatch.setattr(worker_harness.sys, "stdin", type("Stdin", (), {"buffer": stdin})())

    try:
        worker_harness.main()
    finally:
        from plugin.scripting.host_tool_call import set_process_role

        set_process_role(None)

    stdout.seek(0)
    ready = read_pickle_frame(stdout, require_dict=True)
    assert ready is not None and ready.get("status") == "ready"
    started = read_pickle_frame(stdout, require_dict=True)
    assert started is not None
    assert started["type"] == EXEC_STARTED
    assert started["id"] == "req-1"
    terminal = read_pickle_frame(stdout, require_dict=True)
    assert terminal is not None
    assert terminal["id"] == "req-1"
    assert terminal["status"] == "error"
    assert "SystemExit" in terminal.get("traceback", "")


@patch(
    "plugin.scripting.venv.trusted_dispatch.dispatch_spec_domain",
    return_value={"helper": "describe_data"},
)
def test_allow_heartbeat_frames_non_heartbeat_success(mock_dispatch) -> None:
    from plugin.framework.ipc import DEFAULT_MAX_PAYLOAD_BYTES, read_frame_payload

    frame, stdout = _run_heartbeat_frame_request(
        "plain-hb",
        {"domain": "analysis", "helper": "describe_data", "params": {}},
    )
    mock_dispatch.assert_called_once()
    assert "heartbeat_fn" not in mock_dispatch.call_args.kwargs
    assert frame["frame_type"] == "result"
    assert frame["status"] == "ok"
    assert frame["id"] == "plain-hb"
    assert frame["result"] == {"helper": "describe_data"}
    assert read_frame_payload(stdout, max_payload_bytes=DEFAULT_MAX_PAYLOAD_BYTES) is None


@patch(
    "plugin.scripting.venv.trusted_dispatch.dispatch_spec_domain",
    side_effect=RuntimeError("bad spec"),
)
def test_allow_heartbeat_frames_non_heartbeat_error(mock_dispatch) -> None:
    frame, _stdout = _run_heartbeat_frame_request(
        "plain-hb-err",
        {"domain": "analysis", "helper": "describe_data", "params": {}},
    )
    assert frame["frame_type"] == "result"
    assert frame["status"] == "error"
    assert "bad spec" in frame["message"]
    assert "traceback" in frame


def test_allow_heartbeat_frames_unknown_domain() -> None:
    frame, _stdout = _run_heartbeat_frame_request(
        "missing-hb",
        {"domain": "missing_domain", "helper": "demo"},
    )
    assert frame["status"] == "error"
    assert frame["frame_type"] == "result"
    assert "Unknown trusted action domain" in frame["message"]


@patch(
    "plugin.scripting.venv.trusted_dispatch.dispatch_spec_domain",
    return_value={"helper": "describe_data"},
)
def test_stdout_without_allow_heartbeat_returns_dict(mock_dispatch) -> None:
    stdout = BytesIO()
    res = _handle_request(
        {
            "id": "no-hb",
            "action": "run_trusted_action",
            "data": {
                "domain": "analysis",
                "helper": "describe_data",
                "params": {},
            },
        },
        stdout=stdout,
    )
    assert res == {"status": "ok", "result": {"helper": "describe_data"}}
    assert stdout.getvalue() == b""


def test_harness_library_import_does_not_claim_or_load_sandbox() -> None:
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}:{existing_pp}" if existing_pp else repo_root

    child_code = (
        "import sys\n"
        "import plugin.framework.ipc as ipc\n"
        "initial_stream = ipc._child_ipc_stream\n"
        "import plugin.scripting.venv.worker_harness\n"
        "if ipc._child_ipc_stream is not initial_stream:\n"
        "    sys.stderr.write('ipc._child_ipc_stream changed during harness import\\n')\n"
        "    sys.exit(1)\n"
        "if 'plugin.scripting.venv.venv_sandbox' in sys.modules:\n"
        "    sys.stderr.write('plugin.scripting.venv.venv_sandbox loaded during harness import\\n')\n"
        "    sys.exit(1)\n"
        "if 'plugin.framework.config' in sys.modules:\n"
        "    sys.stderr.write('plugin.framework.config loaded during harness import\\n')\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n"
    )

    proc = subprocess.run(
        [sys.executable, "-c", child_code],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Child failed (stdout={proc.stdout}, stderr={proc.stderr})"


def test_heartbeat_result_id_beats_resp_id() -> None:
    from plugin.framework.ipc import DEFAULT_MAX_PAYLOAD_BYTES, read_frame_payload
    from plugin.scripting.venv_worker import parse_worker_stdout_frame

    fake_err = {"id": "from-exception", "status": "error", "message": "boom", "traceback": "tb"}
    with (
        patch("plugin.scripting.venv.worker_harness.error_result", return_value=fake_err),
        patch(
            "plugin.embeddings.venv.embeddings_index_dispatch.dispatch_trusted",
            side_effect=RuntimeError("boom"),
        ),
    ):
        stdout = BytesIO()
        res = _handle_request(
            {
                "id": "req-1",
                "action": "run_trusted_action",
                "allow_heartbeat": True,
                "data": {
                    "domain": "embeddings_index",
                    "helper": "maintain_folder_index",
                    "params": {},
                },
            },
            stdout=stdout,
        )
        assert res is None
        stdout.seek(0)
        raw = read_frame_payload(stdout, max_payload_bytes=DEFAULT_MAX_PAYLOAD_BYTES)
        assert raw is not None
        frame = parse_worker_stdout_frame(raw)
        assert frame["id"] == "req-1"
        assert frame["frame_type"] == "result"
        assert frame["status"] == "error"


def test_action_execute_forwards_sandbox_policy() -> None:
    from plugin.scripting.venv.sandbox_request import SandboxRequest
    from plugin.scripting.venv.worker_harness import _action_execute
    from plugin.scripting.venv_worker import ExecRequest

    policy = {"network": True, "files": True, "os": False, "extra_modules": "requests"}
    fields = {
        "code": "result = 42",
        "session_id": "calc:x",
        "init_script": "x = 1",
        "init_session_id": "calc:x:init",
        "init_script_hash": "h",
        "sandbox_policy": policy,
        "bindings": {"a": 1},
        "timeout_sec": 15,
    }
    req = ExecRequest(**fields).wire()
    with patch("plugin.scripting.venv.venv_sandbox.run_sandboxed_code", return_value={"status": "ok", "result": 42}) as mock_run:
        res = _action_execute(req)
        assert res == {"status": "ok", "result": 42}
        mock_run.assert_called_once()
        assert mock_run.call_args.args[0] == SandboxRequest(**fields)


def test_trusted_action_ignores_sandbox_policy() -> None:
    policy = {"network": True, "files": True, "os": True, "extra_modules": "all"}
    req = {
        "action": "run_trusted_action",
        "sandbox_policy": policy,
        "data": {
            "domain": "analysis",
            "helper": "describe_data",
            "params": {},
            "data_range": "A1:B2",
            "context": {},
        },
    }
    with (
        patch("plugin.scripting.venv.trusted_dispatch.dispatch_spec_domain", return_value={"status": "ok"}) as mock_dispatch,
        patch("plugin.scripting.venv.venv_sandbox.run_sandboxed_code") as mock_run_code,
    ):
        res = _handle_request(req)
        assert res == {"status": "ok", "result": {"status": "ok"}}
        mock_dispatch.assert_called_once()
        mock_run_code.assert_not_called()


def test_worker_debug_log_masks_secret_arguments(tmp_path, monkeypatch) -> None:
    import logging

    from plugin.scripting.venv import worker_harness

    log_path = tmp_path / "worker_debug.log"
    monkeypatch.setenv("WRITERAGENT_DEBUG_LOG_PATH", str(log_path))

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    try:
        worker_harness._init_logging()
        worker_log = logging.getLogger("worker_harness")
        worker_log.debug("args %s", {"name": "Sec", "password": "hunter2"})
        try:
            args = {"password": "hunter2"}
            raise RuntimeError(f"bad args: {args!r}")
        except RuntimeError:
            worker_log.exception("failed")
    finally:
        for h in list(root.handlers):
            if h not in saved_handlers:
                root.removeHandler(h)
                h.close()
        root.setLevel(saved_level)

    text = log_path.read_text(encoding="utf-8")
    assert "hunter2" not in text
    assert "<redacted>" in text
    assert "Sec" in text
    assert "[Worker]" in text


def test_worker_log_follows_host_rotation(tmp_path, monkeypatch) -> None:
    import logging
    import os

    from plugin.scripting.venv import worker_harness

    log_path = tmp_path / "worker_debug.log"
    monkeypatch.setenv("WRITERAGENT_DEBUG_LOG_PATH", str(log_path))

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    added: list[logging.Handler] = []
    try:
        worker_harness._init_logging()
        added = [h for h in root.handlers if h not in saved_handlers]
        assert len(added) == 1
        worker_log = logging.getLogger("worker_harness")
        worker_log.debug("first")
        assert added[0].stream is None  # type: ignore[attr-defined]
        os.replace(log_path, str(log_path) + ".1")
        worker_log.debug("second")
        assert added[0].stream is None  # type: ignore[attr-defined]
    finally:
        for h in list(root.handlers):
            if h not in saved_handlers:
                root.removeHandler(h)
                h.close()
        root.setLevel(saved_level)

    assert "first" not in log_path.read_text(encoding="utf-8")
    assert "second" in log_path.read_text(encoding="utf-8")
    backup_text = (tmp_path / "worker_debug.log.1").read_text(encoding="utf-8")
    assert "first" in backup_text
    assert "second" not in backup_text


def test_worker_log_open_failure_does_not_raise(tmp_path, monkeypatch) -> None:
    import logging

    from plugin.scripting.venv import worker_harness

    log_dir = tmp_path / "not_a_file"
    log_dir.mkdir()
    monkeypatch.setenv("WRITERAGENT_DEBUG_LOG_PATH", str(log_dir))
    monkeypatch.setattr(logging, "raiseExceptions", False)

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    try:
        worker_harness._init_logging()
        worker_log = logging.getLogger("worker_harness")
        worker_log.debug("should not raise")
    finally:
        for h in list(root.handlers):
            if h not in saved_handlers:
                root.removeHandler(h)
                h.close()
        root.setLevel(saved_level)
