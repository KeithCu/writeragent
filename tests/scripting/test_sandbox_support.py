# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tests.scripting.sandbox_support."""

from __future__ import annotations

import signal
import sys

import pytest

from plugin.contrib.compiled_python_executor._gates import timeout
from tests.scripting.sandbox_support import refuse_sigalrm


@pytest.mark.skipif(sys.platform == "win32", reason="No SIGALRM")
def test_refuse_sigalrm_refuses_only_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """pytest-timeout sets SIGALRM while a failed test's patches are still in place."""
    refuse_sigalrm(monkeypatch)
    signal.signal(signal.SIGALRM, signal.getsignal(signal.SIGALRM))
    assert timeout(1, lambda call, seconds: "thread")(lambda: "alarm")() == "thread"
