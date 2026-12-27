# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests: image_mark.bake crops and renders highlights via hidden Draw export."""

from __future__ import annotations

import os
import struct
import tempfile
from typing import Any

from com.sun.star.text import GraphicCrop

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
