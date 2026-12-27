# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for compute_service.worker_stdio."""

from __future__ import annotations

import io
import os
import sys
import threading
import types

import pytest

from compute_service.worker_stdio import run_worker_stdio_loop
from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy
from plugin.framework.ipc import pack_pickle_frame, read_pickle_frame
from plugin.scripting.venv.sandbox_request import SandboxRequest
from plugin.scripting.venv.venv_sandbox import SESSIONS, reset_sandbox_session, run_sandboxed_code
from tests.scripting.sandbox_support import refuse_sigalrm


@pytest.mark.nightly
def test_abandoned_script_thread_marks_the_reply_and_exits_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A script thread left running after its time limit ends the worker: the reply says so, then the process exits."""
    fake_stdout = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(pack_pickle_frame({"id": "r1"}))))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(buffer=fake_stdout))
    refuse_sigalrm(monkeypatch)

    class Exited(Exception):
        pass

    def fake_exit(code: int) -> None:
        raise Exited(code)

    monkeypatch.setattr(os, "_exit", fake_exit)

    sid = "stuck-compute"
    release = threading.Event()
    before = set(threading.enumerate())
    executor, _created = SESSIONS.get_or_create(sid, policy=build_sandbox_policy())
    executor.send_variables({"wait": release.wait})

    def handler(req: dict) -> dict:
        raw = run_sandboxed_code(SandboxRequest(code="wait()", session_id=sid, timeout_sec=1))
        return {"id": req["id"], "code": raw["code"]}

    try:
        with pytest.raises(Exited) as exited:
            run_worker_stdio_loop(handler)
    finally:
        release.set()
        for thread in set(threading.enumerate()) - before:
            thread.join(10)
        reset_sandbox_session(sid)
    assert exited.value.args == (1,)

    fake_stdout.seek(0)
    assert read_pickle_frame(fake_stdout)["status"] == "ready"
    assert read_pickle_frame(fake_stdout) == {"id": "r1", "code": "EXECUTION_TIMEOUT", "exiting": True}
