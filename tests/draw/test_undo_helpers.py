# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Draw/Impress undo helpers (live re-lookup, no-op skip, deleted targets)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from plugin.doc.compound_undo import unlocked_undo_manager
from plugin.draw.undo_helpers import (
    capture_master_ref,
    capture_page_ref,
    capture_shape_ref,
    edit_text_with_undo,
    resolve_live_master,
    resolve_live_page,
    resolve_live_shape,
    snapshot_edit_text,
)


class _FakeUM:
    def __init__(self, *, locked: bool = False) -> None:
        self.locked = locked
        self.actions: list[Any] = []

    def isLocked(self) -> bool:
        return self.locked

    def addUndoAction(self, action: Any) -> None:
        self.actions.append(action)

    def getParent(self) -> None:
        return None


class _FakeShape:
    def __init__(self, name: str, stype: str = "com.sun.star.drawing.RectangleShape", text: str = "") -> None:
        self.Name = name
        self._stype = stype
        self._text = text

    def getShapeType(self) -> str:
        return self._stype

    def getString(self) -> str:
        return self._text

    def setString(self, value: str) -> None:
        self._text = value


class _FakePage:
    def __init__(self, name: str, shapes: list[_FakeShape]) -> None:
        self.Name = name
        self.shapes = shapes

    def getCount(self) -> int:
        return len(self.shapes)

    def getByIndex(self, idx: int) -> _FakeShape:
        return self.shapes[idx]


class _FakeCollection:
    def __init__(self, items: list[Any]) -> None:
        self.items = items

    def getCount(self) -> int:
        return len(self.items)

    def getByIndex(self, idx: int) -> Any:
        return self.items[idx]


class _FakeDoc:
    def __init__(self, pages: list[_FakePage], masters: list[Any] | None = None, um: _FakeUM | None = None) -> None:
        self._pages = _FakeCollection(pages)
        self._masters = _FakeCollection(masters or [])
        self._um = um if um is not None else _FakeUM()

    def getDrawPages(self) -> _FakeCollection:
        return self._pages

    def getMasterPages(self) -> _FakeCollection:
        return self._masters

    def getUndoManager(self) -> _FakeUM:
        return self._um


def test_unlocked_undo_manager_respects_lock() -> None:
    locked = _FakeDoc([], um=_FakeUM(locked=True))
    unlocked = _FakeDoc([], um=_FakeUM(locked=False))
    assert unlocked_undo_manager(None) is None
    assert unlocked_undo_manager(locked) is None
    assert unlocked_undo_manager(unlocked) is unlocked.getUndoManager()


def test_resolve_live_page_follows_moved_named_slide_and_returns_none_when_deleted() -> None:
    p0 = _FakePage("Intro", [])
    p1 = _FakePage("Metrics", [])
    doc = _FakeDoc([p0, p1])

    ref = capture_page_ref(p0, 0)
    assert ref.custom_name is True

    # Move Intro to index 1: resolve_live_page still finds Intro.
    doc._pages.items[:] = [p1, p0]
    assert resolve_live_page(doc, ref) is p0

    # Delete Intro: resolve_live_page returns None instead of returning Metrics at index 0.
    doc._pages.items[:] = [p1]
    assert resolve_live_page(doc, ref) is None


def test_resolve_live_shape_distinguishes_same_name_shapes_and_never_jumps_slides() -> None:
    box_a = _FakeShape("Box", text="first")
    box_b = _FakeShape("Box", text="second")
    other_slide_box = _FakeShape("Box", text="slide 1")
    p0 = _FakePage("page1", [box_a, box_b])
    p1 = _FakePage("page2", [other_slide_box])
    doc = _FakeDoc([p0, p1])

    ref_b = capture_shape_ref(p0, 0, box_b, 1)
    assert ref_b.name_ordinal == 1 and ref_b.name_count == 2
    assert resolve_live_shape(doc, ref_b) is box_b

    # Deleting one same-named shape changes the count; resolve returns None instead of hitting the sibling.
    p0.shapes.remove(box_b)
    assert resolve_live_shape(doc, ref_b) is None

    # Deleting all copies on slide 0 never falls back to a same-named shape on slide 1.
    p0.shapes.clear()
    assert resolve_live_shape(doc, ref_b) is None

    # A single-named shape deleted on slide 0 also never falls back to slide 1.
    logo_0 = _FakeShape("Logo")
    logo_1 = _FakeShape("Logo")
    p0.shapes[:] = [logo_0]
    p1.shapes[:] = [logo_1]
    ref_logo = capture_shape_ref(p0, 0, logo_0, 0)
    p0.shapes.clear()
    assert resolve_live_shape(doc, ref_logo) is None


def test_resolve_live_shape_unnamed_placeholder_uses_type_ordinal() -> None:
    title = _FakeShape("", "com.sun.star.presentation.TitleTextShape", "T")
    body = _FakeShape("", "com.sun.star.presentation.OutlinerShape", "B")
    extra = _FakeShape("UserRect")
    page = _FakePage("SlideA", [title, body])
    doc = _FakeDoc([page])

    body_ref = capture_shape_ref(page, 0, body, 1)
    assert body_ref.type_ordinal == 0

    # Insert a user shape ahead of body so its index shifts from 1 to 2.
    page.shapes.insert(0, extra)
    assert resolve_live_shape(doc, body_ref) is body

    # Removing body returns None instead of hitting extra or title.
    page.shapes.remove(body)
    assert resolve_live_shape(doc, body_ref) is None


def test_edit_text_with_undo_records_undo_redo_skips_noop_and_survives_deletion() -> None:
    shape = _FakeShape("NoteBox", text="before")
    page = _FakePage("Slide1", [shape])
    um = _FakeUM()
    doc = _FakeDoc([page], um=um)
    ref = capture_shape_ref(page, 0, shape, 0)

    def _resolve() -> Any | None:
        return resolve_live_shape(doc, ref)

    # No-op edit records nothing.
    edit_text_with_undo(doc, "Edit text", _resolve, lambda: shape.setString("before"))
    assert um.actions == []

    # Real edit records 1 action with working undo and redo.
    edit_text_with_undo(doc, "Edit text", _resolve, lambda: shape.setString("after"))
    assert len(um.actions) == 1
    assert shape.getString() == "after"

    um.actions[0].undo()
    assert shape.getString() == "before"
    um.actions[0].redo()
    assert shape.getString() == "after"

    # Deleting the shape before Undo is a safe no-op.
    page.shapes.clear()
    um.actions[0].undo()
    assert shape.getString() == "after"


def test_resolve_live_master_returns_none_when_named_master_is_gone() -> None:
    m0 = _FakePage("Default", [])
    m1 = _FakePage("Beehive", [])
    m2 = _FakePage("Sunset", [])
    doc = _FakeDoc([], masters=[m0, m1])

    ref = capture_master_ref(doc, m1)
    assert resolve_live_master(doc, ref) is m1

    # Reorder masters: name lookup still finds Beehive.
    doc._masters.items[:] = [m1, m0]
    assert resolve_live_master(doc, ref) is m1

    # Removing Beehive and placing Sunset at its old index must return None, not Sunset.
    doc._masters.items[:] = [m0, m2]
    assert resolve_live_master(doc, ref) is None

    # An unnamed master still resolves by its index.
    unnamed = _FakePage("", [])
    doc._masters.items[:] = [m0, unnamed]
    unnamed_ref = capture_master_ref(doc, unnamed)
    assert resolve_live_master(doc, unnamed_ref) is unnamed


def test_resolve_live_shape_prefers_the_held_shape_and_never_takes_another_unnamed_shape() -> None:
    first, second, third = _FakeShape(""), _FakeShape(""), _FakeShape("")
    page = _FakePage("page1", [first, second, third])
    doc = _FakeDoc([page])
    ref_first = capture_shape_ref(page, 0, first, 0)
    ref_third = capture_shape_ref(page, 0, third, 2)

    # first is gone and second now sits at its index.
    page.shapes.remove(first)
    assert resolve_live_shape(doc, ref_first) is None
    assert resolve_live_shape(doc, ref_third) is third

    # Undo of the delete puts a new object back at the old index.
    recreated = _FakeShape("")
    page.shapes.insert(0, recreated)
    assert resolve_live_shape(doc, ref_first) is recreated


def test_resolve_live_shape_keeps_the_held_shape_when_a_same_named_shape_is_gone() -> None:
    box_a, box_b = _FakeShape("Box"), _FakeShape("Box")
    page = _FakePage("page1", [box_a, box_b])
    doc = _FakeDoc([page])
    ref_b = capture_shape_ref(page, 0, box_b, 1)
    page.shapes.remove(box_a)
    assert resolve_live_shape(doc, ref_b) is box_b


def test_undo_helpers_imports_without_writer_cycle() -> None:
    repo_root = Path(__file__).resolve().parents[2]

    def run_child(code: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=60,
        )

    if run_child("import uno, pyuno").returncode != 0:
        pytest.skip("UNO (pyuno) is not importable in this interpreter")
    proc = run_child("import plugin.draw.undo_helpers")
    assert proc.returncode == 0, proc.stderr


def test_snapshot_edit_text_holds_paragraphs_and_portions_until_return() -> None:
    dropped: list[str] = []
    dropped_at_enum: list[list[str]] = []

    class _Enum:
        def __init__(self, items: list[Any]) -> None:
            self._items = iter(items)
            self._next: Any = None
            self._has = False
            self._advance()

        def _advance(self) -> None:
            try:
                self._next = next(self._items)
                self._has = True
            except StopIteration:
                self._next = None
                self._has = False

        def hasMoreElements(self) -> bool:
            return self._has

        def nextElement(self) -> Any:
            cur = self._next
            self._advance()
            return cur

    class _Portion:
        def __init__(self, label: str, text: str) -> None:
            self._label = label
            self._text = text

        def getPropertyValue(self, name: str) -> Any:
            return "Text" if name == "TextPortionType" else None

        def getPropertyValues(self, names: Any) -> tuple[Any, ...]:
            return ()

        def getString(self) -> str:
            return self._text

        def __del__(self) -> None:
            dropped.append(self._label)

    class _Para:
        def __init__(self, label: str, texts: tuple[str, ...]) -> None:
            self._label = label
            self._texts = texts

        def getPropertySetInfo(self) -> None:
            return None

        def getPropertyState(self, _name: str) -> None:
            return None

        def getPropertyValue(self, _name: str) -> Any:
            return None

        def createEnumeration(self) -> _Enum:
            dropped_at_enum.append(list(dropped))
            return _Enum([_Portion(f"{self._label}:p{idx}", text) for idx, text in enumerate(self._texts)])

        def __del__(self) -> None:
            dropped.append(self._label)

    class _Text:
        def createEnumeration(self) -> _Enum:
            return _Enum([_Para("p0", ("a", "b")), _Para("p1", ("c", "d"))])

    snap = snapshot_edit_text(_Text())
    assert dropped_at_enum == [[], []], dropped_at_enum
    assert snap[0] == "rich"
    assert len(dropped) == 6, dropped


def test_undo_helpers_imports_before_writer() -> None:
    """Importing plugin.draw.undo_helpers first must not hit a cycle with plugin.writer."""
    repo_root = str(Path(__file__).resolve().parents[2])
    env = os.environ.copy()
    env["PYTHONPATH"] = repo_root
    # A fresh interpreter does not inherit the parent's headless uno/com.sun.star stubs.
    code = (
        "import sys; import tests.conftest; "
        "import plugin.draw.undo_helpers; "
        "assert 'plugin.writer' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
