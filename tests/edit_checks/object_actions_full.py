# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared runner for the full per-app object-edit nightly suites.

Each app lives in its own ``test_object_actions_full_<app>_uno.py`` file so the nightly CI can
spread the four 3-to-8-minute suites across its workers instead of queueing them on one.
"""

from __future__ import annotations

import sys
import unittest

from tests.edit_checks.run import main as run_edit_checks


def run_every_edit(app: str) -> None:
    """Every object edit of *app* alone, with all checks; only the known failures may fail."""
    if sys.platform != "linux":
        raise unittest.SkipTest("run.py's own LibreOffice workers are only exercised on Linux")
    assert run_edit_checks(["--app", f"{app}-objects", "--each"]) == 0, "see the known-failure classification above"
