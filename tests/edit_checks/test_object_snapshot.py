# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for what :func:`~tests.edit_checks.object_snapshot.object_differences` lets an edit change."""

from __future__ import annotations

from typing import Any

from tests.edit_checks.object_snapshot import Allow, object_differences


def _snap(*names: str, size: int = 10, title: str = "T") -> Any:
    objects = {name: {"name": name, "size": (size, size), "_index": index} for index, name in enumerate(names)}
    return {"_objects": [objects], "_meta": {"title": title}}


def test_object_differences_reports_what_the_rule_does_not_allow() -> None:
    before = _snap("a", "b")

    assert object_differences(before, _snap("a", "b"), Allow()) == []
    assert object_differences(before, _snap("a", "b", size=20), Allow())
    assert object_differences(before, _snap("a", "b", size=20), Allow(fields=frozenset({("a", "size"), ("b", "size")}))) == []
    assert object_differences(before, _snap("b", "a"), Allow())
    assert object_differences(before, _snap("b", "a"), Allow(reorder=True)) == []
    assert object_differences(before, _snap("a", "b", "c"), Allow())
    assert object_differences(before, _snap("a", "b", "c"), Allow(new=1)) == []
    assert object_differences(before, _snap("a"), Allow())
    assert object_differences(before, _snap("a"), Allow(gone=frozenset({"b"}))) == []
    assert object_differences(before, before, Allow(gone=frozenset({"b"})))
    assert object_differences(before, _snap("a", "b", title="U"), Allow())
    assert object_differences(before, _snap("a", "b", title="U"), Allow(meta=True)) == []
