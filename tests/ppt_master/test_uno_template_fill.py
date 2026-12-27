# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for ppt_master UNO template-fill adapter."""

from __future__ import annotations

from typing import Any

import pytest

from plugin.draw.layouts import layout_id
from plugin.framework.doc_type import IMPRESS_DOCUMENT_SERVICE
from plugin.ppt_master.adapter.uno_template_fill import _choose_layout_id, apply_fill_plan_to_doc


class _FakePlaceholder:
    def __init__(self, shape_type: str, parent: _FakeSlide) -> None:
        self._type = shape_type
        self._parent: _FakeSlide | None = parent
        self.text = ""
        self.Name = ""

    def getParent(self) -> _FakeSlide | None:
        return self._parent

    def getShapeType(self) -> str:
        return self._type

    def getString(self) -> str:
        return self.text

    def setString(self, value: str) -> None:
        self.text = value


class _FakeSlide:
    def __init__(self, master: object, name: str = "") -> None:
        self.MasterPage = master
        self.Name = name
        self._layout = layout_id("blank")
        self.shapes: list[_FakePlaceholder] = []

    @property
    def Layout(self) -> int | None:
        return self._layout

    @Layout.setter
    def Layout(self, val: int) -> None:
        self._layout = val
        if val == layout_id("title_only"):
            self.shapes = [_FakePlaceholder("com.sun.star.presentation.TitleTextShape", self)]
        elif val == layout_id("title"):
            self.shapes = [
                _FakePlaceholder("com.sun.star.presentation.TitleTextShape", self),
                _FakePlaceholder("com.sun.star.presentation.SubtitleShape", self),
            ]
        elif val == layout_id("text"):
            self.shapes = [
                _FakePlaceholder("com.sun.star.presentation.TitleTextShape", self),
                _FakePlaceholder("com.sun.star.presentation.OutlinerShape", self),
            ]
        else:
            self.shapes = []

    def getCount(self) -> int:
        return len(self.shapes)

    def getByIndex(self, idx: int) -> _FakePlaceholder:
        return self.shapes[idx]


class _FakePages:
    def __init__(self, slides: list[_FakeSlide], master: object) -> None:
        self.slides = slides
        self._master = master

    def getCount(self) -> int:
        return len(self.slides)

    def getByIndex(self, idx: int) -> _FakeSlide:
        return self.slides[idx]

    def insertNewByIndex(self, idx: int) -> _FakeSlide:
        slide = _FakeSlide(self._master)
        # Match LibreOffice InsertSdPage: insert after min(count-1, idx).
        pos = min(len(self.slides) - 1, idx) + 1 if self.slides else 0
        self.slides.insert(pos, slide)
        return slide

    def remove(self, page: _FakeSlide) -> None:
        self.slides.remove(page)


class _FakeUM:
    def __init__(self) -> None:
        self.locks = 0
        self.actions: list[Any] = []

    def isLocked(self) -> bool:
        return self.locks > 0

    def lock(self) -> None:
        self.locks += 1

    def unlock(self) -> None:
        self.locks -= 1

    def addUndoAction(self, action: Any) -> None:
        self.actions.append(action)

    def getParent(self) -> None:
        return None


class _FakeImpressDoc:
    def __init__(self) -> None:
        self._master = type("_Master", (), {"Name": "DesignMaster"})()
        self._pages = _FakePages([_FakeSlide(self._master)], self._master)
        self._um = _FakeUM()

    def supportsService(self, service: str) -> bool:
        return service == IMPRESS_DOCUMENT_SERVICE

    def getDrawPages(self) -> _FakePages:
        return self._pages

    def getCurrentController(self) -> None:
        return None

    def getUndoManager(self) -> _FakeUM:
        return self._um


def test_choose_layout_id_matches_requested_placeholders() -> None:
    assert _choose_layout_id({}, {"title": "Hello"}) == (layout_id("title_only"), None)
    assert _choose_layout_id({}, {"title": "Hello", "subtitle": "Sub"}) == (layout_id("title"), None)
    assert _choose_layout_id({}, {"title": "Hello", "body": "Body"}) == (layout_id("text"), None)
    assert _choose_layout_id({}, "Raw body text") == (layout_id("text"), None)
    assert _choose_layout_id({}, {"unknown": "X"}) == (layout_id("blank"), None)
    assert _choose_layout_id({"layout": "two_column_text"}, {"title": "T"}) == (layout_id("two_column_text"), None)
    assert _choose_layout_id({"layout": "no_such_layout"}, {"title": "T"}) == (layout_id("title_only"), "no_such_layout")


def test_apply_fill_plan_fills_placeholders_reports_unmatched_and_undoes_in_one_step() -> None:
    doc = _FakeImpressDoc()
    doc._pages.slides[0].Name = "Original"
    plan = {
        "slides": [
            {"layout": "no_such_layout", "replacements": {"title": "Cover", "subtitle": "Deck Subtitle"}},
            {"replacements": {"title": "Agenda", "body": "Point 1", "sidebar": "Missing"}},
        ]
    }
    res = apply_fill_plan_to_doc(doc, plan)
    assert res["status"] == "ok"
    assert res["slides_created"] == 2
    assert res["fills_recorded"] == 4
    assert res["unmatched_replacements"] == [{"slide": 1, "key": "sidebar"}]
    assert res["unknown_layouts"] == [{"slide": 0, "layout": "no_such_layout"}]

    slides = doc._pages.slides
    assert len(slides) == 3
    assert slides[0].Layout == layout_id("title")
    assert [s.text for s in slides[0].shapes] == ["Cover", "Deck Subtitle"]
    assert slides[1].Layout == layout_id("text")
    assert [s.text for s in slides[1].shapes] == ["Agenda", "Point 1"]
    assert slides[2].Name == "Original"

    # Plain identity case: an unrecorded user slide inserted at index 0 stays intact on undo.
    user_front = _FakeSlide(doc._master, name="UserFront")
    doc._pages.slides.insert(0, user_front)
    assert len(doc._um.actions) == 1
    assert doc._um.locks == 0
    doc._um.actions[0].undo()
    assert [s.Name for s in doc._pages.slides] == ["UserFront", "Original"]

    # Redo refills the tracked-page holder; simulate a fallback front insert where Fill0's shapes move
    # to a new page object while original slot 0 becomes UserFrontFallback.
    doc._um.actions[0].redo()
    assert len(doc._pages.slides) == 4
    assert [s.text for s in doc._pages.slides[1].shapes] == ["Agenda", "Point 1"]
    shifted_fill0 = _FakeSlide(doc._master, name="")
    shifted_fill0.shapes = list(doc._pages.slides[0].shapes)
    for shp in shifted_fill0.shapes:
        shp._parent = shifted_fill0
    doc._pages.slides[0].shapes = []
    doc._pages.slides[0].Name = "UserFrontFallback"
    doc._pages.slides.insert(1, shifted_fill0)
    doc._um.actions[0].undo()
    assert [s.Name for s in doc._pages.slides] == ["UserFrontFallback", "UserFront", "Original"]


def test_apply_fill_plan_undo_skips_anchorless_page_with_user_shapes_and_removes_empty_blank() -> None:
    doc = _FakeImpressDoc()
    doc._pages.slides[0].Name = "Original"
    blank_first_plan = {
        "slides": [
            {"layout": "blank", "replacements": {}},
            {"replacements": {"title": "Second", "body": "Body"}},
        ]
    }
    res = apply_fill_plan_to_doc(doc, blank_first_plan)
    assert res["status"] == "ok"
    assert len(doc._pages.slides) == 3

    # Plain undo removes the still-empty blank filled slide along with the titled one.
    doc._um.actions[0].undo()
    assert [s.Name for s in doc._pages.slides] == ["Original"]

    # After redo, simulate a fallback front insert: slot 0 (recorded as anchorless) now holds UserFront's shape.
    doc._um.actions[0].redo()
    assert len(doc._pages.slides) == 3
    shifted_blank = _FakeSlide(doc._master, name="BlankMoved")
    doc._pages.slides[0].Name = "UserFront"
    doc._pages.slides[0].shapes = [_FakePlaceholder("com.sun.star.drawing.RectangleShape", doc._pages.slides[0])]
    doc._pages.slides.insert(1, shifted_blank)

    doc._um.actions[0].undo()
    assert [s.Name for s in doc._pages.slides] == ["UserFront", "BlankMoved", "Original"]


def test_apply_fill_plan_rejects_empty_or_non_dict_slides() -> None:
    doc = _FakeImpressDoc()
    assert apply_fill_plan_to_doc(doc, {"slides": []})["status"] == "error"
    assert apply_fill_plan_to_doc(doc, {"slides": ["not-a-dict"]})["status"] == "error"
    assert len(doc._pages.slides) == 1
    assert doc._um.actions == []


def test_apply_fill_plan_rolls_back_partial_slides_on_error() -> None:
    doc = _FakeImpressDoc()
    calls = {"n": 0}
    real_insert = doc._pages.insertNewByIndex

    def _fail_second(idx: int) -> _FakeSlide:
        calls["n"] += 1
        if calls["n"] == 3:  # 1st slide + temp page during front exchange, then 2nd slide insert fails
            raise RuntimeError("boom")
        return real_insert(idx)

    doc._pages.insertNewByIndex = _fail_second  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="boom"):
        apply_fill_plan_to_doc(
            doc,
            {"slides": [{"replacements": {"title": "One"}}, {"replacements": {"title": "Two"}}]},
        )
    assert len(doc._pages.slides) == 1
    assert doc._um.actions == []


def test_apply_fill_plan_captures_anchor_before_placeholder_scan() -> None:
    """Anchor must come from before find_placeholder drops proxies, or undo deletes the wrong slide."""

    class _DetachOnRefetchSlide(_FakeSlide):
        def getByIndex(self, idx: int) -> _FakePlaceholder:
            shape = self.shapes[idx]
            # Simulate LibreOffice clearing a re-fetched SvxShape's SdrObject after the
            # fill pass dropped an earlier wrapper (unoshape.cxx:194-199 -> svdobj.cxx:2983-2988).
            if idx == 0 and shape.text:
                detached = _FakePlaceholder(shape._type, self)
                detached._parent = None
                return detached
            return shape

    class _DetachPages(_FakePages):
        def insertNewByIndex(self, idx: int) -> _FakeSlide:
            slide = _DetachOnRefetchSlide(self._master)
            pos = min(len(self.slides) - 1, idx) + 1 if self.slides else 0
            self.slides.insert(pos, slide)
            return slide

    doc = _FakeImpressDoc()
    doc._pages = _DetachPages([_FakeSlide(doc._master, name="Original")], doc._master)
    plan = {"slides": [{"replacements": {"title": "Cover", "subtitle": "Sub"}}]}

    res = apply_fill_plan_to_doc(doc, plan)
    assert res["status"] == "ok"

    def _fallback_front_insert(user_name: str) -> None:
        shifted = _FakeSlide(doc._master, name="")
        shifted.shapes = list(doc._pages.slides[0].shapes)
        for shp in shifted.shapes:
            shp._parent = shifted
        doc._pages.slides[0].shapes = []
        doc._pages.slides[0].Name = user_name
        doc._pages.slides.insert(1, shifted)

    _fallback_front_insert("UserFront")
    doc._um.actions[0].undo()
    assert [s.Name for s in doc._pages.slides] == ["UserFront", "Original"]

    doc._um.actions[0].redo()
    _fallback_front_insert("UserFrontAfterRedo")
    doc._um.actions[0].undo()
    assert [s.Name for s in doc._pages.slides] == ["UserFrontAfterRedo", "UserFront", "Original"]
