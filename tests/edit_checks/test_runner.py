# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :mod:`tests.edit_checks.runner`."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import patch

from tests.edit_checks.runner import run_clean_action
from tests.edit_checks.test_core import _edit_line_action, _FakeDoc, _make_fake_app


def test_run_clean_action_takes_four_snapshots_for_a_clean_edit() -> None:
    """After the edit, the two saved copies and after Undo: the opening snapshot is passed on."""
    fake = _make_fake_app()
    taken: list[str] = []

    def snapshot(doc: Any) -> list[str]:
        taken.append("live")
        return fake.snapshot(doc)

    def save_snapshots(ctx: Any, doc: Any) -> dict[str, list[str]]:
        taken.extend((".odt", ".docx"))
        return {fmt: fake.snapshot(doc) for fmt in (".odt", ".docx")}

    app = replace(fake, snapshot=snapshot, save_snapshots=save_snapshots)
    doc = _FakeDoc(["a", "b"])

    def edit(target: _FakeDoc, *_args: Any, **_kwargs: Any) -> dict[str, str]:
        target.um.push("edit", target.lines)
        target.lines[0] = "A"
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=edit):
        failures, needs_rebuild = run_clean_action(
            None,
            doc,
            app,
            _edit_line_action(0, "A"),
            seed=0,
            initial_saved={".odt": ["a", "b"], ".docx": ["a", "b"]},
            base_open=["a", "b"],
            prepare=lambda: None,
            needs_rebuild=False,
        )

    assert (failures, needs_rebuild) == ([], False)
    assert taken == ["live", ".odt", ".docx", "live"]
