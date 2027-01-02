# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Draw/Impress shape create (no live soffice)."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


from plugin.framework.config import save
from plugin.framework.errors import DocumentDisposedError, ToolExecutionError, make_tool_error
from plugin.framework.tool import prepare_tool_call
from plugin.draw.shapes import (
    AlignShapes,
    ConnectShapes,
    DeleteShape,
    DistributeShapes,
    GetDrawSummary,
    GroupShapes,
    UpsertShape,
    UpsertShapesMany,
    _ENHANCED_CUSTOM_SHAPE_ENGINE,
    _apply_shape_properties,
    _clamp_shape_text_autogrow,
    _failed_props_warning,
    _shrink_node_distance,
    _try_writer_anchor_shape_before_add,
    _try_writer_invalidate_and_pump,
)
from plugin.tests.testing_utils import DisposedException


class _Pos:
    def __init__(self, x, y):
        self.X = x
        self.Y = y


class _Size:
    def __init__(self, w, h):
        self.Width = w
        self.Height = h


class _RecordingShape:
    """Shape stand-in that records property sets for order assertions."""

    def __init__(self, events: list):
        self._events = events
        self._props: dict = {}
        self.Name = ""
        self._parent = None

    def getParent(self):
        return self._parent

    def setPosition(self, position):
        self._events.append(("setPosition", position.X, position.Y))

    def setSize(self, size):
        self._events.append(("setSize", size.Width, size.Height))

    def setPropertyValue(self, name, value):
        self._events.append(("setPropertyValue", name, value))
        self._props[name] = value

    def getPropertyValue(self, name):
        val = self._props.get(name)
        if name == "CustomShapeGeometry" and val is not None:
            return (*val, SimpleNamespace(Name="ViewBox", Value=object()))
        return val

    def getShapeType(self):
        return "com.sun.star.drawing.CustomShape"

    def getPosition(self):
        return _Pos(1000, 1000)

    def getSize(self):
        return _Size(5000, 5000)

    def getPropertySetInfo(self):
        info = MagicMock()
        info.getProperties.return_value = []
        return info


def _invoke_set_property(obj, method, args):
    """Stand-in for ``uno.invoke(shape, 'setPropertyValue', (name, value))``."""
    getattr(obj, method)(*args)


def test_shape_upsert_octagon_sets_geometry_before_page_add():
    """CustomShape Type/engine are set before page.add, and Type is re-applied after add."""
    events: list = []
    shape = _RecordingShape(events)

    page = MagicMock()
    page_shapes: list = []

    def page_add(added):
        events.append(("page.add",))
        page_shapes.append(added)

    page.add.side_effect = page_add
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]

    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page

    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.side_effect = lambda _type: shape

    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("uno.invoke", side_effect=_invoke_set_property),
        patch("uno.Any", side_effect=lambda _type, value: value),
    ):
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.resolve_page.return_value = (page, 0)
        bridge.get_active_page_index.return_value = 0

        result = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="octagon",
            x=1000,
            y=1000,
            width=5000,
            height=5000,
            fill_color="none",
            line_color="black",
            line_width=100,
        )

    assert result["status"] == "ok"
    assert result["geometry_applied"] is True
    assert "warning" not in result
    doc.createInstance.assert_called_once_with("com.sun.star.drawing.CustomShape")
    page.add.assert_called_once_with(shape)

    add_idx = next(i for i, ev in enumerate(events) if ev[0] == "page.add")
    engine_idxs = [i for i, ev in enumerate(events) if ev[0] == "setPropertyValue" and ev[1] == "CustomShapeEngine"]
    geom_idxs = [i for i, ev in enumerate(events) if ev[0] == "setPropertyValue" and ev[1] == "CustomShapeGeometry"]

    assert engine_idxs, events
    assert geom_idxs, events
    assert engine_idxs[0] < add_idx, events
    assert geom_idxs[0] < add_idx, events
    assert events[engine_idxs[0]][2] == _ENHANCED_CUSTOM_SHAPE_ENGINE
    geom_value = events[geom_idxs[0]][2]
    geom_props = geom_value if isinstance(geom_value, tuple) else (geom_value,)
    assert any(getattr(p, "Name", None) == "Type" and getattr(p, "Value", None) == "octagon" for p in geom_props), events

    # Post-add re-apply of CustomShapeGeometry expands preset geometry on Draw too.
    assert any(i > add_idx for i in geom_idxs), events
    assert any(i > add_idx for i in engine_idxs), events


def test_writer_invalidate_does_not_call_process_events_to_idle() -> None:
    """Writer draw-layer invalidate helper must not nest a VCL pump."""
    doc = MagicMock()
    doc.supportsService.return_value = True
    ctrl = MagicMock()
    doc.getCurrentController.return_value = ctrl
    frame = MagicMock()
    ctrl.getFrame.return_value = frame
    win = MagicMock()
    frame.getContainerWindow.return_value = win
    tk = MagicMock()
    win.getToolkit.return_value = tk

    _try_writer_invalidate_and_pump(doc)

    win.invalidate.assert_called_once_with(0)
    tk.processEventsToIdle.assert_not_called()


def test_writer_invalidate_skips_non_writer_doc() -> None:
    doc = MagicMock()
    doc.supportsService.return_value = False
    page = MagicMock()
    page.getCount.return_value = 1
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch("plugin.draw.shapes.create_shape") as create_shape_mock:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        create_shape_mock.return_value = MagicMock()
        UpsertShape().execute(ctx, action="create", shape_type="TextShape", x=0, y=0, width=100, height=100)

    doc.getCurrentController.assert_not_called()


def test_clamp_shape_text_autogrow_sets_autofit_by_default() -> None:
    """When setting text, AutoGrow stays off and TextFitToSize defaults to AUTOFIT."""
    import uno

    shape = MagicMock()
    _clamp_shape_text_autogrow(shape)

    shape.setPropertyValue.assert_any_call("TextAutoGrowHeight", False)
    shape.setPropertyValue.assert_any_call("TextAutoGrowWidth", False)
    shape.setPropertyValue.assert_any_call("TextFitToSize", uno.Enum("com.sun.star.drawing.TextFitToSizeType", "AUTOFIT"))


def test_clamp_shape_text_autogrow_skips_autofit_when_disabled() -> None:
    shape = MagicMock()
    _clamp_shape_text_autogrow(shape, apply_autofit=False)
    names = [c.args[0] for c in shape.setPropertyValue.call_args_list]
    assert names == ["TextAutoGrowHeight", "TextAutoGrowWidth"]


def test_apply_shape_properties_text_defaults_to_autofit() -> None:
    import uno

    shape = MagicMock()
    shape.setString = MagicMock()
    _apply_shape_properties(shape, {"text": "CEO"})

    shape.setString.assert_called_once_with("CEO")
    shape.setPropertyValue.assert_any_call("TextAutoGrowHeight", False)
    shape.setPropertyValue.assert_any_call("TextAutoGrowWidth", False)
    shape.setPropertyValue.assert_any_call("TextFitToSize", uno.Enum("com.sun.star.drawing.TextFitToSizeType", "AUTOFIT"))


def test_apply_shape_properties_font_size_skips_autofit() -> None:
    """Explicit font_size in schema opts out of TextFitToSize=AUTOFIT."""
    shape = MagicMock()
    shape.setString = MagicMock()
    with patch("plugin.draw.shapes.apply_character_properties") as apply_chars:
        _apply_shape_properties(shape, {"text": "CEO", "font_size": 14})

    shape.setString.assert_called_once_with("CEO")
    names = [c.args[0] for c in shape.setPropertyValue.call_args_list]
    assert "TextAutoGrowHeight" in names
    assert "TextAutoGrowWidth" in names
    assert "TextFitToSize" not in names
    apply_chars.assert_called_once()


def test_apply_shape_properties_edit_keeps_text_autogrow_without_size() -> None:
    """Editing text alone on a growing TextShape leaves AutoGrow untouched."""
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    shape.getPropertyValue.side_effect = lambda name: True if name == "TextAutoGrowHeight" else None
    shape.setString = MagicMock()

    _apply_shape_properties(shape, {"action": "edit", "text": "one\ntwo\nthree\nfour"})

    shape.setString.assert_called_once_with("one\ntwo\nthree\nfour")
    shape.setPropertyValue.assert_not_called()


@pytest.mark.parametrize(
    ("shape_type", "autogrow", "extra", "expect_autofit"),
    [
        ("com.sun.star.drawing.TextShape", True, {"width": 5000}, True),
        ("com.sun.star.drawing.TextShape", False, {}, False),
        ("com.sun.star.drawing.CustomShape", True, {}, False),
    ],
    ids=["text-with-size", "text-autogrow-off", "custom-shape"],
)
def test_apply_shape_properties_edit_clamps_text_autogrow_when_required(
    shape_type: str,
    autogrow: bool,
    extra: dict[str, Any],
    expect_autofit: bool,
) -> None:
    shape = MagicMock()
    shape.getShapeType.return_value = shape_type
    shape.getPropertyValue.side_effect = lambda name: autogrow if name == "TextAutoGrowHeight" else None
    shape.setString = MagicMock()

    _apply_shape_properties(shape, {"action": "edit", "text": "hello", **extra})

    names = [c.args[0] for c in shape.setPropertyValue.call_args_list]
    assert "TextAutoGrowHeight" in names
    assert "TextAutoGrowWidth" in names
    assert ("TextFitToSize" in names) is expect_autofit


def test_shape_group_uses_service_manager_not_document_factory() -> None:
    """ShapeCollection is a global service. Document factories reject it (LO 26).

    Writer and Draw ``createInstance`` raise ServiceNotRegisteredException
    (``unknown service: com.sun.star.drawing.ShapeCollection``). Calc returns None.
    Writer and Calc documents run this same Draw ``execute``.
    """
    shapes = [MagicMock(), MagicMock()]
    for shape in shapes:
        shape.getPropertyValue.return_value = False  # not a Writer text box
    page = MagicMock()
    page.getByIndex.side_effect = lambda i, shapes=shapes: shapes[i]
    page.getCount.return_value = 2

    doc = MagicMock()
    doc.createInstance.side_effect = RuntimeError(
        "unknown service: com.sun.star.drawing.ShapeCollection"
    )

    collection = MagicMock()
    uno_ctx = MagicMock()
    uno_ctx.ServiceManager.createInstanceWithContext.return_value = collection

    tool_ctx = MagicMock()
    tool_ctx.doc = doc
    tool_ctx.ctx = uno_ctx

    pages = MagicMock()
    pages.getByIndex.return_value = page

    page.group.return_value.getPropertyValue.return_value = 0
    page.group.return_value.getCount.return_value = 2

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b
    ):
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.get_active_page.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        result = GroupShapes().execute(tool_ctx, indices=[0, 1])

    assert result["status"] == "ok", result
    assert result["index"] == 0
    doc.createInstance.assert_not_called()
    uno_ctx.ServiceManager.createInstanceWithContext.assert_called_once_with(
        "com.sun.star.drawing.ShapeCollection",
        uno_ctx,
    )
    assert [c.args[0] for c in collection.add.call_args_list] == shapes
    page.group.assert_called_once_with(collection)


def test_shape_upsert_line_allows_zero_width_or_height():
    """Axis-aligned LineShape and ConnectorShape allow one zero side. Rectangles do not."""
    from plugin.draw.shapes import create_shape

    class _Size:
        def __init__(self, width, height):
            self.Width = width
            self.Height = height

    class _Pos:
        def __init__(self):
            self.X = 100
            self.Y = 200

    def _make(shape_type, width, height):
        shape = MagicMock()
        doc = MagicMock()
        doc.createInstance.return_value = shape
        page = MagicMock()
        return create_shape(doc, page, shape_type, _Pos(), _Size(width, height), writer=False), shape, page

    created, shape, page = _make("LineShape", 4000, 0)
    assert created is shape
    page.add.assert_called_once_with(shape)
    shape.setSize.assert_called_once()
    assert shape.setSize.call_args[0][0].Height == 0

    created, shape, page = _make("com.sun.star.drawing.LineShape", 0, 2500)
    assert created is shape
    page.add.assert_called_once_with(shape)

    created, shape, page = _make("LineShape", -2890, 0)
    assert created is shape
    page.add.assert_called_once_with(shape)

    created, shape, page = _make("com.sun.star.drawing.ConnectorShape", 0, 100)
    assert created is shape
    page.add.assert_called_once_with(shape)

    created, shape, page = _make("ConnectorShape", 4000, 0)
    assert created is shape
    page.add.assert_called_once_with(shape)

    from plugin.draw.shapes import DrawError

    for shape_type, width, height in (
        ("LineShape", 0, 0),
        ("ConnectorShape", 0, 0),
        ("ConnectorShape", -100, 0),
        ("ConnectorShape", 0, -100),
        ("RectangleShape", 4000, 0),
        ("RectangleShape", 0, 2500),
        ("RectangleShape", -100, 200),
    ):
        try:
            _make(shape_type, width, height)
        except DrawError as exc:
            assert exc.code == "DRAW_INVALID_SIZE"
            assert exc.details == {"size": (width, height)}
        else:
            raise AssertionError("%s %s x %s should be invalid" % (shape_type, width, height))


def test_create_shape_creation_returned_none():
    """create_shape raises a coded DrawError when createInstance returns no shape."""
    from plugin.draw.shapes import DrawError, create_shape

    doc = MagicMock()
    doc.createInstance.return_value = None
    pos = MagicMock()
    pos.X = 100
    pos.Y = 200
    size = MagicMock()
    size.Width = 300
    size.Height = 400
    with pytest.raises(DrawError) as exc_info:
        create_shape(doc, MagicMock(), "RectangleShape", pos, size, writer=False)
    assert exc_info.value.code == "DRAW_SHAPE_CREATION_FAILED"


def test_create_shape_error_details_are_json_serializable():
    """DrawError details use plain ints so format_error_payload serializes them directly."""
    import json
    from plugin.draw.shapes import DrawError, create_shape
    from plugin.framework.errors import format_error_payload

    doc = MagicMock()
    doc.createInstance.side_effect = RuntimeError("boom")
    pos = SimpleNamespace(X=12, Y=34)
    size = SimpleNamespace(Width=56, Height=78)
    with pytest.raises(DrawError) as exc_info:
        create_shape(doc, MagicMock(), "RectangleShape", pos, size, writer=False)
    payload = format_error_payload(exc_info.value)
    assert payload["details"]["position"] == (12, 34)
    assert payload["details"]["size"] == (56, 78)
    json.dumps(payload)


def test_shape_upsert_execute_connector_zero_side():
    events: list = []
    shape = _RecordingShape(events)
    page = MagicMock()
    page_shapes: list = []
    page.add.side_effect = page_shapes.append
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]
    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page
    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.return_value = shape
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.resolve_page.return_value = (page, 0)
        bridge.get_active_page_index.return_value = 0
        horiz = UpsertShape().execute(ctx, action="create", shape_type="connector", x=100, y=200, width=4000, height=0)
        vert = UpsertShape().execute(ctx, action="create", shape_type="connector", x=100, y=200, width=0, height=2500)
        neg_horiz = UpsertShape().execute(ctx, action="create", shape_type="connector", x=5000, y=200, width=-4000, height=0)
        zero = UpsertShape().execute(ctx, action="create", shape_type="connector", x=100, y=200, width=0, height=0)
    assert horiz["status"] == "ok", horiz
    assert vert["status"] == "ok", vert
    assert neg_horiz["status"] == "ok", neg_horiz
    assert zero["status"] == "error", zero
    assert zero["code"] == "DRAW_INVALID_SIZE"


def test_shape_upsert_execute_line_zero_height():
    events: list = []
    shape = _RecordingShape(events)
    page = MagicMock()
    page_shapes: list = []

    def page_add(added):
        page_shapes.append(added)

    page.add.side_effect = page_add
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]
    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page
    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.return_value = shape
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.resolve_page.return_value = (page, 0)
        bridge.get_active_page_index.return_value = 0
        ok = UpsertShape().execute(ctx, action="create", shape_type="line", x=100, y=200, width=4000, height=0)
        rejected = UpsertShape().execute(ctx, action="create", shape_type="rectangle", x=100, y=200, width=4000, height=0)
    assert ok["status"] == "ok", ok
    assert rejected["status"] == "error", rejected
    assert rejected["code"] == "DRAW_INVALID_SIZE"
    doc.createInstance.assert_called_once_with("com.sun.star.drawing.LineShape")
    assert ("setSize", 4000, 0) in events


@pytest.mark.parametrize(
    ("tool_cls", "kwargs", "is_disposed", "page_idx"),
    [
        pytest.param(
            UpsertShape,
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "page": 0},
            True,
            0,
            id="upsert-disposed",
        ),
        pytest.param(
            UpsertShape,
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "page": 3},
            False,
            3,
            id="upsert-bad-page",
        ),
        pytest.param(GetDrawSummary, {"page": 0}, True, 0, id="summary-disposed"),
        pytest.param(AlignShapes, {"indices": [0, 1], "alignment": "left", "page": 0}, True, 0, id="align-disposed"),
        pytest.param(AlignShapes, {"indices": [0, 1], "alignment": "left", "page": 9}, False, 9, id="align-bad-page"),
    ],
)
def test_shape_tools_propagate_resolve_page_errors(tool_cls, kwargs, is_disposed, page_idx):

    ctx = MagicMock()
    ctx.active_page_index = 0
    exc = DisposedException("gone") if is_disposed else ToolExecutionError(f"Page index {page_idx} out of range.")
    expected_exc = DisposedException if is_disposed else ToolExecutionError
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.side_effect = exc
        with pytest.raises(expected_exc) as exc_info:
            tool_cls().execute(ctx, **kwargs)
    if not is_disposed:
        assert f"Page index {page_idx} out of range." in str(exc_info.value)


@pytest.mark.parametrize(
    ("kwargs", "expected_ok", "err_substrings"),
    [
        pytest.param({"action": "edit"}, False, ("index", "name"), id="edit-missing-target"),
        pytest.param({"action": "edit", "name": "fld_product"}, True, (), id="edit-by-name"),
        pytest.param({"action": "edit", "index": 0}, True, (), id="edit-by-index"),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": "10", "y": 0, "width": 10, "height": 10},
            False,
            ("x",),
            id="create-bad-x",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "rotation_angle": "5"},
            False,
            ("rotation_angle",),
            id="create-bad-rotation",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "fill_style": "plaid"},
            False,
            ("fill_style",),
            id="create-bad-fill-style",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "fill_style": "solid", "rotation_angle": 5},
            True,
            (),
            id="create-valid",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "rotation_origin": "top_left"},
            False,
            ("rotation_angle",),
            id="rotation-origin-without-angle",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "rotation_angle": None, "rotation_origin": "top_left"},
            False,
            ("rotation_angle",),
            id="rotation-origin-with-null-angle",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "rotation_angle": 45, "rotation_origin": "corner"},
            False,
            ("rotation_origin",),
            id="rotation-origin-bad-str",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "rotation_angle": 45, "rotation_origin": [1, 2, 3]},
            False,
            ("rotation_origin",),
            id="rotation-origin-bad-len",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "rotation_angle": 45, "rotation_origin": [True, 1]},
            False,
            ("rotation_origin",),
            id="rotation-origin-bool",
        ),
        pytest.param(
            {"action": "create", "shape_type": "right-triangle", "x": 0, "y": 0, "width": 10, "height": 10, "flip_h": True, "rotation_angle": 45, "rotation_origin": "top_left"},
            False,
            ("rotation_origin", "flip_h"),
            id="rotation-origin-with-flip",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "rotation_angle": 45, "rotation_origin": "top_left"},
            True,
            (),
            id="rotation-origin-top-left",
        ),
        pytest.param(
            {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10, "rotation_angle": 45, "rotation_origin": [100.5, 200]},
            True,
            (),
            id="rotation-origin-point",
        ),
    ],
)
def test_shape_upsert_validate(kwargs, expected_ok, err_substrings):
    ok, err = UpsertShape().validate(kwargs)
    assert ok is expected_ok
    if expected_ok:
        assert err is None
    else:
        assert err is not None
        for sub in err_substrings:
            assert sub in err


def test_shape_upsert_creation_failure_keeps_draw_error_code():
    """createInstance failure must stay DRAW_SHAPE_CREATION_ERROR, not TOOL_EXECUTION_ERROR."""
    page = MagicMock()
    pages = MagicMock()
    pages.getByIndex.return_value = page
    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.side_effect = RuntimeError("uno failed")
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.resolve_page.return_value = (page, 0)
        bridge.get_active_page_index.return_value = 0
        out = UpsertShape().execute(ctx, action="create", shape_type="rectangle", x=0, y=0, width=10, height=10)
    assert out["status"] == "error"
    assert out["code"] == "DRAW_SHAPE_CREATION_ERROR"


def test_shape_group_failure_propagates():
    shapes = [MagicMock(), MagicMock()]
    for shape in shapes:
        shape.getPropertyValue.return_value = False  # not a Writer text box
    page = MagicMock()
    page.getByIndex.side_effect = lambda i, shapes=shapes: shapes[i]
    page.getCount.return_value = 2
    page.group.side_effect = RuntimeError("nope")

    collection = MagicMock()
    uno_ctx = MagicMock()
    uno_ctx.ServiceManager.createInstanceWithContext.return_value = collection

    tool_ctx = MagicMock()
    tool_ctx.doc = MagicMock()
    tool_ctx.ctx = uno_ctx

    pages = MagicMock()
    pages.getByIndex.return_value = page

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b
    ):
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.resolve_page.return_value = (page, 0)
        bridge.get_active_page.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(RuntimeError):
            GroupShapes().execute(tool_ctx, indices=[0, 1])


def test_shape_upsert_off_page_adds_warning():
    """Shapes positioned outside page bounds return a warning without failing."""
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page_shapes = []

    page.add.side_effect = lambda s: page_shapes.append(s)
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]

    shape = MagicMock()
    shape.getPosition.return_value = _Pos(30000, 1000)
    shape.getSize.return_value = _Size(2000, 2000)
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shape.getPropertyValue.return_value = [SimpleNamespace(Name="ViewBox", Value=object())]

    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page

    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.return_value = shape

    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.resolve_page.return_value = (page, 0)
        bridge.get_active_page_index.return_value = 0

        # Off-slide position x=30000 on a 28000 slide
        out = UpsertShape().execute(ctx, action="create", shape_type="rectangle", x=30000, y=1000, width=2000, height=2000)

    assert out["status"] == "ok"
    assert "warnings" in out
    assert "Shape is outside the page bounds." in out["warnings"]
    # Invariant: dimensions belong in chat document context, not every tool result.
    assert "page_width" not in out and "width_mm" not in out


def _make_name_test_env(existing_names: list[str], created_name: str = ""):
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page_shapes = []
    for existing in existing_names:
        s = MagicMock()
        s.Name = existing
        s.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
        s.getPosition.return_value = _Pos(100, 100)
        s.getSize.return_value = _Size(100, 100)
        page_shapes.append(s)

    page.add.side_effect = lambda s: page_shapes.append(s)
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]

    created = MagicMock()
    created.Name = created_name
    created.getPosition.return_value = _Pos(100, 100)
    created.getSize.return_value = _Size(200, 200)
    created.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    created.getPropertyValue.return_value = [SimpleNamespace(Name="ViewBox", Value=object())]

    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.return_value = created

    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0
    return ctx, doc, page, page_shapes, created


def test_shape_upsert_create_assigns_unused_name():
    ctx, _doc, page, _shapes, created = _make_name_test_env(["Shape1"], created_name="")
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, action="create", shape_type="rectangle", x=100, y=100, width=200, height=200)
    assert out["status"] == "ok"
    assert out["name"] == "Shape2"
    assert created.Name == "Shape2"


@pytest.mark.parametrize(
    ("existing_names", "expected_name"),
    [
        (["Shape2", "Shape3"], "Shape4"),
        (["Title", "Shape1a", "Shape\u00b2", "Shape2"], "Shape3"),
        (["Title"], "Shape1"),
    ],
)
def test_shape_upsert_create_uses_max_plus_one_not_deleted_gap(existing_names, expected_name):
    ctx, _doc, page, _shapes, created = _make_name_test_env(existing_names, created_name="")
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, action="create", shape_type="rectangle", x=100, y=100, width=200, height=200)
    assert out["status"] == "ok"
    assert out["name"] == expected_name
    assert created.Name == expected_name


def test_shape_upsert_create_keeps_existing_name():
    ctx, _doc, page, _shapes, created = _make_name_test_env(["Shape1"], created_name="Shape7")
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, action="create", shape_type="rectangle", x=100, y=100, width=200, height=200)
    assert out["status"] == "ok"
    assert out["name"] == "Shape7"
    assert created.Name == "Shape7"


@pytest.mark.parametrize(
    ("kwargs", "expect_status"),
    [
        ({"action": "create", "shape_type": "rectangle", "x": 100, "y": 100, "width": 200, "height": 200, "name": "Box"}, "error"),
        ({"action": "edit", "index": 0, "x": 999, "name": "Box"}, "error"),
        ({"action": "edit", "index": 0, "name": "First"}, "ok"),
    ],
)
def test_shape_upsert_rejects_taken_name(kwargs, expect_status):
    ctx, doc, page, page_shapes, _created = _make_name_test_env(["First", "Box"])
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, **kwargs)
    assert out["status"] == expect_status
    assert page_shapes[0].Name == "First"
    doc.createInstance.assert_not_called()
    if expect_status == "error":
        assert out["code"] == "INVALID_PARAM"
        page_shapes[0].setPosition.assert_not_called()


def test_shape_upsert_edit_unknown_name_lists_available():
    ctx, _doc, page, page_shapes, _created = _make_name_test_env(["Title", "Titl"])
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, action="edit", name="Titel", text="x")
    assert out["status"] == "error"
    assert out["details"]["available"] == ["Title", "Titl"]
    assert "Title" in out["details"]["similar"]
    for shape in page_shapes:
        shape.setPosition.assert_not_called()
        shape.setString.assert_not_called()


def test_shape_upsert_create_strips_explicit_name():
    ctx, _doc, page, _shapes, created = _make_name_test_env([], created_name="")
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="rectangle",
            x=100,
            y=100,
            width=200,
            height=200,
            name=" Box",
        )
    assert out["status"] == "ok"
    assert out["name"] == "Box"
    assert created.Name == "Box"


def test_shape_group_name_failure_adds_warning():
    ctx, _doc, page, _shapes, _created = _make_name_test_env(["Left", "Right"])

    class _ReadOnlyNameGroup:
        @property
        def Name(self) -> str:
            return ""

        @Name.setter
        def Name(self, _value: str) -> None:
            raise RuntimeError("Name is read-only")

        def getPropertyValue(self, _name: str) -> int:
            return 0

        def getCount(self) -> int:
            return 2

    page.group.return_value = _ReadOnlyNameGroup()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = GroupShapes().execute(ctx, indices=["Left", "Right"])
    assert out["status"] == "ok"
    assert out["index"] == 0
    assert out["name"] == ""
    assert out["warnings"] == ["Failed to assign group name"]


def test_shape_upsert_within_page_has_no_warning():
    """Shapes within page bounds do not trigger the outside bounds warning."""
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page_shapes = []

    page.add.side_effect = lambda s: page_shapes.append(s)
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]

    shape = MagicMock()
    shape.getPosition.return_value = _Pos(1000, 1000)
    shape.getSize.return_value = _Size(2000, 2000)
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shape.getPropertyValue.return_value = [SimpleNamespace(Name="ViewBox", Value=object())]

    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page

    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.return_value = shape

    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.resolve_page.return_value = (page, 0)
        bridge.get_active_page_index.return_value = 0

        out = UpsertShape().execute(ctx, action="create", shape_type="rectangle", x=1000, y=1000, width=2000, height=2000)

    assert out["status"] == "ok"
    assert "warnings" not in out


def test_outside_page_zero_width_or_height():
    from plugin.draw.shapes import _outside_page
    page = MagicMock(Width=0, Height=1000)
    shape = MagicMock()
    shape.getPosition.return_value = MagicMock(X=10, Y=10)
    shape.getSize.return_value = MagicMock(Width=100, Height=100)
    assert not _outside_page(page, shape)


def test_shape_summary_name():
    tool = GetDrawSummary()

    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.getCount.return_value = 1
    shape = MagicMock()
    shape.Name = "Box1"
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shape.getPosition.return_value = MagicMock(X=10, Y=20)
    shape.getSize.return_value = MagicMock(Width=100, Height=200)
    shape.getString.return_value = "Hello"
    page.getByIndex.return_value = shape

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = tool.execute(ctx, page=0)

    assert out["status"] == "ok"
    assert out["shapes"][0]["name"] == "Box1"


def test_upsert_shape_invalid_fill_color_adds_warning():
    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0
    page = MagicMock()
    page.getCount.return_value = 1
    page.Width = 10000
    page.Height = 10000
    shape = MagicMock()
    shape.getPosition.return_value = MagicMock(X=100, Y=100)
    shape.getSize.return_value = MagicMock(Width=100, Height=100)
    shape.getPropertyValue.return_value = [SimpleNamespace(Name="ViewBox", Value=object())]

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, \
         patch("plugin.draw.shapes.create_shape", return_value=shape):
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, action="create", shape_type="rectangle", x=100, y=100, width=100, height=100, fill_color="not_a_color")

    assert out["status"] == "ok"
    assert any("fill_color" in w for w in out.get("warnings", []))


def test_create_diagram_node_id_uniqueness():
    from plugin.draw.shapes import CreateDiagram
    tool = CreateDiagram()
    ctx = MagicMock()
    # 1 and "1" collide
    out = tool.execute(ctx, nodes=[{"id": 1}, {"id": "1"}])
    assert out["status"] == "error"


def test_create_diagram_returns_layout_str():
    from plugin.draw.shapes import CreateDiagram
    tool = CreateDiagram()
    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0
    page = MagicMock(Width=10000, Height=10000)
    page.getCount.return_value = 1
    shape = MagicMock()
    shape.getPosition.return_value = MagicMock(X=100, Y=100)
    shape.getSize.return_value = MagicMock(Width=100, Height=100)
    shape.getPropertyValue.return_value = [SimpleNamespace(Name="ViewBox", Value=object())]

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, \
         patch("plugin.draw.shapes.create_shape", return_value=shape):
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = tool.execute(ctx, nodes=[{"id": "a", "text": "A"}], layout="horizontal_flow")

    assert out["status"] == "ok"
    assert out["layout"] == "horizontal_flow"


def test_upsert_shape_edit_text_only_does_not_set_text_fit_to_size():
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock(Width=10000, Height=10000)
    page.getCount.return_value = 1
    shape = MagicMock()
    shape.getPosition.return_value = MagicMock(X=100, Y=100)
    shape.getSize.return_value = MagicMock(Width=100, Height=100)
    shape.getPropertyValue.return_value = [SimpleNamespace(Name="ViewBox", Value=object())]
    page.getByIndex.return_value = shape

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, action="edit", index=0, text="New text")

    assert out["status"] == "ok"
    shape.setString.assert_called_once_with("New text")
    for call in shape.setPropertyValue.call_args_list:
        assert call[0][0] != "TextFitToSize"


def test_upsert_shape_edit_in_record_mode_says_it_is_not_tracked():
    """A Writer shape edit is never a tracked change, so in Record mode the result must say so."""
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock(Width=10000, Height=10000)
    page.getCount.return_value = 1
    shape = MagicMock()
    shape.getPosition.return_value = MagicMock(X=100, Y=100)
    shape.getSize.return_value = MagicMock(Width=100, Height=100)
    shape.getPropertyValue.return_value = [SimpleNamespace(Name="ViewBox", Value=object())]
    page.getByIndex.return_value = shape
    save({"doc.agent_edit_review_mode": "record"})

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, action="edit", index=0, text="New text")

    assert out["status"] == "ok"
    assert out["tracked"] is False
    assert "not tracked" in out["warning"]


def test_apply_shape_properties_disposal_on_text_propagates():
    shape = MagicMock()
    shape.setString.side_effect = DisposedException("gone")
    with pytest.raises(DisposedException):
        _apply_shape_properties(shape, {"text": "x"})


def test_apply_shape_properties_disposal_on_fill_color_propagates():
    shape = MagicMock()
    shape.setPropertyValue.side_effect = DisposedException("gone")
    with pytest.raises(DisposedException):
        _apply_shape_properties(shape, {"fill_color": "#FF0000"})


def _line_style_only_fail(name: str, _value: object) -> None:
    if name == "LineStyle":
        raise RuntimeError("line style fail")


def _noop_shape(_shape: MagicMock) -> None:
    return None


@pytest.mark.parametrize(
    ("props", "setup_shape", "char_patch", "expected"),
    [
        pytest.param({"text": "x"}, lambda s: setattr(s.setString, "side_effect", RuntimeError("text fail")), None, ["text"], id="text-runtime"),
        pytest.param({"text": "x"}, lambda s: setattr(s.setString, "side_effect", DisposedException("gone")), None, DisposedException, id="text-disposed"),
        pytest.param({"fill_color": "none"}, lambda s: setattr(s.setPropertyValue, "side_effect", RuntimeError("prop fail")), None, ["fill_color"], id="fill-none-runtime"),
        pytest.param({"fill_color": "none"}, lambda s: setattr(s.setPropertyValue, "side_effect", DisposedException("gone")), None, DisposedException, id="fill-none-disposed"),
        pytest.param({"fill_style": "solid"}, lambda s: setattr(s.setPropertyValue, "side_effect", RuntimeError("prop fail")), None, ["fill_style"], id="fill-solid-runtime"),
        pytest.param({"fill_style": "solid"}, lambda s: setattr(s.setPropertyValue, "side_effect", DisposedException("gone")), None, DisposedException, id="fill-solid-disposed"),
        pytest.param({"fill_style": "gradient"}, _noop_shape, None, [], id="fill-gradient-noop"),
        pytest.param({"line_color": "#000000"}, lambda s: setattr(s.setPropertyValue, "side_effect", _line_style_only_fail), None, ["line_style"], id="line-style-runtime"),
        pytest.param({"line_color": "#000000"}, lambda s: setattr(s.setPropertyValue, "side_effect", DisposedException("gone")), None, DisposedException, id="line-disposed"),
        pytest.param({"font_size": 12}, _noop_shape, lambda: patch("plugin.draw.shapes.apply_character_properties", return_value={"CharHeight": False}), ["CharHeight"], id="char-false"),
        pytest.param({"font_size": 12}, _noop_shape, lambda: patch("plugin.draw.shapes.apply_character_properties", side_effect=RuntimeError("chars fail")), ["text_properties"], id="char-runtime"),
        pytest.param({"font_size": 12}, _noop_shape, lambda: patch("plugin.draw.shapes.apply_character_properties", side_effect=DisposedException("gone")), DisposedException, id="char-disposed"),
        pytest.param({"bold": True}, _noop_shape, lambda: patch("plugin.draw.shapes.apply_character_properties", return_value={"CharWeight": False}), ["CharWeight"], id="bold-only-reaches-char-path"),
        pytest.param({"corner_radius": 300}, lambda s: setattr(s.setPropertyValue, "side_effect", RuntimeError("no CornerRadius")), None, ["corner_radius"], id="corner-radius-runtime"),
        pytest.param({"h_align": "center"}, lambda s: setattr(s.setPropertyValue, "side_effect", RuntimeError("x")), None, ["h_align"], id="h-align-runtime"),
        pytest.param({"wrap_text": True}, lambda s: setattr(s.setPropertyValue, "side_effect", DisposedException("gone")), None, DisposedException, id="wrap-disposed"),
    ],
)
def test_apply_shape_properties_failed_prop_arms(props, setup_shape, char_patch, expected) -> None:
    import uno

    shape = MagicMock()
    shape.FillStyle = True
    shape.LineStyle = True
    shape.getPropertyValue.side_effect = lambda name: uno.Enum("com.sun.star.drawing.LineStyle", "NONE") if name == "LineStyle" else MagicMock()
    setup_shape(shape)

    char_ctx = char_patch() if char_patch is not None else nullcontext()
    raise_ctx = pytest.raises(expected) if isinstance(expected, type) else nullcontext()
    with char_ctx, raise_ctx:
        failed = _apply_shape_properties(shape, props)
        if not isinstance(expected, type):
            assert failed == expected


def test_apply_shape_properties_color_forces_solid_style():
    def _make_shape(line_style=("LineStyle", "NONE")):
        shape = MagicMock()
        shape.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
        shape.FillStyle = True
        shape.LineStyle = True
        shape.getPropertyValue.side_effect = lambda name: line_style if name == "LineStyle" else MagicMock()
        return shape

    with patch("plugin.draw.shapes._drawing_enum", side_effect=lambda enum_name, member: (enum_name, member)):
        s1 = _make_shape()
        assert _apply_shape_properties(s1, {"fill_color": "#FF0000"}) == []
        assert ("FillColor", 0xFF0000) in [c.args for c in s1.setPropertyValue.call_args_list]
        assert ("FillStyle", ("FillStyle", "SOLID")) in [c.args for c in s1.setPropertyValue.call_args_list]

        s2 = _make_shape()
        assert _apply_shape_properties(s2, {"fill_color": "#FF0000", "fill_style": "none"}) == []
        fill_styles = [c.args[1] for c in s2.setPropertyValue.call_args_list if c.args[0] == "FillStyle"]
        assert fill_styles == [("FillStyle", "NONE")]

        s3 = _make_shape()
        assert _apply_shape_properties(s3, {"fill_color": "not_a_color"}) == ["fill_color"]
        assert not any(c.args[0] == "FillStyle" for c in s3.setPropertyValue.call_args_list)

        s4 = _make_shape()
        assert _apply_shape_properties(s4, {"line_color": "#0000FF"}) == []
        assert ("LineColor", 0x0000FF) in [c.args for c in s4.setPropertyValue.call_args_list]
        assert ("LineStyle", ("LineStyle", "SOLID")) in [c.args for c in s4.setPropertyValue.call_args_list]

        s4_dash = _make_shape(line_style=("LineStyle", "DASH"))
        assert _apply_shape_properties(s4_dash, {"line_color": "#FF0000", "line_width": 50}) == []
        assert ("LineColor", 0xFF0000) in [c.args for c in s4_dash.setPropertyValue.call_args_list]
        assert not any(c.args[0] == "LineStyle" for c in s4_dash.setPropertyValue.call_args_list)

        s4_dash_explicit = _make_shape(line_style=("LineStyle", "DASH"))
        assert _apply_shape_properties(s4_dash_explicit, {"line_color": "#FF0000", "line_style": "solid"}) == []
        assert ("LineStyle", ("LineStyle", "SOLID")) in [c.args for c in s4_dash_explicit.setPropertyValue.call_args_list]

        s5 = _make_shape()
        s5.getShapeType.return_value = "com.sun.star.drawing.LineShape"
        assert _apply_shape_properties(s5, {"fill_color": "#FF0000"}) == []
        assert ("LineColor", 0xFF0000) in [c.args for c in s5.setPropertyValue.call_args_list]
        assert not any(c.args[0] == "FillStyle" for c in s5.setPropertyValue.call_args_list)


def test_apply_shape_properties_clears_fill_complex_color_when_present():
    def _make_shape(shape_type: str, *, complex_props: frozenset[str]) -> MagicMock:
        shape = MagicMock()
        shape.getShapeType.return_value = shape_type
        shape.FillStyle = True
        info = MagicMock()
        info.hasPropertyByName.side_effect = lambda name: name in complex_props
        shape.getPropertySetInfo.return_value = info
        return shape

    invoked: list[tuple[Any, str, Any]] = []

    def _fake_invoke(obj: Any, method: str, args: Any) -> None:
        invoked.append((obj, method, args))

    with (
        patch("plugin.draw.shapes._drawing_enum", side_effect=lambda enum_name, member: (enum_name, member)),
        patch("plugin.doc.visual_helpers.uno.invoke", side_effect=_fake_invoke),
        patch("plugin.doc.visual_helpers.uno_any", side_effect=lambda t, v: ("any", t, v)),
    ):
        rect = _make_shape("com.sun.star.drawing.RectangleShape", complex_props=frozenset({"FillComplexColor"}))
        assert _apply_shape_properties(rect, {"fill_color": "#CC3300"}) == []
        assert invoked == [
            (rect, "setPropertyValue", ("FillComplexColor", ("any", "com.sun.star.util.XComplexColor", None)))
        ]

        invoked.clear()
        no_prop = _make_shape("com.sun.star.drawing.RectangleShape", complex_props=frozenset())
        assert _apply_shape_properties(no_prop, {"fill_color": "#CC3300"}) == []
        assert invoked == []

        line = _make_shape("com.sun.star.drawing.LineShape", complex_props=frozenset({"LineComplexColor"}))
        assert _apply_shape_properties(line, {"fill_color": "#0055AA"}) == []
        assert invoked == [
            (line, "setPropertyValue", ("LineComplexColor", ("any", "com.sun.star.util.XComplexColor", None)))
        ]

        invoked.clear()
        none_fill = _make_shape("com.sun.star.drawing.RectangleShape", complex_props=frozenset({"FillComplexColor"}))
        assert _apply_shape_properties(none_fill, {"fill_color": "none"}) == []
        assert invoked == []


def _prop_obj(props: set[str], *, text_box: bool = False) -> MagicMock:
    obj = MagicMock()
    info = MagicMock()
    info.hasPropertyByName.side_effect = lambda name: name in props
    obj.getPropertySetInfo.return_value = info
    obj.getPropertyValue.side_effect = lambda name: text_box if name == "TextBox" else None
    return obj


def _mock_writer_text_frame(*, text: str, para_props: set[str] | None = None) -> tuple[MagicMock, MagicMock | None]:
    """Mock Writer TextFrame with a property set, text, and optional top-level paragraph."""
    para = None
    frame = _prop_obj(set())
    frame.getShapeType.return_value = "FrameShape"
    frame.supportsService.side_effect = lambda name: name == "com.sun.star.text.TextFrame"
    frame.getPropertyValue.return_value = False
    frame.getString.return_value = text
    if para_props is not None:
        para = _prop_obj(para_props)
        para.supportsService.side_effect = lambda name: name == "com.sun.star.text.Paragraph"
        enum = MagicMock()
        enum.hasMoreElements.side_effect = [True, False]
        enum.nextElement.return_value = para
        frame.createEnumeration.return_value = enum
    return frame, para


def test_apply_shape_properties_text_color_clears_theme_on_shape_and_runs():
    shape = _prop_obj({"CharColor", "CharColorTheme"})
    cursor = _prop_obj({"CharColor", "CharColorTheme"})
    shape.getString.return_value = "Hello"
    shape.createTextCursor.return_value = cursor

    assert _apply_shape_properties(shape, {"text_color": "#0000FF"}) == []
    shape.setPropertyValue.assert_any_call("CharColor", 0x0000FF)
    shape.setPropertyValue.assert_any_call("CharColorTheme", -1)
    cursor.gotoStart.assert_called_once_with(False)
    cursor.gotoEnd.assert_called_once_with(True)
    cursor.setPropertyValue.assert_any_call("CharColor", 0x0000FF)
    cursor.setPropertyValue.assert_any_call("CharColorTheme", -1)

    # Empty shape: do not create a text cursor (preserves IsEmptyPresObj).
    empty_shape = _prop_obj({"CharColor", "CharColorTheme"})
    empty_shape.getString.return_value = ""
    assert _apply_shape_properties(empty_shape, {"text_color": "#0000FF"}) == []
    empty_shape.createTextCursor.assert_not_called()

    # Writer attached text box (TextBox=True): skip the run pass.
    textbox_shape = _prop_obj({"CharColor", "CharColorTheme"}, text_box=True)
    textbox_shape.getString.return_value = "Hello"
    assert _apply_shape_properties(textbox_shape, {"text_color": "#0000FF"}) == []
    textbox_shape.createTextCursor.assert_not_called()


def test_apply_shape_properties_text_frame_bold_skips_missing_char_weight():
    """A Writer TextFrame has no CharWeight; bold still applies on its paragraphs."""
    frame, para = _mock_writer_text_frame(text="Caption", para_props={"CharWeight"})
    assert para is not None

    assert _apply_shape_properties(frame, {"bold": True}) == []
    frame.setPropertyValue.assert_not_called()
    para.setPropertyValue.assert_any_call("CharWeight", 150.0)


def test_apply_shape_properties_text_frame_reports_failed_paragraph_format():
    """A character format that fails on a Writer TextFrame paragraph is reported."""
    frame, _para = _mock_writer_text_frame(text="Caption", para_props=set())

    assert _apply_shape_properties(frame, {"text_color": "#0000FF"}) == ["CharColor"]
    frame.setPropertyValue.assert_not_called()


def test_apply_shape_properties_empty_text_frame_reports_requested_format():
    """Bold on an empty Writer TextFrame is reported as not applied."""
    frame, _para = _mock_writer_text_frame(text="")

    assert _apply_shape_properties(frame, {"bold": True}) == ["CharWeight"]
    frame.setPropertyValue.assert_not_called()
    frame.createEnumeration.assert_not_called()


def _writer_text_frame_edit_execute(frame: MagicMock, **kwargs: Any) -> dict[str, Any]:
    """Run a recorded Writer text-frame edit against *frame*."""
    frame.Name = kwargs.pop("_frame_name", "F")
    frame.getText.return_value = MagicMock()
    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = frame
    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"
    doc.getPropertyValue.side_effect = lambda name: True if name == "RecordChanges" else None
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0
    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.has_redline_overlapping", return_value=True),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        return UpsertShape().execute(ctx, action="edit", **kwargs)


def test_text_frame_modifier_params_do_not_warn_untracked_on_text_edit():
    """gradient_angle and rotation_origin alone are not untracked text-frame changes."""
    frame, _para = _mock_writer_text_frame(text="Old text")
    for extra in (
        {"gradient": ["notacolor", "#0000FF"], "gradient_angle": 45},
        {"gradient_angle": 45},
        {"rotation_origin": "center"},
    ):
        out = _writer_text_frame_edit_execute(frame, name="F", text="T", **extra)
        assert out["status"] == "ok", out
        assert out.get("tracked") is True, out
        assert "are not tracked" not in str(out.get("warning") or ""), out


def test_text_frame_index_and_current_name_is_not_a_rename():
    """Sending index plus the frame's current name is identification, not a rename."""
    frame, _para = _mock_writer_text_frame(text="Old text")
    same = _writer_text_frame_edit_execute(frame, index=0, name="F", text="T")
    assert same["status"] == "ok", same
    assert same.get("tracked") is True, same
    assert "are not tracked" not in str(same.get("warning") or ""), same

    renamed = _writer_text_frame_edit_execute(frame, index=0, name="G", text="T")
    assert renamed["status"] == "ok", renamed
    assert renamed.get("tracked") is True, renamed
    assert "are not tracked" in str(renamed.get("warning") or ""), renamed


def test_clamp_shape_text_autogrow_disposal_propagates():
    shape = MagicMock()
    shape.setPropertyValue.side_effect = DisposedException("gone")
    with pytest.raises(DisposedException):
        _clamp_shape_text_autogrow(shape)


def test_writer_invalidate_disposal_propagates():
    doc = MagicMock()
    doc.supportsService.return_value = True
    doc.getCurrentController.side_effect = DisposedException("gone")
    with pytest.raises(DisposedException):
        _try_writer_invalidate_and_pump(doc)


def test_writer_anchor_disposal_propagates():
    shape = MagicMock()
    shape.setPropertyValue.side_effect = DisposedException("gone")
    with pytest.raises(DisposedException):
        _try_writer_anchor_shape_before_add(shape)


def test_draw_summary_nested_group_shapes():
    rect = MagicMock()
    rect.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    rect.Name = "Rect"
    rect.getPosition.return_value = _Pos(0, 0)
    rect.getSize.return_value = _Size(10, 10)
    rect.getString.return_value = "rect text"

    child = MagicMock()
    child.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    child.Name = "Child"
    child.getPosition.return_value = _Pos(10, 20)
    child.getSize.return_value = _Size(30, 40)
    child.getString.return_value = "child text"

    grandchild = MagicMock()
    grandchild.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    grandchild.Name = "Grandchild"
    grandchild.getPosition.return_value = _Pos(50, 60)
    grandchild.getSize.return_value = _Size(70, 80)
    grandchild.getString.return_value = "grandchild text"

    inner_group = MagicMock()
    inner_group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    inner_group.Name = "InnerGroup"
    inner_group.getPosition.return_value = _Pos(5, 5)
    inner_group.getSize.return_value = _Size(100, 100)
    inner_group.getCount.return_value = 1
    inner_group.getByIndex.side_effect = lambda i: grandchild if i == 0 else None

    outer_group = MagicMock()
    outer_group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    outer_group.Name = "OuterGroup"
    outer_group.getPosition.return_value = _Pos(0, 0)
    outer_group.getSize.return_value = _Size(200, 200)
    outer_group.getCount.return_value = 2
    outer_group.getByIndex.side_effect = lambda i: child if i == 0 else (inner_group if i == 1 else None)

    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: rect if i == 0 else (outer_group if i == 1 else None)

    ctx = MagicMock()
    ctx.doc = MagicMock()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = GetDrawSummary().execute(ctx, page=0)

    assert res["status"] == "ok"
    indices = [s["index"] for s in res["shapes"]]
    assert indices == [0, 1, "1.0", "1.1", "1.1.0"]


def test_upsert_shape_validate_dotted_index():
    tool = UpsertShape()
    ok, err = tool.validate({"action": "edit", "index": "2.0.1"})
    assert ok is True
    assert err is None

    ok_float, err_float = tool.validate({"action": "edit", "index": 2.5})
    assert ok_float is False
    assert err_float is not None


def test_upsert_shape_edit_nested_group_child():
    grandchild = MagicMock()
    grandchild.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    grandchild.getPosition.return_value = _Pos(0, 0)
    grandchild.getSize.return_value = _Size(10, 10)
    grandchild.Name = "star"

    inner_group = MagicMock()
    inner_group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    inner_group.getCount.return_value = 1
    inner_group.getByIndex.side_effect = lambda i: grandchild if i == 0 else None

    child = MagicMock()
    child.getShapeType.return_value = "com.sun.star.drawing.TextShape"

    outer_group = MagicMock()
    outer_group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    outer_group.getCount.return_value = 2
    outer_group.getByIndex.side_effect = lambda i: child if i == 0 else (inner_group if i == 1 else None)

    rect = MagicMock()
    rect.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"

    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: rect if i == 0 else (outer_group if i == 1 else None)

    ctx = MagicMock()
    ctx.doc = MagicMock()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        result = UpsertShape().execute(ctx, action="edit", index="1.1.0", text="star")

    assert result["status"] == "ok"
    assert result["index"] == "1.1.0"
    grandchild.setString.assert_called_once_with("star")


def test_delete_shape_group_child_and_page_shape():
    child = MagicMock()
    child.getShapeType.return_value = "com.sun.star.drawing.TextShape"

    outer_group = MagicMock()
    outer_group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    outer_group.getCount.return_value = 1
    outer_group.getByIndex.side_effect = lambda i: child if i == 0 else None

    rect = MagicMock()
    rect.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"

    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: rect if i == 0 else (outer_group if i == 1 else None)

    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService.return_value = False

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        # Delete of "1.0" calls group.remove(child) and not page.remove
        res_child = DeleteShape().execute(ctx, index="1.0")
        assert res_child["status"] == "ok"
        assert "warning" in res_child
        outer_group.remove.assert_called_once_with(child)
        page.remove.assert_not_called()

        # Delete of 0 calls page.remove(rect)
        res_page = DeleteShape().execute(ctx, index=0)
        assert res_page["status"] == "ok"
        assert "warning" not in res_page
        page.remove.assert_called_once_with(rect)


def test_shape_delete_by_name_and_index_wins():
    named = MagicMock()
    named.Name = "Target"
    named.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = named

    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService.return_value = False
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = DeleteShape().execute(ctx, index=0, name="Target")
    assert out["status"] == "ok"
    page.remove.assert_called_once_with(named)


def test_shape_delete_unknown_name_hint():
    page = MagicMock()
    page.getCount.return_value = 0

    ctx = MagicMock()
    ctx.doc = MagicMock()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes.page_shape_names", return_value=["Title", "Titl"]):
            out = DeleteShape().execute(ctx, name="Titel")
    assert out["status"] == "error"
    assert out["details"]["available"] == ["Title", "Titl"]
    assert "Titl" in out["details"]["similar"]


def test_shape_connect_group_align_distribute_by_name():
    left = MagicMock()
    left.Name = "Left"
    left.getPosition.return_value = MagicMock(X=0, Y=0)
    left.getSize.return_value = MagicMock(Width=100, Height=100)
    left.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    left.getPropertyValue.side_effect = lambda prop: 0 if prop == "RotateAngle" else MagicMock()
    right = MagicMock()
    right.Name = "Right"
    right.getPosition.return_value = MagicMock(X=500, Y=0)
    right.getSize.return_value = MagicMock(Width=100, Height=100)
    right.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    right.getPropertyValue.side_effect = lambda prop: 0 if prop == "RotateAngle" else MagicMock()

    page_shapes = [left, right]
    page = MagicMock()
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]

    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.ctx = MagicMock()
    ctx.active_page_index = 0

    conn_shape = MagicMock()
    conn_shape.Name = ""
    group_shape = MagicMock()
    group_shape.Name = ""
    group_shape.getCount.return_value = 2
    page.group.return_value = group_shape

    def _create_shape(*_args, **_kwargs):
        page_shapes.append(conn_shape)
        return conn_shape

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.create_shape",
        side_effect=_create_shape,
    ), patch("plugin.draw.shapes._apply_shape_properties", return_value=[]), patch(
        "plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        conn = ConnectShapes().execute(ctx, start="Left", end="Right")
        assert conn["status"] == "ok"
        assert conn["name"]

        page.group.reset_mock()
        group_out = GroupShapes().execute(ctx, indices=["Left", "Right"])
        assert group_out["status"] == "ok"
        assert group_out["name"]
        assert group_out["name"] != conn["name"]
        page.group.assert_called_once()

        align_out = AlignShapes().execute(ctx, indices=["Left", "Right"], alignment="left")
        assert align_out["status"] == "ok"
        assert align_out["indices"] == [0, 1]


def test_shape_group_nested_ref_does_not_group():
    child = MagicMock()
    child.Name = "Inner"
    child.getShapeType.return_value = "com.sun.star.drawing.TextShape"

    group = MagicMock()
    group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    group.getCount.return_value = 1
    group.getByIndex.return_value = child

    top = MagicMock()
    top.Name = "Top"
    top.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"

    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: top if i == 0 else group

    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.ctx = MagicMock()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = GroupShapes().execute(ctx, indices=["1.0", "Top"])
    assert out["status"] == "error"
    page.group.assert_not_called()


def _make_fresh_proxy_page() -> tuple[MagicMock, list[MagicMock]]:
    proxies: list[MagicMock] = []

    def _get_by_index(_idx: int) -> MagicMock:
        proxy = MagicMock()
        proxy.Name = "Left"
        proxy.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
        proxies.append(proxy)
        return proxy

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.side_effect = _get_by_index
    return page, proxies


@pytest.mark.parametrize("refs", [[0, 0], [0, "0"], [0, "Left"]])
def test_shape_group_rejects_duplicate_indices(refs: list[int | str]) -> None:
    page, _proxies = _make_fresh_proxy_page()
    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.ctx = MagicMock()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = GroupShapes().execute(ctx, indices=refs)
    assert out["status"] == "error"
    page.group.assert_not_called()


def test_shape_align_rejects_duplicate_indices() -> None:
    page, proxies = _make_fresh_proxy_page()
    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.ctx = MagicMock()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = AlignShapes().execute(ctx, indices=[0, "Left"], alignment="left")
    assert out["status"] == "error"
    assert all(p.setPosition.call_count == 0 for p in proxies)


def test_shape_group_null_group_raises() -> None:
    ctx, _doc, page, _shapes, _created = _make_name_test_env(["Left", "Right"])
    page.group.return_value = None
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(ToolExecutionError):
            GroupShapes().execute(ctx, indices=["Left", "Right"])


def test_apply_shape_properties_sets_fill_and_line_style_via_uno_enum() -> None:
    import uno

    shape = MagicMock()
    shape.FillStyle = True
    shape.LineStyle = True
    shape.LineWidth = True
    shape.getPropertyValue.side_effect = lambda name: uno.Enum("com.sun.star.drawing.LineStyle", "NONE") if name == "LineStyle" else MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"

    failed = _apply_shape_properties(
        shape,
        {"fill_style": "solid", "line_color": "#0000FF", "line_width": 50},
    )
    assert failed == []
    shape.setPropertyValue.assert_any_call("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", "SOLID"))
    shape.setPropertyValue.assert_any_call("LineStyle", uno.Enum("com.sun.star.drawing.LineStyle", "SOLID"))

    shape.setPropertyValue.reset_mock()
    failed = _apply_shape_properties(shape, {"fill_style": "transparent"})
    assert failed == []
    shape.setPropertyValue.assert_any_call("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", "NONE"))


def test_shape_upsert_negative_size_create_and_edit() -> None:
    rect = MagicMock()
    rect.Name = "Shape 1"
    rect.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    rect.getPosition.return_value = MagicMock(X=1000, Y=2000)
    rect.getSize.return_value = MagicMock(Width=500, Height=600)
    rect.getPropertyValue.return_value = [SimpleNamespace(Name="ViewBox", Value=object())]

    line = MagicMock()
    line.Name = "Shape 2"
    line.getShapeType.return_value = "com.sun.star.drawing.LineShape"
    line.getPosition.return_value = MagicMock(X=1000, Y=2000)
    line.getSize.return_value = MagicMock(Width=500, Height=0)

    page = MagicMock()
    page.getCount.return_value = 0
    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.side_effect = [rect, line]

    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        # Create rectangle with negative width and height: normalized to top-left + abs size.
        res_rect = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="rectangle",
            x=5000,
            y=3000,
            width=-2000,
            height=-1000,
        )
        assert res_rect["status"] == "ok"
        assert (rect.setPosition.call_args[0][0].X, rect.setPosition.call_args[0][0].Y) == (3000, 2000)
        assert (rect.setSize.call_args[0][0].Width, rect.setSize.call_args[0][0].Height) == (2000, 1000)

        # Create line with negative width: keeps start x=5000 and signed width=-2890 for direction.
        res_line = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="line",
            x=5000,
            y=3000,
            width=-2890,
            height=0,
        )
        assert res_line["status"] == "ok"
        assert (line.setPosition.call_args[0][0].X, line.setPosition.call_args[0][0].Y) == (5000, 3000)
        assert (line.setSize.call_args[0][0].Width, line.setSize.call_args[0][0].Height) == (-2890, 0)

        # Edit rectangle with only negative width (no x): shifts existing x=1000 by -400 -> 600.
        page.getCount.return_value = 2
        page.getByIndex.side_effect = lambda i: rect if i == 0 else line
        rect.setPosition.reset_mock()
        rect.setSize.reset_mock()
        res_edit = UpsertShape().execute(ctx, action="edit", index=0, width=-400, text="hi")
        assert res_edit["status"] == "ok"
        assert (rect.setPosition.call_args[0][0].X, rect.setPosition.call_args[0][0].Y) == (600, 2000)
        assert (rect.setSize.call_args[0][0].Width, rect.setSize.call_args[0][0].Height) == (400, 600)


def test_shape_upsert_arrowheads_create_and_edit() -> None:
    ok, _err = UpsertShape().validate(
        {
            "action": "create",
            "shape_type": "line",
            "x": 100,
            "y": 100,
            "width": 2000,
            "height": 0,
            "line_end": "arrow",
            "line_start": "none",
        }
    )
    assert ok is True

    bad_ok, bad_err = UpsertShape().validate(
        {
            "action": "create",
            "shape_type": "line",
            "x": 100,
            "y": 100,
            "width": 2000,
            "height": 0,
            "line_end": "invalid_marker",
        }
    )
    assert bad_ok is False
    assert bad_err is not None and "line_end" in bad_err

    line = MagicMock()
    line.Name = "Line 1"
    line.getShapeType.return_value = "com.sun.star.drawing.LineShape"
    line.getPosition.return_value = MagicMock(X=100, Y=100)
    line.getSize.return_value = MagicMock(Width=2000, Height=0)

    page = MagicMock()
    page.getCount.return_value = 0
    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.createInstance.return_value = line
    # The fakes have no property values to remember; undo is covered by the native tests.
    doc.getUndoManager.return_value.isLocked.return_value = True

    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        created = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="line",
            x=100,
            y=100,
            width=2000,
            height=0,
            line_end="arrow",
            line_start="none",
        )
        assert created["status"] == "ok"
        set_calls = [(c.args[0], c.args[1]) for c in line.setPropertyValue.call_args_list]
        assert ("LineStartName", "") in set_calls
        assert ("LineEndName", "Arrow") in set_calls
        assert any(prop == "LineEndWidth" and val >= 300 for prop, val in set_calls)
        assert any(prop == "LineEnd" for prop, _val in set_calls)

        page.getCount.return_value = 1
        page.getByIndex.return_value = line
        line.setPropertyValue.reset_mock()
        line.getPropertyValue.return_value = 200

        edited = UpsertShape().execute(
            ctx,
            action="edit",
            index=0,
            line_end="none",
            line_start="arrow",
        )
        assert edited["status"] == "ok"
        edit_calls = [(c.args[0], c.args[1]) for c in line.setPropertyValue.call_args_list]
        assert ("LineStartName", "Arrow") in edit_calls
        assert ("LineEndName", "") in edit_calls
        assert ("LineStartWidth", 600) in edit_calls

        no_line_props = MagicMock(spec=["Name", "getShapeType", "getPosition", "getSize", "setPosition", "setSize"])
        no_line_props.Name = "NoLine"
        no_line_props.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
        no_line_props.getPosition.return_value = MagicMock(X=100, Y=100)
        no_line_props.getSize.return_value = MagicMock(Width=1000, Height=500)
        page.getByIndex.return_value = no_line_props
        warned = UpsertShape().execute(ctx, action="edit", index=0, line_end="arrow")
        assert warned["status"] == "ok"
        assert any("line_end" in w for w in warned.get("warnings", []))


def test_shape_connect_prepare_keeps_arrowhead_params():
    from types import SimpleNamespace
    from plugin.framework.tool import prepare_tool_call

    prep = prepare_tool_call(
        ConnectShapes(),
        SimpleNamespace(doc_type="draw"),
        "shape_connect",
        {"start": 0, "end": 1, "line_end": "arrow"},
    )
    assert prep.error is None
    assert prep.kwargs["line_end"] == "arrow"
    assert not prep.ignored


def _box(x: int, y: int = 0) -> MagicMock:
    box = MagicMock()
    rect = SimpleNamespace(X=x, Y=y, Width=4000, Height=2000)
    box.getPropertyValue.side_effect = lambda prop: rect if prop == "BoundRect" else (_ for _ in ()).throw(KeyError(prop))
    return box


_NO_NODE_DIST = {"EdgeNode1HorzDist": 0, "EdgeNode1VertDist": 0, "EdgeNode2HorzDist": 0, "EdgeNode2VertDist": 0}
_SHRUNK_HORZ_DIST = {"EdgeNode1HorzDist": 266, "EdgeNode2HorzDist": 266}


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"start_side": "bottom", "end_side": "top"}, {"StartGluePointIndex": 2, "EndGluePointIndex": 0, **_NO_NODE_DIST}),
        ({"start_side": "right", "end_side": "left"}, {"StartGluePointIndex": 1, "EndGluePointIndex": 3, **_NO_NODE_DIST}),
        ({"start_side": "bottom", "end_side": "bottom"}, {"StartGluePointIndex": 2, "EndGluePointIndex": 2}),
        ({"start_side": "right"}, {"StartGluePointIndex": 1, **_SHRUNK_HORZ_DIST}),
        ({"end_side": "left"}, {"EndGluePointIndex": 3, **_SHRUNK_HORZ_DIST}),
        ({"LineStyle": "DASH"}, {"LineStyle": "DASH", "LineDash": 200, **_SHRUNK_HORZ_DIST}),
        ({"LineStyle": "SOLID"}, {"LineStyle": "SOLID", **_SHRUNK_HORZ_DIST}),
        ({}, _SHRUNK_HORZ_DIST),
    ],
)
def test_shape_connect_glue_sides_and_line_style(extra, expected):
    ends = [_box(0), _box(4800)]
    conn = MagicMock()
    conn.getPropertyValue.return_value = 500
    page = MagicMock()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.create_shape", return_value=conn
    ), patch("plugin.draw.shapes._apply_shape_properties", return_value=[]), patch(
        "plugin.draw.shapes._lookup_ref", side_effect=[(0, ends[0], page, None), (1, ends[1], page, None)]
    ), patch("plugin.draw.shapes.ensure_shape_name", return_value="C"), patch(
        "uno.Enum", side_effect=lambda _name, member: member
    ), patch("uno.createUnoStruct", side_effect=lambda _name, **kw: SimpleNamespace(**kw)):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        doc = MagicMock()
        doc.supportsService.return_value = False
        res = ConnectShapes().execute(MagicMock(doc=doc), start=0, end=1, **extra)

    assert res["status"] == "ok"
    calls = [c.args for c in conn.setPropertyValue.call_args_list]
    names = [name for name, _value in calls]
    written = {name: value for name, value in calls if name not in ("StartShape", "EndShape")}
    if "LineDash" in written:
        written["LineDash"] = written["LineDash"].DashLen
    assert written == expected
    # Binding a shape resets its glue point, so every side must be written after both ends.
    for glue_prop in ("StartGluePointIndex", "EndGluePointIndex"):
        if glue_prop in names:
            assert names.index(glue_prop) > names.index("EndShape")


@pytest.mark.parametrize(
    ("x", "y", "expected"),
    [
        (4800, 0, {"EdgeNode1HorzDist": 266, "EdgeNode2HorzDist": 266}),
        (-4800, 0, {"EdgeNode1HorzDist": 266, "EdgeNode2HorzDist": 266}),
        (0, 2800, {"EdgeNode1VertDist": 266, "EdgeNode2VertDist": 266}),
        (0, -2800, {"EdgeNode1VertDist": 266, "EdgeNode2VertDist": 266}),
        (5600, 0, {}),
        (4000, 0, {}),
        (1000, 0, {}),
    ],
)
def test_shrink_node_distance_only_across_a_narrow_gap(x, y, expected):
    conn = MagicMock()
    conn.getPropertyValue.return_value = 500
    _shrink_node_distance(conn, _box(0), _box(x, y))
    written = dict(call.args for call in conn.setPropertyValue.call_args_list)
    assert written == expected


def test_shrink_node_distance_falls_back_to_frame_rect_when_bound_rect_is_empty():
    def _locked_box(x: int) -> MagicMock:
        box = MagicMock()
        empty = SimpleNamespace(X=0, Y=0, Width=0, Height=0)
        frame = SimpleNamespace(X=x, Y=0, Width=4000, Height=2000)
        box.getPropertyValue.side_effect = lambda prop: empty if prop == "BoundRect" else frame if prop == "FrameRect" else (_ for _ in ()).throw(KeyError(prop))
        return box

    conn = MagicMock()
    conn.getPropertyValue.return_value = 500
    _shrink_node_distance(conn, _locked_box(0), _locked_box(4800))
    assert dict(call.args for call in conn.setPropertyValue.call_args_list) == _SHRUNK_HORZ_DIST


def test_apply_shape_properties_zero_black_and_empty_omitted():
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    with patch("plugin.draw.shapes.apply_character_properties", return_value={}) as mock_char:
        failed = _apply_shape_properties(shape, {"fill_color": 0, "line_color": 0, "text_color": 0})
    assert failed == []
    set_calls = [(c.args[0], c.args[1]) for c in shape.setPropertyValue.call_args_list]
    assert ("FillColor", 0) in set_calls
    assert ("LineColor", 0) in set_calls
    assert mock_char.call_args.kwargs["color"] == 0

    shape.setPropertyValue.reset_mock()
    with patch("plugin.draw.shapes.apply_character_properties", return_value={}) as mock_char:
        failed_empty = _apply_shape_properties(shape, {"fill_color": "", "line_color": "", "text_color": ""})
    assert failed_empty == []
    shape.setPropertyValue.assert_not_called()
    mock_char.assert_not_called()


def test_shape_group_rejects_frame_shape_member():
    frame = MagicMock()
    frame.getShapeType.return_value = "FrameShape"
    rect = MagicMock()
    rect.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shapes = [frame, rect]
    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: shapes[i]
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.ctx.ServiceManager.createInstanceWithContext.return_value = MagicMock()

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = GroupShapes().execute(ctx, indices=[0, 1])

    assert out["status"] == "error"
    assert out["code"] == "INVALID_PARAM"
    assert out["details"]["parameter"] == "indices"
    page.group.assert_not_called()


def test_shape_group_partial_count_adds_warning():
    s0 = MagicMock()
    s0.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    s1 = MagicMock()
    s1.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shapes = [s0, s1]
    for shape in shapes:
        shape.getPropertyValue.return_value = False  # not a Writer text box
    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: shapes[i]
    group = MagicMock()
    group.Name = "Group1"
    group.getPropertyValue.return_value = 0
    group.getCount.return_value = 1
    page.group.return_value = group
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.ctx.ServiceManager.createInstanceWithContext.return_value = MagicMock()

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = GroupShapes().execute(ctx, indices=[0, 1])

    assert out["status"] == "ok"
    assert out["message"] == "Grouped 1 shapes."
    assert any("Only 1 of 2 shapes were grouped" in w for w in out["warnings"])


def test_shape_upsert_edit_refuses_x_on_as_character_page_shape():
    from types import SimpleNamespace

    shape = MagicMock()
    shape.Name = "InlineBox"
    shape.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    shape.getPosition.return_value = SimpleNamespace(X=100, Y=200)
    shape.getSize.return_value = SimpleNamespace(Width=500, Height=600)
    shape.getPropertyValue.side_effect = lambda k: 0 if k == "RotateAngle" else None
    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = shape
    ctx = MagicMock()
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.shape_is_as_character", return_value=True
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(ctx, action="edit", index=0, x=3000, text="nope")

        assert out["status"] == "error"
        assert out["code"] == "INVALID_PARAM"
        assert out["details"]["parameter"] == "x"
        shape.setPosition.assert_not_called()
        shape.setSize.assert_not_called()
        shape.setString.assert_not_called()

        out_neg_w = UpsertShape().execute(ctx, action="edit", index=0, width=-400, text="nope")
        assert out_neg_w["status"] == "error"
        assert out_neg_w["code"] == "INVALID_PARAM"
        assert out_neg_w["details"]["parameter"] == "width"
        shape.setPosition.assert_not_called()
        shape.setSize.assert_not_called()
        shape.setString.assert_not_called()

        out_both = UpsertShape().execute(ctx, action="edit", index=0, x=3000, width=-400)
        assert out_both["status"] == "error"
        assert out_both["code"] == "INVALID_PARAM"
        assert out_both["details"]["parameter"] == "x"
        shape.setPosition.assert_not_called()
        shape.setSize.assert_not_called()


def test_shape_upsert_edit_refuses_non_center_rotation_origin_on_as_character_page_shape():
    from types import SimpleNamespace

    shape = MagicMock()
    shape.Name = "InlineBox"
    shape.getShapeType.return_value = "com.sun.star.drawing.PolyPolygonShape"
    shape.getPosition.return_value = SimpleNamespace(X=0, Y=200)
    shape.getSize.return_value = SimpleNamespace(Width=500, Height=600)
    shape.getPropertyValue.side_effect = lambda k: 0 if k == "RotateAngle" else None
    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = shape
    ctx = MagicMock()
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch(
        "plugin.draw.shapes.shape_is_as_character", return_value=True
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(
            ctx,
            action="edit",
            index=0,
            points=[[0, 0], [100, 0], [100, 100]],
            rotation_angle=45,
            rotation_origin="top_left",
        )

        assert out["status"] == "error"
        assert out["code"] == "INVALID_PARAM"
        assert out["details"]["parameter"] == "rotation_origin"
        shape.setPosition.assert_not_called()
        poly_calls = [c for c in shape.setPropertyValue.call_args_list if c.args and c.args[0] == "PolyPolygon"]
        assert poly_calls == []


def test_shape_upsert_edit_refuses_non_center_rotation_origin_when_unflipping():
    from types import SimpleNamespace

    shape = MagicMock()
    shape.Name = "FlippedBox"
    shape.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    shape.getPosition.return_value = SimpleNamespace(X=100, Y=200)
    shape.getSize.return_value = SimpleNamespace(Width=500, Height=600)
    shape.getPropertyValue.side_effect = lambda k: (
        [SimpleNamespace(Name="MirroredX", Value=True)] if k == "CustomShapeGeometry" else (0 if k == "RotateAngle" else None)
    )
    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = shape
    ctx = MagicMock()
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = UpsertShape().execute(
            ctx,
            action="edit",
            index=0,
            flip_h=False,
            rotation_angle=30,
            rotation_origin="top_left",
        )

        assert out["status"] == "error"
        assert out["code"] == "INVALID_PARAM"
        assert out["details"]["parameter"] == "rotation_origin"
        shape.setPropertyValue.assert_not_called()


def test_apply_rotation_records_failure_when_position_unreadable():
    from plugin.draw.shapes import _apply_rotation

    shape = MagicMock()
    shape.RotateAngle = 0
    shape.getPosition.return_value = None
    shape.getSize.return_value = None
    failed: list[str] = []
    _apply_rotation(shape, {"rotation_angle": 45, "rotation_origin": "top_left"}, failed)
    assert failed == ["rotation_angle"]
    shape.setPropertyValue.assert_not_called()


def test_shift_compensates_large_position_offset():
    from types import SimpleNamespace

    from plugin.draw.shapes import _shift

    def _make_shape(offset: tuple[int, int]):
        logic = [4268, 6634]
        calls: list[tuple[int, int]] = []
        shape = MagicMock()
        shape.getPosition.side_effect = lambda: SimpleNamespace(X=logic[0] + offset[0], Y=logic[1] + offset[1])

        def _set_pos(pt):
            calls.append((pt.X, pt.Y))
            logic[0], logic[1] = pt.X, pt.Y

        shape.setPosition.side_effect = _set_pos
        return shape, calls

    shape, calls = _make_shape((1500, -2500))
    _shift(shape, 0, 0)
    assert calls == []

    before = shape.getPosition()
    _shift(shape, 300, -400)
    after = shape.getPosition()
    assert (after.X - before.X, after.Y - before.Y) == (300, -400)
    assert len(calls) == 2

    # Misses within one twip (0 or 1 unit) do not trigger a second write.
    for small_offset in ((0, 0), (1, -1)):
        shape, calls = _make_shape(small_offset)
        _shift(shape, 50, 60)
        assert len(calls) == 1


def test_shape_align_and_distribute_refuse_inline_page_shapes():
    from types import SimpleNamespace

    shapes = []
    for i, (x, y) in enumerate([(0, 100), (3000, 700), (6000, 900)]):
        s = MagicMock()
        s.Name = f"S{i}"
        s.getPosition.return_value = SimpleNamespace(X=x, Y=y)
        s.setPosition.side_effect = lambda pt, shape=s: setattr(shape.getPosition, "return_value", SimpleNamespace(X=pt.X, Y=pt.Y))
        s.getSize.return_value = SimpleNamespace(Width=1000, Height=1000)
        s.getPropertyValue.side_effect = lambda prop: 0 if prop == "RotateAngle" else None
        shapes.append(s)

    page = MagicMock()
    page.getCount.return_value = len(shapes)
    page.getByIndex.side_effect = lambda i: shapes[i]
    ctx = MagicMock()
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.shape_is_as_character", side_effect=lambda s: s is shapes[1]),
        patch("plugin.draw.shapes._outside_page", return_value=False),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)

        for alignment in ("left", "center_horizontal", "right"):
            res = AlignShapes().execute(ctx, indices=[0, 1, 2], alignment=alignment)
            assert res["status"] == "error"
            assert res["code"] == "INVALID_PARAM"
            assert res["details"]["parameter"] == "indices"
            for s in shapes:
                s.setPosition.assert_not_called()

        res_dist_h = DistributeShapes().execute(ctx, indices=[0, 1, 2], axis="horizontal")
        assert res_dist_h["status"] == "error"
        assert res_dist_h["code"] == "INVALID_PARAM"
        assert res_dist_h["details"]["parameter"] == "indices"
        for s in shapes:
            s.setPosition.assert_not_called()

        res_top = AlignShapes().execute(ctx, indices=[0, 1, 2], alignment="top")
        assert res_top["status"] == "ok"
        shapes[0].setPosition.assert_not_called()
        assert shapes[1].setPosition.call_args.args[0].Y == 100
        assert shapes[2].setPosition.call_args.args[0].Y == 100

        for s, (x, y) in zip(shapes, [(0, 100), (3000, 700), (6000, 900)]):
            s.setPosition.reset_mock()
            s.getPosition.return_value = SimpleNamespace(X=x, Y=y)

        res_dist_v = DistributeShapes().execute(ctx, indices=[0, 1, 2], axis="vertical")
        assert res_dist_v["status"] == "ok"
        shapes[0].setPosition.assert_not_called()
        assert shapes[1].setPosition.call_args.args[0].Y == 500
        shapes[2].setPosition.assert_not_called()


def test_delete_shape_grouped_text_boxes_failed_rollback_reports_rollback_failed():
    from plugin.tests.testing_utils import FakeUndoManager

    fake_undo = FakeUndoManager(undo_error=RuntimeError("undo broke"))
    doc = MagicMock()
    doc.supportsService.return_value = True
    doc.getUndoManager.return_value = fake_undo
    ctx = MagicMock()
    ctx.doc = doc

    shape = MagicMock()
    shape.supportsService.return_value = False
    frame = MagicMock()
    parent = MagicMock()

    def _remove(_item):
        fake_undo.record()
        raise RuntimeError("remove boom")

    parent.remove.side_effect = _remove

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes._lookup_ref", return_value=(0, shape, parent, None)),
        patch("plugin.draw.shapes.shape_text_boxes", return_value=[("0.0", shape, frame)]),
        patch("plugin.draw.shapes.is_group", return_value=True),
    ):
        bridge_cls.return_value.resolve_page.return_value = (MagicMock(), 0)
        res = DeleteShape().execute(ctx, index=0)

    assert res["status"] == "error"
    assert res["code"] == "ROLLBACK_FAILED"
    assert "remove boom" in res["message"]
    assert "undo broke" in res["message"]


def test_upsert_shape_validate_new_parameters():
    tool = UpsertShape()

    ok, _ = tool.validate({"action": "create", "shape_type": "polygon", "points": [[0, 0], [100, 0], [50, 100]], "x": 0, "y": 0, "width": 100, "height": 100})
    assert not ok

    ok, _ = tool.validate({"action": "create", "shape_type": "polygon"})
    assert not ok

    ok, _ = tool.validate({"action": "create", "shape_type": "polygon", "points": [[0, 0], [100, 0]]})
    assert not ok

    ok, _ = tool.validate({"action": "create", "shape_type": "polygon", "closed": False, "points": [[0, 0], [100, 0]]})
    assert ok

    ok, _ = tool.validate({"action": "edit", "index": 0, "origin": "page"})
    assert not ok

    ok, _ = tool.validate({"action": "edit", "index": 0, "closed": True})
    assert not ok

    ok, _ = tool.validate({"action": "edit", "index": 0, "z": -1})
    assert not ok

    ok, _ = tool.validate({"action": "edit", "index": 0, "z": "middle"})
    assert not ok

    ok, _ = tool.validate({"action": "edit", "index": 0, "transparency": 150})
    assert not ok

    ok, _ = tool.validate({"action": "edit", "index": 0, "gradient_angle": 45})
    assert not ok

    ok, _ = tool.validate({"action": "edit", "index": 0, "gradient": ["red", "blue"], "fill_style": "none"})
    assert not ok


def test_page_get_info_empty_printable_returns_invalid_param():
    from plugin.draw.shapes import PageGetInfo

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0
    page = MagicMock()
    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch(
            "plugin.draw.shapes.page_box",
            return_value={
                "landscape": False,
                "paper": {"width": 10000, "height": 10000},
                "margins": {"left": 6000, "right": 6000, "top": 2000, "bottom": 2000},
            },
        ),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = PageGetInfo().execute(ctx, fit_width=16, fit_height=9)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"


def test_upsert_many_error_clauses_match_created_and_edited():
    from plugin.draw.shapes import UpsertShapesMany

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0
    page = MagicMock()
    page.getByIndex.return_value = MagicMock()

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes.remove_shapes"),
        patch(
            "plugin.draw.shapes._execute_upsert_shape",
            side_effect=[
                {"status": "ok", "action": "create", "index": 0, "name": "S1"},
                make_tool_error("bad", code="INVALID_PARAM"),
            ],
        ),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res_create_fail = UpsertShapesMany().execute(
            ctx,
            shapes=[
                {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 100, "height": 100},
                {"action": "create", "shape_type": "octogon", "x": 0, "y": 0, "width": 100, "height": 100},
            ],
        )
    assert "shapes created in this batch were removed" in res_create_fail["message"]
    assert "earlier edits remain" not in res_create_fail["message"]

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes.remove_shapes"),
        patch(
            "plugin.draw.shapes._execute_upsert_shape",
            side_effect=[
                {"status": "ok", "action": "edit", "index": 0, "name": "S1"},
                make_tool_error("bad", code="INVALID_PARAM"),
            ],
        ),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res_edit_fail = UpsertShapesMany().execute(
            ctx,
            shapes=[
                {"action": "edit", "index": 0, "text": "ok"},
                {"action": "edit", "index": 1, "text": "fail"},
            ],
        )
    assert "earlier edits remain" in res_edit_fail["message"]
    assert "shapes created in this batch were removed" not in res_edit_fail["message"]
    assert "bad" in res_edit_fail["message"]
    assert res_edit_fail["details"]["item"] == 1
    assert res_edit_fail["details"]["applied_edits"] == ["S1"]
    assert "details" not in res_edit_fail["details"]


def test_upsert_many_excludes_created_shape_edit_by_name_from_applied_edits():
    from plugin.draw.shapes import UpsertShapesMany

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0
    created_shape = MagicMock(Name="MA")
    page = MagicMock()
    page.getByIndex.return_value = created_shape

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo") as undo_cls,
        patch("plugin.draw.shapes.remove_shapes") as remove_mock,
        patch("plugin.draw.shapes.find_shape_on_page", return_value=(0, created_shape, page, None)),
        patch(
            "plugin.draw.shapes._execute_upsert_shape",
            side_effect=[
                {"status": "ok", "action": "create", "index": 0, "name": "MA"},
                {"status": "ok", "action": "edit", "index": 0, "name": "MA"},
                make_tool_error("bad", code="INVALID_PARAM"),
            ],
        ),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShapesMany().execute(
            ctx,
            shapes=[
                {"action": "create", "shape_type": "rectangle", "name": "MA", "x": 0, "y": 0, "width": 100, "height": 100},
                {"action": "edit", "name": "MA", "text": "edited"},
                {"action": "create", "shape_type": "octogon", "x": 0, "y": 0, "width": 100, "height": 100},
            ],
        )
    assert res["details"]["applied_edits"] == []
    assert "shapes created in this batch were removed" in res["message"]
    assert "earlier edits remain" not in res["message"]
    remove_mock.assert_called_once()
    undo_cls.return_value.rollback_if_top.assert_called_once()


def test_upsert_many_excludes_created_shape_rename_by_index_and_removes_new_name():
    from plugin.draw.shapes import UpsertShapesMany

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0
    detached_created = MagicMock(Name="MB")
    detached_created.getPropertyValue.return_value = None
    fresh_renamed = MagicMock(Name="MB")
    page = MagicMock()
    page.getByIndex.return_value = detached_created

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo") as undo_cls,
        patch("plugin.draw.shapes.remove_shapes") as remove_mock,
        patch(
            "plugin.draw.shapes.find_shape_on_page",
            side_effect=[(0, detached_created, page, None), (0, fresh_renamed, page, None)],
        ) as find_mock,
        patch(
            "plugin.draw.shapes._execute_upsert_shape",
            side_effect=[
                {"status": "ok", "action": "create", "index": 0, "name": "MA"},
                {"status": "ok", "action": "edit", "index": 0, "name": "MB"},
                make_tool_error("bad", code="INVALID_PARAM"),
            ],
        ),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res_renamed = UpsertShapesMany().execute(
            ctx,
            shapes=[
                {"action": "create", "shape_type": "rectangle", "name": "MA", "x": 0, "y": 0, "width": 100, "height": 100},
                {"action": "edit", "index": 0, "name": "MB"},
                {"action": "create", "shape_type": "octogon", "x": 0, "y": 0, "width": 100, "height": 100},
            ],
        )
    assert res_renamed["details"]["applied_edits"] == []
    assert "earlier edits remain" not in res_renamed["message"]
    undo_cls.return_value.rollback_if_top.assert_called_once()
    find_mock.assert_any_call(page, name="MB")
    assert remove_mock.call_args.args[1] == [fresh_renamed]


def test_upsert_many_keeps_preexisting_edit_in_applied_edits_beside_created_shape():
    from plugin.draw.shapes import UpsertShapesMany

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0
    created_shape = MagicMock(Name="MA")
    existing_shape = MagicMock(Name="OLD")
    page = MagicMock()
    page.getByIndex.return_value = created_shape

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo") as undo_cls,
        patch("plugin.draw.shapes.find_shape_on_page", side_effect=[(1, created_shape, page, None), (0, existing_shape, page, None)]),
        patch("plugin.draw.shapes.remove_shapes"),
        patch(
            "plugin.draw.shapes._execute_upsert_shape",
            side_effect=[
                {"status": "ok", "action": "create", "index": 1, "name": "MA"},
                {"status": "ok", "action": "edit", "index": 1, "name": "MA"},
                {"status": "ok", "action": "edit", "index": 0, "name": "OLD"},
                make_tool_error("bad", code="INVALID_PARAM"),
            ],
        ),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res_mixed = UpsertShapesMany().execute(
            ctx,
            shapes=[
                {"action": "create", "shape_type": "rectangle", "name": "MA", "x": 0, "y": 0, "width": 100, "height": 100},
                {"action": "edit", "name": "MA", "text": "edited"},
                {"action": "edit", "name": "OLD", "text": "kept"},
                {"action": "create", "shape_type": "octogon", "x": 0, "y": 0, "width": 100, "height": 100},
            ],
        )
    assert res_mixed["details"]["applied_edits"] == ["OLD"]
    assert "shapes created in this batch were removed" in res_mixed["message"]
    assert "earlier edits remain" in res_mixed["message"]
    undo_cls.return_value.rollback_if_top.assert_not_called()


def test_upsert_many_validate():
    from plugin.draw.shapes import UpsertShapesMany

    tool = UpsertShapesMany()
    ok, _ = tool.validate({"shapes": [{"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 100, "height": 100, "page": 0}]})
    assert not ok

    ok, err = tool.validate({"shapes": [{"action": "create", "shape_type": "polygon"}]})
    assert not ok
    assert "Item 0:" in (err or "")

    ok, _ = tool.validate({"shapes": [{"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 100, "height": 100}]})
    assert ok


def test_upsert_many_item_schema_matches_upsert_minus_page():
    assert UpsertShape.parameters is not None
    assert UpsertShapesMany.parameters is not None
    items_schema = UpsertShapesMany.parameters["properties"]["shapes"]["items"]
    src_props = UpsertShape.parameters["properties"]
    assert "page" in src_props
    assert "page" not in items_schema["properties"]
    assert set(items_schema["properties"]) == set(src_props) - {"page"}
    assert all("description" not in prop for prop in items_schema["properties"].values())
    assert all(
        items_schema["properties"][k] == {pk: pv for pk, pv in src_props[k].items() if pk != "description"}
        for k in items_schema["properties"]
    )
    assert all("description" in prop for prop in src_props.values())
    assert items_schema["type"] == "object"
    assert items_schema["required"] == ["action"]
    assert "additionalProperties" not in items_schema
    assert UpsertShapesMany.description
    assert UpsertShapesMany.parameters["properties"]["shapes"]["description"]


def test_upsert_many_prepare_tool_call_coerces_items_and_drops_optional_nulls():
    tool = UpsertShapesMany()
    ctx = SimpleNamespace(doc_type="draw", caller="chat")
    prepared = prepare_tool_call(
        tool,
        ctx,
        "shape_upsert_many",
        {
            "shapes": [
                {
                    "action": "create",
                    "shape_type": "rectangle",
                    "x": "100",
                    "y": 0,
                    "width": 10,
                    "height": 10,
                    "text": None,
                }
            ]
        },
    )
    assert prepared.error is None
    item = prepared.kwargs["shapes"][0]
    assert item["x"] == 100
    assert type(item["x"]) is int
    assert "text" not in item


def test_apply_shape_properties_line_style_gradient_transparency_and_flip():
    from plugin.draw.shapes import _apply_shape_properties

    class _FakeShape:
        FillStyle = None
        FillGradient = None
        FillTransparence = None
        LineStyle = None
        LineColor = None
        LineWidth = None
        LineTransparence = None

        def __init__(self, shape_type: str = "com.sun.star.drawing.RectangleShape") -> None:
            self._type = shape_type
            self.props: dict[str, object] = {}

        def getShapeType(self) -> str:
            return self._type

        def setPropertyValue(self, name: str, value: object) -> None:
            self.props[name] = value

    shape = _FakeShape()
    with (
        patch("uno.Enum", side_effect=lambda _name, member: SimpleNamespace(value=member)),
        patch("uno.createUnoStruct", side_effect=lambda _name, **kw: SimpleNamespace(**kw)),
    ):
        failed = _apply_shape_properties(
            shape,
            {
                "line_color": "red",
                "line_width": 100,
                "line_style": "none",
                "gradient": ["red", "green", "blue"],
                "gradient_angle": 90,
                "transparency": 40,
                "line_transparency": 70,
                "flip_h": True,
            },
        )
    assert "flip_h" in failed
    assert shape.props["LineStyle"].value == "NONE"
    assert shape.props["LineWidth"] == 100
    assert shape.props["FillStyle"].value == "GRADIENT"
    grad = shape.props["FillGradient"]
    assert grad.Angle == 900
    assert len(grad.ColorStops) == 3
    assert shape.props["FillTransparence"] == 40
    assert shape.props["LineTransparence"] == 70


def test_write_points_draw_writes_points_without_shift():
    from plugin.draw.shapes import _write_points

    draw_doc = MagicMock()
    draw_doc.supportsService.return_value = False
    draw_shape = MagicMock()
    written: list[list[tuple[int, int]]] = []

    def _fake_invoke(_shape, _method, args):
        prop, val = args
        assert prop == "PolyPolygon"
        written.append([(pt.X, pt.Y) for pt in val[0]])

    with (
        patch("plugin.draw.undo_helpers.uno.invoke", side_effect=_fake_invoke),
        patch("plugin.draw.undo_helpers.uno_any", side_effect=lambda _t, v: v),
        patch("plugin.draw.shapes.Point", side_effect=lambda x, y: SimpleNamespace(X=x, Y=y)),
    ):
        _write_points(draw_shape, [[1000, 2500], [5000, 2500], [3000, 5000]], doc=draw_doc)

    draw_shape.setPosition.assert_not_called()
    assert written == [[(1000, 2500), (5000, 2500), (3000, 5000)]]


def test_write_points_writer_flushes_layout_before_reading_frame_rect():
    from plugin.draw.shapes import _write_points

    state = {
        "pos": SimpleNamespace(X=3136, Y=2499),
        "frame": SimpleNamespace(X=5637, Y=5001),
        "dirty": False,
    }
    ctrl = MagicMock()

    def _get_ctrl_prop(name):
        assert name == "PageCount"
        if state["dirty"]:
            state["frame"] = SimpleNamespace(X=2501 + state["pos"].X, Y=2501 + state["pos"].Y)
            state["dirty"] = False
        return 1

    ctrl.getPropertyValue.side_effect = _get_ctrl_prop

    writer_doc = MagicMock()
    writer_doc.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"
    writer_doc.hasControllersLocked.return_value = False
    writer_doc.getCurrentController.return_value = ctrl

    writer_shape = MagicMock()
    writer_shape.getPosition.side_effect = lambda: state["pos"]

    def _set_pos(pt):
        state["pos"] = pt
        state["dirty"] = True

    writer_shape.setPosition.side_effect = _set_pos
    writer_shape.getPropertyValue.side_effect = (
        lambda name: SimpleNamespace(X=501, Y=501) if name == "AnchorPosition" else state["frame"]
    )
    written: list[list[tuple[int, int]]] = []

    def _fake_invoke(_shape, _method, args):
        prop, val = args
        assert prop == "PolyPolygon"
        written.append([(pt.X, pt.Y) for pt in val[0]])

    with (
        patch("plugin.draw.undo_helpers.uno.invoke", side_effect=_fake_invoke),
        patch("plugin.draw.undo_helpers.uno_any", side_effect=lambda _t, v: v),
        patch("plugin.draw.shapes.Point", side_effect=lambda x, y: SimpleNamespace(X=x, Y=y)),
    ):
        _write_points(writer_shape, [[3137, 2500], [5000, 2500], [3137, 2917]], doc=writer_doc)

    assert written == [[(5638, 5001), (7501, 5001), (5638, 5418)]]


def test_get_summary_match_fields_and_shape_count():
    from plugin.draw.shapes import ShapeCount

    def _make_shape(
        name: str,
        x: int = 10,
        shape_type: str = "com.sun.star.drawing.RectangleShape",
        text: str = "",
    ):
        s = MagicMock()
        s.Name = name
        s.getShapeType.return_value = shape_type
        s.getPosition.return_value = MagicMock(X=x, Y=20)
        s.getSize.return_value = MagicMock(Width=100, Height=50)
        s.getString.return_value = text
        s.getPropertyValue.side_effect = KeyError("no prop")
        return s

    s0 = _make_shape("sky_1", 10, text="horizon")
    s1 = _make_shape("ground_1", 20, shape_type="com.sun.star.drawing.PolyPolygonShape", text="")
    s2 = _make_shape("peak_1", 30, shape_type="com.sun.star.drawing.PolyPolygonShape", text="peak")
    child = _make_shape("child_1", 40, shape_type="com.sun.star.drawing.PolyLineShape", text="")
    grp = _make_shape("group_1", 50, shape_type="com.sun.star.drawing.GroupShape", text="")
    grp.getCount.return_value = 1
    grp.getByIndex.side_effect = lambda i: [child][i]

    top_shapes = [s0, s1, s2, grp]
    page = MagicMock()
    page.getCount.return_value = len(top_shapes)
    page.getByIndex.side_effect = lambda i: top_shapes[i]

    doc = MagicMock()
    doc.supportsService.return_value = False
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = GetDrawSummary().execute(ctx, match="sky_*", fields=["name"])
        assert res["shapes"] == [{"index": 0, "name": "sky_1"}]

        full = GetDrawSummary().execute(ctx)
        by_name = {row["name"]: row for row in full["shapes"]}
        assert by_name["sky_1"]["text"] == "horizon"
        assert "text" not in by_name["ground_1"]
        assert by_name["peak_1"]["text"] == "peak"
        assert "text" not in by_name["child_1"]
        assert by_name["child_1"]["index"] == "3.0"

        top_only = GetDrawSummary().execute(ctx, top_level_only=True)
        assert [row["index"] for row in top_only["shapes"]] == [0, 1, 2, 3]
        assert "child_1" not in {row["name"] for row in top_only["shapes"]}

        assert ShapeCount().execute(ctx)["count"] == 4
        assert ShapeCount().execute(ctx, match="sky_*")["count"] == 1


def test_has_ancestor_address():
    from plugin.draw.shapes import _has_ancestor_address

    assert _has_ancestor_address("2.0.1", {2}) is True
    assert _has_ancestor_address("2.0.1", {"2.0"}) is True
    assert _has_ancestor_address("2.0.1", {"2.1"}) is False
    assert _has_ancestor_address(2, {2, "2.0"}) is False


def test_live_shape_refetches_detached_proxy():
    from plugin.draw.shapes import _live_shape

    page = MagicMock()
    attached = MagicMock()
    attached.getPropertyValue.return_value = 0
    assert _live_shape(page, attached, "S1") is attached

    detached = MagicMock()
    detached.getPropertyValue.return_value = None
    fresh = MagicMock()
    fresh.Name = "S1"
    with patch("plugin.draw.shapes.find_shape_on_page", return_value=(0, fresh, page, None)) as find_mock:
        assert _live_shape(page, detached, "S1") is fresh
        find_mock.assert_called_once_with(page, name="S1")


def test_live_shape_rejects_control_model_name_hit():
    from plugin.draw.shapes import _live_shape

    page = MagicMock()
    detached = MagicMock()
    detached.getPropertyValue.return_value = None
    control_shape = MagicMock()
    control_shape.Name = "Control1"
    with patch("plugin.draw.shapes.find_shape_on_page", return_value=(0, control_shape, page, None)):
        assert _live_shape(page, detached, "S1") is detached


def test_upsert_many_locks_controllers_and_invalidates_once_after_unlock():
    events: list[str] = []
    ctx, page, _ctrl = _make_upsert_many_mock_doc(writer=True, events=events)

    def _fake_bbox(_shape, *, writer=False):
        events.append("shape_bbox")
        return {"x": 7142, "y": 1442, "width": 1921, "height": 1219} if "page_count" in events else {"x": 7398, "y": 1699, "width": 1921, "height": 1219}

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes._try_writer_invalidate_and_pump", side_effect=lambda _d: events.append("invalidate")),
        patch("plugin.draw.shapes.shape_bbox", side_effect=_fake_bbox),
        patch("plugin.draw.shapes.flag_untracked"),
        patch("plugin.draw.shapes.page_size", return_value=None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShapesMany().execute(
            ctx,
            shapes=[
                {"action": "create", "shape_type": "rectangle", "name": "s1", "x": 100, "y": 100, "width": 200, "height": 200},
                {"action": "create", "shape_type": "rectangle", "name": "s2", "x": 400, "y": 100, "width": 200, "height": 200},
                {"action": "create", "shape_type": "rectangle", "name": "s3", "x": 700, "y": 100, "width": 200, "height": 200},
            ],
        )

    assert res["status"] == "ok", res
    assert [s["name"] for s in res["shapes"]] == ["s1", "s2", "s3"]
    assert [s["index"] for s in res["shapes"]] == [0, 1, 2]
    assert all(s["bbox"] == {"x": 7142, "y": 1442, "width": 1921, "height": 1219} for s in res["shapes"])
    post_unlock = events[events.index("unlock") :]
    assert post_unlock == ["unlock", "page_count", "invalidate", "shape_bbox", "shape_bbox", "shape_bbox"]
    assert events[0] == "lock"


def _make_upsert_many_mock_doc(*, writer: bool, events: list[str], page_count_side_effect=None):
    shapes_on_page: list[MagicMock] = []
    page = MagicMock()
    page.getCount.side_effect = lambda: len(shapes_on_page)
    page.getByIndex.side_effect = lambda i: shapes_on_page[i]
    page.add.side_effect = shapes_on_page.append

    ctrl = MagicMock()

    def _ctrl_get_prop(prop):
        if prop == "PageCount":
            events.append("page_count")
            if page_count_side_effect is not None:
                return page_count_side_effect()
            return 1
        return None

    ctrl.getPropertyValue.side_effect = _ctrl_get_prop

    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: writer and svc == "com.sun.star.text.TextDocument"
    doc.hasControllersLocked.return_value = False
    doc.lockControllers.side_effect = lambda: events.append("lock")
    doc.unlockControllers.side_effect = lambda: events.append("unlock")
    doc.getCurrentController.return_value = ctrl

    def _make_shape(_uno_type):
        s = MagicMock()
        s.Name = ""
        s.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
        s.getPosition.return_value = _Pos(100, 100)
        s.getSize.return_value = _Size(200, 200)
        s.getPropertyValue.side_effect = lambda prop, _s=s: (
            (SimpleNamespace(Name="ViewBox", Value=object()),)
            if prop == "CustomShapeGeometry"
            else (shapes_on_page.index(_s) if prop == "ZOrder" else 0)
        )
        return s

    doc.createInstance.side_effect = _make_shape
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0
    return ctx, page, ctrl


def test_upsert_many_writer_page_count_disposal_propagates():
    events: list[str] = []

    def _raise_disposed():
        raise DisposedException("gone")

    ctx, page, _ctrl = _make_upsert_many_mock_doc(writer=True, events=events, page_count_side_effect=_raise_disposed)
    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes._try_writer_invalidate_and_pump"),
        patch("plugin.draw.shapes.flag_untracked"),
        patch("plugin.draw.shapes.page_size", return_value=None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(DocumentDisposedError) as exc_info:
            UpsertShapesMany().execute(
                ctx,
                shapes=[{"action": "create", "shape_type": "rectangle", "name": "s1", "x": 100, "y": 100, "width": 200, "height": 200}],
            )
    assert isinstance(exc_info.value.__cause__, DisposedException)


def test_upsert_many_non_writer_does_not_read_page_count():
    events: list[str] = []
    ctx, page, ctrl = _make_upsert_many_mock_doc(writer=False, events=events)
    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes._try_writer_invalidate_and_pump", side_effect=lambda _d: events.append("invalidate")),
        patch("plugin.draw.shapes.flag_untracked"),
        patch("plugin.draw.shapes.page_size", return_value=None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShapesMany().execute(
            ctx,
            shapes=[{"action": "create", "shape_type": "rectangle", "name": "s1", "x": 100, "y": 100, "width": 200, "height": 200}],
        )

    assert res["status"] == "ok", res
    assert events == ["lock", "unlock"]
    ctrl.getPropertyValue.assert_not_called()


def test_resolve_top_level_name_refs_rewrites_unique_names_and_preserves_other_refs():
    from plugin.draw.shapes import DeleteShapesMany, _resolve_top_level_name_refs

    def _shape(name: str, x: int = 0) -> MagicMock:
        s = MagicMock()
        s.Name = name
        s.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
        s.getPosition.return_value = _Pos(x, 0)
        s.getSize.return_value = _Size(100, 100)
        s.getPropertyValue.return_value = 0
        return s

    unnamed = _shape("")
    s_a = _shape("Alpha", x=0)
    s_dup1 = _shape("Dup", x=200)
    s_dup2 = _shape("Dup", x=400)
    s_digit = _shape("0", x=600)
    s_b = _shape("Beta", x=800)
    s_c = _shape("Gamma", x=1200)
    s_shared_top = _shape("Shared", x=1400)
    s_shared_child = _shape("Shared", x=1600)
    s_nested_only = _shape("InnerOnly", x=1800)
    grp = MagicMock()
    grp.Name = "Grp"
    grp.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    grp.getCount.return_value = 2
    grp.getByIndex.side_effect = lambda i: [s_shared_child, s_nested_only][i]
    page_shapes = [unnamed, s_a, s_dup1, s_dup2, s_digit, s_b, s_c, s_shared_top, grp]

    page = MagicMock()
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]

    rewritten = _resolve_top_level_name_refs(
        page, ["Alpha", " Beta ", 0, "0", "2.0", "Dup", "Shared", "InnerOnly", "Missing", ""]
    )
    assert rewritten == [1, 5, 0, "0", "2.0", "Dup", "Shared", "InnerOnly", "Missing", ""]

    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.UndoStepOrRollback"),
        patch("plugin.draw.shapes.flag_untracked"),
        patch("plugin.draw.shapes.page_size", return_value=None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)

        # Duplicate (top-level or top-level + nested) and missing Names still surface _lookup_ref's errors.
        dup_err = DeleteShapesMany().execute(ctx, indices=["Alpha", "Dup"])
        assert dup_err["status"] == "error" and "Several shapes named" in dup_err["message"]

        nested_dup_err = DeleteShapesMany().execute(ctx, indices=["Alpha", "Shared"])
        assert nested_dup_err["status"] == "error" and "Several shapes named" in nested_dup_err["message"]

        miss_err = AlignShapes().execute(ctx, indices=["Alpha", "Missing"], alignment="left")
        assert miss_err["status"] == "error" and "No shape named" in miss_err["message"]
        assert "Alpha" in miss_err["details"]["available"]

        dist_ok = DistributeShapes().execute(ctx, indices=["Alpha", "Beta", "Gamma"], axis="horizontal")
        assert dist_ok["status"] == "ok", dist_ok
        assert dist_ok["indices"] == [1, 5, 6]

        del_ok = DeleteShapesMany().execute(ctx, indices=["Alpha", "Beta"])
        assert del_ok["status"] == "ok" and del_ok["deleted"] == 2
        assert page.remove.call_count == 2


def test_single_create_skips_extra_walks_and_zero_rotation():
    from plugin.draw.shapes import UpsertShape

    existing = MagicMock()
    existing.Name = "Existing"
    existing.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shapes_on_page: list[MagicMock] = [existing]

    page = MagicMock()
    page.getCount.side_effect = lambda: len(shapes_on_page)
    page.getByIndex.side_effect = lambda i: shapes_on_page[i]

    created_seq = 0

    def _add(shape):
        nonlocal created_seq
        created_seq += 1
        # Writer's SwFmDrawPage::add assigns a unique default Name on add.
        if not shape.Name:
            shape.Name = f"Auto{created_seq}"
        shapes_on_page.append(shape)

    page.add.side_effect = _add

    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"

    created_mocks: list[MagicMock] = []

    def _make_shape(_uno_type):
        s = MagicMock()
        s.Name = ""
        s.RotateAngle = 0
        s.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
        s.getPosition.return_value = _Pos(100, 100)
        s.getSize.return_value = _Size(200, 200)
        s.getPropertyValue.side_effect = lambda prop, _s=s: (
            (SimpleNamespace(Name="ViewBox", Value=object()),)
            if prop == "CustomShapeGeometry"
            else (shapes_on_page.index(_s) if prop == "ZOrder" else 0)
        )
        created_mocks.append(s)
        return s

    doc.createInstance.side_effect = _make_shape
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes._try_writer_invalidate_and_pump"),
        patch("plugin.draw.shapes.flag_untracked"),
        patch("plugin.draw.shapes.page_size", return_value=None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)

        # Unnamed Writer create with rotation_angle=0: one post-add getCount, no page walk, no RotateAngle write.
        res = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="rectangle",
            x=100,
            y=100,
            width=200,
            height=200,
            rotation_angle=0,
        )
        assert res["status"] == "ok", res
        assert res["index"] == 1
        assert res["shape_count_after"] == 2
        assert res["name"] == "Auto1"
        assert page.getCount.call_count == 1
        assert page.getByIndex.call_count == 0
        assert all(call.args[0] != "RotateAngle" for call in created_mocks[-1].setPropertyValue.call_args_list)

        # Explicit duplicate name still walks and rejects before adding.
        dup = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="rectangle",
            name="Existing",
            x=100,
            y=100,
            width=200,
            height=200,
        )
        assert dup["status"] == "error" and dup["code"] == "INVALID_PARAM"
        assert len(shapes_on_page) == 2

        # Explicit unique name succeeds and only reads getCount once after add (plus once inside page_shape_names).
        page.getCount.reset_mock()
        named = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="rectangle",
            name="UniqueBox",
            x=100,
            y=100,
            width=200,
            height=200,
            rotation_angle=30,
        )
        assert named["status"] == "ok", named
        assert named["index"] == 2
        assert named["shape_count_after"] == 3
        assert named["name"] == "UniqueBox"
        assert page.getCount.call_count == 2  # 1 in page_shape_names + 1 post-add
        assert any(call.args == ("RotateAngle", 3000) for call in created_mocks[-1].setPropertyValue.call_args_list)

        # Edit with rotation_angle=0 still writes RotateAngle=0 so a prior rotation can be cleared.
        edit_res = UpsertShape().execute(ctx, action="edit", index=2, rotation_angle=0)
        assert edit_res["status"] == "ok", edit_res
        assert any(call.args == ("RotateAngle", 0) for call in created_mocks[-1].setPropertyValue.call_args_list)


def test_upsert_many_unnamed_draw_reuses_name_cache_without_per_item_walks():
    from plugin.draw.shapes import UpsertShapesMany
    from plugin.draw.tree import page_shape_names as real_page_shape_names

    existing = MagicMock()
    existing.Name = "Shape4"
    existing.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shapes_on_page: list[MagicMock] = [existing]

    page = MagicMock()
    page.getCount.side_effect = lambda: len(shapes_on_page)
    page.getByIndex.side_effect = lambda i: shapes_on_page[i]
    page.add.side_effect = shapes_on_page.append

    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.hasControllersLocked.return_value = False

    def _make_shape(_uno_type):
        s = MagicMock()
        s.Name = ""
        s.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
        s.getPosition.return_value = _Pos(100, 100)
        s.getSize.return_value = _Size(200, 200)
        s.getPropertyValue.side_effect = lambda prop, _s=s: (
            (SimpleNamespace(Name="ViewBox", Value=object()),)
            if prop == "CustomShapeGeometry"
            else (shapes_on_page.index(_s) if prop == "ZOrder" else 0)
        )
        return s

    doc.createInstance.side_effect = _make_shape
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes.flag_untracked"),
        patch("plugin.draw.shapes.page_size", return_value=None),
        patch("plugin.draw.tree.page_shape_names", wraps=real_page_shape_names) as tree_names,
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShapesMany().execute(
            ctx,
            shapes=[
                {"action": "create", "shape_type": "rectangle", "x": 100, "y": 100, "width": 200, "height": 200},
                {"action": "create", "shape_type": "rectangle", "x": 400, "y": 100, "width": 200, "height": 200},
                {"action": "create", "shape_type": "rectangle", "x": 700, "y": 100, "width": 200, "height": 200},
            ],
        )

    assert res["status"] == "ok", res
    assert [s["name"] for s in res["shapes"]] == ["Shape5", "Shape6", "Shape7"]
    assert [s["index"] for s in res["shapes"]] == [1, 2, 3]
    # ensure_shape_name used taken_names rather than walking the page per item.
    assert tree_names.call_count == 0


def test_upsert_many_exception_rollback_refetches_detached_proxy():
    from plugin.draw.shapes import UpsertShapesMany

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.doc.hasControllersLocked.return_value = False
    ctx.doc.getUndoManager.return_value.isLocked.return_value = False
    ctx.active_page_index = 0
    page = MagicMock()
    page.getCount.return_value = 0

    detached = MagicMock()
    detached.getPropertyValue.return_value = None
    fresh = MagicMock()
    fresh.Name = "S1"
    page.getByIndex.return_value = detached

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes.find_shape_on_page", return_value=(0, fresh, page, None)) as find_mock,
        patch(
            "plugin.draw.shapes._execute_upsert_shape",
            side_effect=[
                {"status": "ok", "action": "create", "index": 0, "name": "S1"},
                RuntimeError("boom"),
            ],
        ),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(RuntimeError, match="boom"):
            UpsertShapesMany().execute(
                ctx,
                shapes=[
                    {"action": "create", "shape_type": "rectangle", "x": 0, "y": 0, "width": 100, "height": 100},
                    {"action": "create", "shape_type": "rectangle", "x": 200, "y": 0, "width": 100, "height": 100},
                ],
            )

    find_mock.assert_called_once_with(page, name="S1")
    page.remove.assert_called_once_with(fresh)


def test_delete_shape_and_delete_many_preserve_tool_execution_error_details():
    from plugin.draw.shapes import DeleteShapesMany

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0
    page = MagicMock()
    shape = MagicMock()
    err = ToolExecutionError("delete failed", code="ROLLBACK_FAILED", details={"cause": "x"})

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes._lookup_ref", return_value=(0, shape, page, None)),
        patch("plugin.draw.shapes._remove_with_text_boxes", side_effect=err),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res_single = DeleteShape().execute(ctx, index=0)

    assert res_single == {
        "status": "error",
        "code": "ROLLBACK_FAILED",
        "message": "delete failed",
        "details": {"cause": "x"},
    }

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes._lookup_ref", return_value=(0, shape, page, None)),
        patch("plugin.draw.shapes.UndoStepOrRollback"),
        patch("plugin.draw.shapes._remove_with_text_boxes", side_effect=err),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(ToolExecutionError) as exc_info:
            DeleteShapesMany().execute(ctx, indices=[0])
        assert exc_info.value is err
        res_many = DeleteShapesMany().execute_safe(ctx, indices=[0])

    assert res_many == {
        "status": "error",
        "code": "ROLLBACK_FAILED",
        "message": "delete failed",
        "details": {"cause": "x"},
    }


def test_get_draw_summary_omits_text_when_get_string_fails():
    good = MagicMock()
    good.Name = "good_box"
    good.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    good.getPosition.return_value = MagicMock(X=10, Y=20)
    good.getSize.return_value = MagicMock(Width=100, Height=50)
    good.getPropertyValue.return_value = None
    good.getString.return_value = "hello"

    bad = MagicMock()
    bad.Name = "bad_box"
    bad.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    bad.getPosition.return_value = MagicMock(X=10, Y=80)
    bad.getSize.return_value = MagicMock(Width=100, Height=50)
    bad.getPropertyValue.return_value = None
    bad.getString.side_effect = RuntimeError("unreadable")

    shapes = [good, bad]
    page = MagicMock()
    page.getCount.return_value = len(shapes)
    page.getByIndex.side_effect = lambda i: shapes[i]

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = GetDrawSummary().execute(ctx)

    assert res["status"] == "ok"
    by_name = {row["name"]: row for row in res["shapes"]}
    assert by_name["good_box"]["text"] == "hello"
    assert "text" not in by_name["bad_box"]


@pytest.mark.parametrize(
    ("service", "expect_action"),
    [
        pytest.param("com.sun.star.drawing.DrawingDocument", True, id="draw"),
        pytest.param("com.sun.star.presentation.PresentationDocument", True, id="impress"),
        pytest.param("com.sun.star.text.TextDocument", False, id="writer"),
    ],
)
def test_upsert_create_records_undo_only_for_draw_documents(service, expect_action):
    shape = _RecordingShape([])
    shape.setPropertyValue("ZOrder", 2)
    page_shapes: list = []
    page = MagicMock()
    page.add.side_effect = page_shapes.append
    page.remove.side_effect = page_shapes.remove
    page.getCount.side_effect = lambda: len(page_shapes)
    page.getByIndex.side_effect = lambda i: page_shapes[i]
    shape._parent = page

    um = MagicMock()
    um.isLocked.return_value = False
    um.getParent.return_value = None
    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == service
    doc.createInstance.return_value = shape
    doc.getUndoManager.return_value = um
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.flag_untracked"),
        patch("plugin.draw.shapes._try_writer_at_page_shape_finalize"),
        patch("plugin.draw.shapes._try_writer_reapply_position_after_anchor"),
        patch("plugin.draw.shapes._try_writer_invalidate_and_pump"),
        patch("plugin.draw.shapes.shape_bbox", return_value=None),
        patch("plugin.draw.shapes._outside_page", return_value=False),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShape().execute(
            ctx,
            action="create",
            shape_type="RectangleShape",
            x=100,
            y=200,
            width=300,
            height=400,
        )
    assert res["status"] == "ok"
    if expect_action:
        um.addUndoAction.assert_called_once()
        action = um.addUndoAction.call_args.args[0]
        assert action.Title == "WriterAgent: Shape"
        action.undo()
        assert page_shapes == []
        action.redo()
        assert page_shapes == [shape]
        assert shape.getPropertyValue("ZOrder") == 2
    else:
        um.addUndoAction.assert_not_called()


def test_shape_upsert_schema_keys_covered_by_edit_undo() -> None:
    """Every shape_upsert schema key is accounted for by Draw edit undo or explicitly non-mutating on edit."""
    from plugin.draw.shapes import _EDIT_KWARG_PROPS, _GEOM_EDIT_KEYS

    schema_keys = set(UpsertShape.parameters["properties"].keys())
    covered_table = {key for key, _props in _EDIT_KWARG_PROPS}
    covered_geom = set(_GEOM_EDIT_KEYS)
    covered_explicit = {"fill_color", "corner_radius", "flip_h", "flip_v", "index", "name"}
    non_mutating_on_edit = {"action", "page", "shape_type", "closed", "origin", "gradient_angle", "rotation_origin"}
    accounted = covered_table | covered_geom | covered_explicit | non_mutating_on_edit
    missing = schema_keys - accounted
    assert not missing, f"shape_upsert schema keys missing from Draw edit undo coverage: {sorted(missing)}"


def test_resync_writer_connectors_for_only_syncs_attached_connectors():
    from plugin.draw.shapes import _resync_writer_connectors_for
    from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE

    moved, other, third = MagicMock(), MagicMock(), MagicMock()
    moved.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    other.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    third.getShapeType.return_value = "com.sun.star.drawing.CustomShape"

    attached_conn = MagicMock()
    attached_conn.getShapeType.return_value = "com.sun.star.drawing.ConnectorShape"
    attached_conn.getPropertyValue.side_effect = lambda p: moved if p == "StartShape" else other

    unrelated_conn = MagicMock()
    unrelated_conn.getShapeType.return_value = "com.sun.star.drawing.ConnectorShape"
    unrelated_conn.getPropertyValue.side_effect = lambda p: other if p == "StartShape" else third

    items = [moved, other, third, attached_conn, unrelated_conn]
    page = MagicMock()
    page.getCount.return_value = len(items)
    page.getByIndex.side_effect = lambda i: items[i]

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == TEXT_DOCUMENT_SERVICE
    doc.hasControllersLocked.return_value = False

    with (
        patch("plugin.draw.shapes.uno_same", side_effect=lambda a, b: a is b),
        patch("plugin.draw.shapes.flush_writer_layout") as mock_flush,
        patch("plugin.draw.shapes._sync_writer_connector") as mock_sync,
    ):
        _resync_writer_connectors_for(doc, page, [moved])

    mock_flush.assert_called_once_with(doc)
    mock_sync.assert_called_once_with(doc, attached_conn, flush=False, restyle=True)


def test_shape_upsert_on_writer_text_frame_points_to_frame_set_properties():
    frame = MagicMock()
    frame.Name = "Frame1"
    frame.getShapeType.return_value = "FrameShape"
    frame.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextFrame"
    frame.getPosition.side_effect = RuntimeError("position cannot be determined with this method")

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = frame

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShape().execute(ctx, action="edit", name="Frame1", width=5000)

    assert res["status"] == "error"
    assert res["code"] == "TEXT_FRAME_OBJECT"
    assert "frame_set_properties" in res["message"]
    frame.getPosition.assert_not_called()


@pytest.mark.parametrize(
    "geom_kwargs",
    [
        {"x": 1000},
        {"width": 5000},
    ],
)
def test_shape_upsert_on_writer_picture_points_to_image_set_properties(geom_kwargs):
    pic = MagicMock()
    pic.Name = "Pic1"
    pic.getShapeType.return_value = "FrameShape"
    pic.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextGraphicObject"
    pic.getPosition.side_effect = RuntimeError("position cannot be determined with this method")

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = pic

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShape().execute(ctx, action="edit", name="Pic1", **geom_kwargs)

    assert res["status"] == "error"
    assert res["code"] == "TEXT_GRAPHIC_OBJECT"
    assert "move or resize" in res["message"]
    assert "image_set_properties" in res["message"]
    assert "rotated" not in res["message"]
    assert res["details"]["image_name"] == "Pic1"
    pic.getPosition.assert_not_called()


def test_shape_align_and_distribute_on_writer_picture_point_to_image_set_properties():
    pic1 = MagicMock()
    pic1.Name = "Pic1"
    pic1.getShapeType.return_value = "FrameShape"
    pic1.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextGraphicObject"
    pic1.getPosition.side_effect = RuntimeError("position cannot be determined with this method")

    pic2 = MagicMock()
    pic2.Name = "Pic2"
    pic2.getShapeType.return_value = "FrameShape"
    pic2.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextGraphicObject"
    pic2.getPosition.side_effect = RuntimeError("position cannot be determined with this method")

    rect1 = MagicMock()
    rect1.Name = "Rect1"
    rect1.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    rect2 = MagicMock()
    rect2.Name = "Rect2"
    rect2.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"

    shapes = [pic1, pic2, rect1, rect2]
    page = MagicMock()
    page.getCount.return_value = len(shapes)
    page.getByIndex.side_effect = lambda i: shapes[i]
    ctx = MagicMock()
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.shape_is_as_character", side_effect=lambda s: s is pic1),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        for alignment in ("left", "top"):
            res = AlignShapes().execute(ctx, indices=[0, 1, 2], alignment=alignment)
            assert res["status"] == "error"
            assert res["code"] == "TEXT_GRAPHIC_OBJECT"
            assert "Pic1" in res["message"]
            assert "Pic2" in res["message"]
            assert "image_set_properties" in res["message"]
            assert res["details"]["parameter"] == "indices"

        res_dist = DistributeShapes().execute(ctx, indices=[0, 2, 3], axis="horizontal")
        assert res_dist["status"] == "error"
        assert res_dist["code"] == "TEXT_GRAPHIC_OBJECT"
        assert "Pic1" in res_dist["message"]
        assert "image_set_properties" in res_dist["message"]
        assert res_dist["details"]["parameter"] == "indices"

    pic1.getPosition.assert_not_called()
    pic2.getPosition.assert_not_called()
    rect1.setPosition.assert_not_called()
    rect2.setPosition.assert_not_called()


@pytest.mark.parametrize("geom_kwargs", [{"x": 1000}, {"width": 5000}])
def test_shape_upsert_on_writer_embedded_returns_embedded_object_error(geom_kwargs):
    emb = MagicMock()
    emb.Name = "Embed1"
    emb.getShapeType.return_value = "FrameShape"
    emb.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextEmbeddedObject"
    emb.getPosition.side_effect = RuntimeError("position cannot be determined with this method")

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = emb

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShape().execute(ctx, action="edit", name="Embed1", **geom_kwargs)

    assert res["status"] == "error"
    assert res["code"] == "TEXT_EMBEDDED_OBJECT"
    assert res["details"]["object_name"] == "Embed1"
    emb.getPosition.assert_not_called()


@pytest.mark.parametrize(
    ("service", "name", "expected_code", "expected_hint"),
    [
        ("com.sun.star.text.TextFrame", "Frame1", "TEXT_FRAME_OBJECT", "frame_set_properties"),
        ("com.sun.star.text.TextEmbeddedObject", "Embed1", "TEXT_EMBEDDED_OBJECT", "anchor and orientation"),
    ],
)
def test_shape_align_and_distribute_on_writer_frame_and_embedded_return_pointer(
    service, name, expected_code, expected_hint
):
    obj = MagicMock()
    obj.Name = name
    obj.getShapeType.return_value = "FrameShape"
    obj.supportsService.side_effect = lambda s: s == service
    obj.getPosition.side_effect = RuntimeError("position cannot be determined with this method")

    rect1 = MagicMock()
    rect1.Name = "Rect1"
    rect1.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    rect2 = MagicMock()
    rect2.Name = "Rect2"
    rect2.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"

    shapes = [obj, rect1, rect2]
    page = MagicMock()
    page.getCount.return_value = len(shapes)
    page.getByIndex.side_effect = lambda i: shapes[i]
    ctx = MagicMock()
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.shape_is_as_character", side_effect=lambda s: s is obj),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        for alignment in ("left", "top"):
            res = AlignShapes().execute(ctx, indices=[0, 1], alignment=alignment)
            assert res["status"] == "error"
            assert res["code"] == expected_code
            assert name in res["message"]
            assert expected_hint in res["message"]
            assert res["details"]["parameter"] == "indices"

        res_dist = DistributeShapes().execute(ctx, indices=[0, 1, 2], axis="horizontal")
        assert res_dist["status"] == "error"
        assert res_dist["code"] == expected_code
        assert name in res_dist["message"]
        assert expected_hint in res_dist["message"]
        assert res_dist["details"]["parameter"] == "indices"

    obj.getPosition.assert_not_called()
    rect1.setPosition.assert_not_called()
    rect2.setPosition.assert_not_called()


def test_apply_shape_properties_reports_unsupported_props_and_ignores_empty_text():
    class _BareShape:
        def getShapeType(self) -> str:
            return "com.sun.star.drawing.GroupShape"

    shape = _BareShape()
    assert _apply_shape_properties(shape, {"text": ""}) == []
    assert _apply_shape_properties(shape, {"text": None}) == []
    failed = _apply_shape_properties(
        shape,
        {
            "text": "hello",
            "fill_style": "solid",
            "gradient": ["#ff0000", "#0000ff"],
            "transparency": 50,
            "line_width": 100,
            "line_style": "solid",
            "line_transparency": 25,
        },
    )
    assert failed == ["text", "fill_style", "gradient", "transparency", "line_width", "line_style", "line_transparency"]

    # line_width alone must not invent a line_style failure on a shape without LineStyle.
    assert _apply_shape_properties(shape, {"line_width": 100}) == ["line_width"]


def test_failed_props_warning_adds_table_and_group_hints():
    table = SimpleNamespace(getShapeType=lambda: "com.sun.star.drawing.TableShape")
    group = SimpleNamespace(getShapeType=lambda: "com.sun.star.drawing.GroupShape")
    rect = SimpleNamespace(getShapeType=lambda: "com.sun.star.drawing.RectangleShape")

    table_text = _failed_props_warning(table, ["text", "gradient"])
    assert "text" in table_text
    assert "gradient" in table_text
    assert "table_set_cell" in table_text

    table_no_text = _failed_props_warning(table, ["gradient"])
    assert table_no_text == "Failed to apply properties: gradient"

    group_text = _failed_props_warning(group, ["text", "transparency"])
    assert "text" in group_text
    assert "transparency" in group_text
    assert "index (such as 2.0) or name" in group_text

    group_grad = _failed_props_warning(group, ["gradient"])
    assert "gradient" in group_grad
    assert "index (such as 2.0) or name" in group_grad

    assert _failed_props_warning(rect, ["fill_color"]) == "Failed to apply properties: fill_color"


def test_text_box_objects_includes_non_picture_shapes_and_tables():
    from plugin.draw.shapes import _text_box_objects

    def _named(name: str, service: str) -> MagicMock:
        obj = MagicMock()
        obj.getName.return_value = name
        obj.supportsService.side_effect = lambda s: s == service
        return obj

    chart = _named("Chart1", "com.sun.star.text.TextEmbeddedObject")
    frame = _named("Frame1", "com.sun.star.text.TextFrame")
    rect = _named("Rect1", "com.sun.star.drawing.RectangleShape")
    table = _named("Table1", "com.sun.star.text.TextTable")
    para = _named("", "com.sun.star.text.Paragraph")

    remaining = [para, table]
    enum = MagicMock()
    enum.hasMoreElements.side_effect = lambda: bool(remaining)
    enum.nextElement.side_effect = lambda: remaining.pop(0)
    tb_text = MagicMock()
    tb_text.createEnumeration.return_value = enum
    tb_frame = MagicMock()
    tb_frame.getText.return_value = tb_text

    with patch("plugin.draw.shapes.region_shapes", return_value=([(chart, None), (frame, None), (rect, None)], True)):
        names, struck = _text_box_objects(MagicMock(), tb_frame)

    assert names == ["Chart1", "Frame1", "Rect1", "Table1"]
    assert struck is True


@pytest.mark.parametrize("action", ["group", "ungroup"])
@pytest.mark.parametrize("anchor_attr", ["AT_PARAGRAPH", "AT_CHARACTER"])
def test_group_crash_refusal_rejects_unrendered_anchor(action: str, anchor_attr: str) -> None:
    import plugin.draw.shapes as shapes_mod

    anchor = MagicMock()
    anchor.getPropertyValue.side_effect = lambda name: "" if name == "PageStyleName" else None
    shape = MagicMock()
    shape.getName.return_value = "HdrShape"
    shape.getPropertyValue.side_effect = lambda name: {
        "AnchorType": anchor_attr,
        "LayerName": "Hell",
        "Visible": True,
    }.get(name)
    shape.getAnchor.return_value = anchor

    with (
        patch.multiple(shapes_mod, AT_PARAGRAPH="AT_PARAGRAPH", AT_CHARACTER="AT_CHARACTER", AT_PAGE="AT_PAGE"),
        patch("plugin.draw.shapes.shape_text_boxes", return_value=[]),
    ):
        res = shapes_mod._group_crash_refusal(MagicMock(), action, [(0, shape)], parameter="indices")

    assert res is not None
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "shape HdrShape (0)" in res["message"]
    assert "not shown on any page" in res["message"]
    assert action in res["message"]


@pytest.mark.parametrize(
    ("anchor_attr", "page_style"),
    [
        ("AT_PARAGRAPH", "Standard"),
        ("AT_CHARACTER", "Standard"),
        ("AT_PAGE", ""),
    ],
)
def test_group_crash_refusal_allows_rendered_or_at_page_anchor(anchor_attr: str, page_style: str) -> None:
    import plugin.draw.shapes as shapes_mod

    anchor = MagicMock()
    anchor.getPropertyValue.side_effect = lambda name: page_style if name == "PageStyleName" else None
    shape = MagicMock()
    shape.getName.return_value = "OkShape"
    shape.getPropertyValue.side_effect = lambda name: {
        "AnchorType": anchor_attr,
        "LayerName": "Hell",
        "Visible": True,
    }.get(name)
    shape.getAnchor.return_value = anchor

    with (
        patch.multiple(shapes_mod, AT_PARAGRAPH="AT_PARAGRAPH", AT_CHARACTER="AT_CHARACTER", AT_PAGE="AT_PAGE"),
        patch("plugin.draw.shapes.shape_text_boxes", return_value=[]),
    ):
        assert shapes_mod._group_crash_refusal(MagicMock(), "group", [(0, shape)]) is None


def test_group_crash_refusal_checks_only_lowest_member_for_anchor() -> None:
    import plugin.draw.shapes as shapes_mod

    def _shape(name: str, page_style: str, layer: str = "Hell") -> MagicMock:
        anchor = MagicMock()
        anchor.getPropertyValue.side_effect = lambda prop: page_style if prop == "PageStyleName" else None
        shape = MagicMock()
        shape.getName.return_value = name
        shape.getPropertyValue.side_effect = lambda prop: {
            "AnchorType": "AT_CHARACTER",
            "LayerName": layer,
            "Visible": True,
        }.get(prop)
        shape.getAnchor.return_value = anchor
        return shape

    visible = _shape("Visible", "Standard")
    hidden = _shape("Hidden", "", "InvisibleHell")

    with (
        patch.multiple(shapes_mod, AT_PARAGRAPH="AT_PARAGRAPH", AT_CHARACTER="AT_CHARACTER", AT_PAGE="AT_PAGE"),
        patch("plugin.draw.shapes.shape_text_boxes", return_value=[]),
    ):
        # Upper member unrendered, lowest visible -> allowed regardless of argument order.
        assert shapes_mod._group_crash_refusal(MagicMock(), "group", [(1, hidden), (0, visible)]) is None
        # Lowest member unrendered -> refused regardless of argument order.
        res = shapes_mod._group_crash_refusal(MagicMock(), "group", [(1, visible), (0, hidden)], parameter="indices")

    assert res is not None
    assert "shape Hidden (0)" in res["message"]


def test_shape_align_and_undo_preserve_flipped_custom_shape_position() -> None:
    from types import SimpleNamespace

    class _RecordingUM:
        def __init__(self) -> None:
            self._undo: list[Any] = []
            self._redo: list[Any] = []

        def isLocked(self) -> bool:
            return False

        def enterUndoContext(self, _title: str) -> None:
            pass

        def leaveUndoContext(self) -> None:
            pass

        def addUndoAction(self, action: Any) -> None:
            self._undo.append(action)
            self._redo.clear()

        def undo(self) -> None:
            action = self._undo.pop()
            action.undo()
            self._redo.append(action)

        def redo(self) -> None:
            action = self._redo.pop()
            action.redo()
            self._undo.append(action)

    class _FlippedShape:
        """Emulates a flipped Draw CustomShape whose getPosition() is offset from GetLogicRect."""

        def __init__(self, name: str, logic_x: int, logic_y: int, w: int, h: int, offset: tuple[int, int]) -> None:
            self.Name = name
            self._logic = (logic_x, logic_y)
            self._size = (w, h)
            self._offset = offset

        def getShapeType(self) -> str:
            return "com.sun.star.drawing.CustomShape"

        def getPosition(self) -> SimpleNamespace:
            return SimpleNamespace(X=self._logic[0] + self._offset[0], Y=self._logic[1] + self._offset[1])

        def setPosition(self, pt: Any) -> None:
            self._logic = (pt.X, pt.Y)

        def getSize(self) -> SimpleNamespace:
            return SimpleNamespace(Width=self._size[0], Height=self._size[1])

        def getPropertyValue(self, prop: str) -> Any:
            if prop == "RotateAngle":
                return 0
            if prop == "CustomShapeGeometry":
                return (SimpleNamespace(Name="MirroredY", Value=True),) if any(self._offset) else ()
            return None

    ref = _FlippedShape("Ref", 2000, 9000, 4000, 2000, (0, 0))
    flipped = _FlippedShape("FY", 8000, 9000, 4000, 2000, (-4000, -2000))
    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: [ref, flipped][i]
    fake_um = _RecordingUM()
    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.getUndoManager.return_value = fake_um
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes._outside_page", return_value=False),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = AlignShapes().execute(ctx, indices=["Ref", "FY"], alignment="left")
        assert res["status"] == "ok"
        assert (flipped.getPosition().X, flipped.getPosition().Y) == (2000, 7000)

        fake_um.undo()
        assert (flipped.getPosition().X, flipped.getPosition().Y) == (4000, 7000)

        fake_um.redo()
        assert (flipped.getPosition().X, flipped.getPosition().Y) == (2000, 7000)


@pytest.mark.parametrize(
    ("start", "end", "edit_kwargs", "expected_pts"),
    [
        ((1000, 8000), (5000, 5000), {"width": 6000}, ((1000, 8000), (7000, 5000))),
        ((1000, 8000), (5000, 5000), {"height": 4000}, ((1000, 9000), (5000, 5000))),
        ((8000, 14000), (5000, 12000), {"width": 6000}, ((11000, 14000), (5000, 12000))),
        ((8000, 14000), (5000, 12000), {"height": 3000}, ((8000, 15000), (5000, 12000))),
        ((8000, 14000), (5000, 12000), {"x": 5000, "y": 12000, "width": 4000}, ((9000, 14000), (5000, 12000))),
        ((8000, 14000), (5000, 12000), {"x": 9000, "width": 6000}, ((15000, 14000), (9000, 12000))),
        ((1000, 5000), (5000, 8000), {"x": 6000, "width": -4000}, ((6000, 5000), (2000, 8000))),
    ],
)
def test_shape_upsert_edit_preserves_reversed_line_direction(
    start: tuple[int, int],
    end: tuple[int, int],
    edit_kwargs: dict[str, int],
    expected_pts: tuple[tuple[int, int], tuple[int, int]],
) -> None:
    from types import SimpleNamespace

    line = MagicMock()
    line.Name = "RevLine"
    line.getShapeType.return_value = "com.sun.star.drawing.LineShape"
    line.getPosition.return_value = SimpleNamespace(X=min(start[0], end[0]), Y=min(start[1], end[1]))
    line.getSize.return_value = SimpleNamespace(Width=abs(end[0] - start[0]), Height=abs(end[1] - start[1]))
    line.getPropertyValue.side_effect = lambda name: (
        ((SimpleNamespace(X=start[0], Y=start[1]), SimpleNamespace(X=end[0], Y=end[1])),)
        if name == "PolyPolygon"
        else None
    )

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = line
    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.getUndoManager.return_value = None
    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes._write_points") as write_pts,
        patch("plugin.draw.shapes._apply_shape_properties", return_value=[]),
        patch("plugin.draw.shapes._outside_page", return_value=False),
        patch("plugin.draw.shapes.shape_bbox", return_value=None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = UpsertShape().execute(ctx, action="edit", name="RevLine", **edit_kwargs)

    assert res["status"] == "ok"
    write_pts.assert_called_once_with(line, expected_pts, doc=doc)


def test_shape_upsert_corner_radius_preserves_writer_and_draw_mirror_flags() -> None:
    from types import SimpleNamespace
    import plugin.draw.shapes as shapes_mod

    shape = MagicMock()
    shape.getSize.return_value = SimpleNamespace(Width=4000, Height=2000)
    shape.getPropertyValue.side_effect = lambda name: (
        (
            SimpleNamespace(Name="Type", Value="round-rectangle"),
            SimpleNamespace(Name="MirroredX", Value=True),
            SimpleNamespace(Name="MirroredY", Value=True),
        )
        if name == "CustomShapeGeometry"
        else None
    )

    with patch("plugin.draw.shapes.write_custom_shape_geometry") as write_geom:
        shapes_mod._apply_corner_radius(shape, 500)

    write_geom.assert_called_once()
    written = {p.Name: p.Value for p in write_geom.call_args.args[1]}
    assert written["Type"] == "round-rectangle"
    assert written["MirroredX"] is True
    assert written["MirroredY"] is True
    assert "AdjustmentValues" in written
