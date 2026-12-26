# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Writer nested-table discovery, guards, and host-cell paragraph read/write."""
from types import SimpleNamespace
from typing import Any

import pytest
from com.sun.star.style.BreakType import NONE as BREAK_NONE, PAGE_BEFORE

from plugin.framework.errors import is_disposal
from plugin.writer.table_nesting import (
    cell_hosted_table_names,
    cell_plain_siblings,
    ensure_beginning_paragraph,
    set_host_paragraphs,
)
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum


class _Portion:
    def __init__(self, **props: Any):
        self._props = props

    def getPropertyValue(self, key: str) -> Any:
        if key not in self._props:
            raise RuntimeError(key)
        return self._props[key]

    def getString(self) -> str:
        return str(self._props.get("Text", "") or "")


class _Paragraph:
    def __init__(self, text: str = "", portions: list[Any] | None = None):
        self._text = text
        self._portions = list(portions) if portions is not None else None

    def supportsService(self, name: str) -> bool:
        return name == "com.sun.star.text.Paragraph"

    def getString(self) -> str:
        return self._text

    def setString(self, text: str) -> None:
        self._text = text
        self._portions = None

    def createEnumeration(self) -> FakeUnoEnum:
        if self._portions is not None:
            return FakeUnoEnum(self._portions)
        if self._text:
            return FakeUnoEnum([_Portion(TextPortionType="Text", Text=self._text)])
        return FakeUnoEnum([])


class _Table:
    def __init__(self, name: str = ""):
        self._name = name

    def supportsService(self, name: str) -> bool:
        return name == "com.sun.star.text.TextTable"

    def getName(self) -> str:
        return self._name


class _Frame:
    def __init__(self, elements: list[Any]):
        self._elements = list(elements)

    def supportsService(self, name: str) -> bool:
        return name == "com.sun.star.text.TextFrame"

    def getText(self) -> Any:
        return SimpleNamespace(createEnumeration=lambda: FakeUnoEnum(self._elements))


class _Cell:
    def __init__(self, elements: list[Any] | None = None):
        self._elements = list(elements or [])

    def createEnumeration(self) -> FakeUnoEnum:
        return FakeUnoEnum(self._elements)

    def getStart(self) -> Any:
        return object()

    def insertString(self, _cursor: Any, text: str, _absorb: bool = False) -> None:
        self._elements.insert(0, _Paragraph(text))


def test_host_read_skips_frame_text() -> None:
    from plugin.doc.text_helpers import DeletionState

    cell = _Cell([_Paragraph("CAPTION"), _Table("Child"), _Frame([_Paragraph("FRAME")])])
    res = cell_plain_siblings(cell, DeletionState())
    assert res == "CAPTION"
    assert "FRAME" not in res


def test_set_host_paragraphs_writes_only_direct_paragraphs() -> None:
    p1 = _Paragraph("first")
    p2 = _Paragraph("second")
    frame_p = _Paragraph("frame text")
    frame = _Frame([frame_p])
    table = _Table("Nested")
    cell = _Cell([p1, p2, frame, table])

    set_host_paragraphs(cell, "x")

    assert p1.getString() == "x"
    assert p2.getString() == ""
    assert frame_p.getString() == "frame text"
    assert table in cell._elements


def test_host_set_then_get_round_trip_ignores_frame_text() -> None:
    from plugin.doc.text_helpers import DeletionState

    frame_p = _Paragraph("frame text")
    frame = _Frame([frame_p])
    table = _Table("Nested")
    cell = _Cell([frame, table])

    assert cell_plain_siblings(cell, DeletionState()) == ""
    set_host_paragraphs(cell, "cap")
    assert cell_plain_siblings(cell, DeletionState()) == "cap"
    assert frame_p.getString() == "frame text"


def test_host_read_drops_blank_paragraphs() -> None:
    from plugin.doc.text_helpers import DeletionState

    cell = _Cell([_Paragraph(""), _Paragraph("A"), _Paragraph("")])
    assert cell_plain_siblings(cell, DeletionState()) == "A"


def test_nested_table_discovery_follows_frame_portions() -> None:
    frame = _Frame([_Table("Child")])
    cell = _Cell([
        _Table("Direct"),
        _Paragraph("", portions=[_Portion(TextContent=None, TextFrame=frame)]),
    ])
    assert cell_hosted_table_names(cell) == ["Direct", "Child"]


def test_cell_walk_disposal_mid_enumeration_propagates() -> None:
    class _MidWalkDisposedEnum(FakeUnoEnum):
        def nextElement(self) -> Any:
            if self._idx == 1:
                raise DisposedException("gone")
            return super().nextElement()

    class _DisposingCell(_Cell):
        def createEnumeration(self) -> FakeUnoEnum:
            return _MidWalkDisposedEnum(self._elements)

    cell = _DisposingCell([_Paragraph("a"), _Table("T")])
    with pytest.raises(Exception) as exc_info:
        cell_hosted_table_names(cell)
    assert is_disposal(exc_info.value)


def test_iter_text_frames_in_para_sees_frame_inside_content_control() -> None:
    from unittest.mock import MagicMock
    from plugin.writer.table_nesting import _iter_text_frames_in_para
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    frame = _Frame([])
    inner = MagicMock()
    inner.getPropertyValue.side_effect = lambda k: (
        "Frame" if k == "TextPortionType" else (frame if k == "TextFrame" else None)
    )
    cc = FakeUnoPortion("ContentControl", inner=[inner])
    para = FakeUnoPara([cc])

    assert list(_iter_text_frames_in_para(para)) == [frame]


def test_ensure_beginning_paragraph_inserts_before_leading_table_or_enclosing_section() -> None:
    inserted: list[tuple[Any, Any]] = []
    para_sets: list[tuple[str, Any]] = []
    para_marker = object()

    def _make_doc(elements: list[Any], *, recording: bool = False) -> Any:
        cursor = SimpleNamespace(
            gotoStart=lambda _expand: None,
            setPropertyValue=lambda k, v: para_sets.append((k, v)),
        )
        text = SimpleNamespace(
            createEnumeration=lambda: FakeUnoEnum(elements),
            insertTextContentBefore=lambda p, target: inserted.append((p, target)),
            createTextCursor=lambda: cursor,
        )
        return SimpleNamespace(
            getText=lambda: text,
            createInstance=lambda _svc: para_marker,
            getPropertyValue=lambda k: recording if k == "RecordChanges" else None,
        )

    def _make_table(name: str, **props: Any) -> Any:
        state = {"PageDescName": "", "PageNumberOffset": None, "BreakType": BREAK_NONE, "TextSection": None, **props}
        tbl = _Table(name)
        tbl.getPropertyValue = lambda k: state[k]  # type: ignore[attr-defined]
        tbl.setPropertyValue = lambda k, v: state.__setitem__(k, v)  # type: ignore[attr-defined]
        tbl._state = state  # type: ignore[attr-defined]
        return tbl

    # Leading paragraph: nothing inserted.
    assert ensure_beginning_paragraph(_make_doc([_Paragraph("intro"), _make_table("T1")])) is False
    assert inserted == []

    # Recording on: leaves recorded inserts untouched.
    assert ensure_beginning_paragraph(_make_doc([_make_table("T1")], recording=True)) is False
    assert inserted == []

    # Plain leading table with page style, page number, and page break: moves them to the new paragraph
    # (PageDescName before PageNumberOffset) and clears them on the table.
    tbl = _make_table("T1", PageDescName="Standard", PageNumberOffset=5, BreakType=PAGE_BEFORE)
    assert ensure_beginning_paragraph(_make_doc([tbl])) is True
    assert inserted == [(para_marker, tbl)]
    assert para_sets == [("BreakType", PAGE_BEFORE), ("PageDescName", "Standard"), ("PageNumberOffset", 5)]
    assert tbl._state["PageDescName"] == ""
    assert tbl._state["BreakType"] == BREAK_NONE

    # Leading table inside nested sections: paragraph inserted before the outermost section.
    inserted.clear()
    para_sets.clear()
    outer_sec = SimpleNamespace(getParentSection=lambda: None)
    inner_sec = SimpleNamespace(getParentSection=lambda: outer_sec)
    tbl_in_sec = _make_table("T2", TextSection=inner_sec)
    assert ensure_beginning_paragraph(_make_doc([tbl_in_sec])) is True
    assert inserted == [(para_marker, outer_sec)]
    assert para_sets == []

    # Leading index or protected section: inserted before it, taking the first paragraph's page style.
    inserted.clear()
    state = {"PageDescName": "First Page", "PageNumberOffset": None, "BreakType": BREAK_NONE}
    para = _Paragraph("Contents")
    para.getPropertyValue = lambda k: state[k]  # type: ignore[attr-defined]
    para.setPropertyValue = lambda k, v: state.__setitem__(k, v)  # type: ignore[attr-defined]
    para.getPropertyState = lambda _k: SimpleNamespace(value="DIRECT_VALUE")  # type: ignore[attr-defined]
    assert ensure_beginning_paragraph(_make_doc([para]), outer_sec) is True
    assert inserted == [(para_marker, outer_sec)]
    assert para_sets == [("PageDescName", "First Page")]
    assert state["PageDescName"] == ""
