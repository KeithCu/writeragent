# WriterAgent — unit tests for align/distribute/graphic/diagram tools
# SPDX-License-Identifier: GPL-3.0-or-later

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.draw.shapes import AlignShapes, CreateDiagram, DistributeShapes
from plugin.framework.tool import prepare_tool_call
from plugin.tests.testing_utils import DisposedException


class _Pos:
    def __init__(self, x, y):
        self.X = x
        self.Y = y


class _Size:
    def __init__(self, w, h):
        self.Width = w
        self.Height = h


class _Shape:
    def __init__(self, x, y, w, h):
        self._pos = _Pos(x, y)
        self._size = _Size(w, h)

    def getPosition(self):
        return self._pos

    def getSize(self):
        return self._size

    def setPosition(self, point):
        self._pos = _Pos(point.X, point.Y)

    def getShapeType(self):
        return "com.sun.star.drawing.RectangleShape"


def test_align_shapes_left():
    shapes = [_Shape(100, 0, 50, 10), _Shape(200, 5, 50, 10)]
    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: shapes[i]
    ctx = MagicMock()
    ctx.active_page_index = 0
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("com.sun.star.awt.Point", lambda x, y: _Pos(x, y), create=True):
            out = AlignShapes().execute(ctx, indices=[0, 1], alignment="left")
    assert out["status"] == "ok"
    assert shapes[0]._pos.X == 100
    assert shapes[1]._pos.X == 100


def test_align_shapes_needs_two():
    out = AlignShapes().execute(MagicMock(), indices=[0], alignment="left")
    assert out["status"] == "error"


def test_distribute_shapes_needs_three():
    out = DistributeShapes().execute(MagicMock(), indices=[0, 1], axis="horizontal")
    assert out["status"] == "error"


def test_create_diagram_reuses_upsert():
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.doc.hasControllersLocked.return_value = False
    um = ctx.doc.getUndoManager.return_value
    um.isLocked.return_value = False
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert, patch("plugin.draw.shapes._execute_connect_shapes") as mock_conn:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0},
                {"status": "ok", "index": 1},
            ]
            mock_conn.return_value = {"status": "ok", "index": 2}
            out = CreateDiagram().execute(
                ctx,
                layout="horizontal_flow",
                nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                connections=[{"from": "a", "to": "b"}],
            )
    assert out["status"] == "ok"
    assert out["layout"] == "horizontal_flow"
    assert out["id_to_index"] == {"a": 0, "b": 1}
    assert len(out["connections"]) == 1
    assert mock_upsert.call_count == 2
    first_kw = mock_upsert.call_args_list[0].kwargs
    second_kw = mock_upsert.call_args_list[1].kwargs
    assert first_kw["width"] > 100 and first_kw["height"] > 100
    assert second_kw["width"] > 100 and second_kw["height"] > 100
    assert first_kw["x"] < second_kw["x"]
    assert first_kw["y"] == second_kw["y"]
    assert first_kw["invalidate"] is False
    assert second_kw["invalidate"] is False
    assert isinstance(first_kw["taken_names"], set)
    assert first_kw["taken_names"] is second_kw["taken_names"]
    ctx.doc.lockControllers.assert_called_once()
    ctx.doc.unlockControllers.assert_called_once()
    um.enterUndoContext.assert_called_once()
    um.leaveUndoContext.assert_called_once()


def test_create_diagram_numeric_ids_pass_connection_check():
    """Up-front validation compares string forms, like id_to_index does."""
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    prepared = prepare_tool_call(
        CreateDiagram(),
        SimpleNamespace(doc_type="impress", caller=None),
        "shape_create_diagram",
        {
            "nodes": [{"id": 1, "text": "A"}, {"id": 2, "text": "B"}],
            "connections": [{"from": 1, "to": "2"}],
        },
    )
    assert prepared.error is None
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert, patch("plugin.draw.shapes._execute_connect_shapes") as mock_conn:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0},
                {"status": "ok", "index": 1},
            ]
            mock_conn.return_value = {"status": "ok", "index": 2}
            out = CreateDiagram().execute(ctx, **prepared.kwargs)
    assert out["status"] == "ok"
    assert out["layout"] == "horizontal_flow"
    assert len(out["connections"]) == 1


def test_create_diagram_unknown_connection_creates_nothing():
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert:
            out = CreateDiagram().execute(
                ctx,
                layout="horizontal_flow",
                nodes=[{"id": "a", "text": "A"}],
                connections=[{"from": "a", "to": "missing"}],
            )
            mock_upsert.assert_not_called()
    assert out["status"] == "error"


def test_create_diagram_invalid_connection_arrowhead_creates_nothing():
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert:
            out = CreateDiagram().execute(
                ctx,
                layout="horizontal_flow",
                nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                connections=[{"from": "a", "to": "b", "line_end": "triangle"}],
            )
            mock_upsert.assert_not_called()
    assert out["status"] == "error"
    assert out["code"] == "INVALID_PARAM"
    assert "line_end" in out["message"]


def test_create_diagram_null_arrowhead_is_omitted():
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert, patch("plugin.draw.shapes._execute_connect_shapes") as mock_conn:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0},
                {"status": "ok", "index": 1},
            ]
            mock_conn.return_value = {"status": "ok", "index": 2}
            out = CreateDiagram().execute(
                ctx,
                layout="horizontal_flow",
                nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                connections=[{"from": "a", "to": "b", "line_start": None, "line_end": "arrow"}],
            )
    assert out["status"] == "ok"
    conn_kw = mock_conn.call_args.kwargs
    assert conn_kw["line_end"] == "arrow"
    assert "line_start" not in conn_kw


def _align_page(side_effect):
    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = side_effect
    ctx = MagicMock()
    ctx.active_page_index = 0
    return page, ctx


def test_align_shapes_disposed_propagates():
    page, ctx = _align_page(DisposedException("closed"))
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(DisposedException):
            AlignShapes().execute(ctx, indices=[0, 1], alignment="left")


def test_align_shapes_bad_index_propagates():
    page, ctx = _align_page(IndexError("bad"))
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = AlignShapes().execute(ctx, indices=[0, 1], alignment="left")
    assert out["status"] == "error"


def test_distribute_shapes_disposed_propagates():
    shapes = [_Shape(0, 0, 10, 10), _Shape(20, 0, 10, 10), _Shape(40, 0, 10, 10)]
    page = MagicMock()

    def get_by_index(i):
        if i == 1:
            raise DisposedException("closed")
        return shapes[i]

    page.getByIndex.side_effect = get_by_index
    page.getCount.return_value = 3
    ctx = MagicMock()
    ctx.active_page_index = 0
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(DisposedException):
            DistributeShapes().execute(ctx, indices=[0, 1, 2], axis="horizontal")


def test_create_diagram_connector_failure_removes_connectors():
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    shapes = [MagicMock(), MagicMock(), MagicMock()]
    page.getByIndex.side_effect = shapes
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert, patch("plugin.draw.shapes._execute_connect_shapes") as conn_cls:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0},
                {"status": "ok", "index": 1},
            ]
            conn_cls.side_effect = [
                {"status": "ok", "index": 2},
                {"status": "error", "message": "connector failed"},
            ]
            out = CreateDiagram().execute(
                ctx,
                layout="horizontal_flow",
                nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                connections=[{"from": "a", "to": "b"}, {"from": "b", "to": "a"}],
            )
    assert out["status"] == "error"
    assert [c.args[0] for c in page.remove.call_args_list] == list(reversed(shapes))


def test_create_diagram_cleanup_reraises_disposed():
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    page.getByIndex.return_value = MagicMock()
    page.remove.side_effect = DisposedException("closed")
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0},
                {"status": "error", "message": "second node failed"},
            ]
            with pytest.raises(DisposedException):
                CreateDiagram().execute(
                    ctx,
                    layout="horizontal_flow",
                    nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                )


def test_create_diagram_cleanup_continues_past_live_runtime_exception():
    """A live-document RuntimeException on one remove must not strand the rest."""

    class RuntimeException(Exception):
        pass

    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    shapes = [MagicMock(), MagicMock()]
    page.getByIndex.side_effect = shapes
    page.remove.side_effect = [RuntimeException("busy"), None]
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0},
                {"status": "ok", "index": 1},
                {"status": "error", "message": "third node failed"},
            ]
            out = CreateDiagram().execute(
                ctx,
                layout="horizontal_flow",
                nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}, {"id": "c", "text": "C"}],
            )
    assert out["status"] == "error"
    assert [c.args[0] for c in page.remove.call_args_list] == list(reversed(shapes))


def test_create_diagram_exception_on_node_2_removes_node_1():
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.doc.hasControllersLocked.return_value = False
    um = ctx.doc.getUndoManager.return_value
    um.isLocked.return_value = False
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    node1 = MagicMock()
    page.getByIndex.side_effect = [node1]
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0, "name": "Shape1"},
                RuntimeError("boom"),
            ]
            with pytest.raises(RuntimeError, match="boom"):
                CreateDiagram().execute(
                    ctx,
                    layout="horizontal_flow",
                    nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                )
    page.remove.assert_called_once_with(node1)
    ctx.doc.lockControllers.assert_called_once()
    ctx.doc.unlockControllers.assert_called_once()
    um.enterUndoContext.assert_called_once()
    um.leaveUndoContext.assert_called_once()


def test_create_diagram_disposal_on_node_2_skips_rollback():
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    page.getByIndex.return_value = MagicMock()
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0, "name": "Shape1"},
                DisposedException("closed"),
            ]
            with pytest.raises(DisposedException):
                CreateDiagram().execute(
                    ctx,
                    layout="horizontal_flow",
                    nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                )
    page.remove.assert_not_called()


def test_create_diagram_writer_invalidates_once_after_unlock():
    events: list[str] = []
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.doc.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"
    ctx.doc.hasControllersLocked.return_value = False
    ctx.doc.lockControllers.side_effect = lambda: events.append("lock")
    ctx.doc.unlockControllers.side_effect = lambda: events.append("unlock")
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes._try_writer_invalidate_and_pump", side_effect=lambda _d: events.append("invalidate")),
        patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert,
        patch("plugin.draw.shapes._execute_connect_shapes") as mock_conn,
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        mock_upsert.side_effect = [{"status": "ok", "index": 0}, {"status": "ok", "index": 1}]
        mock_conn.return_value = {"status": "ok", "index": 2}
        out = CreateDiagram().execute(
            ctx,
            layout="horizontal_flow",
            nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
            connections=[{"from": "a", "to": "b"}],
        )
    assert out["status"] == "ok"
    assert events == ["lock", "unlock", "invalidate"]


def test_create_diagram_reads_connector_bound_rect_after_unlock():
    events: list[str] = []
    ctx = MagicMock()
    ctx.active_page_index = 0
    ctx.doc.supportsService.return_value = False
    ctx.doc.hasControllersLocked.return_value = False
    ctx.doc.lockControllers.side_effect = lambda: events.append("lock")
    ctx.doc.unlockControllers.side_effect = lambda: events.append("unlock")
    node1 = MagicMock()
    node2 = MagicMock()
    conn_shape = MagicMock()
    conn_shape.getPropertyValue.side_effect = lambda prop: events.append("bound_rect") if prop == "BoundRect" else 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    page.getByIndex.side_effect = [node1, node2, conn_shape]
    with (
        patch("plugin.draw.shapes.DrawBridge") as bridge_cls,
        patch("plugin.draw.shapes.WriterCompoundUndo"),
        patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert,
        patch("plugin.draw.shapes._execute_connect_shapes") as mock_conn,
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        mock_upsert.side_effect = [
            {"status": "ok", "index": 0, "name": "Shape1"},
            {"status": "ok", "index": 1, "name": "Shape2"},
        ]
        mock_conn.return_value = {"status": "ok", "index": 2, "name": "Shape3"}
        out = CreateDiagram().execute(
            ctx,
            layout="horizontal_flow",
            nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
            connections=[{"from": "a", "to": "b"}],
        )
    assert out["status"] == "ok"
    assert events == ["lock", "unlock", "bound_rect"]
    node1.getPropertyValue.assert_not_called()
    node2.getPropertyValue.assert_not_called()


def test_connect_shapes_failure_removes_connector_and_raises():
    """A failed connect removes the connector under UndoLock, then lets execute_safe report the error."""
    from plugin.draw.shapes import ConnectShapes

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    um = ctx.doc.getUndoManager.return_value
    # UndoLock leaves a locked manager alone, so the mock has to report the lock it took.
    um.isLocked.side_effect = lambda: um.lock.call_count > um.unlock.call_count
    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: MagicMock()
    connector = MagicMock()
    connector.setPropertyValue.side_effect = ValueError("bad end shape")
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch("plugin.draw.shapes.create_shape", return_value=connector):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(ValueError, match="bad end shape"):
            ConnectShapes().execute(ctx, start=0, end=1)
    page.remove.assert_called_once_with(connector)
    um.lock.assert_called_once()
    um.unlock.assert_called_once()


def test_connect_shapes_disposal_skips_cleanup():
    from plugin.draw.shapes import ConnectShapes

    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: MagicMock()
    connector = MagicMock()
    connector.setPropertyValue.side_effect = DisposedException("closed")
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls, patch("plugin.draw.shapes.create_shape", return_value=connector):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(DisposedException):
            ConnectShapes().execute(ctx, start=0, end=1)
    page.remove.assert_not_called()


def test_create_diagram_connection_line_end_enum_folds():
    prep = prepare_tool_call(
        CreateDiagram(),
        SimpleNamespace(doc_type="draw"),
        "shape_create_diagram",
        {
            "nodes": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
            "connections": [{"from": "a", "to": "b", "line_end": "Arrow", "start_side": "Bottom", "end_side": "Top"}],
        },
    )
    assert prep.error is None
    assert prep.kwargs["connections"][0]["line_end"] == "arrow"
    assert prep.kwargs["connections"][0]["start_side"] == "bottom"
    assert prep.kwargs["connections"][0]["end_side"] == "top"


@pytest.mark.parametrize("field,bad_value", [("start_side", "diagonal"), ("end_side", ""), ("start_side", ["top"])])
def test_create_diagram_invalid_connection_side_creates_nothing(field, bad_value):
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert:
            out = CreateDiagram().execute(
                ctx,
                layout="horizontal_flow",
                nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                connections=[{"from": "a", "to": "b", field: bad_value}],
            )
            mock_upsert.assert_not_called()
    assert out["status"] == "error"
    assert out["code"] == "INVALID_PARAM"
    assert field in out["message"]


def test_create_diagram_forwards_connection_sides_and_omits_null():
    ctx = MagicMock()
    ctx.active_page_index = 0
    page = MagicMock()
    page.Width = 28000
    page.Height = 15750
    page.getCount.return_value = 0
    with patch("plugin.draw.shapes.DrawBridge") as bridge_cls:
        bridge_cls.return_value.get_pages.return_value.getByIndex.return_value = page
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with patch("plugin.draw.shapes._execute_upsert_shape") as mock_upsert, patch("plugin.draw.shapes._execute_connect_shapes") as mock_conn:
            mock_upsert.side_effect = [
                {"status": "ok", "index": 0},
                {"status": "ok", "index": 1},
            ]
            mock_conn.return_value = {"status": "ok", "index": 2}
            out = CreateDiagram().execute(
                ctx,
                layout="horizontal_flow",
                nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                connections=[{"from": "a", "to": "b", "start_side": "bottom", "end_side": None}],
            )
    assert out["status"] == "ok"
    conn_kw = mock_conn.call_args.kwargs
    assert conn_kw["start_side"] == "bottom"
    assert "end_side" not in conn_kw
