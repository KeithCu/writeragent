# WriterAgent - tests for python_run_script image handling

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import struct
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import uno  # noqa: F401
from com.sun.star.awt import Point, Size

from plugin.calc.python.image_egress import (
    _DRAW_GRAPHIC_SERVICE,
    _IMAGE_ANNOTATION_PREFIX,
    _PLOT_SHAPE_NAME_PREFIX,
    _PLOT_TAG_ATTR,
    ImageEgressError,
    _PlotTag,
    _aspect_ratio_changed,
    _attach_to_newest_undo,
    _format_plot_tag,
    _intrinsic_aspect,
    _parse_plot_tag,
    _plot_slot_index,
    _plot_slot_name,
    _read_image_bytes,
    _shape_anchor_matches_cell,
    insert_image_result_on_sheet,
)
from plugin.tests.testing_utils import CalcCellStub
from plugin.calc.python.venv import RunVenvPythonScript
from plugin.scripting.payload_codec import PAYLOAD_IMAGE


def _make_png_payload(w: int, h: int) -> dict[str, Any]:
    header = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        + struct.pack(">II", w, h)
        + b"\x08\x06\x00\x00\x00\x00\x00\x00\x00"
    )
    return {
        "__wa_payload__": PAYLOAD_IMAGE,
        "format": "png",
        "data": header,
    }

_IMAGE_PAYLOAD = {
    "__wa_payload__": PAYLOAD_IMAGE,
    "format": "svg",
    "data": b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
}


def _plot_tag(data: bytes, col: int, row: int, anchor: tuple[int, int] | None = None, *, by_formula: bool = True) -> str:
    """Owner, anchor, digest, and formula mark the =PY() egress path writes for *data* at (col, row)."""
    return _format_plot_tag(
        (col, row), anchor or (col, row), hashlib.sha256(data).hexdigest(), by_formula=by_formula
    )


class _AttrContainer:
    """Name container standing in for a shape's UserDefinedAttributes."""

    def __init__(self) -> None:
        self.items: dict[str, Any] = {}

    def hasByName(self, name: str) -> bool:
        return name in self.items

    def getByName(self, name: str) -> Any:
        return self.items[name]

    def insertByName(self, name: str, value: Any) -> None:
        self.items[name] = value

    def replaceByName(self, name: str, value: Any) -> None:
        self.items[name] = value


def _set_tag(shape: Any, tag: str | None) -> None:
    """Set (or with None, clear) the wa-plot tag on a stub shape."""
    attrs = _AttrContainer()
    if tag is not None:
        attrs.items[_PLOT_TAG_ATTR] = SimpleNamespace(Value=tag)
    shape.props["UserDefinedAttributes"] = attrs


def _get_tag(shape: Any) -> str | None:
    item = shape.props["UserDefinedAttributes"].items.get(_PLOT_TAG_ATTR)
    return None if item is None else item.Value


def _graphic(width: int, height: int) -> Any:
    """Stand-in for a shape's Graphic whose logical size gives its aspect."""
    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: Size(width, height) if name == "Size100thMM" else None
    return graphic


def test_calc_image_result_inserts_on_sheet():
    tool = RunVenvPythonScript()
    ctx = MagicMock()
    ctx.doc_type = "calc"
    ctx.ctx = MagicMock()
    target = MagicMock(name="target_doc")
    ctx.doc = target

    with (
        patch("plugin.calc.python.venv.run_code_in_user_venv", return_value={"status": "ok", "result": _IMAGE_PAYLOAD}),
        patch("plugin.calc.python.venv.write_image_payload_to_temp", return_value="/tmp/plot.svg"),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs),
        ) as main_thread,
        patch("plugin.calc.python.venv.insert_image_result_on_sheet") as insert,
        patch("plugin.calc.calc_addin_data.configured_python_max_data_cells", return_value=10000),
        patch("os.unlink") as mock_unlink,
    ):
        out = tool.execute(ctx, code="import matplotlib.pyplot as plt\nplt.plot([1])")

    assert out["status"] == "ok"
    assert out.get("image_inserted") is True
    assert "image_path" not in out
    assert "image_paths" not in out
    assert "active sheet" in out["message"]
    assert main_thread.call_count == 1
    insert.assert_called_once_with(_IMAGE_PAYLOAD, doc=target, image_index=0, image_path="/tmp/plot.svg", image_count=1)
    mock_unlink.assert_called_once_with("/tmp/plot.svg")


def test_stdout_and_result_survives_image_result():
    tool = RunVenvPythonScript()
    ctx = MagicMock()
    ctx.doc_type = "calc"
    ctx.ctx = MagicMock()
    target = MagicMock(name="target_doc")
    ctx.doc = target

    payload = {"status": "ok", "result": [_IMAGE_PAYLOAD, 42], "stdout": "printed output\n"}
    with (
        patch("plugin.calc.python.venv.run_code_in_user_venv", return_value=payload),
        patch("plugin.calc.python.venv.write_image_payload_to_temp", return_value="/tmp/plot.svg"),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs),
        ),
        patch("plugin.calc.python.venv.insert_image_result_on_sheet"),
        patch("plugin.calc.calc_addin_data.configured_python_max_data_cells", return_value=10000),
        patch("os.unlink"),
    ):
        out = tool.execute(ctx, code="print('printed output'); plt.plot([1]); result = 42")

    assert out["status"] == "ok"
    assert out["stdout"] == "printed output\n"
    assert out["result"] == ["<image>", 42]


def test_write_image_payload_to_temp_not_called_from_egress_when_image_path_supplied():
    doc = MagicMock()
    sheet = MagicMock()
    draw_page = MagicMock()
    sheet.DrawPage = draw_page
    sheets = MagicMock()
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = sheet
    doc.getSheets.return_value = sheets
    doc.getCurrentController.return_value = None
    shape = MagicMock()
    doc.createInstance.return_value = shape

    with (
        patch("plugin.calc.python.image_egress.write_image_payload_to_temp") as mock_write,
        patch("plugin.calc.python.image_egress._unlink_temp_image") as mock_unlink,
        patch("uno.systemPathToFileUrl", return_value="file:///tmp/supplied.svg"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, doc=doc, image_path="/tmp/supplied.svg")

    mock_write.assert_not_called()
    shape.setPropertyValue.assert_called_with("GraphicURL", "file:///tmp/supplied.svg")
    # Egress did not create the temp file, so it must not unlink it
    mock_unlink.assert_not_called()



def test_calc_image_insert_failure_is_not_success():
    """A missing sheet or draw page must not report the plot as inserted."""
    tool = RunVenvPythonScript()
    ctx = MagicMock()
    ctx.doc_type = "calc"
    ctx.ctx = MagicMock()
    ctx.doc = MagicMock(name="target_doc")

    with (
        patch("plugin.calc.python.venv.run_code_in_user_venv", return_value={"status": "ok", "result": _IMAGE_PAYLOAD}),
        patch("plugin.calc.python.venv.write_image_payload_to_temp", return_value="/tmp/plot.svg"),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs),
        ),
        patch(
            "plugin.calc.python.venv.insert_image_result_on_sheet",
            side_effect=ImageEgressError("target sheet has no DrawPage; image was not inserted"),
        ),
        patch("plugin.calc.calc_addin_data.configured_python_max_data_cells", return_value=10000),
    ):
        out = tool.execute(ctx, code="import matplotlib.pyplot as plt\nplt.plot([1])")

    assert out["status"] == "error"
    assert out["image_inserted"] is False
    assert "not inserted" in out["message"]
    assert "active sheet" not in out["message"]


def test_all_plot_inserts_fail_reports_first_error_and_keeps_every_temp():
    tool = RunVenvPythonScript()
    ctx = MagicMock()
    ctx.doc_type = "calc"
    ctx.ctx = MagicMock()
    ctx.doc = MagicMock(name="target_doc")
    two_images = {
        "__writeragent_type__": "image_list",
        "items": [_IMAGE_PAYLOAD, _IMAGE_PAYLOAD],
    }

    with (
        patch("plugin.calc.python.venv.run_code_in_user_venv", return_value={"status": "ok", "result": two_images}),
        patch("plugin.calc.python.venv.write_image_payload_to_temp", side_effect=["/tmp/p0.svg", "/tmp/p1.svg"]),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs),
        ),
        patch(
            "plugin.calc.python.venv.insert_image_result_on_sheet",
            side_effect=[ImageEgressError("e1"), ImageEgressError("e2")],
        ),
        patch("plugin.calc.python.venv.os.unlink") as mock_unlink,
        patch("plugin.calc.calc_addin_data.configured_python_max_data_cells", return_value=10000),
    ):
        out = tool.execute(ctx, code="import matplotlib.pyplot as plt\nplt.plot([1])")

    assert out["status"] == "error"
    assert out["message"] == "Plot was not inserted: e1"
    assert out["plot_error"] == "e1; e2"
    assert out["image_paths"] == ["/tmp/p0.svg", "/tmp/p1.svg"]
    assert out["image_path"] == out["image_paths"]
    mock_unlink.assert_not_called()


def test_writer_image_result_returns_path_only():
    tool = RunVenvPythonScript()
    ctx = MagicMock()
    ctx.doc_type = "writer"
    ctx.ctx = MagicMock()

    with (
        patch("plugin.calc.python.venv.run_code_in_user_venv", return_value={"status": "ok", "result": _IMAGE_PAYLOAD}),
        patch("plugin.calc.python.venv.write_image_payload_to_temp", return_value="/tmp/plot.svg"),
        patch("plugin.calc.python.venv.insert_image_result_on_sheet"),
        patch("plugin.calc.calc_addin_data.configured_python_max_data_cells", return_value=10000),
    ):
        out = tool.execute(ctx, code="import matplotlib.pyplot as plt\nplt.plot([1])")

    assert out["status"] == "ok"
    assert out.get("image_inserted") is None
    assert out["image_path"] == "/tmp/plot.svg"


def test_insert_image_result_on_sheet_none_doc_is_failure():
    """A missing document is an insert failure, not a silent success."""
    with (
        patch("plugin.scripting.document_scripts.get_calc_document_from_ctx") as front_window,
        pytest.raises(ImageEgressError, match="no Calc document"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD)
    # The front window is never used as a fallback.
    front_window.assert_not_called()


def test_insert_image_result_on_sheet_active_sheet_fallback():
    """Fallback to getSheets().getByIndex(0) when getCurrentController is None."""
    doc = MagicMock()
    doc.getCurrentController.return_value = None
    sheet = MagicMock()
    draw_page = MagicMock()
    sheet.DrawPage = draw_page
    sheets = MagicMock()
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = sheet
    doc.getSheets.return_value = sheets
    shape = MagicMock()
    doc.createInstance.return_value = shape

    with (
        patch("plugin.calc.python.image_egress.write_image_payload_to_temp", return_value="/tmp/chart.svg"),
        patch("uno.systemPathToFileUrl", return_value="file:///tmp/chart.svg"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, doc=doc)

    assert draw_page.add.call_count == 1
    shape.setPropertyValue.assert_called_with("GraphicURL", "file:///tmp/chart.svg")


def test_insert_image_result_on_sheet_background_thread_marshaling():
    """When called off main thread, insert_image_result_on_sheet posts asynchronously to main thread."""
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.post") as post_main,
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD)

    assert post_main.call_count == 1


def test_insert_image_result_on_sheet_uses_passed_doc_not_front_window():
    front = MagicMock(name="front")
    target = MagicMock(name="target")
    sheet = MagicMock()
    cell = MagicMock()
    draw_page = MagicMock()
    sheet.DrawPage = draw_page
    target.getCurrentController.return_value = MagicMock(getActiveSheet=MagicMock(return_value=None))
    with (
        patch("plugin.scripting.document_scripts.get_calc_document_from_ctx", return_value=front),
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (0, 0)),
        ) as locate,
        patch("plugin.calc.python.image_egress.write_image_payload_to_temp", return_value="/tmp/chart.svg"),
        patch("uno.systemPathToFileUrl", return_value="file:///tmp/chart.svg"),
        patch("plugin.calc.python.image_egress.get_cell_geometry", return_value=(MagicMock(), MagicMock(Width=5000, Height=4000))),
    ):
        target.createInstance.return_value = MagicMock()
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=target)
    locate.assert_called()
    assert locate.call_args[0][0] is target


def test_insert_image_result_on_sheet_aborts_when_formula_location_fails_for_code():
    """When code is supplied and formula cell location fails, image egress aborts without inserting on active sheet."""
    doc = MagicMock()
    ctrl = MagicMock()
    active_sheet = MagicMock()
    draw_page = MagicMock()
    active_sheet.DrawPage = draw_page
    ctrl.getActiveSheet.return_value = active_sheet
    doc.getCurrentController.return_value = ctrl

    code = "import matplotlib.pyplot as plt; plt.plot([1, 2, 3])"

    with (
        patch("plugin.calc.python.image_egress.locate_formula_cell_in_doc", return_value=None),
        patch("plugin.calc.python.image_egress.write_image_payload_to_temp") as mock_write,
        pytest.raises(ImageEgressError, match="could not locate formula cell"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code=code, doc=doc)

    # Must abort before writing temp file or adding shape to active sheet's DrawPage
    mock_write.assert_not_called()
    draw_page.add.assert_not_called()


def test_shape_anchor_matches_by_address_not_identity():
    """Reuse must key off sheet/col/row, not UNO object identity."""
    cell_a = CalcCellStub(col=3, row=6)
    cell_same = CalcCellStub(col=3, row=6)
    cell_other = CalcCellStub(col=0, row=0)
    shape = MagicMock()
    shape.getPropertyValue.return_value = cell_a
    assert _shape_anchor_matches_cell(shape, cell_same)
    assert not _shape_anchor_matches_cell(shape, cell_other)


def test_page_anchored_shape_matches_no_cell():
    """A page-anchored shape's Anchor is the sheet; its range starts at 0,0 but it is not A1."""

    class _SheetAnchor:
        def supportsService(self, name):
            return name == "com.sun.star.sheet.Spreadsheet"

        def getRangeAddress(self):
            return MagicMock(Sheet=None, StartColumn=0, StartRow=0)

    shape = MagicMock()
    shape.getPropertyValue.return_value = _SheetAnchor()
    assert not _shape_anchor_matches_cell(shape, CalcCellStub(col=0, row=0))


class _AnchoredShape:
    """Minimal draw shape for reuse checks (service + name + anchor)."""

    def __init__(self, service: str, name: str, anchor: CalcCellStub):
        self.service = service
        self.props: dict[str, object] = {
            "Name": name,
            "Anchor": anchor,
            "ResizeWithCell": False,
            "UserDefinedAttributes": _AttrContainer(),
        }

    def supportsService(self, service: str) -> bool:
        return service == self.service

    def getPropertyValue(self, key: str):
        return self.props.get(key)

    def setPropertyValue(self, key: str, value: object) -> None:
        self.props[key] = value
        if key == "GraphicURL":
            # A GraphicURL set that returns has stored a picture. Tests that
            # model a failed load replace this method and leave Graphic empty.
            self.props["Graphic"] = _graphic(10000, 6000)

    def setSize(self, size: object) -> None:
        self.props["Size"] = size

    def getSize(self):
        return self.props.get("Size")

    def setPosition(self, pos: object) -> None:
        self.props["Position"] = pos

    def getPosition(self):
        return self.props.get("Position")


class _SheetStub:
    """Sheet stub with drawing page, optional table layout, and row/column visibility."""

    def __init__(
        self,
        page: _DrawPage,
        *,
        table_layout: int = 0,
        rows_visible: bool = True,
        cols_visible: bool = True,
        formulas: dict[tuple[int, int], str] | None = None,
    ):
        self.DrawPage = page
        self.TableLayout = table_layout
        self._rows_visible = rows_visible
        self._cols_visible = cols_visible
        self._formulas = formulas or {}

    def getCellByPosition(self, col: int, row: int):
        formula = self._formulas.get((col, row), "")
        return SimpleNamespace(getFormula=lambda: formula)

    def getPropertyValue(self, name: str):
        if name == "TableLayout":
            return self.TableLayout
        return None

    def getRows(self):
        row = MagicMock()
        row.IsVisible = self._rows_visible
        rows = MagicMock()
        rows.getByIndex.return_value = row
        return rows

    def getColumns(self):
        col = MagicMock()
        col.IsVisible = self._cols_visible
        cols = MagicMock()
        cols.getByIndex.return_value = col
        return cols


class _DrawPage:
    def __init__(self, shapes: list):
        self.shapes = list(shapes)
        self.added: list = []

    def getCount(self) -> int:
        return len(self.shapes)

    def getByIndex(self, index: int):
        return self.shapes[index]

    def add(self, shape) -> None:
        self.added.append(shape)
        self.shapes.append(shape)

    def remove(self, shape) -> None:
        if shape in self.shapes:
            self.shapes.remove(shape)


@contextmanager
def _sheet_insert_ctx(
    sheet: Any = None,
    cell: Any = None,
    *,
    temp_path: str | list[str] = "/tmp/chart.svg",
    geometry: tuple[Any, Any] | Exception | None = None,
):
    """Patch temp-file/UNO URL egress, optional cell location, and optional geometry (reuse skips geometry)."""
    with ExitStack() as stack:
        if cell is not None:
            stack.enter_context(
                patch(
                    "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
                    return_value=(sheet, cell, (cell._row, cell._col)),
                )
            )
        if isinstance(temp_path, list):
            stack.enter_context(
                patch("plugin.calc.python.image_egress.write_image_payload_to_temp", side_effect=temp_path)
            )
            stack.enter_context(patch("uno.systemPathToFileUrl", side_effect=[f"file://{p}" for p in temp_path]))
        else:
            stack.enter_context(
                patch("plugin.calc.python.image_egress.write_image_payload_to_temp", return_value=temp_path)
            )
            stack.enter_context(patch("uno.systemPathToFileUrl", return_value=f"file://{temp_path}"))
        if geometry is not None:
            geom_kw = {"side_effect": geometry} if isinstance(geometry, Exception) else {"return_value": geometry}
            stack.enter_context(patch("plugin.calc.python.image_egress.get_cell_geometry", **geom_kw))
        yield


def _insert_at_cell(
    cell: CalcCellStub,
    page: _DrawPage,
    *,
    image_index: int = 0,
    image_count: int | None = None,
) -> MagicMock:
    target = MagicMock(name="target")
    sheet = MagicMock()
    sheet.DrawPage = page
    target.getCurrentController.return_value = None
    with _sheet_insert_ctx(sheet, cell, geometry=(MagicMock(), MagicMock(Width=5000, Height=4000))):
        target.createInstance.return_value = MagicMock()
        insert_image_result_on_sheet(
            _IMAGE_PAYLOAD,
            code="plt.show()",
            doc=target,
            image_index=image_index,
            image_count=image_count,
        )
    return target


def test_reuse_does_not_clobber_user_image_or_other_shape():
    """A photo or rectangle anchored at the cell is not overwritten."""
    cell = CalcCellStub(col=3, row=6)
    other = CalcCellStub(col=0, row=0)
    user_image = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "Picture 1", cell)
    rectangle = _AnchoredShape("com.sun.star.drawing.RectangleShape", "Box", cell)
    other_plot = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, other)
    page = _DrawPage([user_image, rectangle, other_plot])

    target = _insert_at_cell(cell, page)

    assert "GraphicURL" not in user_image.props
    assert "GraphicURL" not in rectangle.props
    assert "GraphicURL" not in other_plot.props
    target.createInstance.assert_called_once_with(_DRAW_GRAPHIC_SERVICE)
    assert page.added
    page.added[0].setPropertyValue.assert_any_call("GraphicURL", "file:///tmp/chart.svg")
    page.added[0].setPropertyValue.assert_any_call("Name", _PLOT_SHAPE_NAME_PREFIX)


def test_reuse_replaces_named_plot_shape_only():
    """The next plot updates the WriterAgentPlot graphic at that cell."""
    cell = CalcCellStub(col=3, row=6)
    plot = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    user_image = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "Picture 1", cell)
    page = _DrawPage([user_image, plot])

    target = _insert_at_cell(cell, page)

    assert plot.props["GraphicURL"] == "file:///tmp/chart.svg"
    assert "GraphicURL" not in user_image.props
    target.createInstance.assert_not_called()
    assert page.added == []


def test_two_plots_in_single_call_create_distinct_shapes():
    """Two payloads at the same cell produce two shapes with distinct slot names and offsets."""
    cell = CalcCellStub(col=3, row=6)
    page = _DrawPage([])

    shape0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    shape1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", cell)

    def _create_inst(_srv):
        return shape0 if not page.shapes else shape1

    target = MagicMock(name="target")
    target.createInstance.side_effect = _create_inst
    target.getCurrentController.return_value = None

    sheet = MagicMock()
    sheet.DrawPage = page

    with _sheet_insert_ctx(
        sheet,
        cell,
        temp_path=["/tmp/chart0.svg", "/tmp/chart1.svg"],
        geometry=(MagicMock(X=1000, Y=2000), MagicMock(Width=5000, Height=4000)),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=target, image_index=0)
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=target, image_index=1)

    assert len(page.shapes) == 2
    assert shape0.props["GraphicURL"] == "file:///tmp/chart0.svg"
    assert shape1.props["GraphicURL"] == "file:///tmp/chart1.svg"
    assert shape0.props["Name"] == f"{_PLOT_SHAPE_NAME_PREFIX} wa-plot:3,6@3,6;formula"
    assert shape1.props["Name"] == f"{_PLOT_SHAPE_NAME_PREFIX}_2 wa-plot:3,6@3,6;formula"


def test_subsequent_call_replaces_slot_0_and_leaves_slot_1():
    """A subsequent single-image call reuses slot 0 and leaves slot 1 untouched."""
    cell = CalcCellStub(col=3, row=6)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    slot0.props["GraphicURL"] = "file:///tmp/old0.svg"
    slot1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", cell)
    slot1.props["GraphicURL"] = "file:///tmp/old1.svg"
    page = _DrawPage([slot0, slot1])

    target = _insert_at_cell(cell, page, image_index=0)

    assert slot0.props["GraphicURL"] == "file:///tmp/chart.svg"
    assert slot1.props["GraphicURL"] == "file:///tmp/old1.svg"
    target.createInstance.assert_not_called()
    assert page.added == []


def test_image_count_removes_higher_slot():
    """image_index=0, image_count=1 removes WriterAgentPlot_2 at that cell and leaves user image and other plot."""
    cell = CalcCellStub(col=3, row=6)
    other = CalcCellStub(col=0, row=0)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    slot1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", cell)
    user_img = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "UserPhoto", cell)
    other_plot = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", other)
    page = _DrawPage([slot0, slot1, user_img, other_plot])

    _insert_at_cell(cell, page, image_index=0, image_count=1)

    assert slot1 not in page.shapes
    assert slot0 in page.shapes
    assert user_img in page.shapes
    assert other_plot in page.shapes


def test_failed_insert_sweeps_extra_slots_while_preserving_slot0():
    """A failed reload of a picture still sweeps higher slots and keeps that picture."""
    cell = CalcCellStub(col=3, row=6)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    slot0.setPropertyValue("Graphic", _graphic(10000, 5000))
    slot1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", cell)
    page = _DrawPage([slot0, slot1])

    target = MagicMock(name="target")
    sheet = MagicMock()
    sheet.DrawPage = page
    target.getCurrentController.return_value = None

    def _set_fail(prop, _val):
        if prop == "GraphicURL":
            raise RuntimeError("graphic update failed")

    slot0.setPropertyValue = _set_fail

    with _sheet_insert_ctx(sheet, cell), pytest.raises(ImageEgressError, match="could not load image into graphic shape"):
        # Revert target: ImageEgressError from _refresh_existing_plot, then the finally sweep.
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=target, image_index=0, image_count=1)

    assert slot0 in page.shapes
    assert slot0.getPropertyValue("Graphic") is not None
    assert slot1 not in page.shapes


def test_temp_image_removed_after_graphic_url_and_on_failure(tmp_path):
    """GraphicURL still sees the file; the file is gone after the setter returns or fails."""
    png = tmp_path / "plot.png"
    png.write_bytes(b"png-bytes")
    doc = MagicMock()
    doc.getCurrentController.return_value = None
    sheet = MagicMock()
    page = _DrawPage([])
    sheet.DrawPage = page
    sheets = MagicMock()
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = sheet
    doc.getSheets.return_value = sheets
    shape = MagicMock()

    def _set(prop, value):
        if prop == "GraphicURL":
            assert png.exists()

    shape.setPropertyValue.side_effect = _set
    doc.createInstance.return_value = shape

    with (
        patch("plugin.calc.python.image_egress.write_image_payload_to_temp", return_value=str(png)),
        patch("uno.systemPathToFileUrl", return_value=png.as_uri()),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, doc=doc)

    assert not png.exists()
    shape.setPropertyValue.assert_any_call("GraphicURL", png.as_uri())

    png.write_bytes(b"png-bytes")
    page.shapes.clear()
    page.added.clear()

    def _set_fail(prop, _value):
        if prop == "GraphicURL":
            assert png.exists()
            raise RuntimeError("graphic load failed")

    shape.setPropertyValue.side_effect = _set_fail
    with (
        patch("plugin.calc.python.image_egress.write_image_payload_to_temp", return_value=str(png)),
        patch("uno.systemPathToFileUrl", return_value=png.as_uri()),
        pytest.raises(ImageEgressError, match="could not load image into graphic shape"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, doc=doc)

    assert not png.exists()
    # Without a target cell, a failed graphic load removes the temporary shape
    assert shape not in page.shapes


@pytest.mark.parametrize(
    ("payload", "temp_path"),
    [
        pytest.param(
            {"__wa_payload__": PAYLOAD_IMAGE, "format": "svg", "data": b'<svg xmlns="http://www.w3.org/2000/svg" width="8in" height="4in"></svg>'},
            "/tmp/chart.svg",
            id="svg",
        ),
        pytest.param(_make_png_payload(100, 50), "/tmp/chart.png", id="png"),
    ],
)
def test_image_aspect_preserved(payload: dict[str, Any], temp_path: str):
    cell = CalcCellStub(col=3, row=6)
    page = _DrawPage([])
    target = MagicMock(name="target")
    sheet = MagicMock()
    sheet.DrawPage = page
    target.getCurrentController.return_value = None
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    target.createInstance.return_value = shape

    with _sheet_insert_ctx(
        sheet,
        cell,
        temp_path=temp_path,
        geometry=(MagicMock(), MagicMock(Width=5000, Height=4000)),
    ):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=target, image_index=0)

    assert shape.props.get("Size") == Size(10000, 5000)


def test_read_image_bytes_reads_full_file(tmp_path):
    data = bytes(range(256)) * 80  # > 8 KB
    img_path = tmp_path / "x.png"
    img_path.write_bytes(data)
    out = _read_image_bytes({}, str(img_path))
    assert out is not None
    assert len(out) == len(data)
    assert hashlib.sha256(out).digest() == hashlib.sha256(data).digest()


def test_intrinsic_aspect_handles_mixed_svg_units():
    assert _intrinsic_aspect(b'<svg xmlns="http://www.w3.org/2000/svg" width="2in" height="192px"></svg>') == (50800, 50800)


def test_anchor_failure_removes_new_shape_and_raises():
    """setPropertyValue('Anchor') raises, draw_page.remove was called, ImageEgressError propagates."""
    doc = MagicMock()
    sheet = MagicMock()
    cell = CalcCellStub(col=0, row=0)
    sheet.getCellByPosition.return_value = cell
    ctrl = MagicMock()
    sel = MagicMock()
    sel.getRangeAddress.return_value = SimpleNamespace(StartColumn=0, StartRow=0)
    ctrl.getSelection.return_value = sel
    doc.getCurrentController.return_value = ctrl
    page = _DrawPage([])
    sheet.DrawPage = page
    sheets = MagicMock()
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = sheet
    doc.getSheets.return_value = sheets
    shape = MagicMock()

    def _set_prop(prop, val):
        if prop == "Anchor":
            raise RuntimeError("anchor error")

    shape.setPropertyValue.side_effect = _set_prop
    doc.createInstance.return_value = shape

    with (
        patch("plugin.calc.python.image_egress.write_image_payload_to_temp", return_value="/tmp/plot.svg"),
        patch("uno.systemPathToFileUrl", return_value="file:///tmp/plot.svg"),
        patch("plugin.calc.python.image_egress._unlink_temp_image"),
        patch("plugin.calc.python.image_egress.get_cell_geometry", return_value=(MagicMock(), MagicMock(Width=5000, Height=4000))),
        pytest.raises(ImageEgressError, match="could not anchor plot to the formula cell"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, doc=doc)

    assert shape not in page.shapes


def test_off_main_failure_annotates_and_does_not_raise():
    """When off-main with notify_cell=True, an ImageEgressError sets an annotation and does not raise."""
    doc = MagicMock()
    sheet = MagicMock()
    cell = CalcCellStub(col=0, row=0)
    ann = MagicMock()
    ann_text = []
    ann.setString.side_effect = lambda t: ann_text.append(t)
    ann.getString.return_value = ""
    cell.getAnnotation = lambda: ann

    annotations = MagicMock()
    inserted_annotations = []
    annotations.insertNew.side_effect = lambda addr, text: inserted_annotations.append(text)
    sheet.getAnnotations.return_value = annotations

    posted_calls = []

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: posted_calls.append(fn)),
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (0, 0)),
        ),
        patch(
            "plugin.calc.python.image_egress._insert_image_result_on_sheet_impl",
            side_effect=ImageEgressError("test egress failure"),
        ),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, notify_cell=True)
        assert len(posted_calls) == 1
        posted_calls[0]()

    assert any("WriterAgent image: test egress failure" in t for t in inserted_annotations + ann_text)


def test_off_main_later_success_keeps_earlier_failure_note():
    """A later slot that loads must not erase the note an earlier failed slot wrote."""
    doc = MagicMock()
    sheet = MagicMock()
    cell = CalcCellStub(col=0, row=0)
    note = {"text": ""}

    class _Ann:
        def getString(self) -> str:
            return note["text"]

        def setString(self, text: str) -> None:
            note["text"] = text

    cell.getAnnotation = lambda: _Ann()

    class _AnnItem:
        def getPosition(self):
            return SimpleNamespace(Column=0, Row=0)

    class _Annotations:
        def insertNew(self, _addr, text: str) -> None:
            note["text"] = text

        def getCount(self) -> int:
            return 1 if note["text"] else 0

        def getByIndex(self, _index: int) -> _AnnItem:
            return _AnnItem()

        def removeByIndex(self, _index: int) -> None:
            note["text"] = ""

    sheet.getAnnotations.return_value = _Annotations()
    posted_calls = []

    def _post(fn) -> None:
        posted_calls.append(fn)

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.post", side_effect=_post),
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (0, 0)),
        ),
        patch(
            "plugin.calc.python.image_egress._insert_image_result_on_sheet_impl",
            side_effect=[ImageEgressError("bad image"), None],
        ),
    ):
        insert_image_result_on_sheet(
            _IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_index=0, image_count=2, notify_cell=True
        )
        insert_image_result_on_sheet(
            _IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_index=1, image_count=2, notify_cell=True
        )
        assert len(posted_calls) == 2
        posted_calls[0]()
        posted_calls[1]()

    # Revert target: the clear after every successful slot. Slot 1 would erase this note.
    assert note["text"].startswith("WriterAgent image: ")
    assert "bad image" in note["text"]

    posted_calls.clear()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.post", side_effect=_post),
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (0, 0)),
        ),
        patch("plugin.calc.python.image_egress._insert_image_result_on_sheet_impl"),
    ):
        insert_image_result_on_sheet(
            _IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_index=0, image_count=2, notify_cell=True
        )
        assert len(posted_calls) == 1
        posted_calls[0]()

    assert note["text"] == ""


@pytest.mark.parametrize("mode", ["empty_removed", "picture_kept", "picture_restored"])
def test_reused_shape_load_failure_raises(mode: str):
    """A failed refresh raises, drops an empty shape, and keeps or restores a picture."""
    cell = CalcCellStub(col=3, row=6)
    plot = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    plot.setPosition(Point(100, 200))
    plot.setSize(Size(3000, 2000))
    saved = None
    if mode != "empty_removed":
        saved = _graphic(8000, 4000)
        plot.setPropertyValue("Graphic", saved)
    page = _DrawPage([plot])
    target = MagicMock(name="target")
    sheet = MagicMock()
    sheet.DrawPage = page
    target.getCurrentController.return_value = None

    def _set_fail(prop, val):
        if prop == "GraphicURL":
            if mode == "picture_restored":
                plot.props.pop("Graphic", None)
            raise RuntimeError("graphic update failed")
        _AnchoredShape.setPropertyValue(plot, prop, val)

    plot.setPropertyValue = _set_fail

    with _sheet_insert_ctx(sheet, cell), pytest.raises(ImageEgressError, match="could not load image into graphic shape"):
        # Revert target: ImageEgressError from _refresh_existing_plot. An empty shape is
        # removed; a setter that clears Graphic is undone with the saved picture.
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=target, image_index=0)

    if mode == "empty_removed":
        assert plot not in page.shapes
    else:
        assert plot in page.shapes
        assert plot.getPosition() == Point(100, 200)
        assert plot.getSize() == Size(3000, 2000)
        assert plot.getPropertyValue("Graphic") is saved


def test_off_main_failure_does_not_replace_user_annotation():
    """A user comment (including whitespace) is never replaced by an egress failure."""
    doc = MagicMock()
    sheet = MagicMock()
    cell = CalcCellStub(col=0, row=0)
    ann = MagicMock()
    ann.getString.return_value = "keep me"
    cell.getAnnotation = lambda: ann

    annotations = MagicMock()
    sheet.getAnnotations.return_value = annotations

    posted_calls = []

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: posted_calls.append(fn)),
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (0, 0)),
        ),
        patch(
            "plugin.calc.python.image_egress._insert_image_result_on_sheet_impl",
            side_effect=ImageEgressError("test egress failure"),
        ),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, notify_cell=True)
        assert len(posted_calls) == 1
        posted_calls[0]()

        ann.setString.assert_not_called()
        annotations.insertNew.assert_not_called()

        # Second case with whitespace comment
        ann.getString.return_value = " "
        posted_calls.clear()
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, notify_cell=True)
        assert len(posted_calls) == 1
        posted_calls[0]()

        ann.setString.assert_not_called()
        annotations.insertNew.assert_not_called()


def test_off_main_failure_updates_existing_writeragent_annotation():
    """An existing WriterAgent image: note is updated in place via setString without calling insertNew."""
    doc = MagicMock()
    sheet = MagicMock()
    cell = CalcCellStub(col=0, row=0)
    ann = MagicMock()
    ann.getString.return_value = f"{_IMAGE_ANNOTATION_PREFIX}old"
    cell.getAnnotation = lambda: ann

    annotations = MagicMock()
    sheet.getAnnotations.return_value = annotations

    posted_calls = []

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: posted_calls.append(fn)),
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (0, 0)),
        ),
        patch(
            "plugin.calc.python.image_egress._insert_image_result_on_sheet_impl",
            side_effect=ImageEgressError("new error text"),
        ),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, notify_cell=True)
        assert len(posted_calls) == 1
        posted_calls[0]()

    ann.setString.assert_called_once()
    called_text = ann.setString.call_args[0][0]
    assert called_text.startswith(_IMAGE_ANNOTATION_PREFIX)
    assert "new error text" in called_text
    annotations.insertNew.assert_not_called()


def test_off_main_annotation_requires_cell_address():
    """When getCellAddress fails, insertNew is not called."""
    doc = MagicMock()
    sheet = MagicMock()
    cell = MagicMock()
    ann = MagicMock()
    ann.getString.return_value = ""
    cell.getAnnotation = lambda: ann
    cell.getCellAddress.side_effect = RuntimeError("no address")

    annotations = MagicMock()
    sheet.getAnnotations.return_value = annotations

    posted_calls = []

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: posted_calls.append(fn)),
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (0, 0)),
        ),
        patch(
            "plugin.calc.python.image_egress._insert_image_result_on_sheet_impl",
            side_effect=ImageEgressError("test egress failure"),
        ),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, notify_cell=True)
        assert len(posted_calls) == 1
        posted_calls[0]()

    annotations.insertNew.assert_not_called()


def test_off_main_success_clears_only_writeragent_annotation():
    """Success clears only annotations starting with WriterAgent image:, leaving user notes intact."""
    doc = MagicMock()
    sheet = MagicMock()
    cell = CalcCellStub(col=2, row=5)
    ann = MagicMock()
    ann.getString.return_value = "keep me"
    cell.getAnnotation = lambda: ann

    annotations = MagicMock()
    sheet.getAnnotations.return_value = annotations

    posted_calls = []

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: posted_calls.append(fn)),
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (5, 2)),
        ),
        patch("plugin.calc.python.image_egress._insert_image_result_on_sheet_impl"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, notify_cell=True)
        assert len(posted_calls) == 1
        posted_calls[0]()

        annotations.removeByIndex.assert_not_called()
        ann.setString.assert_not_called()

        # Other case: note starts with prefix, annotations list has matching item
        ann.getString.return_value = f"{_IMAGE_ANNOTATION_PREFIX}old error"
        item = MagicMock()
        item.getPosition.return_value = SimpleNamespace(Column=2, Row=5)
        annotations.getCount.return_value = 1
        annotations.getByIndex.return_value = item

        posted_calls.clear()
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, notify_cell=True)
        assert len(posted_calls) == 1
        posted_calls[0]()

        annotations.removeByIndex.assert_called_once_with(0)


def test_main_thread_failure_raises_without_annotation():
    """Main-thread insert failure raises ImageEgressError without setting cell annotations."""
    doc = MagicMock()
    sheet = MagicMock()
    cell = CalcCellStub(col=0, row=0)
    ann = MagicMock()
    cell.getAnnotation = lambda: ann
    annotations = MagicMock()
    sheet.getAnnotations.return_value = annotations

    with (
        patch(
            "plugin.calc.python.image_egress.locate_formula_cell_in_doc",
            return_value=(sheet, cell, (0, 0)),
        ),
        patch(
            "plugin.calc.python.image_egress._insert_image_result_on_sheet_impl",
            side_effect=ImageEgressError("boom"),
        ),
        pytest.raises(ImageEgressError, match="boom"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, notify_cell=True)

    ann.setString.assert_not_called()
    annotations.insertNew.assert_not_called()


def test_plot_slot_index_round_trip_and_rejects_int_junk():
    assert _plot_slot_name(0) == "WriterAgentPlot"
    assert _plot_slot_index("WriterAgentPlot") == 0
    assert _plot_slot_name(1) == "WriterAgentPlot_2"
    assert _plot_slot_index("WriterAgentPlot_2") == 1
    assert _plot_slot_index("WriterAgentPlot_10") == 9
    assert _plot_slot_index("WriterAgentPlot_2 wa-plot:1,2@6,2") == 1
    assert _plot_slot_index("WriterAgentPlot wa-plot:1,2@6,2;formula") == 0

    assert _plot_slot_index("WriterAgentPlot_1") is None
    assert _plot_slot_index("WriterAgentPlot_02") is None
    assert _plot_slot_index("WriterAgentPlot_+2") is None
    assert _plot_slot_index("WriterAgentPlot_1_0") is None
    assert _plot_slot_index("WriterAgentPlot_ 2") is None
    assert _plot_slot_index("WriterAgentPlot_2 ") is None
    assert _plot_slot_index("WriterAgentPlot wa-plot:1,2@1, 1") is None
    assert _plot_slot_index("WriterAgentPlot 1") is None


def test_image_count_keeps_non_decimal_names():
    """Only valid decimal plot slot names >= image_count are dropped; non-decimal names are preserved."""
    cell = CalcCellStub(col=3, row=6)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    slot2 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", cell)
    slot10 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_10", cell)

    junk_1_0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_1_0", cell)
    junk_plus = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_+2", cell)
    junk_02 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_02", cell)
    junk_1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_1", cell)
    user_photo = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "UserPhoto", cell)

    page = _DrawPage([slot0, slot2, slot10, junk_1_0, junk_plus, junk_02, junk_1, user_photo])

    _insert_at_cell(cell, page, image_index=0, image_count=1)

    assert slot2 not in page.shapes
    assert slot10 not in page.shapes
    assert slot0 in page.shapes
    assert junk_1_0 in page.shapes
    assert junk_plus in page.shapes
    assert junk_02 in page.shapes
    assert junk_1 in page.shapes
    assert user_photo in page.shapes


def test_temp_images_unlinked_when_a_later_write_fails():
    tool = RunVenvPythonScript()
    ctx = MagicMock()
    ctx.doc_type = "calc"
    ctx.ctx = MagicMock()
    target = MagicMock(name="target_doc")
    ctx.doc = target

    img1 = dict(_IMAGE_PAYLOAD)
    img2 = dict(_IMAGE_PAYLOAD)

    with (
        patch("plugin.calc.python.venv.run_code_in_user_venv", return_value={"status": "ok", "result": [img1, img2]}),
        patch("plugin.calc.python.venv.write_image_payload_to_temp", side_effect=["/tmp/plot0.svg", OSError("second write failed")]),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs),
        ),
        patch("plugin.calc.python.venv.insert_image_result_on_sheet") as mock_insert,
        patch("plugin.calc.calc_addin_data.configured_python_max_data_cells", return_value=10000),
        patch("os.unlink") as mock_unlink,
        pytest.raises(OSError, match="second write failed"),
    ):
        tool.execute(ctx, code="plt.plot([1]); plt.plot([2])")

    mock_unlink.assert_called_once_with("/tmp/plot0.svg")
    mock_insert.assert_not_called()


def test_partial_insert_failure_unlinks_only_embedded_temps():
    tool = RunVenvPythonScript()
    ctx = MagicMock()
    ctx.doc_type = "calc"
    ctx.ctx = MagicMock()
    target = MagicMock(name="target_doc")
    ctx.doc = target

    img1 = dict(_IMAGE_PAYLOAD)
    img2 = dict(_IMAGE_PAYLOAD)

    with (
        patch("plugin.calc.python.venv.run_code_in_user_venv", return_value={"status": "ok", "result": [img1, img2]}),
        patch("plugin.calc.python.venv.write_image_payload_to_temp", side_effect=["/tmp/plot0.svg", "/tmp/plot1.svg"]),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs),
        ),
        patch(
            "plugin.calc.python.venv.insert_image_result_on_sheet",
            side_effect=[None, ImageEgressError("second insert failed")],
        ),
        patch("plugin.calc.calc_addin_data.configured_python_max_data_cells", return_value=10000),
        patch("os.unlink") as mock_unlink,
    ):
        out = tool.execute(ctx, code="plt.plot([1]); plt.plot([2])")

    assert out["status"] == "ok"
    assert out.get("image_inserted") is True
    assert "1 of 2" in out["message"]
    mock_unlink.assert_called_once_with("/tmp/plot0.svg")
    assert out["image_paths"] == ["/tmp/plot1.svg"]
    assert out["image_path"] == "/tmp/plot1.svg"


def test_middle_insert_failure_continues_later_plots():
    """A failed middle slot still inserts later plots; only the failed path is returned."""
    tool = RunVenvPythonScript()
    ctx = MagicMock()
    ctx.doc_type = "calc"
    ctx.ctx = MagicMock()
    target = MagicMock(name="target_doc")
    ctx.doc = target

    img1 = dict(_IMAGE_PAYLOAD)
    img2 = dict(_IMAGE_PAYLOAD)
    img3 = dict(_IMAGE_PAYLOAD)

    with (
        patch(
            "plugin.calc.python.venv.run_code_in_user_venv",
            return_value={"status": "ok", "result": [img1, img2, img3]},
        ),
        patch(
            "plugin.calc.python.venv.write_image_payload_to_temp",
            side_effect=["/tmp/plot0.svg", "/tmp/plot1.svg", "/tmp/plot2.svg"],
        ),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs),
        ),
        patch(
            "plugin.calc.python.venv.insert_image_result_on_sheet",
            side_effect=[None, ImageEgressError("middle insert failed"), None],
        ) as mock_insert,
        patch("plugin.calc.calc_addin_data.configured_python_max_data_cells", return_value=10000),
        patch("os.unlink") as mock_unlink,
    ):
        out = tool.execute(ctx, code="plt.plot([1]); plt.plot([2]); plt.plot([3])")

    assert out["status"] == "ok"
    assert out.get("image_inserted") is True
    assert "2 of 3" in out["message"]
    assert out["plot_error"] == "middle insert failed"
    assert mock_insert.call_count == 3
    assert mock_unlink.call_count == 2
    mock_unlink.assert_any_call("/tmp/plot0.svg")
    mock_unlink.assert_any_call("/tmp/plot2.svg")
    assert out["image_paths"] == ["/tmp/plot1.svg"]
    assert out["image_path"] == "/tmp/plot1.svg"


def test_mixed_aspect_slots_chain_edges():
    """Slot 0 aspect 100x50 and slot 1 aspect 50x100 chain flush at slot 0's right edge."""
    cell = CalcCellStub(col=1, row=2)
    page = _DrawPage([])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    created_shapes: list[_AnchoredShape] = []

    def _create_shape(service):
        shape = _AnchoredShape(service, "", cell)
        created_shapes.append(shape)
        return shape

    doc.createInstance.side_effect = _create_shape

    cell_pos = Point(1000, 2000)
    cell_size = Size(3000, 1000)
    payload0 = _make_png_payload(100, 50)
    payload1 = _make_png_payload(50, 100)

    with _sheet_insert_ctx(sheet, cell, temp_path=["/tmp/p0.png", "/tmp/p1.png"], geometry=(cell_pos, cell_size)):
        insert_image_result_on_sheet(payload0, code="plt.show()", doc=doc, image_index=0)
        insert_image_result_on_sheet(payload1, code="plt.show()", doc=doc, image_index=1)

    assert len(created_shapes) == 2
    slot0, slot1 = created_shapes
    assert slot0.getSize() == Size(10000, 5000)
    assert slot0.getPosition() == Point(3990, 2000)
    assert slot1.getSize() == Size(5000, 10000)
    # Revert target: _slot_cursor chaining. Without chaining, slot 1 would start at 3990.
    assert slot1.getPosition() == Point(13990, 2000)


def test_missing_earlier_slot_chains_from_last_existing():
    """With slot 0 absent, slot 2 starts at slot 1's right edge instead of the cell edge."""
    cell = CalcCellStub(col=1, row=2)
    page = _DrawPage([])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    created_shapes: list[_AnchoredShape] = []

    def _create_shape(service):
        shape = _AnchoredShape(service, "", cell)
        created_shapes.append(shape)
        return shape

    doc.createInstance.side_effect = _create_shape

    cell_pos = Point(1000, 2000)
    cell_size = Size(3000, 1000)
    payload1 = _make_png_payload(100, 50)
    payload2 = _make_png_payload(50, 100)

    with _sheet_insert_ctx(sheet, cell, temp_path=["/tmp/p1.png", "/tmp/p2.png"], geometry=(cell_pos, cell_size)):
        insert_image_result_on_sheet(payload1, code="plt.show()", doc=doc, image_index=1)
        insert_image_result_on_sheet(payload2, code="plt.show()", doc=doc, image_index=2)

    assert len(created_shapes) == 2
    slot1, slot2 = created_shapes
    # Revert target: break on a missing slot. Both plots would sit at the cell edge, 3990.
    assert slot2.getPosition() == Point(slot1.getPosition().X + slot1.getSize().Width, slot1.getPosition().Y)
    assert slot1.getPosition().X == 3990


def test_name_tag_routes_untagged_shape_to_recorded_owner():
    """An untagged shape with a wa-plot tag in its Name belongs to its recorded owner, not its anchor cell."""
    from plugin.calc.python.image_egress import _anchored_plot_slots

    owner_cell = CalcCellStub(col=3, row=6)
    anchor_cell = CalcCellStub(col=9, row=6)
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot_2 wa-plot:3,6@9,6", anchor_cell)
    page = _DrawPage([shape])
    sheet = _SheetStub(page)

    assert _anchored_plot_slots(sheet, owner_cell) == [(shape, 1)]
    assert _anchored_plot_slots(sheet, anchor_cell) == []


def test_zero_width_cell_keeps_slot0_at_cell_origin():
    """A zero-width (hidden) column clamps the inset so slot 0 starts at cell_pos.X."""
    cell = CalcCellStub(col=1, row=2)
    page = _DrawPage([])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    created_shapes: list[_AnchoredShape] = []

    def _create_shape(service):
        shape = _AnchoredShape(service, "", cell)
        created_shapes.append(shape)
        return shape

    doc.createInstance.side_effect = _create_shape

    cell_pos = Point(1000, 2000)
    cell_size = Size(0, 1000)
    with _sheet_insert_ctx(sheet, cell, temp_path="/tmp/zw.png", geometry=(cell_pos, cell_size)):
        insert_image_result_on_sheet(_make_png_payload(100, 50), code="plt.show()", doc=doc, image_index=0)

    assert len(created_shapes) == 1
    assert created_shapes[0].getPosition() == Point(1000, 2000)


def test_large_merge_slot0_fills_and_slot1_chains_at_aspect():
    """Slot 0 fills large merge; slot 1 preserves aspect size and starts at merged block's edge."""
    cell = CalcCellStub(col=1, row=2)
    cell.IsMerged = True
    page = _DrawPage([])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    created_shapes: list[_AnchoredShape] = []

    def _create_shape(service):
        shape = _AnchoredShape(service, "", cell)
        created_shapes.append(shape)
        return shape

    doc.createInstance.side_effect = _create_shape

    cell_pos = Point(1000, 2000)
    cell_size = Size(8000, 5000)
    payload0 = _make_png_payload(100, 50)
    payload1 = _make_png_payload(100, 50)

    with _sheet_insert_ctx(sheet, cell, temp_path=["/tmp/m0.png", "/tmp/m1.png"], geometry=(cell_pos, cell_size)):
        insert_image_result_on_sheet(payload0, code="plt.show()", doc=doc, image_index=0)
        insert_image_result_on_sheet(payload1, code="plt.show()", doc=doc, image_index=1)

    assert len(created_shapes) == 2
    slot0, slot1 = created_shapes
    assert slot0.getPropertyValue("ResizeWithCell") is True
    assert slot0.getSize() == Size(8000, 5000)
    assert slot0.getPosition() == Point(1000, 2000)
    # Revert target: the fill branch requiring image_index == 0. Without it, slot 1 also fills.
    assert slot1.getPropertyValue("ResizeWithCell") is False
    assert slot1.getSize() == Size(10000, 5000)
    assert slot1.getPosition() == Point(9000, 2000)


def test_rtl_sheet_slots_layout_right_to_left():
    """In RTL sheets (TableLayout=1), slots chain from right to left."""
    cell = CalcCellStub(col=1, row=2)
    page = _DrawPage([])
    sheet = _SheetStub(page, table_layout=1)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    created_shapes: list[_AnchoredShape] = []

    def _create_shape(service):
        shape = _AnchoredShape(service, "", cell)
        created_shapes.append(shape)
        return shape

    doc.createInstance.side_effect = _create_shape

    cell_pos = Point(-3000, 100)
    cell_size = Size(3000, 1000)
    payload0 = _make_png_payload(100, 60)
    payload1 = _make_png_payload(50, 100)

    with _sheet_insert_ctx(sheet, cell, temp_path=["/tmp/r0.png", "/tmp/r1.png"], geometry=(cell_pos, cell_size)):
        insert_image_result_on_sheet(payload0, code="plt.show()", doc=doc, image_index=0)
        insert_image_result_on_sheet(payload1, code="plt.show()", doc=doc, image_index=1)

    assert len(created_shapes) == 2
    slot0, slot1 = created_shapes
    # Revert target: RTL place-x calculation (cursor_x - aspect_size.Width)
    assert slot0.getPosition() == Point(-12990, 100)
    assert slot1.getPosition() == Point(-17990, 100)


def test_existing_slot_matching_byte_tag_skips_graphic_and_layout():
    """An existing slot whose tag matches the byte digest skips reload and geometry."""
    cell = CalcCellStub(col=3, row=6)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    payload = _make_png_payload(100, 50)
    _set_tag(slot0, _plot_tag(payload["data"], col=3, row=6))
    slot0.setPosition(Point(500, 600))
    slot0.setSize(Size(8000, 4000))
    page = _DrawPage([slot0])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(sheet, cell, temp_path="/tmp/match.png", geometry=(Point(1000, 2000), Size(3000, 1000))):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    # Revert target: early match return on matching byte tag
    assert slot0.getPropertyValue("GraphicURL") is None
    assert slot0.getPosition() == Point(500, 600)
    assert slot0.getSize() == Size(8000, 4000)


def test_existing_non_fill_slot_same_aspect_keeps_rectangle():
    """An existing slot with changed bytes but same aspect ratio updates graphic and keeps rectangle."""
    cell = CalcCellStub(col=3, row=6)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    slot0.setPosition(Point(500, 600))
    slot0.setSize(Size(8000, 4000))
    slot0.setPropertyValue("Graphic", _graphic(10000, 5000))
    page = _DrawPage([slot0])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    payload = _make_png_payload(200, 100)
    with _sheet_insert_ctx(sheet, cell, temp_path="/tmp/same_aspect.png", geometry=(Point(1000, 2000), Size(3000, 1000))):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    assert slot0.getPropertyValue("GraphicURL") == "file:///tmp/same_aspect.png"
    # Revert target: update path not snapping existing slots back to cell origin
    assert slot0.getPosition() == Point(500, 600)
    assert slot0.getSize() == Size(8000, 4000)


def test_existing_non_fill_slot_aspect_ratio_change_and_threshold():
    """Existing slot updates size when aspect changes by >1%; preserves size when <=1% or ResizeWithCell."""
    # Direct helper checks
    assert not _aspect_ratio_changed(200, 100, 202, 100)
    assert _aspect_ratio_changed(200, 100, 203, 100)

    cell = CalcCellStub(col=3, row=6)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    slot0.setPosition(Point(500, 600))
    slot0.setSize(Size(10000, 5000))
    slot0.setPropertyValue("Graphic", _graphic(10000, 5000))
    page = _DrawPage([slot0])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    # Ratio change: 10000x5000 (2:1) to 50x100 (1:2). Long side max(10000, 5000) = 10000.
    payload = _make_png_payload(50, 100)
    with _sheet_insert_ctx(sheet, cell, temp_path="/tmp/change_aspect.png", geometry=(Point(1000, 2000), Size(3000, 1000))):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    # Revert target: _aspect_size(..., long_side=max(old_w, old_h)) on update path
    assert slot0.getPosition() == Point(500, 600)
    assert slot0.getSize() == Size(5000, 10000)

    # A box with max side 8000 (8000x4000) becomes (4000, 8000)
    slot0.setSize(Size(8000, 4000))
    slot0.setPropertyValue("Graphic", _graphic(10000, 5000))
    _set_tag(slot0, None)
    with _sheet_insert_ctx(sheet, cell, temp_path="/tmp/change_aspect2.png", geometry=(Point(1000, 2000), Size(3000, 1000))):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    assert slot0.getSize() == Size(4000, 8000)

    # A slot with ResizeWithCell=True does not resize on aspect change
    slot0.setPropertyValue("ResizeWithCell", True)
    slot0.setSize(Size(8000, 5000))
    slot0.setPropertyValue("Graphic", _graphic(10000, 5000))
    _set_tag(slot0, None)
    with _sheet_insert_ctx(sheet, cell, temp_path="/tmp/change_aspect3.png", geometry=(Point(1000, 2000), Size(3000, 1000))):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    assert slot0.getSize() == Size(8000, 5000)


@pytest.mark.parametrize("silent", [False, True], ids=["setter_raises", "no_graphic"])
def test_new_shape_graphic_url_failure_removes_shape_and_raises(silent: bool):
    """A new shape whose load fails is removed and ImageEgressError is raised."""
    cell = CalcCellStub(col=0, row=0)
    page = _DrawPage([])
    sheet = _SheetStub(page)
    annotations = MagicMock()
    sheet.getAnnotations = lambda: annotations
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)

    def _set_fail(prop, val):
        if prop == "GraphicURL":
            if silent:
                # The setter returned, but the shape has no graphic.
                shape.props[prop] = val
                shape.props["Graphic"] = None
                return
            raise RuntimeError("graphic load error")
        _AnchoredShape.setPropertyValue(shape, prop, val)

    shape.setPropertyValue = _set_fail
    doc.createInstance.return_value = shape

    with (
        _sheet_insert_ctx(sheet, cell, temp_path="/tmp/fail.png", geometry=(Point(0, 0), Size(3000, 1000))),
        pytest.raises(ImageEgressError, match="could not load image into graphic shape"),
    ):
        # Revert target: remove the new shape and raise in _place_new_plot when the load fails.
        insert_image_result_on_sheet(_make_png_payload(50, 100), code="plt.show()", doc=doc, image_index=0)

    assert shape not in page.shapes
    annotations.insertNew.assert_not_called()


def test_new_shape_hides_when_formula_row_or_col_hidden():
    """A newly created shape anchored to a hidden row or column is set to Visible=False."""
    cell = CalcCellStub(col=0, row=0)

    # Case 1: Hidden row
    page_row = _DrawPage([])
    sheet_row = _SheetStub(page_row, rows_visible=False, cols_visible=True)
    doc_row = MagicMock(name="doc_row")
    doc_row.getCurrentController.return_value = None
    shape_row = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)
    doc_row.createInstance.return_value = shape_row

    with _sheet_insert_ctx(sheet_row, cell, temp_path="/tmp/vis1.svg", geometry=(Point(0, 0), Size(3000, 1000))):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc_row, image_index=0)

    # Revert target: Visible assignment when _formula_axis_hidden is true
    assert shape_row.getPropertyValue("Visible") is False

    # Case 2: Hidden column
    page_col = _DrawPage([])
    sheet_col = _SheetStub(page_col, rows_visible=True, cols_visible=False)
    doc_col = MagicMock(name="doc_col")
    doc_col.getCurrentController.return_value = None
    shape_col = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)
    doc_col.createInstance.return_value = shape_col

    with _sheet_insert_ctx(sheet_col, cell, temp_path="/tmp/vis2.svg", geometry=(Point(0, 0), Size(3000, 1000))):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc_col, image_index=0)

    assert shape_col.getPropertyValue("Visible") is False

    # Case 3: Visible row and column sets Visible True
    page_vis = _DrawPage([])
    sheet_vis = _SheetStub(page_vis, rows_visible=True, cols_visible=True)
    doc_vis = MagicMock(name="doc_vis")
    doc_vis.getCurrentController.return_value = None
    shape_vis = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)
    doc_vis.createInstance.return_value = shape_vis

    with _sheet_insert_ctx(sheet_vis, cell, temp_path="/tmp/vis3.svg", geometry=(Point(0, 0), Size(3000, 1000))):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc_vis, image_index=0)

    assert shape_vis.getPropertyValue("Visible") is True


def test_reused_shape_preserves_visibility_across_recalc():
    """An existing shape preserves its Visible property across recalculations."""
    cell = CalcCellStub(col=0, row=0)
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    shape.setPropertyValue("Visible", False)
    page = _DrawPage([shape])
    sheet = _SheetStub(page, rows_visible=True, cols_visible=True)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(sheet, cell, temp_path="/tmp/vis4.svg", geometry=(Point(0, 0), Size(3000, 1000))):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_index=0)

    # Revert target: Visible must not be overwritten on existing shapes during recalc
    assert shape.getPropertyValue("Visible") is False


def test_new_shape_graphic_url_failure_without_target_cell_removes_shape():
    """When target_cell is None and GraphicURL fails, the placeholder shape is removed and ImageEgressError is raised."""
    page = _DrawPage([])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None
    sheets = MagicMock()
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = sheet
    doc.getSheets.return_value = sheets

    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", None)

    def _set_fail(prop, _val):
        if prop == "GraphicURL":
            raise RuntimeError("graphic load error")

    shape.setPropertyValue = _set_fail
    doc.createInstance.return_value = shape

    with (
        _sheet_insert_ctx(temp_path="/tmp/fail.svg"),
        pytest.raises(ImageEgressError, match="could not load image into graphic shape"),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, doc=doc, image_index=0)

    # Revert target: removing the placeholder shape when target_cell is None
    assert shape not in page.shapes


def test_reanchored_slot_is_reused_via_owner_tag():
    """A slot Calc re-anchored to the cell under its new position is reused via its owner tag."""
    formula_cell = CalcCellStub(col=2, row=3)

    slot1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", CalcCellStub(col=7, row=3))
    _set_tag(slot1, "wa-plot:2,3:oldtag")
    page = _DrawPage([slot1])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/reanchored.svg"):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_index=1)

    # slot1 was reused rather than creating a new shape
    doc.createInstance.assert_not_called()
    assert slot1 in page.shapes
    assert len(page.shapes) == 1


def test_reanchored_slot_is_swept_via_owner_tag():
    """A stale slot Calc re-anchored to another cell is found via its owner tag and removed."""
    formula_cell = CalcCellStub(col=2, row=3)

    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, formula_cell)
    slot1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", CalcCellStub(col=7, row=3))
    _set_tag(slot1, "wa-plot:2,3:oldtag")
    page = _DrawPage([slot0, slot1])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/sweep.svg", geometry=(Point(0, 0), Size(3000, 1000))):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_index=0, image_count=1)

    assert slot0 in page.shapes
    assert slot1 not in page.shapes


def test_other_formulas_plot_anchored_at_formula_cell_not_matched():
    """A plot Calc anchored at this formula cell, but tagged for another formula, is left alone."""
    formula_cell = CalcCellStub(col=2, row=3)

    other_shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, formula_cell)
    _set_tag(other_shape, "wa-plot:5,5:oldtag")
    page = _DrawPage([other_shape])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    new_shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", formula_cell)
    doc.createInstance.return_value = new_shape

    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/new.svg", geometry=(Point(0, 0), Size(3000, 1000))):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_index=0)

    # Revert target: the tag deciding ownership in _shape_matches_target_cell. A new shape is
    # created for formula_cell rather than taking the other formula's plot.
    doc.createInstance.assert_called_once()
    assert other_shape in page.shapes
    assert new_shape in page.shapes


def test_untagged_anchored_plot_is_reused_and_tagged():
    """A plot with no tag is matched by its anchor and then gets its owner and digest tag."""
    formula_cell = CalcCellStub(col=1, row=2)
    payload = _make_png_payload(100, 50)

    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, formula_cell)
    page = _DrawPage([shape])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/match.png"):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    # Revert target: anchor fallback for untagged shapes and _record_plot_tag after the reload
    doc.createInstance.assert_not_called()
    assert _get_tag(shape) == _plot_tag(payload["data"], col=1, row=2)


def test_parse_and_format_plot_tag():
    """Verify wa-plot tag formatting and parsing for current and 0.9.1 formats."""
    assert _format_plot_tag((0, 0), None) == "wa-plot:0,0"
    assert _format_plot_tag((2, 5), (6, 5), "sha123") == "wa-plot:2,5@6,5:sha123"
    assert _format_plot_tag((2, 5), (6, 5), "sha123", by_formula=True) == "wa-plot:2,5@6,5:sha123;formula"

    assert _parse_plot_tag("wa-plot:2,5@6,5:sha123") == _PlotTag((2, 5), "sha123", (6, 5))
    assert _parse_plot_tag("wa-plot:2,5@6,5:sha123;formula") == _PlotTag((2, 5), "sha123", (6, 5), by_formula=True)
    assert _parse_plot_tag("wa-plot:0,0") == _PlotTag((0, 0), None, None)
    assert _parse_plot_tag("wa-plot:2,5:sha123") == _PlotTag((2, 5), "sha123", None)

    # Revert target: rejection of bare sha, comma-less coordinates, or malformed anchor in _parse_plot_tag
    assert _parse_plot_tag("wa-plot:2,5@x,5:s") is None
    assert _parse_plot_tag("wa-plot:sha123") is None
    assert _parse_plot_tag("wa-plot") is None
    assert _parse_plot_tag("wa-plot:") is None
    assert _parse_plot_tag("wa-plot:invalid,coord:sha") is None
    assert _parse_plot_tag("not-a-plot-tag") is None


def test_new_shape_load_failure_chains_graphic_exception():
    """A GraphicURL exception is the cause of the load error, and anchoring is not attempted."""
    cell = CalcCellStub(col=0, row=0)
    page = _DrawPage([])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)

    graphic_error = RuntimeError("graphic load boom")

    def _set_prop(name: str, val: Any) -> None:
        if name == "GraphicURL":
            raise graphic_error

    shape.setPropertyValue = MagicMock(side_effect=_set_prop)
    doc.createInstance.return_value = shape

    with (
        _sheet_insert_ctx(sheet, cell, temp_path="/tmp/test.png", geometry=RuntimeError("geom boom")),
        pytest.raises(ImageEgressError, match="could not load image into graphic shape") as exc_info,
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_index=0)

    # Revert target: raise ImageEgressError from the GraphicURL exception before positioning.
    assert exc_info.value.__cause__ is graphic_error
    assert shape not in page.shapes


@pytest.mark.parametrize("code", ["plt.show()", None])
def test_slot0_failure_still_sweeps_extra_slots(code):
    """When slot 0 raises ImageEgressError, extra slots >= image_count are still swept via finally."""
    cell = CalcCellStub(col=0, row=0)
    slot1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX}_2", cell)
    page = _DrawPage([slot1])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.createInstance.return_value = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)
    doc.getCurrentController.return_value = SimpleNamespace(
        getActiveSheet=lambda: sheet,
        getSelection=lambda: cell,
    )

    events: list[Any] = []
    locked = False
    orig_remove = page.remove

    def _remove(shape) -> None:
        events.append(("remove", shape))
        orig_remove(shape)

    page.remove = _remove

    def _lock() -> None:
        nonlocal locked
        locked = True
        events.append("lock")

    def _unlock() -> None:
        nonlocal locked
        locked = False
        events.append("unlock")

    um = SimpleNamespace(
        isLocked=lambda: locked,
        lock=_lock,
        unlock=_unlock,
    )
    doc.getUndoManager.return_value = um

    with (
        # Slot 0 fails while it is being anchored.
        _sheet_insert_ctx(sheet, cell, temp_path="/tmp/test.png", geometry=RuntimeError("geom boom")),
        patch("plugin.calc.python.image_egress.selection_top_left_cell", return_value=cell),
        pytest.raises(ImageEgressError),
    ):
        insert_image_result_on_sheet(
            _IMAGE_PAYLOAD, code=code, doc=doc, image_index=0, image_count=1
        )

    # Revert target: _drop_extra_plot_slots running in finally block of _insert_image_result_on_sheet_impl
    assert slot1 not in page.shapes
    if code:
        assert events.index(("remove", slot1)) < events.index("unlock")
    else:
        assert events.index("unlock") < events.index(("remove", slot1))


def test_reused_shape_skips_tag_write_when_tag_unchanged():
    """When the tag already matches, neither UserDefinedAttributes nor GraphicURL is written."""
    formula_cell = CalcCellStub(col=1, row=2)
    payload = _make_png_payload(100, 50)

    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, formula_cell)
    _set_tag(shape, _plot_tag(payload["data"], col=1, row=2))
    page = _DrawPage([shape])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    set_calls: list[tuple[str, Any]] = []
    original_set_prop = shape.setPropertyValue

    def _track_set_prop(name: str, val: Any) -> None:
        set_calls.append((name, val))
        original_set_prop(name, val)

    shape.setPropertyValue = _track_set_prop

    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/match.png"):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    # Revert target: digest match early return in _refresh_existing_plot
    assert [c for c in set_calls if c[0] in ("UserDefinedAttributes", "GraphicURL")] == []


class _ReanchoringShape(_AnchoredShape):
    """Stub shape that, like stock Calc, re-anchors to the cell under its new top-left corner.

    ScDrawView::adjustAnchoredPosition (drawvie3.cxx) runs SetCellAnchoredFromPosition on every
    move. Here every cell is 3000 x 1000, so the anchor is (X // 3000, Y // 1000).
    """

    def setPosition(self, pos: Any) -> None:
        super().setPosition(pos)
        self.props["Anchor"] = CalcCellStub(col=int(pos.X) // 3000, row=int(pos.Y) // 1000)


def test_three_reanchored_slots_chain_reuse_and_sweep():
    """Slots that Calc re-anchors to other cells still chain, are reused on recalc, and are swept."""
    cell = CalcCellStub(col=1, row=2)
    page = _DrawPage([])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None
    created: list[_ReanchoringShape] = []

    def _create_shape(service):
        shape = _ReanchoringShape(service, "", cell)
        created.append(shape)
        return shape

    doc.createInstance.side_effect = _create_shape
    payloads = [_make_png_payload(200, 100), _make_png_payload(100, 50), _make_png_payload(300, 150)]

    def _run(count: int) -> None:
        with _sheet_insert_ctx(sheet, cell, temp_path="/tmp/re.png", geometry=(Point(3000, 2000), Size(3000, 1000))):
            for i in range(count):
                insert_image_result_on_sheet(
                    payloads[i], code="plt.show()", doc=doc, image_index=i, image_count=count
                )

    _run(3)
    assert len(created) == 3
    slot0, slot1, slot2 = created
    # Calc moved slots 1 and 2 to the cells under them, away from the formula cell (1, 2);
    # slot 0 stays anchored to the formula cell (1, 2).
    assert slot0.getPropertyValue("Anchor")._col == 1
    assert (slot1.getPropertyValue("Anchor")._col, slot2.getPropertyValue("Anchor")._col) == (5, 8)
    # Revert target: tag-decided ownership in _shape_matches_target_cell. Slot 2 sits at
    # slot 1's right edge, not on top of it.
    assert slot0.getPosition() == Point(5990, 2000)
    assert slot1.getPosition() == Point(15990, 2000)
    assert slot2.getPosition() == Point(25990, 2000)

    for shape in created:
        shape.props.pop("GraphicURL")
    _run(3)
    # Recalc with unchanged images creates nothing and reloads nothing.
    assert len(created) == 3
    assert all("GraphicURL" not in shape.props for shape in created)

    _run(2)
    assert slot0 in page.shapes and slot1 in page.shapes
    assert slot2 not in page.shapes


def test_existing_slot_user_stretch_kept_when_aspect_unchanged():
    """A box the user stretched keeps its size when new bytes have the old graphic's aspect."""
    cell = CalcCellStub(col=3, row=6)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    slot0.setPosition(Point(500, 600))
    slot0.setSize(Size(10000, 8000))
    slot0.setPropertyValue("Graphic", _graphic(10000, 5000))
    page = _DrawPage([slot0])
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(_SheetStub(page), cell, temp_path="/tmp/stretch.png"):
        insert_image_result_on_sheet(_make_png_payload(400, 200), code="plt.show()", doc=doc)

    assert slot0.getPropertyValue("GraphicURL") == "file:///tmp/stretch.png"
    # _refresh_existing_plot compares the new bytes with the old graphic's aspect, not the box's.
    assert slot0.getSize() == Size(10000, 8000)
    assert slot0.getPosition() == Point(500, 600)


def test_rtl_existing_slot_aspect_change_keeps_top_right():
    """In RTL, an existing slot whose aspect changes keeps its top-right corner and long side."""
    cell = CalcCellStub(col=1, row=2)
    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    slot0.setPosition(Point(-10000, 100))
    slot0.setSize(Size(10000, 5000))
    slot0.setPropertyValue("Graphic", _graphic(10000, 5000))
    page = _DrawPage([slot0])
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(_SheetStub(page, table_layout=1), cell, temp_path="/tmp/rtl.png"):
        insert_image_result_on_sheet(_make_png_payload(50, 100), code="plt.show()", doc=doc)

    # Revert target: the RTL setPosition in _refresh_existing_plot. The right edge stays at 0.
    assert slot0.getSize() == Size(5000, 10000)
    assert slot0.getPosition() == Point(-5000, 100)


def test_duplicate_shape_for_taken_slot_is_swept():
    """A second shape for an already-taken slot (e.g. a plot pasted from another workbook) is removed; the first is kept."""
    cell = CalcCellStub(col=3, row=6)
    first = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    copy = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    _set_tag(copy, "wa-plot:3,6:old")
    page = _DrawPage([first, copy])
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(_SheetStub(page), cell, temp_path="/tmp/dup.svg"):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_count=1)

    # Revert target: the `slot_idx in taken` check in _drop_extra_plot_slots
    assert page.shapes == [first]
    assert first.getPropertyValue("GraphicURL") == "file:///tmp/dup.svg"


def test_xlsx_name_tagged_duplicate_slot_is_swept():
    """A duplicate plot tagged only by Name (XLSX reload) is swept on recalc, leaving the first."""
    cell = CalcCellStub(col=3, row=6)
    tag_name = f"{_PLOT_SHAPE_NAME_PREFIX} wa-plot:3,6@3,6"
    first = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, tag_name, cell)
    copy = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, tag_name, CalcCellStub(col=3, row=36))
    page = _DrawPage([first, copy])
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    with _sheet_insert_ctx(_SheetStub(page), cell, temp_path="/tmp/dup-xlsx.svg"):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code="plt.show()", doc=doc, image_count=1)

    assert page.shapes == [first]


def test_plot_moved_with_formula_is_reused_and_retagged():
    """A plot whose anchor shifted by the same delta as its formula is reused and retagged."""
    payload = _make_png_payload(100, 50)
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, CalcCellStub(col=2, row=4))
    _set_tag(shape, _plot_tag(payload["data"], col=2, row=3, anchor=(2, 3)))
    page = _DrawPage([shape])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    set_calls: list[tuple[str, Any]] = []
    orig_set_prop = shape.setPropertyValue

    def _track(name: str, val: Any) -> None:
        set_calls.append((name, val))
        orig_set_prop(name, val)

    shape.setPropertyValue = _track
    formula_cell = CalcCellStub(col=2, row=4)
    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/moved.png"):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    # Revert target: _moved_owner matching target cell in _shape_matches_target_cell
    doc.createInstance.assert_not_called()
    assert [c for c in set_calls if c[0] == "GraphicURL"] == []
    assert _get_tag(shape) == _plot_tag(payload["data"], col=2, row=4, anchor=(2, 4))


def test_dragged_plot_stays_with_formula():
    """A plot dragged to another cell without a =PY() formula at the shifted owner keeps its owner."""
    payload = _make_png_payload(100, 50)
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, CalcCellStub(col=9, row=12))
    _set_tag(shape, _format_plot_tag((2, 3), (2, 3), "oldsha"))
    page = _DrawPage([shape])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    formula_cell = CalcCellStub(col=2, row=3)
    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/drag.png"):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    doc.createInstance.assert_not_called()
    assert _get_tag(shape) == _plot_tag(payload["data"], col=2, row=3, anchor=(9, 12))


def test_moved_plot_of_another_formula_is_not_taken():
    """When the shifted owner cell holds another =PY() formula, the original cell does not steal its plot."""
    payload = _make_png_payload(100, 50)
    other_plot = _AnchoredShape(
        _DRAW_GRAPHIC_SERVICE,
        f"{_PLOT_SHAPE_NAME_PREFIX}_2",
        CalcCellStub(col=6, row=4),
    )
    _set_tag(other_plot, _plot_tag(payload["data"], col=2, row=3, anchor=(6, 3)))
    page = _DrawPage([other_plot])
    sheet = _SheetStub(page, formulas={(2, 4): '=PY("x")'})
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None
    doc.createInstance.return_value = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", CalcCellStub(col=2, row=3))

    formula_cell = CalcCellStub(col=2, row=3)
    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/other.png", geometry=(Point(0, 0), Size(3000, 1000))):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0, image_count=1)

    # Revert target: _holds_py_formula check in _shape_matches_target_cell
    assert other_plot in page.shapes
    assert _get_tag(other_plot) == _plot_tag(payload["data"], col=2, row=3, anchor=(6, 3))


def test_same_image_adds_anchor_to_old_tag():
    """A 0.9.1 tag without an anchor gains @<col>,<row> on a same-digest recalc without GraphicURL write."""
    payload = _make_png_payload(100, 50)
    sha = hashlib.sha256(payload["data"]).hexdigest()
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, CalcCellStub(col=1, row=2))
    _set_tag(shape, f"wa-plot:1,2:{sha}")
    page = _DrawPage([shape])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.getCurrentController.return_value = None

    set_calls: list[tuple[str, Any]] = []
    orig_set_prop = shape.setPropertyValue

    def _track(name: str, val: Any) -> None:
        set_calls.append((name, val))
        orig_set_prop(name, val)

    shape.setPropertyValue = _track
    formula_cell = CalcCellStub(col=1, row=2)
    with _sheet_insert_ctx(sheet, formula_cell, temp_path="/tmp/oldtag.png"):
        insert_image_result_on_sheet(payload, code="plt.show()", doc=doc, image_index=0)

    # Revert target: _record_plot_tag in _refresh_existing_plot's same-digest branch
    assert [c for c in set_calls if c[0] == "GraphicURL"] == []
    assert _get_tag(shape) == f"wa-plot:1,2@1,2:{sha};formula"


def test_drop_egress_of_undone_formula_keeps_array_py_and_removes_empty():
    """Array-entered {=PY("x")} keeps its plot and note; an empty cell has both removed."""
    from plugin.calc.python.image_egress import _drop_egress_of_undone_formula

    cell = CalcCellStub(col=0, row=0)
    cell.getAnnotation = lambda: SimpleNamespace(getString=lambda: f"{_IMAGE_ANNOTATION_PREFIX}err")
    plot = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    page = _DrawPage([plot])
    doc = MagicMock()
    doc.getUndoManager.return_value = MagicMock(isLocked=MagicMock(return_value=True))

    annotations = MagicMock()
    annotations.getCount.return_value = 1
    annotations.getByIndex.return_value = SimpleNamespace(getPosition=lambda: SimpleNamespace(Column=0, Row=0))

    array_sheet = _SheetStub(page, formulas={(0, 0): '{=PY("x")}'})
    array_sheet.getAnnotations = lambda: annotations
    _drop_egress_of_undone_formula(doc, array_sheet, cell, page)
    assert plot in page.shapes
    annotations.removeByIndex.assert_not_called()

    empty_sheet = _SheetStub(page, formulas={(0, 0): ""})
    empty_sheet.getAnnotations = lambda: annotations
    _drop_egress_of_undone_formula(doc, empty_sheet, cell, page)
    assert plot not in page.shapes
    annotations.removeByIndex.assert_called_once_with(0)



def test_drop_egress_of_undone_formula_matches_page_by_uno_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second PyUNO wrapper of the same draw page still counts as the page the plot was placed on."""
    from plugin.calc.python.image_egress import _drop_egress_of_undone_formula

    cell = CalcCellStub(col=0, row=0)
    cell.getAnnotation = lambda: SimpleNamespace(getString=lambda: "")
    plot = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, _PLOT_SHAPE_NAME_PREFIX, cell)
    page = _DrawPage([plot])
    doc = MagicMock()
    doc.getUndoManager.return_value = MagicMock(isLocked=MagicMock(return_value=True))
    sheet = _SheetStub(page, formulas={(0, 0): ""})

    class _OtherWrapper:
        """Same page, different Python object: ``is`` is False, ``==`` is True."""

        def __eq__(self, other: object) -> bool:
            return other is page

        def __getattr__(self, name: str) -> Any:
            return getattr(page, name)

    sheet.DrawPage = _OtherWrapper()
    sheet.getAnnotations = lambda: MagicMock(getCount=MagicMock(return_value=0))

    _drop_egress_of_undone_formula(doc, sheet, cell, page)
    assert plot not in page.shapes


class _NoteList:
    def __init__(self, items: list[Any]) -> None:
        self.items = items

    def getCount(self) -> int:
        return len(self.items)

    def getByIndex(self, index: int) -> Any:
        return self.items[index]

    def removeByIndex(self, index: int) -> None:
        self.items.pop(index)


def test_clear_image_results_on_sheet_removes_slots_and_image_note_keeps_user_shapes():
    """Clearing one cell removes its formula-placed slots, a dragged formula plot, and the image note.

    A tool plot on the same cell, user pictures, pasted copies, user notes, and another
    cell's plot stay. A cell with no matching slot does not lock the undo manager.
    """
    from plugin.calc.python.formula_locator_cache import FormulaOrigin
    from plugin.calc.python.image_egress import clear_image_results_on_sheet

    b2 = CalcCellStub(col=1, row=1)
    c2 = CalcCellStub(col=2, row=1)
    dragged_anchor = CalcCellStub(col=6, row=4)
    empty = CalcCellStub(col=3, row=3)
    b2.getAnnotation = lambda: SimpleNamespace(getString=lambda: f"{_IMAGE_ANNOTATION_PREFIX}chart")
    empty.getAnnotation = lambda: SimpleNamespace(getString=lambda: "keep this note")

    slot0 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot", b2)
    slot1 = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot_2", b2)
    dragged = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot_3", dragged_anchor)
    tool = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot_4", b2)
    _set_tag(slot0, "wa-plot:1,1@1,1;formula")
    _set_tag(slot1, "wa-plot:1,1@1,1;formula")
    _set_tag(dragged, "wa-plot:1,1@1,1;formula")
    _set_tag(tool, "wa-plot:1,1@1,1")
    user = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "Picture 1", b2)
    pasted = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot 1", b2)
    other = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot", c2)
    page = _DrawPage([slot0, slot1, dragged, user, tool, pasted, other])
    sheet = _SheetStub(page)
    image_note = SimpleNamespace(getPosition=lambda: SimpleNamespace(Column=1, Row=1))
    user_note = SimpleNamespace(getPosition=lambda: SimpleNamespace(Column=2, Row=1))
    notes = _NoteList([image_note, user_note])
    sheet.getAnnotations = lambda: notes
    doc = MagicMock(name="doc")

    entered: list[str] = []

    class _SpyLock:
        def __init__(self, _doc: Any, *, hide: bool = False) -> None:
            pass

        def __enter__(self) -> None:
            entered.append("lock")
            return None

        def __exit__(self, *_args: object) -> bool:
            return False

    with patch("plugin.calc.python.image_egress.UndoLock", _SpyLock):
        clear_image_results_on_sheet(doc, origin=FormulaOrigin(sheet, empty, "Sheet1", 3, 3))
        assert entered == []
        assert page.shapes == [slot0, slot1, dragged, user, tool, pasted, other]

        clear_image_results_on_sheet(doc, origin=FormulaOrigin(sheet, b2, "Sheet1", 1, 1))

    assert entered
    assert page.shapes == [user, tool, pasted, other]
    assert notes.items == [user_note]


def test_recalc_clear_shifted_owner_removes_formula_plot():
    """A non-image recalc of the shifted owner removes a formula-marked plot; the recorded owner cell does not.

    The plot is tagged ``wa-plot:1,2@1,2;formula`` and its anchor now sits on B4, the geometry
    after a row inserted above B2. B4 is the cell refresh would claim. B3 is the recorded
    owner and its clear leaves the plot.
    """
    from plugin.calc.python.formula_locator_cache import FormulaOrigin
    from plugin.calc.python.image_egress import clear_image_results_on_sheet

    b3 = CalcCellStub(col=1, row=2)
    b4 = CalcCellStub(col=1, row=3)
    b3.getAnnotation = lambda: SimpleNamespace(getString=lambda: "")
    b4.getAnnotation = lambda: SimpleNamespace(getString=lambda: "")
    plot = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "WriterAgentPlot", CalcCellStub(col=1, row=3))
    _set_tag(plot, "wa-plot:1,2@1,2;formula")
    page = _DrawPage([plot])
    sheet = _SheetStub(page, formulas={(1, 2): '=PY("a")', (1, 3): '=PY("b")'})
    doc = MagicMock(name="doc")

    clear_image_results_on_sheet(doc, origin=FormulaOrigin(sheet, b3, "Sheet1", 2, 1))
    assert plot in page.shapes

    clear_image_results_on_sheet(doc, origin=FormulaOrigin(sheet, b4, "Sheet1", 3, 1))

    # Revert target: formula-only filter in _drop_cell_egress.
    assert plot not in page.shapes


def test_rtl_name_tag_ignores_column_shift():
    """On an RTL sheet, a Name-only tag ignores column shift while still following row moves."""
    from plugin.calc.python.image_egress import _shape_matches_target_cell

    cell_b3 = CalcCellStub(col=1, row=2)
    cell_c3 = CalcCellStub(col=2, row=2)
    cell_c4 = CalcCellStub(col=2, row=3)
    shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX} wa-plot:2,2@2,2", cell_b3)
    page = _DrawPage([shape])

    rtl_sheet = _SheetStub(page, formulas={(1, 2): '=PY("a")', (2, 2): '=PY("b")'})
    rtl_sheet.TableLayout = 1
    assert _shape_matches_target_cell(rtl_sheet, shape, cell_c3)
    assert not _shape_matches_target_cell(rtl_sheet, shape, cell_b3)

    ltr_sheet = _SheetStub(page, formulas={(1, 2): '=PY("a")', (2, 2): '=PY("b")'})
    ltr_sheet.TableLayout = 0
    assert _shape_matches_target_cell(ltr_sheet, shape, cell_b3)
    assert not _shape_matches_target_cell(ltr_sheet, shape, cell_c3)

    moved_row_shape = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, f"{_PLOT_SHAPE_NAME_PREFIX} wa-plot:2,2@2,2", CalcCellStub(col=1, row=3))
    rtl_row_sheet = _SheetStub(page, formulas={(1, 2): '=PY("a")', (2, 3): '=PY("b")'})
    rtl_row_sheet.TableLayout = 1
    assert _shape_matches_target_cell(rtl_row_sheet, moved_row_shape, cell_c4)
    assert not _shape_matches_target_cell(rtl_row_sheet, moved_row_shape, cell_c3)


@pytest.mark.parametrize("code", ["plt.show()", None])
def test_insert_image_result_uses_single_undo_lock(code):
    """Plot placement and refresh each enter UndoLock once."""
    cell = CalcCellStub(col=1, row=2)
    page = _DrawPage([])
    sheet = _SheetStub(page)
    doc = MagicMock(name="doc")
    doc.createInstance.return_value = _AnchoredShape(_DRAW_GRAPHIC_SERVICE, "", cell)
    doc.getCurrentController.return_value = SimpleNamespace(
        getActiveSheet=lambda: sheet,
        getSelection=lambda: cell,
    )

    events: list[str] = []
    locked = False

    def _lock() -> None:
        nonlocal locked
        locked = True
        events.append("lock")

    def _unlock() -> None:
        nonlocal locked
        locked = False
        events.append("unlock")

    um = SimpleNamespace(
        isLocked=lambda: locked,
        isUndoPossible=lambda: True,
        isRedoPossible=lambda: False,
        lock=_lock,
        unlock=_unlock,
        enterHiddenUndoContext=lambda: events.append("enterHiddenUndoContext"),
        leaveUndoContext=lambda: events.append("leaveUndoContext"),
        addUndoAction=lambda _action: events.append("addUndoAction"),
    )
    doc.getUndoManager.return_value = um

    with (
        _sheet_insert_ctx(sheet, cell, geometry=(Point(0, 0), Size(2000, 500))),
        patch("plugin.calc.python.image_egress.selection_top_left_cell", return_value=cell),
    ):
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code=code, doc=doc, image_index=0, image_count=1)
        expected_place = (
            ["lock", "unlock", "enterHiddenUndoContext", "addUndoAction", "leaveUndoContext"]
            if code
            else ["lock", "unlock", "addUndoAction"]
        )
        assert events == expected_place
        assert len(page.added) == 1

        events.clear()
        insert_image_result_on_sheet(_IMAGE_PAYLOAD, code=code, doc=doc, image_index=0, image_count=1)
        assert len(page.added) == 1
        assert events == ["lock", "unlock"]


def test_attach_to_newest_undo_skips_when_redo_is_pending() -> None:
    um = MagicMock()
    um.isLocked.return_value = False
    um.isRedoPossible.return_value = True

    _attach_to_newest_undo(um, lambda: None)

    um.enterHiddenUndoContext.assert_not_called()
    um.addUndoAction.assert_not_called()
