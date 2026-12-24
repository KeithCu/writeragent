# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for compute_service.worker_stdio."""

from __future__ import annotations

import io
import os
import sys
import types

import pytest

from compute_service.worker_stdio import run_worker_stdio_loop
from plugin.contrib.compiled_python_executor import _gates
from plugin.framework.ipc import pack_pickle_frame, read_pickle_frame


def test_abandoned_script_thread_marks_the_reply_and_exits_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A script thread left running after its time limit ends the worker: the reply says so, then the process exits."""
    fake_stdout = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(pack_pickle_frame({"id": "r1"}))))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(buffer=fake_stdout))
    monkeypatch.setattr(_gates, "abandoned_timeout", False)

    class Exited(Exception):
        pass

    def fake_exit(code: int) -> None:
        raise Exited(code)

    monkeypatch.setattr(os, "_exit", fake_exit)

    def handler(req: dict) -> dict:
        # What finalize_thread_pool_timeout records when the script's thread outlives the grace wait.
        _gates.abandoned_timeout = True
        return {"id": req["id"], "status": "error"}

    with pytest.raises(Exited) as exited:
        run_worker_stdio_loop(handler)
    assert exited.value.args == (1,)
    assert _gates.abandoned_timeout is False

    fake_stdout.seek(0)
    assert read_pickle_frame(fake_stdout)["status"] == "ready"
    assert read_pickle_frame(fake_stdout) == {"id": "r1", "status": "error", "exiting": True}
