# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests: Calc vision egress keeps the chosen image, finds free cells below it, and keeps "=" text."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from com.sun.star.awt import Size
from com.sun.star.table.CellContentType import EMPTY, TEXT

from plugin.calc.vision_egress import insert_vision_html_into_calc
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import unique_png_bytes, with_native_doc
from plugin.vision.vision_egress import insert_vision_result
from plugin.vision.vision_runner import run_and_insert_vision_for_selection
from plugin.writer.images.image_tools import export_graphic_object_to_bytes, graphic_from_bytes


def _add_calc_image(ctx: Any, doc: Any, sheet: Any, col: int, row: int, rgb: tuple[int, int, int], *, name: str = "", height: int = 300) -> Any:
    """Add an image anchored at (col, row); the default *height* fits one row, so output starts in the next."""
    shape = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    shape.setPropertyValue("Graphic", graphic_from_bytes(ctx, unique_png_bytes(*rgb)))
    shape.setSize(Size(2000, height))
    sheet.getDrawPage().add(shape)
    shape.setPropertyValue("Anchor", sheet.getCellByPosition(col, row))
    shape.setName(name)
    return shape


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_unnamed_image_keeps_discovered_shape_across_selection_change_uno(ctx, doc):
    """Switching selection during OCR must still export and insert under the first unnamed image."""
    sheet = doc.getSheets().getByIndex(0)
    shape_a = _add_calc_image(ctx, doc, sheet, 0, 0, (10, 20, 30))
    shape_b = _add_calc_image(ctx, doc, sheet, 5, 20, (200, 100, 50))
    assert shape_a.getName() == ""
    assert shape_b.getName() == ""

    expected_bytes_a = export_graphic_object_to_bytes(ctx, shape_a)
    expected_bytes_b = export_graphic_object_to_bytes(ctx, shape_b)
    assert expected_bytes_a != expected_bytes_b

    controller = doc.getCurrentController()
    controller.select(shape_a)

    captured_bytes: list[bytes] = []

    def fake_run_vision(_ctx: Any, _spec: dict[str, Any], png_bytes: bytes, context: dict[str, Any] | None = None, cancel: Any = None):
        del context, cancel
        captured_bytes.append(png_bytes)
        controller.select(shape_b)
        return {
            "status": "ok",
            "helper": "extract_structure",
            "full_text": "hello",
            "blocks": [{"type": "text", "text": "hello", "box": [0, 0, 10, 10]}],
            "tables": [],
            "html": "<p>hello</p>",
        }

    with patch("plugin.vision.vision_runner.run_vision", side_effect=fake_run_vision):
        result = run_and_insert_vision_for_selection(
            ctx,
            doc,
            helper="extract_structure",
            params={"delete_image_after_insert": False},
            insert_into_document=True,
        )

    assert result.get("status") == "ok", result
    assert captured_bytes == [expected_bytes_a]
    assert sheet.getCellByPosition(0, 1).getString() == "hello"
    assert sheet.getCellByPosition(5, 21).getString() == ""


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_duplicate_name_across_sheets_inserts_and_deletes_selected_with_one_undo_uno(ctx, doc):
    """A duplicate-named Calc image on sheet 2 inserts below itself, deletes itself, and undoes in one step."""
    sheets = doc.getSheets()
    sheets.insertNewByName("Sheet2", 1)
    sheet0 = sheets.getByIndex(0)
    sheet1 = sheets.getByIndex(1)

    _add_calc_image(ctx, doc, sheet0, 0, 0, (10, 20, 30), name="Pic")
    shape1 = _add_calc_image(ctx, doc, sheet1, 0, 0, (200, 100, 50), name="Pic")
    expected_bytes_1 = export_graphic_object_to_bytes(ctx, shape1)

    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet1)
    controller.select(shape1)

    captured_bytes: list[bytes] = []

    def fake_run_vision(_ctx: Any, _spec: dict[str, Any], png_bytes: bytes, context: dict[str, Any] | None = None, cancel: Any = None):
        del context, cancel
        captured_bytes.append(png_bytes)
        return {
            "status": "ok",
            "helper": "extract_structure",
            "full_text": "hello",
            "blocks": [{"type": "text", "text": "hello", "box": [0, 0, 10, 10]}],
            "tables": [],
            "html": "<p>hello</p>",
        }

    with patch("plugin.vision.vision_runner.run_vision", side_effect=fake_run_vision):
        result = run_and_insert_vision_for_selection(
            ctx,
            doc,
            helper="extract_structure",
            params={"delete_image_after_insert": True},
            insert_into_document=True,
        )

    assert result.get("status") == "ok", result
    assert result.get("deleted_images") == ["Pic"]
    assert captured_bytes == [expected_bytes_1]
    assert sheet1.getCellByPosition(0, 1).getString() == "hello"
    assert sheet1.getDrawPage().getCount() == 0
    assert sheet0.getDrawPage().getCount() == 1
    assert sheet0.getCellByPosition(0, 1).getString() == ""

    doc.getUndoManager().undo()
    assert sheet1.getDrawPage().getCount() == 1
    assert export_graphic_object_to_bytes(ctx, sheet1.getDrawPage().getByIndex(0)) == expected_bytes_1
    assert sheet1.getCellByPosition(0, 1).getString() == ""


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_unnamed_image_deletes_discovered_shape_after_selection_change_uno(ctx, doc):
    """Delete image after OCR removes the discovered unnamed shape even when selection moves during OCR."""
    sheet = doc.getSheets().getByIndex(0)
    shape_a = _add_calc_image(ctx, doc, sheet, 0, 0, (10, 20, 30))
    shape_b = _add_calc_image(ctx, doc, sheet, 5, 20, (200, 100, 50))

    controller = doc.getCurrentController()
    controller.select(shape_a)

    def fake_run_vision(_ctx: Any, _spec: dict[str, Any], _png_bytes: bytes, context: dict[str, Any] | None = None, cancel: Any = None):
        del context, cancel
        controller.select(shape_b)
        return {
            "status": "ok",
            "helper": "extract_structure",
            "full_text": "hello",
            "blocks": [{"type": "text", "text": "hello", "box": [0, 0, 10, 10]}],
            "tables": [],
            "html": "<p>hello</p>",
        }

    with patch("plugin.vision.vision_runner.run_vision", side_effect=fake_run_vision):
        result = run_and_insert_vision_for_selection(
            ctx,
            doc,
            helper="extract_structure",
            params={"delete_image_after_insert": True},
            insert_into_document=True,
        )

    assert result.get("status") == "ok", result
    assert result.get("deleted_images") == [""]
    assert sheet.getDrawPage().getCount() == 1
    assert sheet.getDrawPage().getByIndex(0) == shape_b
    assert sheet.getCellByPosition(0, 1).getString() == "hello"
    assert sheet.getCellByPosition(5, 21).getString() == ""


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_insert_matches_typed_cell_values_uno(ctx, doc):
    """Calc OCR insert stores leading-zero numbers, decimals, ints, and text like setFormula.

    Calc OCR deliberately stores what typing would (00123 becomes 123). Only text
    that starts with "=" is kept as text.
    """
    sheet = doc.getSheets().getByIndex(0)
    samples = ("00123", "1.50", "12", "abc")

    for idx, text in enumerate(samples):
        anchor_row = idx * 2
        target_row = anchor_row + 1
        shape = _add_calc_image(ctx, doc, sheet, 0, anchor_row, (10 + idx, 20, 30), name=f"OcrSample{idx}")

        insert_vision_html_into_calc(doc, ctx, f"<p>{text}</p>", graphic=shape)

        ocr_cell = sheet.getCellByPosition(0, target_row)
        typed_cell = sheet.getCellByPosition(1, target_row)
        typed_cell.setFormula(text)

        assert ocr_cell.getType() == typed_cell.getType(), f"type mismatch for {text!r}"
        assert ocr_cell.getFormula() == typed_cell.getFormula(), f"formula mismatch for {text!r}"
        assert ocr_cell.getString() == typed_cell.getString(), f"string mismatch for {text!r}"
        assert ocr_cell.getValue() == typed_cell.getValue(), f"value mismatch for {text!r}"


def _filled_cells(sheet: Any) -> dict[tuple[int, int], str]:
    """Map (col, row) to the formula text of every filled cell in the test area."""
    grid = sheet.getCellRangeByPosition(0, 0, 9, 59).getFormulaArray()
    return {(col, row): text for row, cells in enumerate(grid) for col, text in enumerate(cells) if text}


def _check_insert_below(ctx: Any, doc: Any, sheet: Any, shape: Any, result: dict[str, Any], expected: set[str]) -> None:
    """Insert *result* and check it lands clear of *shape* and the filled cells, and that one Undo removes it."""
    before = _filled_cells(sheet)
    bottom = shape.getPosition().Y + shape.getSize().Height

    outcome, _recorded = insert_vision_result(ctx, doc, result, params={"delete_image_after_insert": False}, graphic=shape)

    assert outcome == "inserted", outcome
    after = _filled_cells(sheet)
    assert {pos: after.get(pos) for pos in before} == before, after
    added = {pos: text for pos, text in after.items() if pos not in before}
    assert set(added.values()) == expected, added
    for col, row in added:
        assert sheet.getCellByPosition(col, row).Position.Y >= bottom, added
        assert row >= max(r for _c, r in before) + 2, added

    doc.getUndoManager().undo()
    assert _filled_cells(sheet) == before


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_insert_clears_image_and_filled_cells_uno(ctx, doc):
    """OCR text goes below a tall image and below the filled cells under it."""
    sheet = doc.getSheets().getByIndex(0)
    shape = _add_calc_image(ctx, doc, sheet, 1, 1, (10, 20, 30), height=4000)
    sheet.getCellByPosition(1, 2).setString("behind")
    sheet.getCellByPosition(1, 14).setValue(42)
    sheet.getCellByPosition(1, 16).setFormula("=B15*2")
    result = {"status": "ok", "helper": "extract_text", "full_text": "one\ntwo", "tables": [], "html": "<p>one</p><p>two</p>"}

    _check_insert_below(ctx, doc, sheet, shape, result, {"one", "two"})


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_insert_clears_filled_cell_in_last_table_column_uno(ctx, doc):
    """A filled cell in the last column of an OCR table moves the whole table below it."""
    sheet = doc.getSheets().getByIndex(0)
    shape = _add_calc_image(ctx, doc, sheet, 1, 1, (10, 20, 30), height=4000)
    sheet.getCellByPosition(3, 14).setString("taken")
    result = {
        "status": "ok",
        "helper": "extract_structure",
        "full_text": "a\tb\tc\nd\te\tf",
        "tables": [{"name": "table_1", "columns": ["a", "b", "c"], "rows": [["d", "e", "f"]]}],
        "html": "<table><tr><th>a</th><th>b</th><th>c</th></tr><tr><td>d</td><td>e</td><td>f</td></tr></table>",
    }

    _check_insert_below(ctx, doc, sheet, shape, result, {"a", "b", "c", "d", "e", "f"})


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_insert_clears_rotated_image_uno(ctx, doc):
    """OCR text goes below the painted outline of a wide image turned a quarter turn."""
    sheet = doc.getSheets().getByIndex(0)
    shape = _add_calc_image(ctx, doc, sheet, 3, 20, (10, 20, 30), height=1000)
    shape.setSize(Size(8000, 1000))
    shape.setPropertyValue("Anchor", sheet.getCellByPosition(3, 20))
    shape.setPropertyValue("RotateAngle", 27000)
    box = shape.getPropertyValue("BoundRect")
    # BoundRect counts both end points, so its last painted unit is one above Y + Height.
    bottom = box.Y + box.Height - 1

    insert_vision_html_into_calc(doc, ctx, "<p>one</p>", graphic=shape)

    added = _filled_cells(sheet)
    assert list(added.values()) == ["one"], added
    col, row = next(iter(added))
    assert sheet.getCellByPosition(col, row).Position.Y >= bottom, (added, bottom)


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_insert_clears_merge_starting_left_of_output_uno(ctx, doc):
    """OCR text goes below a merged title whose first cell is left of the image's column."""
    sheet = doc.getSheets().getByIndex(0)
    shape = _add_calc_image(ctx, doc, sheet, 1, 1, (10, 20, 30), height=1200)
    title = sheet.getCellRangeByName("A6:D6")
    title.merge(True)
    sheet.getCellRangeByName("A6").setString("Title")

    insert_vision_html_into_calc(doc, ctx, "<p>one</p><p>two</p>", graphic=shape)

    assert _filled_cells(sheet) == {(0, 5): "Title", (1, 7): "one", (1, 8): "two"}, _filled_cells(sheet)
    assert title.getIsMerged()


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_insert_clears_merge_reaching_below_image_uno(ctx, doc):
    """OCR text goes below the filled merge that holds the image, whose text sits above the image's bottom."""
    sheet = doc.getSheets().getByIndex(0)
    shape = _add_calc_image(ctx, doc, sheet, 1, 1, (10, 20, 30), height=2000)
    logo = sheet.getCellRangeByName("B2:C10")
    logo.merge(True)
    sheet.getCellRangeByName("B2").setString("Logo")

    insert_vision_html_into_calc(doc, ctx, "<p>one</p><p>two</p>", graphic=shape)

    assert _filled_cells(sheet) == {(1, 1): "Logo", (1, 11): "one", (1, 12): "two"}, _filled_cells(sheet)
    assert logo.getIsMerged()


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_insert_clears_tall_merge_beside_lower_cell_uno(ctx, doc):
    """A two-column OCR table goes below a tall merge that reaches past a lower filled cell beside it."""
    sheet = doc.getSheets().getByIndex(0)
    shape = _add_calc_image(ctx, doc, sheet, 1, 1, (10, 20, 30), height=2000)
    side = sheet.getCellRangeByName("B12:B30")
    side.merge(True)
    sheet.getCellRangeByName("B12").setString("Side")
    sheet.getCellRangeByName("C20").setString("x")

    insert_vision_html_into_calc(doc, ctx, "<table><tr><td>one</td><td>two</td></tr></table>", graphic=shape)

    # The anchor is B32; a leading table lands one row below it (_paste_footprint in rich_html.py).
    assert _filled_cells(sheet) == {(1, 11): "Side", (2, 19): "x", (1, 32): "one", (2, 32): "two"}, _filled_cells(sheet)
    assert side.getIsMerged()


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_insert_keeps_leading_equals_as_text_uno(ctx, doc):
    """OCR text that starts with "=" stays text in a paragraph and in a table cell."""
    sheet = doc.getSheets().getByIndex(0)
    # Separate inserts: paragraphs alone are written directly, a table is pasted.
    for col, html, text in (
        (0, "<p>=SUM of all items</p>", "=SUM of all items"),
        (4, "<table><tr><td>=1+1</td><td>x</td></tr></table>", "=1+1"),
    ):
        shape = _add_calc_image(ctx, doc, sheet, col, 0, (10 + col, 20, 30))
        insert_vision_html_into_calc(doc, ctx, html, graphic=shape)

        cells = [cell for cell in (sheet.getCellByPosition(col, row) for row in range(5)) if cell.getType() != EMPTY]
        assert [cell.getType() for cell in cells] == [TEXT], [cell.getFormula() for cell in cells]
        assert cells[0].getString().strip() == text, cells[0].getString()


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_table_without_or_empty_or_narrow_tables_clears_filled_cell_uno(ctx, doc):
    """Table HTML clears nearby filled cells when tables metadata is missing, empty, narrow, staggered, or back-to-back."""
    from plugin.vision.venv.vision_html_export import tables_to_html

    sheet = doc.getSheets().getByIndex(0)
    html = "<table><tr><td>a</td><td>b</td><td>c</td></tr><tr><td>d</td><td>e</td><td>f</td></tr></table>"
    cases = (
        (0, {"status": "ok", "helper": "extract_structure", "html": html}),
        (4, {"status": "ok", "helper": "extract_structure", "full_text": "a b c\nd e f", "tables": [], "html": html}),
        (8, {"status": "ok", "helper": "extract_structure", "full_text": "a b c\nd e f", "tables": [{"columns": ["a"], "rows": [["d"]]}], "html": html}),
        (12, {"status": "ok", "helper": "extract_structure", "html": '<table align="left"><tr><td>a</td><td>b</td><td>c</td></tr><tr><td>d</td><td>e</td><td>f</td></tr></table>'}),
    )
    for base_col, result in cases:
        shape = _add_calc_image(ctx, doc, sheet, base_col, 0, (10 + base_col, 20, 30), name=f"TblWidth{base_col}")
        # A leading table anchored at row 1 lands at rows 2-3, hitting column base_col + 2 at row 3.
        blocker = sheet.getCellByPosition(base_col + 2, 3)
        blocker.setString("KEEP")

        outcome, _recorded = insert_vision_result(ctx, doc, result, params={"delete_image_after_insert": False}, graphic=shape)

        assert outcome == "inserted", (base_col, outcome)
        assert blocker.getString() == "KEEP", (base_col, blocker.getString())
        placed = {
            (col, row): sheet.getCellByPosition(col, row).getString()
            for col in range(base_col, base_col + 3)
            for row in range(1, 12)
            if sheet.getCellByPosition(col, row).getString() and (col, row) != (base_col + 2, 3)
        }
        assert set(placed.values()) == {"a", "b", "c", "d", "e", "f"}, (base_col, placed)
        assert all(row >= 5 for _col, row in placed), (base_col, placed)

    # Staggered colspan rows: widest row has 2 cells, but distinct column edges create 3 columns;
    # without edge counting, 'b' overwrites KEEP at (18, 2).
    stag_col = 16
    stag_shape = _add_calc_image(ctx, doc, sheet, stag_col, 0, (40, 20, 30), name="Staggered")
    stag_blocker = sheet.getCellByPosition(stag_col + 2, 2)
    stag_blocker.setString("KEEP")
    stag_html = "<table><tr><td colspan=2>a</td><td>b</td></tr><tr><td>c</td><td colspan=2>d</td></tr></table>"
    stag_outcome, _ = insert_vision_result(
        ctx,
        doc,
        {"status": "ok", "helper": "extract_structure", "html": stag_html},
        params={"delete_image_after_insert": False},
        graphic=stag_shape,
    )
    assert stag_outcome == "inserted", stag_outcome
    assert stag_blocker.getString() == "KEEP", stag_blocker.getString()
    stag_placed = {
        (col, row): sheet.getCellByPosition(col, row).getString()
        for col in range(stag_col, stag_col + 3)
        for row in range(1, 12)
        if sheet.getCellByPosition(col, row).getString() and (col, row) != (stag_col + 2, 2)
    }
    assert set(stag_placed.values()) == {"a", "b", "c", "d"}, stag_placed
    assert all(row >= 4 for _col, row in stag_placed), stag_placed

    # Back-to-back tables from tables_to_html (what html_from_paddle_structure joins) share aColTwips
    # and span 4 columns even though tables metadata says 3; KEEP sits where "12.50 EUR" would land.
    pad_col = 20
    pad_shape = _add_calc_image(ctx, doc, sheet, pad_col, 0, (50, 20, 30), name="PaddleRun")
    pad_blocker = sheet.getCellByPosition(pad_col + 3, 3)
    pad_blocker.setString("KEEP")
    long_text = "a long description of the goods delivered under this order " * 4
    tabs = [
        {"columns": ["Item", "Amount"], "rows": [[long_text, "12.50 EUR"]]},
        {"columns": ["Customer", "Street", "City"], "rows": [["Jane", long_text, "Springfield"]]},
    ]
    # Use tables_to_html directly because finalize_fragment requires css-inline, which CI's LO Python omits.
    pad_html = "<p>Invoice</p>" + "".join(tables_to_html(tabs))
    pad_outcome, _ = insert_vision_result(
        ctx,
        doc,
        {"status": "ok", "helper": "extract_structure", "full_text": "x", "tables": tabs, "html": pad_html},
        params={"delete_image_after_insert": False},
        graphic=pad_shape,
    )
    assert pad_outcome == "inserted", pad_outcome
    assert pad_blocker.getString() == "KEEP", pad_blocker.getString()
    pad_placed = {
        (col, row): sheet.getCellByPosition(col, row).getString()
        for col in range(pad_col, pad_col + 4)
        for row in range(1, 15)
        if sheet.getCellByPosition(col, row).getString() and (col, row) != (pad_col + 3, 3)
    }
    assert "12.50 EUR" in pad_placed.values(), pad_placed
    assert all(row >= 5 for _col, row in pad_placed), pad_placed


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_ocr_plain_paragraph_ignores_filled_cell_in_adjacent_column_uno(ctx, doc):
    """Plain paragraph HTML stays one column wide and does not move below a filled neighbor cell."""
    sheet = doc.getSheets().getByIndex(0)
    shape = _add_calc_image(ctx, doc, sheet, 0, 0, (10, 20, 30), name="ParaWidth")
    sheet.getCellRangeByName("C4").setString("KEEP")
    result = {"status": "ok", "helper": "extract_text", "full_text": "one\ntwo", "tables": [], "html": "<p>one</p><p>two</p>"}

    outcome, _recorded = insert_vision_result(ctx, doc, result, params={"delete_image_after_insert": False}, graphic=shape)

    assert outcome == "inserted", outcome
    assert sheet.getCellRangeByName("A2").getString() == "one"
    assert sheet.getCellRangeByName("A3").getString() == "two"
    assert sheet.getCellRangeByName("C4").getString() == "KEEP"
