# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""A few object edits per app through the live tools; ``test_object_actions_full_*_uno.py`` runs them all.

Rebuilding the document and reading every object takes seconds per edit, so this module runs a
small sample without the save check.
"""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.core import check_edits, classify_known_failures
from tests.edit_checks.object_actions import OBJECT_TARGETS


def _run(ctx: Any, app: str, *chains: tuple[str, ...]) -> None:
    """Run each chain of edits on a fresh document, against the known failures of the checks run here."""
    target = OBJECT_TARGETS[app]
    by_name = {action.name: action for action in target.actions}
    known = {key: why for key, why in target.known_failures.items() if not key[1].startswith("save")}
    problems: list[str] = []
    with target.open_doc(ctx) as (doc, reset):
        for index, names in enumerate(chains):
            if index:
                reset()
            skipped: list[str] = []
            # Seed 0 is the seed the known failures are recorded with.
            actions = [by_name[name] for name in names]
            failures = check_edits(ctx, doc, target.app, actions, seed=0, check_save=False, skipped=skipped)
            assert not skipped, f"{app}: no target for {skipped}"
            problems += classify_known_failures(names, failures, known)
    assert not problems, "\n".join(problems)


@native_test
def test_writer_object_edits(ctx: Any) -> None:
    _run(ctx, "writer", ("shape_create_preset",), ("shape_delete_list",))


@native_test
def test_calc_object_edits(ctx: Any) -> None:
    # No chart edit here: over the UNO pipe, a Calc chart edit hangs once the chart has been
    # read (LibreOffice never returns from the diagram's createClone). run.py covers charts.
    _run(ctx, "calc", ("shape_delete_on_page",), ("image_size",), ("form_edit_value",))


@native_test
def test_impress_object_edits(ctx: Any) -> None:
    _run(ctx, "impress", ("shape_edit_place_size",), ("shape_delete_on_page",), ("image_delete",))


@native_test
def test_draw_object_edits(ctx: Any) -> None:
    _run(
        ctx,
        "draw",
        ("shape_edit_place_size",),
        ("image_delete",),
        ("shape_edit_fill", "document_undo", "document_redo"),
        # A turned, flipped or polygon shape reads its place, angle and size differently.
        ("shape_edit_rotate", "shape_edit_place_size"),
        ("shape_create_preset", "shape_edit_flip", "shape_edit_rotate"),
        ("shape_create_polygon", "shape_edit_rotate"),
    )
