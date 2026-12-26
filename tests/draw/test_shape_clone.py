# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import tempfile
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.draw.shape_clone import (
    SHAPE_CLONE_PROPS,
    clone_shape,
    copy_prop,
    fill_style_kind,
    read_prop,
    reimport_graphic,
)
from tests.draw.shape_fakes import FailingPosShape, FakePage, FakeShape
from plugin.tests.testing_utils import DisposedException


def test_clone_shape_sets_geometry_after_add():
    calls: list[str] = []
    dest_doc = MagicMock()
    clone = MagicMock()
    dest_doc.createInstance.return_value = clone
    dest_master = MagicMock()
    dest_master.add.side_effect = lambda _unused: calls.append("add")
    src = MagicMock()
    src.ShapeType = "com.sun.star.drawing.GraphicObjectShape"
    with patch(
        "plugin.draw.shape_clone.copy_prop",
        side_effect=lambda _dest, _src, name: calls.append(name) or True,
    ):
        out = clone_shape(dest_doc, dest_master, src)
    assert out.shape_type == "com.sun.star.drawing.GraphicObjectShape"
    assert calls[0] == "add"
    assert calls[-2:] == ["Position", "Size"]
    dest_doc.createInstance.assert_called_once_with("com.sun.star.drawing.GraphicObjectShape")


def test_clone_shape_rejects_non_uno_type():
    src = MagicMock()
    src.ShapeType = "not.a.sun.star.shape"
    with pytest.raises(RuntimeError, match="Unsupported shape type"):
        clone_shape(MagicMock(), MagicMock(), src)


def test_copy_prop_falls_back_to_attribute_access():
    class ShapeStub:
        def __init__(self, pos=None):
            self.Position = pos

        def getPropertyValue(self, name):
            raise RuntimeError("UnknownPropertyException")

        def setPropertyValue(self, name, val):
            raise RuntimeError("UnknownPropertyException")

    src = ShapeStub((100, 200))
    dest = ShapeStub((0, 0))
    assert copy_prop(dest, src, "Position") == "copied"
    assert dest.Position == (100, 200)

    # Missing attribute returns "missing"
    assert copy_prop(dest, src, "NoSuchProp") == "missing"

    # Destination rejecting a property returns "rejected"
    class RejectDest:
        def getPropertyValue(self, name):
            raise RuntimeError("UnknownPropertyException")

        def setPropertyValue(self, name, val):
            raise RuntimeError("CannotSet")

        def __setattr__(self, name, val):
            if name == "ZOrder":
                raise RuntimeError("CannotSetAttr")
            super().__setattr__(name, val)

    reject_dest = RejectDest()
    src_prop = MagicMock()
    src_prop.getPropertyValue.return_value = 5
    assert copy_prop(reject_dest, src_prop, "ZOrder") == "rejected"


def test_copy_prop_disposal_propagates():
    src = MagicMock()
    src.getPropertyValue.side_effect = DisposedException("disposed")
    dest = MagicMock()

    with pytest.raises(DisposedException):
        copy_prop(dest, src, "Position")

    src_missing = MagicMock(spec=["getPropertyValue"])
    src_missing.getPropertyValue.side_effect = AttributeError("missing")
    assert copy_prop(dest, src_missing, "NoSuchProp") == "missing"


def test_copy_prop_geometry_failure_raises():
    class BrokenDest:
        def setPropertyValue(self, name, val):
            raise RuntimeError("cannot set property")

        def __setattr__(self, name, val):
            if name in ("Position", "Size"):
                raise RuntimeError("cannot set attr")
            super().__setattr__(name, val)

    src = MagicMock()
    src.getPropertyValue.return_value = (10, 20)
    dest = BrokenDest()

    with pytest.raises(RuntimeError, match="Failed to set Position"):
        copy_prop(dest, src, "Position")


def test_clone_shape_rejected_prop_records_warning():
    dest_doc = MagicMock()

    class RejectingShape:
        def getPropertyValue(self, name):
            raise RuntimeError("UnknownPropertyException")

        def setPropertyValue(self, name, val):
            if name in ("ZOrder", "Position", "Size"):
                raise RuntimeError("CannotSet")

        def __setattr__(self, name, val):
            if name in ("ZOrder", "Position", "Size"):
                raise RuntimeError("CannotSetAttr")
            super().__setattr__(name, val)

    clone = RejectingShape()
    dest_doc.createInstance.return_value = clone
    dest_master = MagicMock()

    src_shape = MagicMock()
    src_shape.ShapeType = "com.sun.star.drawing.RectangleShape"
    src_shape.getPropertyValue.side_effect = lambda n: 1 if n == "ZOrder" else (0, 0)

    warnings: list[str] = []
    # Position / Size still raise, and the partial clone is removed from dest_master.
    with pytest.raises(RuntimeError, match="Failed to set Position"):
        clone_shape(dest_doc, dest_master, src_shape, shape_index=2, warnings=warnings)
    dest_master.remove.assert_called_once_with(clone)
    # ZOrder was attempted before Position / Size and recorded its warning
    assert "rejected ZOrder on shape 2" in warnings


def test_clone_fill_gradient_success_copies_gradient_no_warning():
    dest_doc = MagicMock()
    clone = MagicMock()
    dest_doc.createInstance.return_value = clone
    dest_master = MagicMock()

    src_shape = MagicMock()
    src_shape.ShapeType = "com.sun.star.drawing.CustomShape"
    grad_enum = MagicMock()
    grad_enum.value = "GRADIENT"
    gradient_struct = MagicMock()

    def get_prop(n):
        if n == "FillStyle":
            return grad_enum
        if n == "FillGradient":
            return gradient_struct
        return None

    src_shape.getPropertyValue.side_effect = get_prop

    warnings: list[str] = []
    clone_shape(dest_doc, dest_master, src_shape, shape_index=0, warnings=warnings)

    clone.setPropertyValue.assert_any_call("FillGradient", gradient_struct)
    assert not any("fill gradient not copied" in w for w in warnings)


def test_clone_group_shape_with_children():
    dest_doc = MagicMock()
    group_clone = MagicMock()
    group_children: list[Any] = []
    group_clone.add.side_effect = group_children.append
    group_clone.getCount.side_effect = lambda: len(group_children)

    child1_clone = MagicMock()
    child2_clone = MagicMock()
    created_shapes = [group_clone, child1_clone, child2_clone]
    dest_doc.createInstance.side_effect = lambda t: created_shapes.pop(0)

    dest_master = MagicMock()

    src_child1 = MagicMock()
    src_child1.ShapeType = "com.sun.star.drawing.CustomShape"
    src_child1.CustomShapeGeometry = {"geom": 1}
    src_child1.PolyPolygon = ((0, 0), (1, 1))
    src_child1.RotateAngle = 4500
    src_child1.getPropertyValue.side_effect = lambda n: getattr(src_child1, n, None)

    src_child2 = MagicMock()
    src_child2.ShapeType = "com.sun.star.drawing.RectangleShape"
    src_child2.getPropertyValue.side_effect = lambda n: getattr(src_child2, n, None)

    src_group = MagicMock()
    src_group.ShapeType = "com.sun.star.drawing.GroupShape"
    src_group.getCount.return_value = 2
    src_group.getByIndex.side_effect = lambda i: src_child1 if i == 0 else src_child2

    warnings: list[str] = []
    clone_shape(dest_doc, dest_master, src_group, shape_index=0, warnings=warnings)

    dest_master.add.assert_called_once_with(group_clone)
    assert group_children == [child1_clone, child2_clone]

    props_set = [call.args[0] for call in child1_clone.setPropertyValue.call_args_list]
    assert "CustomShapeGeometry" in props_set
    assert "PolyPolygon" in props_set
    assert "RotateAngle" in props_set
    assert "FillBitmap" not in props_set


def test_reimport_graphic_disposed_propagates():
    ctx = MagicMock()
    src_shape = MagicMock()
    src_shape.getPropertyValue.side_effect = DisposedException("disposed")
    dest_shape = MagicMock()

    with pytest.raises(DisposedException):
        reimport_graphic(ctx, src_shape, dest_shape)


def test_reimport_graphic_rejected_file_url_fallback(tmp_path):
    pic = tmp_path / "img.png"
    pic.write_bytes(b"\x89PNG\r\n\x1a\n")

    ctx = MagicMock()
    src_shape = MagicMock()
    src_shape.Graphic = MagicMock()
    dest_shape = MagicMock()

    first_spv = True
    first_attr = True

    def spv(name, val):
        nonlocal first_spv
        if name == "Graphic" and first_spv:
            first_spv = False
            raise RuntimeError("cannot setProperty Graphic from file")
        dest_shape._g = val

    dest_shape.setPropertyValue.side_effect = spv

    def assign_graphic(self, val):
        nonlocal first_attr
        if first_attr:
            first_attr = False
            raise RuntimeError("cannot setattr Graphic from file")
        dest_shape._g = val

    type(dest_shape).Graphic = property(lambda self: getattr(self, "_g", None), assign_graphic)

    provider = MagicMock()
    provider.queryGraphic.return_value = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = provider

    ok = reimport_graphic(ctx, src_shape, dest_shape, image_path=str(pic))
    assert ok is True
    provider.storeGraphic.assert_called_once()

    # Both assigns failing returns False and source graphic object is absent from dest
    fail_dest = MagicMock()
    fail_dest.setPropertyValue.side_effect = RuntimeError("never setProperty")
    type(fail_dest).Graphic = property(
        lambda self: getattr(self, "_g", None),
        lambda self, val: (_ for _ in ()).throw(RuntimeError("never setattr")),
    )
    src_obj = MagicMock()
    src_shape2 = MagicMock()
    src_shape2.Graphic = src_obj
    ok_fail = reimport_graphic(ctx, src_shape2, fail_dest)
    assert ok_fail is False
    assert getattr(fail_dest, "_g", None) is not src_obj


# hidden-document pool items; assigning one and closing the source aborts soffice
_POOL_ITEM_PROPS = ("Graphic", "GraphicURL", "FillBitmap", "Background")


def test_copy_props_omit_hidden_pool_items():
    for name in _POOL_ITEM_PROPS:
        assert name not in SHAPE_CLONE_PROPS
    assert "FillGradient" not in SHAPE_CLONE_PROPS
    assert "FillHatch" not in SHAPE_CLONE_PROPS


def test_graphic_clone_reimports_pixels_instead_of_aliasing_source_pool(monkeypatch):
    live = object()
    owned = object()
    source = FakeShape(
        "com.sun.star.drawing.GraphicObjectShape",
        {"FillColor": 5, "Graphic": live, "GraphicURL": "vnd.sun.star.GraphicObject:hidden-pool"},
        text="cap",
    )
    dest = FakeShape("com.sun.star.drawing.GraphicObjectShape")
    doc = MagicMock()
    doc.createInstance.return_value = dest
    page = FakePage()
    provider = MagicMock()
    provider.queryGraphic.side_effect = [None, owned]
    uno_ctx = MagicMock()
    uno_ctx.ServiceManager.createInstanceWithContext.return_value = provider
    created: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def tracking_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        fd, path = real_mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", tracking_mkstemp)

    result = clone_shape(doc, page, source, uno_ctx=uno_ctx)

    assert result.shape is dest
    assert result.graphic_shapes == 1
    assert result.graphic_reimports == 1
    graphic_values = [value for name, value in dest.sets if name == "Graphic"]
    assert graphic_values == [owned]
    assert live not in graphic_values
    assert all(name != "GraphicURL" for name, value in dest.sets)
    assert dest.props["FillColor"] == 5
    assert created
    assert all(not os.path.exists(path) for path in created)


def test_rectangle_clone_does_not_touch_graphic_provider():
    source = FakeShape("com.sun.star.drawing.RectangleShape", {"FillColor": 9}, text="hi")
    dest = FakeShape("com.sun.star.drawing.RectangleShape")
    doc = MagicMock()
    doc.createInstance.return_value = dest
    uno_ctx = MagicMock()

    result = clone_shape(doc, FakePage(), source, uno_ctx=uno_ctx)

    assert result.shape is dest
    assert result.graphic_shapes == 0
    assert result.graphic_reimports == 0
    assert dest.props["FillColor"] == 9
    assert "Graphic" not in dest.props
    assert "GraphicURL" not in dest.props
    uno_ctx.ServiceManager.createInstanceWithContext.assert_not_called()


def test_graphic_clone_without_context_does_not_alias_live_graphic():
    live = object()
    source = FakeShape(
        "com.sun.star.drawing.GraphicObjectShape",
        {"Graphic": live, "GraphicURL": "vnd.sun.star.GraphicObject:hidden-pool"},
    )
    dest = FakeShape("com.sun.star.drawing.GraphicObjectShape")
    doc = MagicMock()
    doc.createInstance.return_value = dest

    result = clone_shape(doc, FakePage(), source, uno_ctx=None)

    assert result.shape is dest
    assert result.graphic_shapes == 1
    assert result.graphic_reimports == 0
    assert "Graphic" not in dest.props
    assert "GraphicURL" not in dest.props
    assert all(name != "Graphic" or value is not live for name, value in dest.sets)


@pytest.mark.parametrize(
    ("fill_style", "prop_name"),
    [
        (SimpleNamespace(value="GRADIENT"), "FillGradient"),
        (2, "FillGradient"),
        (3, "FillHatch"),
    ],
    ids=["enum_gradient", "int_gradient", "int_hatch"],
)
def test_clone_shape_copies_fill_gradient_and_hatch(fill_style: Any, prop_name: str):
    doc = MagicMock()
    page = FakePage()
    dest = FakeShape("com.sun.star.drawing.RectangleShape")
    doc.createInstance.return_value = dest

    fill_struct = MagicMock()
    source = FakeShape(
        "com.sun.star.drawing.RectangleShape",
        {"FillStyle": fill_style, prop_name: fill_struct},
    )
    clone_shape(doc, page, source)
    assert dest.props.get(prop_name) is fill_struct


class _FakeGroup(FakeShape):
    def __init__(self, shape_type: str = "com.sun.star.drawing.GroupShape", props: dict[str, Any] | None = None) -> None:
        super().__init__(shape_type, props)
        self.children: list[Any] = []

    def add(self, shape: Any) -> None:
        self.children.append(shape)

    def remove(self, shape: Any) -> None:
        self.children.remove(shape)

    def getCount(self) -> int:
        return len(self.children)

    def getByIndex(self, index: int) -> Any:
        return self.children[index]


def test_failed_group_child_removes_the_whole_group_clone():
    src_child = FakeShape("com.sun.star.drawing.RectangleShape", {"Position": (1, 2)})
    src_group = _FakeGroup()
    src_group.add(src_child)

    group_clone = _FakeGroup()
    child_clone = FailingPosShape("com.sun.star.drawing.RectangleShape")
    created = [group_clone, child_clone]
    doc = MagicMock()
    doc.createInstance.side_effect = lambda _t: created.pop(0)
    page = FakePage()

    with pytest.raises(RuntimeError, match="Position"):
        clone_shape(doc, page, src_group)
    assert page.getCount() == 0
    assert group_clone.getCount() == 0


def test_disposal_during_clone_does_not_touch_the_container():
    src = FakeShape("com.sun.star.drawing.RectangleShape", {"Position": (1, 2)})
    clone = FakeShape("com.sun.star.drawing.RectangleShape")
    clone.setPropertyValue = MagicMock(side_effect=DisposedException("disposed"))  # type: ignore[method-assign]
    doc = MagicMock()
    doc.createInstance.return_value = clone
    page = MagicMock()

    with pytest.raises(DisposedException):
        clone_shape(doc, page, src)
    page.remove.assert_not_called()


def test_nested_empty_group_returns_message_without_copying_geometry():
    class OuterRejectingPosGroup(FailingPosShape):
        def __init__(self) -> None:
            super().__init__("com.sun.star.drawing.GroupShape")
            self.children: list[Any] = []

        def add(self, shape: Any) -> None:
            self.children.append(shape)

        def getCount(self) -> int:
            return len(self.children)

    class DroppingGroup(FakeShape):
        def add(self, shape: Any) -> None:
            pass

        def getCount(self) -> int:
            return 0

    src_leaf = FakeShape("com.sun.star.drawing.RectangleShape")
    src_inner = _FakeGroup()
    src_inner.add(src_leaf)
    src_outer = _FakeGroup(props={"Position": (1, 2), "Size": (3, 4)})
    src_outer.add(src_inner)

    outer_clone = OuterRejectingPosGroup()
    inner_clone = DroppingGroup("com.sun.star.drawing.GroupShape")
    leaf_clone = FakeShape("com.sun.star.drawing.RectangleShape")
    created = [outer_clone, inner_clone, leaf_clone]
    doc = MagicMock()
    doc.createInstance.side_effect = lambda _t: created.pop(0)

    result = clone_shape(doc, FakePage(), src_outer)
    assert result.empty_group_message is not None
    assert "has no children" in result.empty_group_message
    assert all(name not in ("Position", "Size") for name, _val in outer_clone.sets)


def test_empty_group_returns_message_without_copying_geometry():
    class DroppingRejectingPosGroup(FailingPosShape):
        def __init__(self) -> None:
            super().__init__("com.sun.star.drawing.GroupShape")

        def add(self, shape: Any) -> None:
            pass

        def getCount(self) -> int:
            return 0

    src_group = _FakeGroup(props={"Position": (1, 2), "Size": (3, 4)})
    src_group.add(FakeShape("com.sun.star.drawing.RectangleShape"))

    group_clone = DroppingRejectingPosGroup()
    leaf_clone = FakeShape("com.sun.star.drawing.RectangleShape")
    created = [group_clone, leaf_clone]
    doc = MagicMock()
    doc.createInstance.side_effect = lambda _t: created.pop(0)

    result = clone_shape(doc, FakePage(), src_group)
    assert result.empty_group_message is not None
    assert "has no children" in result.empty_group_message
    assert all(name not in ("Position", "Size") for name, _val in group_clone.sets)


def test_fill_style_kind_rejects_booleans():
    assert fill_style_kind(True) == "unknown"
    assert fill_style_kind(False) == "unknown"
    assert fill_style_kind(SimpleNamespace(value=True)) == "unknown"
    assert fill_style_kind(SimpleNamespace(value=False)) == "unknown"


def test_read_prop_fallback_and_disposal():
    class AttrOnly:
        FillStyle = 2

    assert read_prop(AttrOnly(), "FillStyle") == 2
    assert read_prop(AttrOnly(), "Missing", "fallback") == "fallback"

    disposed_prop = MagicMock()
    disposed_prop.getPropertyValue.side_effect = DisposedException("disposed")
    with pytest.raises(DisposedException):
        read_prop(disposed_prop, "FillStyle")

    class DisposedAttr:
        def getPropertyValue(self, name: str) -> Any:
            raise RuntimeError("unknown prop")

        @property
        def FillStyle(self) -> Any:
            raise DisposedException("disposed attr")

    with pytest.raises(DisposedException):
        read_prop(DisposedAttr(), "FillStyle")


def test_clone_shape_clears_complex_colors_after_copying_rgb():
    source = FakeShape(
        "com.sun.star.drawing.RectangleShape",
        {"FillColor": 0xCC3300, "LineColor": 0x0055AA, "CharColor": 0x112233},
    )

    class ComplexColorFakeShape(FakeShape):
        def __init__(self, shape_type: str, props: dict[str, Any] | None = None, *, text_obj: Any = None) -> None:
            super().__init__(shape_type, props)
            self._text_obj = text_obj

        def getPropertySetInfo(self) -> Any:
            info = MagicMock()
            info.hasPropertyByName.side_effect = lambda name: name in {
                "FillComplexColor",
                "LineComplexColor",
                "CharColorTheme",
            }
            return info

    dest = ComplexColorFakeShape("com.sun.star.drawing.RectangleShape", {"CharColorTheme": 4})
    doc = MagicMock()
    doc.createInstance.return_value = dest

    cleared: set[tuple[Any, str, Any]] = set()

    def _fake_invoke(obj: Any, method: str, args: Any) -> None:
        cleared.add((obj, method, args))

    with (
        patch("plugin.doc.visual_helpers.uno.invoke", side_effect=_fake_invoke),
        patch("plugin.doc.visual_helpers.uno_any", side_effect=lambda t, v: ("any", t, v)),
    ):
        clone_shape(doc, FakePage(), source)

    assert dest.props["FillColor"] == 0xCC3300
    assert dest.props["LineColor"] == 0x0055AA
    assert dest.props["CharColor"] == 0x112233
    assert dest.props["CharColorTheme"] == -1
    assert cleared == {
        (dest, "setPropertyValue", ("FillComplexColor", ("any", "com.sun.star.util.XComplexColor", None))),
        (dest, "setPropertyValue", ("LineComplexColor", ("any", "com.sun.star.util.XComplexColor", None))),
    }

    # Text-bearing shape: both the post-setString clone CharColor pass and portion CharColor pass clear CharColorTheme.
    class FakePortion:
        def __init__(self, props: dict[str, Any]) -> None:
            self.props = dict(props)

        def getPropertySetInfo(self) -> Any:
            info = MagicMock()
            info.hasPropertyByName.side_effect = lambda name: name == "CharColorTheme"
            return info

        def getPropertyValue(self, name: str) -> Any:
            if name not in self.props:
                raise AttributeError(name)
            return self.props[name]

        def setPropertyValue(self, name: str, value: Any) -> None:
            self.props[name] = value

    class FakeText:
        def __init__(self, string: str, portions: list[FakePortion], on_set_string: Any = None) -> None:
            self._string = string
            self._portions = portions
            self._on_set_string = on_set_string

        def getString(self) -> str:
            return self._string

        def setString(self, value: str) -> None:
            self._string = value
            if self._on_set_string is not None:
                self._on_set_string()

        def createEnumeration(self) -> Any:
            items = iter(self._portions)
            buf: list[Any] = []

            class _Enum:
                def hasMoreElements(self) -> bool:
                    if buf:
                        return True
                    try:
                        buf.append(next(items))
                        return True
                    except StopIteration:
                        return False

                def nextElement(self) -> Any:
                    return buf.pop(0)

            return _Enum()

    src_portion = FakePortion({"CharColor": 0x445566})
    dst_portion = FakePortion({"CharColorTheme": 5})

    class TextFakeShape(ComplexColorFakeShape):
        def getText(self) -> Any:
            return self._text_obj

    src_with_text = TextFakeShape(
        "com.sun.star.drawing.RectangleShape",
        {"CharColor": 0x112233},
        text_obj=FakeText("Hello", [src_portion]),
    )
    dst_with_text = TextFakeShape("com.sun.star.drawing.RectangleShape", {"CharColorTheme": 4})
    # Reset CharColorTheme on setString so the post-setString TEXT_CHAR_PROPS pass must clear it again.
    dst_with_text._text_obj = FakeText(
        "",
        [dst_portion],
        on_set_string=lambda: dst_with_text.props.__setitem__("CharColorTheme", 4),
    )
    doc.createInstance.return_value = dst_with_text
    clone_shape(doc, FakePage(), src_with_text)

    assert dst_with_text.props["CharColor"] == 0x112233
    assert dst_with_text.props["CharColorTheme"] == -1
    assert dst_portion.props["CharColor"] == 0x445566
    assert dst_portion.props["CharColorTheme"] == -1
