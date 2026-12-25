# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Test-only helpers for calling run_sandboxed_code and forcing the SIGALRM fallback."""

from __future__ import annotations

import signal
import sys
from typing import Any

import pytest

from plugin.contrib.compiled_python_executor import _gates
from plugin.scripting.payload_codec import ForceBinary
from plugin.scripting.venv.sandbox_request import SandboxRequest
from plugin.scripting.venv.script_runner import RUNNER
from plugin.scripting.venv.venv_sandbox import run_sandboxed_code


def refuse_sigalrm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the engine run scripts on its fallback thread, as on Windows.

    Only the engine's own call is refused. pytest-timeout sets SIGALRM too, before the patch is undone when a
    test fails, and an error there ends the whole pytest session.
    """
    real_signal = signal.signal

    def _signal(signum, handler):
        from_engine = sys._getframe(1).f_globals["__name__"] == _gates.__name__
        if from_engine and hasattr(signal, "SIGALRM") and signum == signal.SIGALRM:
            raise ValueError("SIGALRM unavailable")
        return real_signal(signum, handler)

    monkeypatch.setattr(signal, "signal", _signal)


def sandbox_run(
    code: str,
    data: Any = None,
    *,
    force: ForceBinary = "auto",
    timeout_sec: int = 10,
    **fields: Any,
) -> dict[str, Any]:
    """Build a ``SandboxRequest`` and run it in ``run_sandboxed_code``, then drain the runner as a worker loop does.

    A worker process exits when a script is still running after the drain. The test process cannot, and the shared
    runner would refuse the scripts of later tests, so a blocking call has to end within the drain's grace.
    """
    reply = run_sandboxed_code(
        SandboxRequest(code=code, data=data, timeout_sec=timeout_sec, **fields),
        force=force,
    )
    assert not RUNNER.drain(), "the timed-out script is still running; shorten its blocking call"
    return reply
