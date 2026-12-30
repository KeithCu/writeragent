# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Every object edit of each app, saved and reopened in the native and the Office format.

``run.py`` runs them inside a LibreOffice of its own, where Calc chart edits work too. They have a
module of their own because a crash of the test LibreOffice skips the rest of its module.
"""

from __future__ import annotations

import sys
import unittest
from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.run import main as run_edit_checks


def _run_every_edit(app: str) -> None:
    """Every object edit of *app* alone, with all checks; only the known failures may fail."""
    if sys.platform != "linux":
        raise unittest.SkipTest("run.py's own LibreOffice workers are only exercised on Linux")
    assert run_edit_checks(["--app", f"{app}-objects", "--each"]) == 0, "see the known-failure classification above"


@native_test(timeout=1500)
def test_every_writer_object_edit(ctx: Any) -> None:
    _run_every_edit("writer")


@native_test(timeout=1500)
def test_every_calc_object_edit(ctx: Any) -> None:
    _run_every_edit("calc")


@native_test(timeout=1500)
def test_every_impress_object_edit(ctx: Any) -> None:
    _run_every_edit("impress")


@native_test(timeout=1500)
def test_every_draw_object_edit(ctx: Any) -> None:
    _run_every_edit("draw")
