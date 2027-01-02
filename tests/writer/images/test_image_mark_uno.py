# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests: image_mark.bake crops and renders highlights via hidden Draw export."""

from __future__ import annotations

import os
import struct
import tempfile
import zlib
from typing import Any

from com.sun.star.style.BreakType import NONE as BREAK_NONE, PAGE_BEFORE
from com.sun.star.text import GraphicCrop
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AT_PAGE, AT_PARAGRAPH

from plugin.doc import visual_helpers
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, png_bytes, with_native_doc
from plugin.writer.images import image_mark
from plugin.writer.images.image_tools import insert_image_at_locator
from plugin.writer.images.images import ImageCropAndHighlight, ImageInsert


def _read_bmp_pixel(bmp_path: str, x: int, y: int) -> tuple[int, int, int, int, int]:
    """Parse uncompressed BMP dimensions and pixel (R, G, B) at (x, y)."""
    with open(bmp_path, "rb") as f:
        data = f.read()

    assert data[:2] == b"BM", "Not a BMP file"
    offset = struct.unpack_from("<I", data, 10)[0]
    width = struct.unpack_from("<i", data, 18)[0]
    height_raw = struct.unpack_from("<i", data, 22)[0]
    bpp = struct.unpack_from("<H", data, 28)[0]
    top_down = height_raw < 0
    height = abs(height_raw)

    bytes_per_pixel = bpp // 8
    row_bytes = ((width * bytes_per_pixel + 3) // 4) * 4

    row_index = y if top_down else (height - 1 - y)
    pixel_offset = offset + row_index * row_bytes + x * bytes_per_pixel

    b = data[pixel_offset]
    g = data[pixel_offset + 1]
    r = data[pixel_offset + 2]
    return width, height, r, g, b


@native_test
@with_native_doc("writer")
def test_image_mark_bake_crop_and_highlight(ctx: Any, doc: Any) -> None:
    png = png_bytes(40, 40, (255, 255, 255))
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tf.write(png)
        tmp_png = tf.name

    tmp_bmp = ""
    try:
        graphic_shape = insert_image_at_locator(ctx, doc, tmp_png, width_mm=20, height_mm=20)
        assert graphic_shape is not None
        source_graphic = graphic_shape.getPropertyValue("Graphic")

        crop_region = (5, 5, 20, 20)
        marks: list[tuple[tuple[int, int, int, int], str, int]] = [((2, 2, 10, 10), "highlight", 0xFFEB3B)]
        baked_graphic = image_mark.bake(ctx, source_graphic, crop_region, marks, stroke=1)
        assert baked_graphic is not None

        fd, tmp_bmp = tempfile.mkstemp(suffix=".bmp")
        os.close(fd)
        smgr = ctx.ServiceManager
        provider = smgr.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
        image_mark._store(provider, baked_graphic, tmp_bmp, "image/x-MS-bmp")

        width, height, r, g, b = _read_bmp_pixel(tmp_bmp, 5, 5)
        assert width == 20
        assert height == 20
        assert abs(r - 0xFF) <= 2, f"Red channel {r} not within 2 of 0xFF"
        assert abs(g - 0xEB) <= 2, f"Green channel {g} not within 2 of 0xEB"
        assert abs(b - 0x3B) <= 2, f"Blue channel {b} not within 2 of 0x3B"
    finally:
        for p in (tmp_png, tmp_bmp):
            if p and os.path.exists(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass


def _check_stretched_picture_mark_and_crop(ctx: Any, doc: Any, doc_type: str) -> None:
    png = png_bytes(300, 200, (255, 255, 255))
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tf.write(png)
        tmp_png = tf.name
    try:
        tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type=doc_type)
        ins = ImageInsert().execute(tctx, path=tmp_png, width_mm=40, height_mm=60, target="body", style="Standard")
        assert ins.get("status") == "ok", ins
        name = ins["image_name"]
        assert name
        # Writer converts mm to twips on insert (e.g. 40x60 mm becomes 4001x6001 1/100 mm).
        obj = visual_helpers.get_graphic_object_by_name(doc, name)
        assert obj is not None
        before = obj.getSize()
        assert abs(before.Width - 4000) <= 2, before.Width
        assert abs(before.Height - 6000) <= 2, before.Height

        marked = ImageCropAndHighlight().execute(
            tctx,
            name=name,
            highlights=[{"box": [10, 10, 50, 20]}],
            units="px",
        )
        assert marked.get("status") == "ok", marked
        assert marked["width_mm"] == before.Width / 100.0, marked
        assert marked["height_mm"] == before.Height / 100.0, marked
        obj = visual_helpers.get_graphic_object_by_name(doc, name)
        assert obj is not None
        size = obj.getSize()
        assert size.Width == before.Width, size.Width
        assert size.Height == before.Height, size.Height

        cropped = ImageCropAndHighlight().execute(
            tctx,
            name=name,
            crop_box=[0, 0, 300, 100],
            units="px",
        )
        assert cropped.get("status") == "ok", cropped
        assert cropped["width_mm"] == before.Width / 100.0, cropped
        assert abs(cropped["height_mm"] - before.Height / 200.0) <= 0.02, cropped
        obj = visual_helpers.get_graphic_object_by_name(doc, name)
        assert obj is not None
        size = obj.getSize()
        assert size.Width == before.Width, size.Width
        assert abs(size.Height - before.Height / 2) <= 2, size.Height
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass


@native_test
@with_native_doc("writer")
def test_image_mark_stretched_picture_writer(ctx: Any, doc: Any) -> None:
    _check_stretched_picture_mark_and_crop(ctx, doc, "writer")


@native_test
@with_native_doc("impress")
def test_image_mark_stretched_picture_impress(ctx: Any, doc: Any) -> None:
    _check_stretched_picture_mark_and_crop(ctx, doc, "impress")


@native_test
@with_native_doc("writer")
def test_image_mark_padded_picture_writer(ctx: Any, doc: Any) -> None:
    png = png_bytes(300, 200, (255, 255, 255))
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tf.write(png)
        tmp_png = tf.name
    try:
        tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
        ins = ImageInsert().execute(tctx, path=tmp_png, width_mm=60, height_mm=80, target="body", style="Standard")
        assert ins.get("status") == "ok", ins
        name = ins["image_name"]
        obj = visual_helpers.get_graphic_object_by_name(doc, name)
        assert obj is not None
        actual = obj.getPropertyValue("ActualSize")
        crop = GraphicCrop()
        crop.Top = -int(actual.Height / 2)
        crop.Bottom = -int(actual.Height / 2)
        obj.setPropertyValue("GraphicCrop", crop)

        marked = ImageCropAndHighlight().execute(
            tctx,
            name=name,
            highlights=[{"box": [100, 60, 50, 20]}],
            units="px",
        )
        assert marked.get("status") == "ok", marked
        assert abs(marked["width_mm"] - 60.0) <= 0.05, marked
        assert abs(marked["height_mm"] - 40.0) <= 0.05, marked
        obj = visual_helpers.get_graphic_object_by_name(doc, name)
        assert obj is not None
        size = obj.getSize()
        assert abs(size.Width - 6000) <= 5, size.Width
        assert abs(size.Height - 4000) <= 5, size.Height
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass


def _quad_png_bytes(w: int = 40, h: int = 20) -> bytes:
    """4-quadrant PNG: TL=red, TR=green, BL=blue, BR=yellow."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    rows = []
    for y in range(h):
        row = bytearray([0])
        for x in range(w):
            if y < h // 2:
                color = (255, 0, 0) if x < w // 2 else (0, 255, 0)
            else:
                color = (0, 0, 255) if x < w // 2 else (255, 255, 0)
            row.extend(color)
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(b"".join(rows))) + _chunk(b"IEND", b"")


def _dominant_color(ctx: Any, graphic: Any) -> str:
    fd, tmp_bmp = tempfile.mkstemp(suffix=".bmp")
    os.close(fd)
    try:
        provider = ctx.ServiceManager.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
        image_mark._store(provider, graphic, tmp_bmp, "image/x-MS-bmp")
        _w, _h, r, g, b = _read_bmp_pixel(tmp_bmp, 15, 7)
        if r > 200 and g < 50 and b < 50:
            return "red"
        if r < 50 and g > 200 and b < 50:
            return "green"
        if r < 50 and g < 50 and b > 200:
            return "blue"
        if r > 200 and g > 200 and b < 50:
            return "yellow"
        return f"rgb({r},{g},{b})"
    finally:
        try:
            os.unlink(tmp_bmp)
        except OSError:
            pass


@native_test
@with_native_doc("writer", reuse=False)
def test_image_mark_mirrored_cropped_writer(ctx: Any, doc: Any) -> None:
    png = _quad_png_bytes(40, 20)
    fd, tmp_png = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        with open(tmp_png, "wb") as tf:
            tf.write(png)
        tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")

        # Add a second page so even/odd horizontal toggle can be verified on both pages.
        text = doc.getText()
        cursor = text.createTextCursor()
        cursor.gotoStart(False)
        text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.setPropertyValue("BreakType", PAGE_BEFORE)
        text.insertString(cursor, "page 2", False)

        cases = [
            # (label, page, h_even, h_odd, vert, expected_color, kept_origin)
            ("hori_both", 1, True, True, False, "green", (20, 0)),
            ("vert", 1, False, False, True, "blue", (0, 10)),
            ("both", 1, True, True, True, "yellow", (20, 10)),
            ("odd_only_p1", 1, False, True, False, "green", (20, 0)),
            ("even_only_p1", 1, True, False, False, "red", (0, 0)),
            ("odd_only_p2", 2, False, True, False, "red", (0, 0)),
            ("even_only_p2", 2, True, False, False, "green", (20, 0)),
        ]
        for label, page_no, h_even, h_odd, vert, expected_color, (ox, oy) in cases:
            if page_no == 1:
                cursor.gotoStart(False)
                obj = insert_image_at_locator(ctx, doc, tmp_png, width_mm=40, height_mm=20, text_cursor=cursor)
            else:
                cursor.gotoEnd(False)
                obj = insert_image_at_locator(ctx, doc, tmp_png, width_mm=40, height_mm=20, text_cursor=cursor)
            assert obj is not None, label
            name = obj.getName()
            actual = obj.getPropertyValue("ActualSize")
            crop = GraphicCrop()
            crop.Right = actual.Width // 2
            crop.Bottom = actual.Height // 2
            obj.setPropertyValue("GraphicCrop", crop)
            obj.setPropertyValue("HoriMirroredOnEvenPages", h_even)
            obj.setPropertyValue("HoriMirroredOnOddPages", h_odd)
            obj.setPropertyValue("VertMirrored", vert)

            # A highlight in the opposite quadrant must be refused for flipped cases.
            if (ox, oy) != (0, 0):
                missed = ImageCropAndHighlight().execute(
                    tctx, name=name, highlights=[{"box": [2, 2, 5, 4]}], units="px"
                )
                assert missed["status"] == "error", f"{label}: expected error, got {missed}"

            res = ImageCropAndHighlight().execute(
                tctx, name=name, highlights=[{"box": [ox + 2, oy + 2, 5, 4]}], units="px"
            )
            assert res["status"] == "ok", f"{label}: {res}"
            obj = visual_helpers.get_graphic_object_by_name(doc, name)
            assert obj is not None
            assert (
                obj.getPropertyValue("HoriMirroredOnEvenPages"),
                obj.getPropertyValue("HoriMirroredOnOddPages"),
                obj.getPropertyValue("VertMirrored"),
            ) == (h_even, h_odd, vert), f"{label}: flip flags changed"
            color = _dominant_color(ctx, obj.getPropertyValue("Graphic"))
            assert color == expected_color, f"{label}: expected {expected_color}, got {color}"
            text.removeTextContent(obj)
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass


@native_test
@with_native_doc("writer", reuse=False)
def test_image_mark_stale_anchor_page_number_writer(ctx: Any, doc: Any) -> None:
    """Re-anchoring away from AT_PAGE leaves a stale AnchorPageNo; use the live page instead."""
    png = _quad_png_bytes(40, 20)
    fd, tmp_png = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        with open(tmp_png, "wb") as tf:
            tf.write(png)
        tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")

        text = doc.getText()
        cursor = text.createTextCursor()
        cursor.gotoStart(False)
        text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.setPropertyValue("BreakType", PAGE_BEFORE)
        text.insertString(cursor, "page 2", False)

        obj = insert_image_at_locator(ctx, doc, tmp_png, width_mm=40, height_mm=20, text_cursor=cursor)
        assert obj is not None
        name = obj.getName()
        actual = obj.getPropertyValue("ActualSize")
        crop = GraphicCrop()
        crop.Right = actual.Width // 2
        crop.Bottom = actual.Height // 2
        obj.setPropertyValue("AnchorType", AT_PAGE)
        obj.setPropertyValue("AnchorPageNo", 2)
        obj.setPropertyValue("GraphicCrop", crop)
        obj.setPropertyValue("HoriMirroredOnEvenPages", False)
        obj.setPropertyValue("HoriMirroredOnOddPages", True)
        obj.setPropertyValue("VertMirrored", False)

        # Re-anchor to a paragraph and remove the page break so the picture moves to page 1.
        obj.setPropertyValue("AnchorType", AT_PARAGRAPH)
        cursor.gotoEnd(False)
        cursor.setPropertyValue("BreakType", BREAK_NONE)
        assert obj.getPropertyValue("AnchorPageNo") == 2
        assert doc.getCurrentController().PageCount == 1

        res = ImageCropAndHighlight().execute(
            tctx, name=name, highlights=[{"box": [22, 2, 5, 4]}], units="px"
        )
        assert res["status"] == "ok", res
        obj = visual_helpers.get_graphic_object_by_name(doc, name)
        assert obj is not None
        assert (
            obj.getPropertyValue("HoriMirroredOnEvenPages"),
            obj.getPropertyValue("HoriMirroredOnOddPages"),
            obj.getPropertyValue("VertMirrored"),
        ) == (False, True, False)
        assert _dominant_color(ctx, obj.getPropertyValue("Graphic")) == "green"
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass
