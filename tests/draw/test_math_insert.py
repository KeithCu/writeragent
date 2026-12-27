# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
from types import SimpleNamespace
from typing import Any

import pytest

from plugin.draw.math_insert import (
    _DISPLAY_BLOCK_RE,
    _MAP_ONE_CM,
    _MAP_ONE_MM,
    InsertMathDraw,
    _content_size_hmm,
    _try_ole_shape_content_size_hmm,
)
from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException
from plugin.writer.math.math_mml_convert import MathConversionResult


class _AwtSize:
    def __init__(self, width: int, height: int) -> None:
        self.Width = width
        self.Height = height


class _ContentEmbed:
    """Stand-in for OLE2Shape.EmbeddedObject (XVisualObject)."""

    def getVisualAreaSize(self, aspect: int) -> _AwtSize:
        assert aspect == 1
        # 1in x 0.5in in twips. 1440 twip = 2540 hundredths of a mm.
        return _AwtSize(1440, 720)

    def getMapUnit(self, aspect: int) -> int:
        assert aspect == 1
        return 9  # EmbedMapUnits.TWIP


def test_content_size_uses_embedded_object_property_not_get_embedded_object() -> None:
    """Draw OLE2Shape exposes EmbeddedObject rather than getEmbeddedObject()."""
    calls = {"getEmbeddedObject": 0}

    class Shape:
        EmbeddedObject = _ContentEmbed()

        def getEmbeddedObject(self) -> None:
            calls["getEmbeddedObject"] += 1
            return None

    assert _try_ole_shape_content_size_hmm(Shape()) == (2540, 1270)
    assert calls["getEmbeddedObject"] == 0


def test_content_size_reads_visible_area_when_embed_is_missing() -> None:
    class Shape:
        VisibleArea = _AwtSize(8000, 2400)

        def getEmbeddedObject(self) -> None:
            raise AssertionError("getEmbeddedObject is not a Draw OLE2Shape API")

    assert _try_ole_shape_content_size_hmm(Shape()) == (8000, 2400)


def test_content_size_is_none_without_draw_size_properties() -> None:
    class Shape:
        def getEmbeddedObject(self) -> None:
            return None

    assert _try_ole_shape_content_size_hmm(Shape()) is None


def test_positive_awt_size() -> None:
    assert _content_size_hmm(None) is None
    assert _content_size_hmm(_AwtSize(0, 10)) is None
    assert _content_size_hmm(_AwtSize(10, 0)) is None
    assert _content_size_hmm(_AwtSize(-5, 10)) is None
    assert _content_size_hmm(_AwtSize(100, 200)) == (100, 200)


@pytest.mark.parametrize(
    ("width", "height", "map_unit", "expected"),
    [
        (1, 2, _MAP_ONE_MM, (100, 200)),
        (1, 2, _MAP_ONE_CM, (1000, 2000)),
        (1, 2, 9999, None),
    ],
)
def test_content_size_hmm_map_units(width: int, height: int, map_unit: int, expected: tuple[int, int] | None) -> None:
    assert _content_size_hmm(_AwtSize(width, height), map_unit) == expected


@pytest.mark.parametrize(
    ("latex", "expected"),
    [
        (r"\intercal", False),
        (r"x^2", False),
        (r"\frac{a}{b}", False),
        (r"\int_0^1", True),
        (r"\iint", True),
        (r"\oint", True),
        (r"\displaystyle x", True),
    ],
)
def test_latex_is_display_block(latex: str, expected: bool) -> None:
    assert bool(_DISPLAY_BLOCK_RE.search(latex)) is expected


class _FakePages:
    def __init__(self, pages: list[Any]) -> None:
        self._pages = pages

    def getCount(self) -> int:
        return len(self._pages)

    def getByIndex(self, idx: int) -> Any:
        return self._pages[idx]


class _FakeDoc:
    def __init__(self, pages: list[Any]) -> None:
        self._draw_pages = _FakePages(pages)

    def getDrawPages(self) -> Any:
        return self._draw_pages


def test_insert_math_invalid_page_returns_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.framework.errors import ToolExecutionError

    monkeypatch.setattr(
        "plugin.draw.math_insert.convert_latex_to_starmath",
        lambda *args, **kwargs: MathConversionResult(True, "x", None),
    )
    ctx = SimpleNamespace(doc=_FakeDoc([]), active_page_index=0, ctx=None)
    with pytest.raises(ToolExecutionError, match="Page index 5 out of range."):
        InsertMathDraw().execute(ctx, formula_type="latex", formula="x^2", page=5, x=0, y=0)


def test_insert_math_disposal_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "plugin.draw.math_insert.convert_latex_to_starmath",
        lambda *args, **kwargs: MathConversionResult(True, "x", None),
    )

    class _DisposedPages:
        def getCount(self) -> int:
            return 1

        def getByIndex(self, idx: int) -> Any:
            raise DocumentDisposedError("disposed")

    class _DocWithDisposedPages:
        def getDrawPages(self) -> Any:
            return _DisposedPages()

    ctx = SimpleNamespace(doc=_DocWithDisposedPages(), active_page_index=0, ctx=None)
    with pytest.raises(DocumentDisposedError):
        InsertMathDraw().execute(ctx, formula_type="latex", formula="x^2", page=0, x=0, y=0)


def test_content_size_disposal_propagates() -> None:
    class _DisposedVisibleAreaShape:
        @property
        def VisibleArea(self) -> Any:
            raise DisposedException("gone")

    with pytest.raises(DisposedException):
        _try_ole_shape_content_size_hmm(_DisposedVisibleAreaShape())

    class _DisposedEmbed:
        def getVisualAreaSize(self, aspect: int) -> Any:
            raise DisposedException("gone")

    class _DisposedEmbedShape:
        EmbeddedObject = _DisposedEmbed()

    with pytest.raises(DisposedException):
        _try_ole_shape_content_size_hmm(_DisposedEmbedShape())

    class _DisposedGetterShape:
        def getPropertyValue(self, name: str) -> Any:
            raise DisposedException("gone")

    with pytest.raises(DisposedException):
        _try_ole_shape_content_size_hmm(_DisposedGetterShape())


def test_insert_math_builds_under_undo_lock_and_records_insert_undo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "plugin.draw.math_insert.convert_latex_to_starmath",
        lambda *args, **kwargs: MathConversionResult(True, "x^2", None),
    )

    class _FakeUndoManager:
        def __init__(self) -> None:
            self.locked = False
            self.locked_on_add: list[bool] = []
            self.locked_on_remove: list[bool] = []
            self.actions: list[Any] = []

        def isLocked(self) -> bool:
            return self.locked

        def lock(self) -> None:
            self.locked = True

        def unlock(self) -> None:
            self.locked = False

        def addUndoAction(self, action: Any) -> None:
            self.actions.append(action)

        def getParent(self) -> None:
            return None

    class _FakeShape:
        def __init__(self, has_formula: bool) -> None:
            self.Model = SimpleNamespace(Formula="") if has_formula else None
            self.VisibleArea = _AwtSize(2000, 1000)
            self.Name = ""
            self.CLSID = ""
            self._parent: Any = None

        def setPosition(self, pos: Any) -> None:
            pass

        def setSize(self, sz: Any) -> None:
            pass

        def getParent(self) -> Any:
            return self._parent

        def getPropertyValue(self, name: str) -> Any:
            assert name == "ZOrder"
            return 0

        def setPropertyValue(self, name: str, value: Any) -> None:
            assert name == "ZOrder"

    class _FakePage:
        def __init__(self, um: _FakeUndoManager) -> None:
            self._um = um
            self.shapes: list[_FakeShape] = []

        def add(self, shape: _FakeShape) -> None:
            self._um.locked_on_add.append(self._um.locked)
            self.shapes.append(shape)
            shape._parent = self

        def remove(self, shape: _FakeShape) -> None:
            self._um.locked_on_remove.append(self._um.locked)
            self.shapes.remove(shape)
            shape._parent = None

        def getCount(self) -> int:
            return len(self.shapes)

        def getByIndex(self, idx: int) -> _FakeShape:
            return self.shapes[idx]

    class _UndoDoc(_FakeDoc):
        def __init__(self, page: _FakePage, um: _FakeUndoManager, has_formula: bool) -> None:
            super().__init__([page])
            self._um = um
            self._has_formula = has_formula

        def getUndoManager(self) -> _FakeUndoManager:
            return self._um

        def createInstance(self, service: str) -> _FakeShape:
            assert service == "com.sun.star.drawing.OLE2Shape"
            return _FakeShape(self._has_formula)

    um = _FakeUndoManager()
    page = _FakePage(um)
    ctx = SimpleNamespace(doc=_UndoDoc(page, um, has_formula=True), active_page_index=0, ctx=None)
    res = InsertMathDraw().execute(ctx, formula_type="latex", formula="x^2", page=0, x=100, y=200)
    assert res["status"] == "ok"
    assert um.locked is False
    assert um.locked_on_add == [True]
    assert len(um.actions) == 1
    assert page.getCount() == 1
    um.actions[0].undo()
    assert page.getCount() == 0
    um.actions[0].redo()
    assert page.getCount() == 1

    fail_um = _FakeUndoManager()
    fail_page = _FakePage(fail_um)
    fail_ctx = SimpleNamespace(doc=_UndoDoc(fail_page, fail_um, has_formula=False), active_page_index=0, ctx=None)
    fail_res = InsertMathDraw().execute(fail_ctx, formula_type="latex", formula="x^2", page=0, x=100, y=200)
    assert fail_res["status"] == "error"
    assert fail_um.locked is False
    assert fail_um.locked_on_add == [True]
    assert fail_um.locked_on_remove == [True]
    assert fail_um.actions == []
    assert fail_page.getCount() == 0
