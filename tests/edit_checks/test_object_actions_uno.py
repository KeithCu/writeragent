# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""A few object edits per app through the live tools; ``run.py --app <app>-objects`` runs them all.

Rebuilding the document and reading every object takes seconds per edit, so this module runs a
small sample without the save check.
"""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.core import check_edits, classify_known_failures
from tests.edit_checks.object_actions import OBJECT_TARGETS


def _run(ctx: Any, app: str, names: tuple[str, ...]) -> None:
    target = OBJECT_TARGETS[app]
    by_name = {action.name: action for action in target.actions}
    problems: list[str] = []
    with target.open_doc(ctx) as (doc, reset):
        for index, name in enumerate(names):
            if index:
                reset()
            skipped: list[str] = []
            failures = check_edits(ctx, doc, target.app, [by_name[name]], seed=7, check_save=False, skipped=skipped)
            assert not skipped, f"{app}: {name} found no target"
            problems += classify_known_failures([name], failures, target.known_failures)
    assert not problems, "\n".join(problems)


@native_test
def test_writer_object_edits(ctx: Any) -> None:
    _run(ctx, "writer", ("shape_create_preset", "shape_delete_list"))


@native_test
def test_calc_object_edits(ctx: Any) -> None:
    _run(ctx, "calc", ("shape_delete_on_page", "chart_data", "form_edit_value"))


@native_test
def test_impress_object_edits(ctx: Any) -> None:
    _run(ctx, "impress", ("shape_edit_place_size", "shape_delete_on_page", "image_delete"))


@native_test
def test_draw_object_edits(ctx: Any) -> None:
    _run(ctx, "draw", ("shape_edit_place_size", "shape_delete_on_page", "image_delete"))
