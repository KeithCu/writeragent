# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Every Impress object edit, saved and reopened in .odp and .pptx."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.object_actions_full import run_every_edit


@native_test(timeout=1500)
def test_every_impress_object_edit(ctx: Any) -> None:
    run_every_edit("impress")
