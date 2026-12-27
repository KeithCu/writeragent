# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for shape_fill_fields resolution and value apply (no soffice)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.draw.field_fill import FillDrawFields, apply_fill_value, resolve_field_node


def _tree():
    return [
        {"type": "TextShape", "index": 0, "name": "lbl_product", "text": "Product:"},
        {
            "type": "TextShape",
            "index": 1,
            "name": "fld_product",
            "fillable": True,
            "label_hint": "Product:",
        },
        {
            "type": "ControlShape",
            "index": 3,
            "name": "AgreeBox",
            "control": {"type": "checkbox", "name": "AgreeBox", "state": 0},
        },
    ]


def test_resolve_field_by_name_index_and_label_hint():
    tree = _tree()
    node, err = resolve_field_node(tree, name="fld_product")
    assert err is None
    assert node is not None
    assert node["index"] == 1

    node, err = resolve_field_node(tree, index=3)
    assert err is None
    assert node is not None
    assert node["name"] == "AgreeBox"

    node, err = resolve_field_node(tree, label_hint="Product:")
    assert err is None
    assert node is not None
    assert node["name"] == "fld_product"


def test_resolve_field_miss_and_ambiguous_hint():
    tree = _tree()
    node, err = resolve_field_node(tree, name="missing")
    assert node is None
    assert err is not None
    assert "No shape named" in err

    tree[0]["fillable"] = True
    tree[0]["label_hint"] = "Product:"
    node, err = resolve_field_node(tree, label_hint="Product:")
    assert node is None
    assert err is not None
    assert "Several" in err


def test_apply_fill_value_setstring_and_checkbox_state():
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    ok, detail = apply_fill_value(shape, "Widget-7")
    assert ok
    shape.setString.assert_called_once_with("Widget-7")
    assert "text" in detail

    class _CheckModel:
        State = 0

    class _CheckShape:
        Control = _CheckModel()

        def getShapeType(self):
            return "com.sun.star.drawing.ControlShape"

    box = _CheckShape()
    ok, detail = apply_fill_value(box, "yes")
    assert ok
    assert box.Control.State == 1
    assert "state" in detail

    # Bad state input expects checkbox/radio in error message
    bad_box = _CheckShape()
    ok_bad, detail_bad = apply_fill_value(bad_box, "invalid_val")
    assert not ok_bad
    assert "checkbox/radio" in detail_bad


def test_apply_fill_value_prefers_text_over_state():
    class _TextAndStateModel:
        Text = "original"
        State = 0

    class _TextAndStateShape:
        Control = _TextAndStateModel()

        def getShapeType(self):
            return "com.sun.star.drawing.ControlShape"

    shape = _TextAndStateShape()
    ok, detail = apply_fill_value(shape, "new text")
    assert ok
    assert shape.Control.Text == "new text"
    assert shape.Control.State == 0
    assert "text" in detail


def test_fill_draw_fields_happy_and_miss_on_mock_page():
    page = MagicMock()
    blank = MagicMock()
    blank.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    blank.Name = "fld_product"
    blank.getString.return_value = ""
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: blank if i == 1 else MagicMock(Name="other", getShapeType=lambda: "com.sun.star.drawing.TextShape")

    tree = _tree()
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.doc = MagicMock()

    with patch("plugin.draw.field_fill.DrawBridge") as bridge_cls, patch("plugin.draw.field_fill.build_shape_tree", return_value=tree):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = FillDrawFields().execute(
            ctx,
            fields=[
                {"name": "fld_product", "value": "Widget-7"},
                {"name": "no_such_field", "value": "x"},
            ],
        )
    assert out["status"] == "partial"
    assert out["ok_count"] == 1
    assert out["fail_count"] == 1
    assert out["results"][0]["ok"] is True
    assert out["results"][1]["ok"] is False
    blank.setString.assert_called_once_with("Widget-7")


def test_resolve_field_node_disambiguation_and_path_index():
    tree_totals = [
        {"type": "TextShape", "index": 2, "name": "Total"},
        {"type": "TextShape", "index": 3, "name": "Total"},
    ]
    node, err = resolve_field_node(tree_totals, name="Total", index=3)
    assert err is None
    assert node is not None
    assert node["index"] == 3

    node, err = resolve_field_node(tree_totals, name="Total")
    assert node is None
    assert err is not None
    assert "Several shapes named" in err
    assert "2" in err
    assert "3" in err

    tree_group = [
        {
            "type": "GroupShape",
            "index": 1,
            "children": [{"type": "TextShape", "path_index": "1.0", "fillable": True}],
        }
    ]
    node, err = resolve_field_node(tree_group, path_index="1.0")
    assert err is None
    assert node is not None
    assert node.get("path_index") == "1.0"

    node_miss, err_miss = resolve_field_node(tree_group, path_index="1.5")
    assert node_miss is None
    assert err_miss is not None
    assert "No shape at path_index" in err_miss

    tree_unique = [{"type": "TextShape", "index": 1, "name": "Single"}]
    node, err = resolve_field_node(tree_unique, name="Single", index=9)
    assert err is None
    assert node is not None
    assert node["index"] == 1

    node, err = resolve_field_node(tree_unique, index=True)  # type: ignore[arg-type]
    assert node is None
    assert err is not None
    assert "Invalid shape index" in err


def test_apply_fill_value_none_clears_text():
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    ok, detail = apply_fill_value(shape, None)
    assert ok
    shape.setString.assert_called_once_with("")
    assert "text" in detail


def test_apply_fill_value_runtime_vs_disposed_exception():
    class CustomRuntimeException(Exception):
        pass

    class CustomDisposedException(Exception):
        pass

    shape_rt = MagicMock()
    shape_rt.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    shape_rt.setString.side_effect = CustomRuntimeException("bridge error")
    ok, detail = apply_fill_value(shape_rt, "test")
    assert not ok
    assert "bridge error" in detail

    shape_disp = MagicMock()
    shape_disp.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    shape_disp.setString.side_effect = CustomDisposedException("disposed")
    with pytest.raises(CustomDisposedException):
        apply_fill_value(shape_disp, "test")


def test_fill_draw_fields_group_child_path_index():
    child = MagicMock()
    child.getShapeType.return_value = "com.sun.star.drawing.TextShape"

    group = MagicMock()
    group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    group.getCount.return_value = 1
    group.getByIndex.side_effect = lambda i: child if i == 0 else None

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.side_effect = lambda i: group if i == 0 else None

    tree = [
        {
            "type": "GroupShape",
            "index": 0,
            "children": [
                {
                    "type": "TextShape",
                    "path_index": "0.0",
                    "fillable": True,
                    "label_hint": "Lot",
                }
            ],
        }
    ]

    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.doc = MagicMock()

    with patch("plugin.draw.field_fill.DrawBridge") as bridge_cls, patch("plugin.draw.field_fill.build_shape_tree", return_value=tree):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = FillDrawFields().execute(
            ctx,
            fields=[{"label_hint": "Lot", "value": "LOT-1"}],
        )

    assert out["status"] == "ok"
    assert out["ok_count"] == 1
    assert out["fail_count"] == 0
    assert out["results"][0]["path_index"] == "0.0"
    child.setString.assert_called_once_with("LOT-1")


def test_fill_draw_fields_missing_value_does_not_clear():
    blank = MagicMock()
    blank.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    blank.Name = "fld_product"

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.side_effect = lambda i: blank if i == 0 else None

    tree = [{"type": "TextShape", "index": 0, "name": "fld_product", "fillable": True}]
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.doc = MagicMock()

    with patch("plugin.draw.field_fill.DrawBridge") as bridge_cls, patch("plugin.draw.field_fill.build_shape_tree", return_value=tree):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = FillDrawFields().execute(
            ctx,
            fields=[{"name": "fld_product"}],
        )

    assert out["status"] == "error"
    assert out["ok_count"] == 0
    assert out["fail_count"] == 1
    assert out["results"][0]["ok"] is False
    assert "has no 'value'" in out["results"][0]["error"]
    assert not blank.setString.called


def test_apply_fill_value_control_without_text_or_state_does_not_call_set_string():
    class _BareControlModel:
        pass

    class _ControlWithSetString:
        Control = _BareControlModel()
        setString = MagicMock()

        def getShapeType(self):
            return "com.sun.star.drawing.ControlShape"

    shape = _ControlWithSetString()
    ok, detail = apply_fill_value(shape, "hello")
    assert ok is False
    assert "Control cannot accept" in detail
    shape.setString.assert_not_called()


def test_fill_draw_fields_records_one_undo_step_binding_each_shape():
    class _FakeUndoManager:
        def __init__(self):
            self.depth = 0
            self.current: list = []
            self.stack: list[tuple[str, list]] = []
            self.open_titles: list[str] = []

        def isLocked(self):
            return False

        def getParent(self):
            return None

        def getAllUndoActionTitles(self):
            return tuple(title for title, _actions in reversed(self.stack))

        def enterUndoContext(self, title):
            self.depth += 1
            self.open_titles.append(title)
            if self.depth == 1:
                self.current = []

        def leaveUndoContext(self):
            self.depth -= 1
            title = self.open_titles.pop()
            if self.depth == 0 and self.current:
                self.stack.append((title, self.current))
                self.current = []

        def addUndoAction(self, action):
            if self.depth > 0:
                self.current.append(action)
            else:
                self.stack.append((action.Title, [action]))

        def undo(self):
            _title, actions = self.stack.pop()
            for action in reversed(actions):
                action.undo()
            return actions

        def redo(self, actions):
            for action in actions:
                action.redo()

    class _FakeTextShape:
        def __init__(self, name, text):
            self.Name = name
            self._text = text

        def getShapeType(self):
            return "com.sun.star.drawing.TextShape"

        def getString(self):
            return self._text

        def setString(self, value):
            self._text = value

        def getText(self):
            return self

        def createEnumeration(self):
            return None

        def getPropertySetInfo(self):
            return None

    class _FakeControlModel:
        def __init__(self, **props):
            for key, value in props.items():
                setattr(self, key, value)

        def getPropertyValue(self, name):
            return getattr(self, name)

        def setPropertyValue(self, name, value):
            setattr(self, name, value)

    class _FakeControlShape:
        def __init__(self, model):
            self.Control = model

        def getShapeType(self):
            return "com.sun.star.drawing.ControlShape"

    tb1 = _FakeTextShape("box_a", "old A")
    tb2 = _FakeTextShape("box_b", "old B")
    chk = _FakeControlShape(_FakeControlModel(State=1))
    inp = _FakeControlShape(_FakeControlModel(Text="old input"))
    shapes = [tb1, tb2, chk, inp]

    page = MagicMock()
    page.getCount.return_value = len(shapes)
    page.getByIndex.side_effect = lambda i: shapes[i]

    um = _FakeUndoManager()
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.doc = MagicMock()
    ctx.doc.getUndoManager.return_value = um

    tree = [
        {"type": "TextShape", "index": 0, "name": "box_a", "fillable": True},
        {"type": "TextShape", "index": 1, "name": "box_b", "fillable": True},
        {"type": "ControlShape", "index": 2, "name": "chk", "control": {"type": "checkbox", "name": "chk", "state": 1}},
        {"type": "ControlShape", "index": 3, "name": "inp", "control": {"type": "text", "name": "inp", "text": "old input"}},
    ]

    with patch("plugin.draw.field_fill.DrawBridge") as bridge_cls, patch("plugin.draw.field_fill.build_shape_tree", return_value=tree):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = FillDrawFields().execute(
            ctx,
            fields=[
                {"name": "box_a", "value": "new A"},
                {"name": "missing", "value": "x"},
                {"name": "box_b", "value": "new B"},
                {"name": "chk", "value": 0},
                {"name": "inp", "value": "new input"},
            ],
        )

    assert out["status"] == "partial"
    assert out["ok_count"] == 4
    assert out["fail_count"] == 1
    assert len(um.stack) == 1
    assert (tb1.getString(), tb2.getString(), chk.Control.State, inp.Control.Text) == ("new A", "new B", 0, "new input")

    actions = um.undo()
    assert (tb1.getString(), tb2.getString(), chk.Control.State, inp.Control.Text) == ("old A", "old B", 1, "old input")

    um.redo(actions)
    assert (tb1.getString(), tb2.getString(), chk.Control.State, inp.Control.Text) == ("new A", "new B", 0, "new input")
