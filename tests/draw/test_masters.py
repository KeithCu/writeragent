# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Draw/Impress master slide tools."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from plugin.draw.masters import GetSlideMaster, ListMasterSlides, SetSlideMaster, find_master, iter_masters
from plugin.framework.errors import DocumentDisposedError


def test_slide_master_list():
    m0 = MagicMock()
    m0.Name = "DefaultMaster"
    m0.Width = 21000
    m0.Height = 29700

    m1 = MagicMock(spec=["Name", "Width", "Height"])
    m1.Name = ""
    m1.Width = 28000
    m1.Height = 21000

    masters = MagicMock()
    masters.getCount.return_value = 2
    masters.getByIndex.side_effect = lambda idx: [m0, m1][idx]

    doc = MagicMock()
    doc.getMasterPages.return_value = masters

    ctx = MagicMock()
    ctx.doc = doc

    tool = ListMasterSlides()
    res = tool.execute(ctx)

    assert res["status"] == "ok"
    assert res["count"] == 2
    assert res["master_slides"] == [
        {"index": 0, "name": "DefaultMaster", "width": 21000, "height": 29700},
        {"index": 1, "name": "", "width": 28000, "height": 21000},
    ]


class _Masters:
    def __init__(self, items):
        self.items = items

    def getCount(self):
        return len(self.items)

    def getByIndex(self, i):
        return self.items[i]


class _Doc:
    def __init__(self, masters, pages):
        self._m, self._p = masters, pages

    def getMasterPages(self):
        return self._m

    def getDrawPages(self):
        return self._p


class _Master:
    def __init__(self, name):
        self.Name = name
        self.Width = 21000
        self.Height = 29700


class _Page:
    def __init__(self, master):
        self.MasterPage = master


def test_get_slide_master_explicit_page():
    m0 = _Master("Default")
    m1 = _Master("Sunset")
    p0 = _Page(m0)
    p1 = _Page(m1)
    doc = _Doc(_Masters([m0, m1]), _Masters([p0, p1]))
    ctx = SimpleNamespace(doc=doc, active_page_index=0)
    res = GetSlideMaster().execute(ctx, page=0)
    assert res["status"] == "ok"
    assert res["page"] == 0
    assert res["master"] == "Default"


def test_get_slide_master_omitted_page_uses_active_page_index():
    m0 = _Master("Default")
    m1 = _Master("Sunset")
    p0 = _Page(m0)
    p1 = _Page(m1)
    doc = _Doc(_Masters([m0, m1]), _Masters([p0, p1]))
    ctx = SimpleNamespace(doc=doc, active_page_index=1)
    res = GetSlideMaster().execute(ctx)
    assert res["status"] == "ok"
    assert res["page"] == 1
    assert res["master"] == "Sunset"


def test_get_slide_master_invalid_page_returns_error():
    from plugin.framework.errors import ToolExecutionError

    m0 = _Master("Default")
    p0 = _Page(m0)
    doc = _Doc(_Masters([m0]), _Masters([p0]))
    ctx = SimpleNamespace(doc=doc, active_page_index=0)
    with pytest.raises(ToolExecutionError, match="Page index 5 out of range."):
        GetSlideMaster().execute(ctx, page=5)


def test_set_slide_master_success():
    m0 = _Master("Default")
    m1 = _Master("Sunset")
    p0 = _Page(m0)
    p1 = _Page(m0)
    pages = [p0, p1]
    doc = _Doc(_Masters([m0, m1]), _Masters(pages))
    ctx = SimpleNamespace(doc=doc, active_page_index=0)
    res = SetSlideMaster().execute(ctx, page=1, master="Sunset")
    assert res["status"] == "ok"
    assert res["page"] == 1
    assert res["master"] == "Sunset"
    assert pages[1].MasterPage is m1


def test_set_slide_master_empty_master_validates_before_uno():
    class _FailingDoc:
        def getMasterPages(self):
            raise AssertionError("getMasterPages should not be called")

        def getDrawPages(self):
            raise AssertionError("getDrawPages should not be called")

    ctx = SimpleNamespace(doc=_FailingDoc(), active_page_index=0)
    res = SetSlideMaster().execute(ctx, master="  ", page=99)
    assert res["status"] == "error"
    assert res["message"] == "master is required."


def test_set_slide_master_unknown_name_lists_available():
    m0 = _Master("Default")
    m1 = _Master("Sunset")
    p0 = _Page(m0)
    doc = _Doc(_Masters([m0, m1]), _Masters([p0]))
    ctx = SimpleNamespace(doc=doc, active_page_index=0)
    res = SetSlideMaster().execute(ctx, page=0, master="Unknown")
    assert res["status"] == "error"
    assert res["details"]["available"] == ["Default", "Sunset"]
    assert res["details"]["hint"] == "Valid names are in details.available."


def test_set_slide_master_disposal_propagates():
    class _DisposedPage:
        @property
        def MasterPage(self):
            return None

        @MasterPage.setter
        def MasterPage(self, val):
            raise DocumentDisposedError("disposed")

    m0 = _Master("Default")
    doc = _Doc(_Masters([m0]), _Masters([_DisposedPage()]))
    ctx = SimpleNamespace(doc=doc, active_page_index=0)
    with pytest.raises(DocumentDisposedError):
        SetSlideMaster().execute(ctx, page=0, master="Default")


def test_iter_masters_and_find_master():
    m0 = _Master("Default")
    m1 = _Master("Sunset")
    doc = _Doc(_Masters([m0, m1]), _Masters([]))

    entries = iter_masters(doc)
    assert len(entries) == 2
    assert entries[0] == (0, m0, "Default")
    assert entries[1] == (1, m1, "Sunset")

    assert find_master(doc, name="Sunset") is m1
    assert find_master(doc, name="Nonexistent") is None
    assert find_master(doc, index=0) is m0
    assert find_master(doc, index=5) is None
    assert find_master(doc) is None

    assert iter_masters(None) == []
    assert iter_masters(object()) == []


def test_assign_master_page_relayouts_dependent_placeholders_and_preserves_hand_moved_and_deleted() -> None:
    from plugin.draw.masters import assign_master_page

    class _PhShape:
        def __init__(self, stype: str, dep: bool, pos: tuple[int, int], size: tuple[int, int]) -> None:
            self._type = stype
            self.dep = dep
            self.pos = pos
            self.size = size

        def getShapeType(self) -> str:
            return self._type

        def getPropertyValue(self, name: str) -> object:
            if name == "IsPlaceholderDependent":
                return self.dep
            if name == "Transformation":
                return (self.pos, self.size)
            raise RuntimeError(name)

        def setPropertyValue(self, name: str, val: object) -> None:
            if name == "IsPlaceholderDependent":
                self.dep = bool(val)
            elif name == "Transformation":
                self.pos, self.size = val  # type: ignore[misc]

    class _LockingUM:
        def __init__(self) -> None:
            self.locks = 0
            self.locked_during_remove: list[bool] = []

        def isLocked(self) -> bool:
            return self.locks > 0

        def lock(self) -> None:
            self.locks += 1

        def unlock(self) -> None:
            self.locks -= 1

    um = _LockingUM()
    doc = SimpleNamespace(getUndoManager=lambda: um)

    class _LayoutPage:
        def __init__(self, master: object, layout: int, shapes: list[_PhShape], *, recreate_on_layout: bool = False) -> None:
            self.MasterPage = master
            self._layout = layout
            self.shapes = list(shapes)
            self.layout_writes = 0
            self._recreate = recreate_on_layout

        def getCount(self) -> int:
            return len(self.shapes)

        def getByIndex(self, idx: int) -> _PhShape:
            return self.shapes[idx]

        def remove(self, shape: _PhShape) -> None:
            um.locked_during_remove.append(um.isLocked())
            self.shapes.remove(shape)

        def getPropertyValue(self, name: str) -> object:
            if name == "Layout":
                return self._layout
            raise RuntimeError(name)

        @property
        def Layout(self) -> int:
            return self._layout

        @Layout.setter
        def Layout(self, val: int) -> None:
            self._layout = val
            self.layout_writes += 1
            for s in self.shapes:
                if (
                    s.getShapeType().startswith("com.sun.star.presentation.")
                    or s.getShapeType() == "com.sun.star.drawing.GraphicObjectShape"
                ):
                    s.pos = (1500, 5500)
                    s.size = (25000, 3500)
                    s.dep = True
            if self._recreate:
                self.shapes.append(_PhShape("com.sun.star.presentation.OutlinerShape", True, (1500, 9500), (25000, 2500)))

    m0, m1 = _Master("Default"), _Master("Beehive")
    moved_title = _PhShape("com.sun.star.presentation.TitleTextShape", False, (5000, 6000), (10000, 2000))
    auto_body = _PhShape("com.sun.star.presentation.OutlinerShape", True, (1400, 3685), (25199, 9134))
    pic = _PhShape("com.sun.star.drawing.GraphicObjectShape", False, (3000, 7000), (4000, 3000))
    page = _LayoutPage(m0, 1, [moved_title, auto_body, pic], recreate_on_layout=True)

    assign_master_page(doc, page, m1)
    assert page.MasterPage is m1
    assert page.layout_writes == 1
    assert um.locked_during_remove == [True]
    assert um.locks == 0
    # Newly recreated placeholder was dropped; hand-moved title and picture kept geometry and dep=False; auto body moved.
    assert page.shapes == [moved_title, auto_body, pic]
    assert moved_title.pos == (5000, 6000) and moved_title.size == (10000, 2000) and moved_title.dep is False
    assert auto_body.pos == (1500, 5500) and auto_body.size == (25000, 3500) and auto_body.dep is True
    assert pic.pos == (3000, 7000) and pic.size == (4000, 3000) and pic.dep is False

    # Blank layout and slides with only hand-moved placeholders skip Layout re-assignment.
    blank_page = _LayoutPage(m0, 20, [auto_body])
    assign_master_page(doc, blank_page, m1)
    assert blank_page.layout_writes == 0

    only_moved_page = _LayoutPage(m0, 1, [moved_title])
    assign_master_page(doc, only_moved_page, m1)
    assert only_moved_page.layout_writes == 0
