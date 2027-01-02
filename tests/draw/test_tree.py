# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Draw tree blank detection, label hints, and control snapshots."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from plugin.draw.tree import (
    attach_label_hints,
    build_shape_tree,
    coerce_control_state,
    control_snapshot,
    custom_geometry_is_empty,
    ensure_shape_name,
    find_shape_on_page,
    is_near_empty_text,
    is_text_capable_shape_type,
    iter_shape_addresses,
    nearest_label_hint,
    normalize_negative_span,
    shape_bbox,
    shape_geometry,
    shape_kind,
    shape_path,
    shape_summary_line,
)
from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException


class _Pos:
    def __init__(self, x: int, y: int) -> None:
        self.X, self.Y = x, y


class _Size:
    def __init__(self, width: int, height: int) -> None:
        self.Width, self.Height = width, height


class _Shapes:
    def __init__(self, items: Any) -> None:
        self._items = list(items)

    def getCount(self) -> int:
        return len(self._items)

    def getByIndex(self, i: int) -> Any:
        return self._items[i]


class _Shape:
    def __init__(
        self,
        shape_type: str,
        *,
        name: str = "",
        text: str | None = None,
        position: Any = None,
        size: Any = None,
        props: dict[str, Any] | None = None,
        control: Any = None,
        children: list[Any] | None = None,
        services: set[str] | None = None,
        clsid: str | None = None,
    ) -> None:
        self._type = shape_type
        self.Name = name
        self._text = text
        self._position = position if position is not None else _Pos(0, 0)
        self._size = size if size is not None else _Size(0, 0)
        self._props = props or {}
        self.Control = control
        self._children = children
        self._shapes = _Shapes(children) if children is not None else None
        self._services = services or set()
        if clsid is not None:
            self.CLSID = clsid

    def supportsService(self, service: str) -> bool:
        return service in self._services

    def getShapeType(self) -> str:
        return self._type

    def getName(self) -> str:
        return self.Name

    def getString(self) -> str | None:
        return self._text

    def getPosition(self) -> Any:
        return self._position

    def getSize(self) -> Any:
        return self._size

    def getPropertyValue(self, prop: str) -> Any:
        return self._props.get(prop)

    def getCount(self) -> int:
        return len(self._children or [])

    def getByIndex(self, i: int) -> Any:
        return (self._children or [])[i]


class _SimpleNameValue:
    def __init__(self, name: str, value: Any) -> None:
        self.Name = name
        self.Value = value



def test_is_near_empty_text_treats_placeholders_as_blank():
    assert is_near_empty_text("")
    assert is_near_empty_text("   ")
    assert is_near_empty_text("____")
    assert is_near_empty_text("...")
    assert is_near_empty_text("☐")
    assert not is_near_empty_text("Name")
    assert not is_near_empty_text("A")


def test_is_text_capable_excludes_lines_graphics_controls():
    assert is_text_capable_shape_type("com.sun.star.drawing.TextShape")
    assert is_text_capable_shape_type("RectangleShape")
    assert is_text_capable_shape_type("CustomShape")
    assert not is_text_capable_shape_type("com.sun.star.drawing.LineShape")
    assert not is_text_capable_shape_type("ConnectorShape")
    assert not is_text_capable_shape_type("GraphicObjectShape")
    assert not is_text_capable_shape_type("ControlShape")
    assert not is_text_capable_shape_type("TableShape")


def test_nearest_label_hint_prefers_left_over_above():
    blank = {"geometry": {"x": 5000, "y": 2000, "width": 4000, "height": 800}}
    left = {"text": "Name:", "geometry": {"x": 500, "y": 1900, "width": 4000, "height": 800}}
    above = {"text": "Heading", "geometry": {"x": 5000, "y": 200, "width": 4000, "height": 800}}
    assert nearest_label_hint(blank, [left, above]) == "Name:"


def test_nearest_label_hint_left_priority_over_smaller_above_gap():
    blank = {"geometry": {"x": 5000, "y": 2000, "width": 4000, "height": 800}}
    left = {"text": "Name:", "geometry": {"x": 100, "y": 2000, "width": 3000, "height": 800}}  # gap = 1900
    above = {"text": "Heading", "geometry": {"x": 5000, "y": 1500, "width": 4000, "height": 400}}  # gap = 100
    assert nearest_label_hint(blank, [left, above]) == "Name:"



def test_attach_label_hints_marks_fillable_only():
    nodes = [
        {"text": "Product:", "geometry": {"x": 100, "y": 1000, "width": 2000, "height": 400}},
        {"fillable": True, "name": "", "geometry": {"x": 2500, "y": 1000, "width": 3000, "height": 400}},
        {"text": "Already filled", "geometry": {"x": 2500, "y": 2000, "width": 3000, "height": 400}},
    ]
    attach_label_hints(nodes)
    assert nodes[1]["label_hint"] == "Product:"
    assert "label_hint" not in nodes[2]


def test_coerce_control_state_accepts_yes_no_and_ints():
    assert coerce_control_state(True) == 1
    assert coerce_control_state(False) == 0
    assert coerce_control_state(1) == 1
    assert coerce_control_state("checked") == 1
    assert coerce_control_state("no") == 0
    assert coerce_control_state("indeterminate") == 2
    assert coerce_control_state("1.0") == 1
    assert coerce_control_state("2.0") == 2
    assert coerce_control_state("1.5") is None
    assert coerce_control_state("not-a-state") is None


def test_control_snapshot_reads_state_and_text():
    class _Model:
        Name = "Agree"
        Label = "I agree"
        State = 1

        def supportsService(self, svc):
            return svc.endswith("CheckBox")

    snap = control_snapshot(_Model())
    assert snap["type"] == "checkbox"
    assert snap["name"] == "Agree"
    assert snap["state"] == 1
    assert snap["label"] == "I agree"


def test_control_snapshot_listbox():
    class _ListBoxModel:
        Name = "Options"
        Label = "Select one"

        def supportsService(self, svc):
            return "ListBox" in svc

    snap = control_snapshot(_ListBoxModel())
    assert snap["type"] == "listbox"
    assert snap["name"] == "Options"
    assert snap["label"] == "Select one"


def test_safe_attr_reraises_disposed():
    from plugin.draw.tree import _safe_attr

    class DisposedObj:
        @property
        def Name(self):
            raise DisposedException("closed")

    with pytest.raises(DisposedException):
        _safe_attr(DisposedObj(), "Name")

    class ErrorObj:
        @property
        def Name(self):
            raise RuntimeError("attribute failed")

    assert _safe_attr(ErrorObj(), "Name") == ""


def test_control_snapshot_reraises_disposed():
    class _DisposedModel:
        Name = "Agree"

        def supportsService(self, svc):
            return True

        @property
        def Text(self):
            raise DocumentDisposedError("disposed")

    with pytest.raises(DocumentDisposedError):
        control_snapshot(_DisposedModel())


def test_build_shape_tree_top_level_and_group_child():
    shape0 = _Shape(
        "com.sun.star.drawing.TextShape",
        name="lbl_product",
        text="Product:",
        position=_Pos(100, 100),
        size=_Size(2000, 400),
    )
    child_a = _Shape(
        "com.sun.star.drawing.TextShape",
        text="Lot",
        position=_Pos(100, 1000),
        size=_Size(2000, 400),
    )
    child_b = _Shape(
        "com.sun.star.drawing.TextShape",
        name="",
        text="",
        position=_Pos(2500, 1000),
        size=_Size(3000, 400),
    )
    shape1 = _Shape(
        "com.sun.star.drawing.GroupShape",
        children=[child_a, child_b],
    )
    tree = build_shape_tree(_Shapes([shape0, shape1]))

    assert tree[0]["index"] == 0
    assert "path_index" not in tree[0]
    assert tree[0]["text"] == "Product:"
    assert tree[0]["geometry"] == {"x": 100, "y": 100, "width": 2000, "height": 400}

    assert tree[1]["type"] == "GroupShape"
    assert tree[1]["index"] == 1
    children = tree[1]["children"]
    assert children[0]["text"] == "Lot"
    assert children[1]["path_index"] == "1.1"
    assert "index" not in children[1]
    assert children[1]["fillable"] is True
    assert children[1]["label_hint"] == "Lot"


def test_build_shape_tree_control_connector_style_and_custom_type():
    class _FakeModel:
        Name = "Agree"
        Label = "I agree"
        State = 0

        def supportsService(self, svc: str) -> bool:
            return svc.endswith("CheckBox")

    control_shape = _Shape("com.sun.star.drawing.ControlShape", control=_FakeModel())
    shape_a = _Shape("com.sun.star.drawing.TextShape", name="NodeA", text="Alpha")
    shape_b = _Shape("com.sun.star.drawing.TextShape", name="NodeB", text="Beta")
    connector_shape = _Shape(
        "com.sun.star.drawing.ConnectorShape",
        props={
            "StartShape": shape_a,
            "EndShape": shape_b,
            "LineStartName": "",
            "LineEndName": "Arrow",
        },
    )
    class _FakeEnum:
        def __init__(self, value: str) -> None:
            self.value = value

    custom_shape = _Shape(
        "com.sun.star.drawing.CustomShape",
        props={
            "FillColor": 0x00FF00,
            "FillStyle": _FakeEnum("SOLID"),
            "LineStyle": _FakeEnum("NONE"),
            "ZOrder": 3,
            "CustomShapeGeometry": [_SimpleNameValue("Type", "octagon")],
        },
    )
    painted_custom = _Shape(
        "com.sun.star.drawing.CustomShape",
        props={
            "FillStyle": _FakeEnum("SOLID"),
            "LineStyle": _FakeEnum("SOLID"),
            "CustomShapeGeometry": [
                _SimpleNameValue("Type", "round-rectangle"),
                _SimpleNameValue("ViewBox", (0, 0, 21600, 21600)),
                _SimpleNameValue("Path", ("coords",)),
            ],
        },
    )

    tree = build_shape_tree(_Shapes([control_shape, connector_shape, custom_shape, painted_custom]))

    assert tree[0]["control"]["type"] == "checkbox"
    assert tree[0]["control"]["state"] == 0
    assert tree[1]["connected_start"] == {"name": "NodeA", "text": "Alpha"}
    assert tree[1]["connected_end"] == {"name": "NodeB", "text": "Beta"}
    assert "start_side" not in tree[1]
    assert "end_side" not in tree[1]
    assert tree[1]["style"]["LineEndName"] == "Arrow"
    assert "LineStartName" not in tree[1]["style"]
    assert tree[2]["style"]["FillColor"] == "#00FF00"
    assert tree[2]["style"]["FillStyle"] == "SOLID"
    assert tree[2]["style"]["LineStyle"] == "NONE"
    assert tree[2]["style"]["ZOrder"] == 3
    assert tree[2]["custom_shape_type"] == "octagon"
    assert tree[2]["custom_geometry_empty"] is True
    assert tree[3]["custom_shape_type"] == "round-rectangle"
    assert "custom_geometry_empty" not in tree[3]


def test_build_shape_tree_connector_sides():
    shape_a = _Shape("com.sun.star.drawing.TextShape", name="A", text="Start")
    shape_b = _Shape("com.sun.star.drawing.TextShape", name="B", text="End")
    explicit = _Shape(
        "com.sun.star.drawing.ConnectorShape",
        props={"StartShape": shape_a, "EndShape": shape_b, "StartGluePointIndex": 2, "EndGluePointIndex": 0},
    )
    auto_and_custom = _Shape(
        "com.sun.star.drawing.ConnectorShape",
        props={"StartShape": shape_a, "EndShape": shape_b, "StartGluePointIndex": -1, "EndGluePointIndex": 4},
    )
    unbound = _Shape(
        "com.sun.star.drawing.ConnectorShape",
        props={"StartGluePointIndex": 1, "EndGluePointIndex": 3},
    )

    tree = build_shape_tree(_Shapes([explicit, auto_and_custom, unbound]))

    assert tree[0]["start_side"] == "bottom"
    assert tree[0]["end_side"] == "top"
    assert "start_side" not in tree[1]
    assert "end_side" not in tree[1]
    assert "start_side" not in tree[2]
    assert "end_side" not in tree[2]


def test_build_shape_tree_geometry_missing_property_degrades():
    class _BrokenPosShape(_Shape):
        def getPosition(self) -> Any:
            raise RuntimeError("no geometry")

    tree = build_shape_tree(_Shapes([_BrokenPosShape("RectangleShape")]))
    assert len(tree) == 1
    assert "geometry" not in tree[0]


def test_build_shape_tree_reraises_disposal_from_text_and_type():
    class _DisposedTextShape(_Shape):
        def getString(self) -> str | None:
            raise DisposedException("text disposed")

    with pytest.raises(DocumentDisposedError):
        build_shape_tree(_Shapes([_DisposedTextShape("TextShape")]))

    class _DisposedTypeShape(_Shape):
        def getShapeType(self) -> str:
            raise DisposedException("type disposed")

    with pytest.raises(DocumentDisposedError):
        build_shape_tree(_Shapes([_DisposedTypeShape("TextShape")]))


def test_build_shape_tree_control_snapshot_runtime_error_degrades_to_unknown():
    class _CrashingModel:
        @property
        def Text(self) -> str:
            raise RuntimeError("snapshot failure")

    tree = build_shape_tree(_Shapes([_Shape("ControlShape", name="ctrl1", control=_CrashingModel())]))
    assert tree[0]["control"]["type"] == "unknown"
    assert tree[0]["control"]["name"] == "ctrl1"


def test_find_shape_on_page_by_index_name_and_control_name():
    shape0 = _Shape("RectangleShape", name="Rect")
    shape1 = _Shape("TextShape", name="Box")
    ctrl_model = SimpleNamespace(Name="Agree")
    ctrl_shape = _Shape("ControlShape", name="CtrlDifferent", control=ctrl_model)
    page = _Shapes([shape0, shape1, ctrl_shape])

    idx, shape, parent, err = find_shape_on_page(page, index=0)
    assert idx == 0
    assert shape is shape0
    assert parent is page
    assert err is None

    idx, shape, parent, err = find_shape_on_page(page, index=-1)
    assert idx is None and shape is None and parent is None
    assert err == "Invalid shape index: -1"

    idx, shape, parent, err = find_shape_on_page(page, index=9)
    assert idx is None and shape is None and parent is None
    assert err == "Invalid shape index: 9"

    idx, shape, parent, err = find_shape_on_page(page, name="Box")
    assert idx == 1
    assert shape is shape1
    assert parent is page
    assert err is None

    idx, shape, parent, err = find_shape_on_page(page, name="Agree")
    assert err is None
    assert shape is ctrl_shape
    assert parent is page
    assert idx == 2


def test_find_shape_on_page_nested_index_is_not_the_group():
    child = _Shape("TextShape", name="Inner")
    group = _Shape("GroupShape", name="Grp", children=[child])
    page = _Shapes([_Shape("RectangleShape", name="Rect"), group])

    idx, shape, parent, err = find_shape_on_page(page, name="Inner")
    assert err is None
    assert shape is child
    assert parent is group
    assert idx == "1.0"

    group_idx, group_shape, group_parent, group_err = find_shape_on_page(page, index=1)
    assert group_err is None
    assert group_idx == 1
    assert group_shape is group
    assert group_parent is page

    grand = _Shape("TextShape", name="Deep")
    inner = _Shape("GroupShape", children=[grand])
    outer = _Shape("GroupShape", children=[inner])
    deep_page = _Shapes([_Shape("RectangleShape"), outer])
    deep_idx, deep_shape, deep_parent, deep_err = find_shape_on_page(deep_page, name="Deep")
    assert deep_err is None
    assert deep_shape is grand
    assert deep_parent is inner
    assert deep_idx == "1.0.0"

    ctrl = _Shape("ControlShape", name="Ctrl", control=SimpleNamespace(Name="Agree"))
    ctrl_page = _Shapes([_Shape("RectangleShape"), _Shape("GroupShape", children=[ctrl])])
    c_idx, c_shape, c_parent, c_err = find_shape_on_page(ctrl_page, name="Agree")
    assert c_err is None
    assert c_shape is ctrl
    assert c_parent is ctrl_page.getByIndex(1)
    assert c_idx == "1.0"


def test_find_shape_on_page_nested_duplicate_and_missing():
    page_dup = _Shapes([_Shape("TextShape", name="Dup"), _Shape("TextShape", name="Dup")])
    idx, shape, parent, err = find_shape_on_page(page_dup, name="Dup")
    assert idx is None and shape is None and parent is None
    assert err == "Several shapes named 'Dup' at 0, 1; pass index instead."

    nested_dup = _Shapes(
        [
            _Shape("TextShape", name="Dup"),
            _Shape("GroupShape", children=[_Shape("TextShape", name="Dup")]),
        ]
    )
    idx, shape, parent, err = find_shape_on_page(nested_dup, name="Dup")
    assert idx is None and shape is None and parent is None
    assert err == "Several shapes named 'Dup' at 0, 1.0; pass index instead."

    idx, shape, parent, err = find_shape_on_page(page_dup, name="Nope")
    assert idx is None and shape is None and parent is None
    assert err == "No shape named 'Nope' on this page."

    idx, shape, parent, err = find_shape_on_page(page_dup)
    assert idx is None and shape is None and parent is None
    assert err == "Pass name or index to address the shape."


def test_find_shape_on_page_path_resolution():
    assert shape_path(None, 0) == "0"
    assert shape_path("2.0", 1) == "2.0.1"

    rect = _Shape("RectangleShape", name="Rect")
    child = _Shape("TextShape", name="Child")
    grandchild = _Shape("TextShape", name="Grandchild")
    inner_group = _Shape("GroupShape", name="InnerGroup", children=[grandchild])
    outer_group = _Shape("GroupShape", name="OuterGroup", children=[child, inner_group])
    page = _Shapes([rect, outer_group])

    # Path 1.0 returns the child, parent is outer_group, address "1.0"
    addr, shape, parent, err = find_shape_on_page(page, index="1.0")
    assert err is None
    assert addr == "1.0"
    assert shape is child
    assert parent is outer_group

    # Path 1.1.0 returns the grandchild, parent is inner_group, address "1.1.0"
    addr, shape, parent, err = find_shape_on_page(page, index="1.1.0")
    assert err is None
    assert addr == "1.1.0"
    assert shape is grandchild
    assert parent is inner_group

    # index=1 and index="1" return the group, parent is page, address 1 (int)
    for lookup in (1, "1"):
        addr, shape, parent, err = find_shape_on_page(page, index=lookup)
        assert err is None
        assert addr == 1
        assert shape is outer_group
        assert parent is page

    # "1.9", "1.a", "1." error
    for bad_idx in ("1.9", "1.a", "1."):
        addr, shape, parent, err = find_shape_on_page(page, index=bad_idx)
        assert addr is None and shape is None and parent is None
        assert err == f"Invalid shape index: {bad_idx}"

    # DisposedException from getByIndex during the walk propagates
    disp_group = _Shape("GroupShape", name="DispGroup")

    def _exploding_get_by_index(i: int):
        raise DisposedException("disposed during walk")

    disp_group.getByIndex = _exploding_get_by_index
    disp_group.getCount = lambda: 1
    disp_page = _Shapes([disp_group])
    with pytest.raises(DisposedException):
        find_shape_on_page(disp_page, index="0.0")


def test_iter_shape_addresses():
    rect = _Shape("RectangleShape", name="Rect")
    child = _Shape("TextShape", name="Child")
    grandchild = _Shape("TextShape", name="Grandchild")
    inner_group = _Shape("GroupShape", name="InnerGroup", children=[grandchild])
    outer_group = _Shape("GroupShape", name="OuterGroup", children=[child, inner_group])
    page = _Shapes([rect, outer_group])

    yielded = list(iter_shape_addresses(page))
    addresses = [addr for addr, shape, parent in yielded]
    assert addresses == ["0", "1", "1.0", "1.1", "1.1.0"]

    # Parents check
    assert yielded[0] == ("0", rect, page)
    assert yielded[1] == ("1", outer_group, page)
    assert yielded[2] == ("1.0", child, outer_group)
    assert yielded[3] == ("1.1", inner_group, outer_group)
    assert yielded[4] == ("1.1.0", grandchild, inner_group)


@pytest.mark.parametrize(
    ("shape_type", "services", "clsid", "props", "expected"),
    [
        ("FrameShape", {"com.sun.star.text.TextEmbeddedObject"}, "12DCAE26-281F-416F-a234-c3086127382e", None, "Chart"),
        ("FrameShape", {"com.sun.star.text.TextEmbeddedObject"}, "078B7ABA-54FC-457F-8551-6147e776a997", None, "Formula"),
        ("FrameShape", {"com.sun.star.text.TextEmbeddedObject"}, "00000000-0000-0000-0000-000000000000", None, "EmbeddedObject"),
        ("FrameShape", {"com.sun.star.text.TextGraphicObject"}, None, None, "Image"),
        ("FrameShape", {"com.sun.star.text.TextFrame"}, None, None, "TextFrame"),
        ("com.sun.star.drawing.OLE2Shape", set(), "12DCAE26-281F-416F-a234-c3086127382e", None, "Chart"),
        ("com.sun.star.drawing.RectangleShape", set(), None, None, "RectangleShape"),
        ("com.sun.star.presentation.TitleTextShape", set(), None, None, "TitleTextShape"),
        ("com.sun.star.drawing.CustomShape", set(), None, {"CustomShapeGeometry": (SimpleNamespace(Name="Type", Value="octagon"),)}, "CustomShape (octagon)"),
        ("com.sun.star.drawing.CustomShape", set(), None, None, "CustomShape"),
    ],
)
def test_shape_kind_tells_writer_frames_and_embeds_apart(shape_type, services, clsid, props, expected):
    shape = _Shape(shape_type, services=services, clsid=clsid, props=props)
    assert shape_kind(shape) == expected


def test_shape_summary_line_carries_name_geometry_and_text():
    named = _Shape(
        "com.sun.star.drawing.RectangleShape",
        name="Box",
        position=_Pos(100, 200),
        size=_Size(300, 400),
        text="Hello\nWorld",
    )
    line = shape_summary_line("3", named)
    assert "[3]" in line
    assert '"Box"' in line
    assert "pos(100, 200) size(300x400)" in line
    assert 'text: "Hello\nWorld"' in line

    unnamed = _Shape("com.sun.star.drawing.RectangleShape", name="")
    assert '""' not in shape_summary_line("0", unnamed)


def test_ensure_shape_name_uses_highest_number_plus_one():
    child = _Shape("RectangleShape", name="Shape7")
    group = _Shape("GroupShape", name="Grp", children=[child])
    unnamed = _Shape("RectangleShape", name="")
    named = _Shape("RectangleShape", name="Custom")
    page = _Shapes([_Shape("RectangleShape", name="Shape1"), group, unnamed, named])

    assert ensure_shape_name(page, unnamed) == "Shape8"
    assert unnamed.Name == "Shape8"
    assert ensure_shape_name(page, named) == "Custom"
    assert named.Name == "Custom"


def test_ensure_shape_name_uses_caller_names_instead_of_page_walk():
    unnamed = _Shape("RectangleShape", name="")
    page = _Shapes([_Shape("RectangleShape", name="Shape7"), unnamed])

    assert ensure_shape_name(page, unnamed, names=["Shape2"]) == "Shape3"
    assert unnamed.Name == "Shape3"

    # An empty names cache still skips walking the page.
    class _NoWalkPage:
        def getCount(self) -> int:
            raise AssertionError("should not walk page when names is provided")

    no_walk_page = _NoWalkPage()
    first = _Shape("RectangleShape", name="")
    assert ensure_shape_name(no_walk_page, first, names=set()) == "Shape1"
    second = _Shape("RectangleShape", name="")
    assert ensure_shape_name(no_walk_page, second, names={"Shape1", "Shape9"}) == "Shape10"


def test_normalize_negative_span():
    assert normalize_negative_span(6000, 4000, -2000, -1000) == (4000, 3000, 2000, 1000)
    assert normalize_negative_span(100, 200, 300, 400) == (100, 200, 300, 400)
    assert normalize_negative_span(500, 200, -100, 400) == (400, 200, 100, 400)
    assert normalize_negative_span(100, 500, 300, -200) == (100, 300, 300, 200)


def test_custom_geometry_is_empty():
    assert custom_geometry_is_empty({}) is True
    assert custom_geometry_is_empty({"Type": "polygon"}) is True
    assert custom_geometry_is_empty({"Type": "rectangle", "Path": ()}) is True
    assert custom_geometry_is_empty({"Type": "rectangle", "ViewBox": object()}) is False


def test_shape_bbox_writer_draw_and_empty():
    class _Rect:
        def __init__(self, x: int, y: int, w: int, h: int) -> None:
            self.X, self.Y, self.Width, self.Height = x, y, w, h

    class _BoundShape:
        def __init__(self, bound, frame=None, pos=None) -> None:
            self._bound = bound
            self._frame = frame
            self._pos = pos

        def getPropertyValue(self, name: str):
            if name == "BoundRect":
                return self._bound
            if name == "FrameRect":
                return self._frame
            raise KeyError(name)

        def getPosition(self):
            return self._pos

    draw_s = _BoundShape(_Rect(715, 80, 4572, 3841))
    assert shape_bbox(draw_s, writer=False) == {"x": 715, "y": 80, "width": 4572, "height": 3841}

    writer_s = _BoundShape(
        _Rect(3501, 3501, 4000, 3000),
        frame=_Rect(3501, 3501, 4000, 3000),
        pos=_Pos(1000, 1000),
    )
    assert shape_bbox(writer_s, writer=True) == {"x": 1000, "y": 1000, "width": 4000, "height": 3000}

    zero_s = _BoundShape(_Rect(0, 0, 0, 0))
    assert shape_bbox(zero_s, writer=False) is None


def test_shape_geometry_rotation_cases():
    from com.sun.star.text.TextContentAnchorType import AS_CHARACTER

    # 90-degree CCW turn of (1000, 1000, 4000x2000) about centre (3000, 2000):
    # Transformation maps (0,0)->(2000, 4000), (1,0)->(2000, 0), (0,1)->(4000, 4000).
    matrix = SimpleNamespace(
        Line1=SimpleNamespace(Column1=0.0, Column2=2000.0, Column3=2000.0),
        Line2=SimpleNamespace(Column1=-4000.0, Column2=0.0, Column3=4000.0),
    )
    turned = _Shape(
        "com.sun.star.drawing.CustomShape",
        position=_Pos(2000, 0),
        size=_Size(4000, 2000),
        props={"RotateAngle": 9000, "Transformation": matrix},
    )
    assert shape_geometry(turned) == {
        "x": 1000,
        "y": 1000,
        "width": 4000,
        "height": 2000,
        "rotation_angle": 90.0,
    }

    poly = _Shape(
        "com.sun.star.drawing.PolyPolygonShape",
        position=_Pos(2000, 0),
        size=_Size(2000, 4000),
        props={"RotateAngle": 9000, "Transformation": matrix},
    )
    assert shape_geometry(poly) == {"x": 2000, "y": 0, "width": 2000, "height": 4000}

    inline = _Shape(
        "com.sun.star.drawing.CustomShape",
        position=_Pos(0, 500),
        size=_Size(4000, 2000),
        props={"RotateAngle": 9000, "AnchorType": AS_CHARACTER, "Transformation": matrix},
    )
    assert shape_geometry(inline) == {"x": 0, "y": 500, "width": 4000, "height": 2000}

    plain = _Shape(
        "com.sun.star.drawing.CustomShape",
        position=_Pos(100, 200),
        size=_Size(300, 400),
        props={"RotateAngle": 0},
    )
    assert shape_geometry(plain) == {"x": 100, "y": 200, "width": 300, "height": 400}


class _Enum:
    def __init__(self, items):
        self._items = list(items)

    def hasMoreElements(self):
        return bool(self._items)

    def nextElement(self):
        return self._items.pop(0)


class _Portion:
    """A text portion: ``Frame`` lists anchored objects, a container portion nests more portions."""

    def __init__(self, kind, objects=(), nested=()):
        self.TextPortionType = kind
        self._objects = objects
        self._nested = nested

    def createContentEnumeration(self, _svc):
        return _Enum(self._objects)

    def createEnumeration(self):
        return _Enum(self._nested)

    def getPropertyValue(self, name):
        return self.TextPortionType if name == "TextPortionType" else self

    def supportsService(self, service):
        return service == "com.sun.star.text.textfield.MetadataField"


class _Para:
    def __init__(self, objects=(), portions=()):
        self._objects = objects
        self._portions = portions

    def supportsService(self, service):
        return service == "com.sun.star.text.Paragraph"

    def createContentEnumeration(self, _svc):
        return _Enum(self._objects)

    def createEnumeration(self):
        return _Enum(self._portions)


class _AnchorText:
    def __init__(self, impl="SwXHeadFootText"):
        self._impl = impl
        self.paragraphs = []

    def getImplementationName(self):
        return self._impl

    def createEnumeration(self):
        return _Enum(self.paragraphs)


class _Anchor:
    def __init__(self, text):
        self._text = text

    def getText(self):
        return self._text


class _WriterShape(_Shape):
    def __init__(self, shape_type, name, anchor_text, pos=(0, 0), size=(100, 100), children=None):
        super().__init__(
            shape_type,
            name=name,
            position=_Pos(*pos),
            size=_Size(*size),
            props={"AnchorType": SimpleNamespace(value="AT_PARAGRAPH")},
            children=children,
        )
        self._anchor = _Anchor(anchor_text)

    def getAnchor(self):
        return self._anchor


class _WriterDrawPage:
    def __init__(self, items):
        self._items = items

    def getImplementationName(self):
        return "SwFmDrawPage"

    def getCount(self):
        return len(self._items)

    def getByIndex(self, idx):
        return self._items[idx]


def _patch_writer_uno(monkeypatch):
    from plugin.doc import text_helpers
    from plugin.draw import tree as tree_mod

    monkeypatch.setattr(text_helpers, "uno_same", lambda a, b: a is b)
    return tree_mod


def test_writer_copy_resolves_by_geometry_when_z_order_interleaves(monkeypatch):
    """Bringing a header shape to the front moves its master past another same-name shape's slots."""
    tree_mod = _patch_writer_uno(monkeypatch)
    header = _AnchorText()

    def _line(width):
        return _WriterShape("com.sun.star.drawing.LineShape", "HL", header, size=(width, 10))

    long_copy, long_master = _line(8000), _line(8000)
    short_copy, short_master = _line(3000), _line(3000)
    header.paragraphs = [_Para([long_master, short_master])]
    page = _WriterDrawPage([long_copy, short_copy, short_master, long_master])

    assert tree_mod.find_shape_on_page(page, index=0) == (3, long_master, page, None)
    assert tree_mod.find_shape_on_page(page, index=1) == (2, short_master, page, None)


def test_writer_header_copies_resolved_and_deduplicated(monkeypatch):
    tree_mod = _patch_writer_uno(monkeypatch)

    ht = _AnchorText()
    hl_c0 = _WriterShape("com.sun.star.drawing.LineShape", "HL", ht, (0, 100), (8000, 10))
    hl_c1 = _WriterShape("com.sun.star.drawing.LineShape", "HL", ht, (0, 100), (8000, 10))
    hl_m = _WriterShape("com.sun.star.drawing.LineShape", "HL", ht, (0, 100), (8000, 10))

    dup_a0 = _WriterShape("com.sun.star.drawing.LineShape", "DUP", ht, (100, 200), (5000, 10))
    dup_a1 = _WriterShape("com.sun.star.drawing.LineShape", "DUP", ht, (100, 200), (5000, 10))
    dup_am = _WriterShape("com.sun.star.drawing.LineShape", "DUP", ht, (100, 200), (5000, 10))
    dup_b0 = _WriterShape("com.sun.star.drawing.LineShape", "DUP", ht, (100, 200), (5000, 10))
    dup_b1 = _WriterShape("com.sun.star.drawing.LineShape", "DUP", ht, (100, 200), (5000, 10))
    dup_bm = _WriterShape("com.sun.star.drawing.LineShape", "DUP", ht, (100, 200), (5000, 10))

    hfrm = _WriterShape("FrameShape", "HFrm", ht, (0, 0), (2000, 600))

    g1_copy = _Shape("com.sun.star.drawing.RectangleShape", name="G1")
    g1_master = _Shape("com.sun.star.drawing.RectangleShape", name="G1")
    grp_c0 = _WriterShape("com.sun.star.drawing.GroupShape", "HGRP", ht, (0, 0), (1000, 500), children=[g1_copy])
    grp_m = _WriterShape("com.sun.star.drawing.GroupShape", "HGRP", ht, (0, 0), (1000, 500), children=[g1_master])

    ht.paragraphs = [_Para([hl_m, dup_am, dup_bm, hfrm, grp_m])]

    page = _WriterDrawPage([
        hl_c0, hl_c1, hl_m,
        dup_a0, dup_a1, dup_am,
        dup_b0, dup_b1, dup_bm,
        hfrm, hfrm, hfrm,
        grp_c0, grp_m,
    ])

    assert list(tree_mod.iter_children(page)) == [
        (2, hl_m),
        (5, dup_am),
        (8, dup_bm),
        (11, hfrm),
        (13, grp_m),
    ]

    assert tree_mod.find_shape_on_page(page, index=0) == (2, hl_m, page, None)
    assert tree_mod.find_shape_on_page(page, index=2) == (2, hl_m, page, None)
    assert tree_mod.find_shape_on_page(page, name="HL") == (2, hl_m, page, None)

    addr, shp, par, err = tree_mod.find_shape_on_page(page, name="DUP")
    assert (addr, shp, par) == (None, None, None)
    assert err == "Several shapes named 'DUP' at 5, 8; pass index instead."
    assert tree_mod.find_shape_on_page(page, index=3) == (5, dup_am, page, None)
    assert tree_mod.find_shape_on_page(page, index=6) == (8, dup_bm, page, None)

    assert tree_mod.find_shape_on_page(page, index=9) == (11, hfrm, page, None)
    assert tree_mod.find_shape_on_page(page, name="HFrm") == (11, hfrm, page, None)

    assert tree_mod.find_shape_on_page(page, index="12.0") == ("13.0", g1_master, grp_m, None)
    assert tree_mod.find_shape_on_page(page, name="G1") == ("13.0", g1_master, grp_m, None)


def test_writer_shapes_in_nested_portions_and_unlisted_shapes(monkeypatch):
    tree_mod = _patch_writer_uno(monkeypatch)
    cell = _AnchorText("SwXCell")
    header = _AnchorText()

    def _rect(name, text):
        return _WriterShape("com.sun.star.drawing.RectangleShape", name, text)

    # Two real shapes with one name, then one that no enumeration lists.
    twin_a, twin_b = _rect("Twin", cell), _rect("Twin", cell)
    unlisted = _rect("Unlisted", cell)
    cell.paragraphs = [_Para(portions=[
        _Portion("ContentControl", nested=[_Portion("Frame", [twin_a]), _Portion("Frame", [twin_b])]),
    ])]

    # Header shapes listed only inside container portions: each has one copy before it.
    masters = [_rect(name, header) for name in ("CC", "Meta", "Field")]
    copies = [_rect(name, header) for name in ("CC", "Meta", "Field")]
    header.paragraphs = [_Para(portions=[
        _Portion(kind, nested=[_Portion("Frame", [shape])])
        for kind, shape in zip(("ContentControl", "InContentMetadata", "TextField"), masters)
    ])]

    page = _WriterDrawPage([twin_a, twin_b, unlisted, copies[0], masters[0], copies[1], masters[1], copies[2], masters[2]])

    assert [i for i, _shape in tree_mod.iter_children(page)] == [0, 1, 2, 4, 6, 8]
    for index, expected in ((0, 0), (1, 1), (2, 2), (3, 4), (5, 6), (7, 8)):
        assert tree_mod.find_shape_on_page(page, index=index)[0] == expected, index
