# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live UNO tests for host-side OCR language inference from nearby document text."""

from __future__ import annotations

from typing import Any

import os
import struct
import tempfile
import zlib

import uno
from com.sun.star.text import GraphicCrop  # type: ignore
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import logo_32_path, with_native_doc
from plugin.vision.vision_runner import _resolve_locale_candidates, discover_vision_images, resolve_vision_image
from plugin.writer.images.image_tools import export_graphic_object_to_bytes, graphic_from_bytes, insert_image_at_locator


def _uno_locale(language: str, country: str = "") -> Any:
    loc = uno.createUnoStruct("com.sun.star.lang.Locale")
    loc.Language = language
    loc.Country = country
    loc.Variant = ""
    return loc


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_nearby_locale_empty_anchor_and_cjk_uno(ctx: Any, doc: Any) -> None:
    text = doc.getText()
    cur = text.createTextCursor()

    # French paragraph followed by an image-only paragraph -> previous paragraph locale wins.
    text.insertString(cur, "Bonjour le monde", False)
    cur.gotoStartOfParagraph(True)
    cur.setPropertyValue("CharLocale", _uno_locale("fr", "FR"))
    cur.gotoEndOfParagraph(False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

    graphic = insert_image_at_locator(ctx, doc, logo_32_path(), width_mm=10, height_mm=10, text_cursor=cur)
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

    p3_start = cur.getStart()
    text.insertString(cur, "繁體中文測試", False)
    p3_cur = text.createTextCursorByRange(p3_start)
    p3_cur.gotoEndOfParagraph(True)
    p3_cur.setPropertyValue("CharLocaleAsian", _uno_locale("zh", "TW"))

    assert _resolve_locale_candidates(ctx, doc, graphic)[0] == "fr-FR"

    # When the previous paragraph has Language → None (zxx), the next CJK paragraph resolves via CharLocaleAsian.
    p1_cur = text.createTextCursor()
    p1_cur.gotoStart(False)
    p1_cur.gotoEndOfParagraph(True)
    p1_cur.setPropertyValue("CharLocale", _uno_locale("zxx"))
    assert _resolve_locale_candidates(ctx, doc, graphic)[0] == "zh-TW"


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_page_and_cell_anchor_locale_uno(ctx: Any, doc: Any) -> None:
    sheet = doc.getSheets().getByIndex(0)
    with open(logo_32_path(), "rb") as fh:
        png = fh.read()
    shape = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    shape.setPropertyValue("Graphic", graphic_from_bytes(ctx, png))
    sheet.getDrawPage().add(shape)

    # Page-anchored image (Anchor is XSpreadsheet) must not raise and returns a fallback locale.
    shape.setPropertyValue("Anchor", sheet)
    assert _resolve_locale_candidates(ctx, doc, shape)[0]

    # Populated anchor cell locale wins when text is present.
    cell = sheet.getCellByPosition(1, 2)
    cell.setString("Österreich")
    cell.setPropertyValue("CharLocale", _uno_locale("de", "AT"))
    shape.setPropertyValue("Anchor", cell)
    assert _resolve_locale_candidates(ctx, doc, shape)[0] == "de-AT"


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_sibling_text_locale_via_get_parent_uno(ctx: Any, doc: Any) -> None:
    page = doc.getDrawPages().getByIndex(0)
    with open(logo_32_path(), "rb") as fh:
        png = fh.read()
    graphic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    graphic.setPropertyValue("Graphic", graphic_from_bytes(ctx, png))
    page.add(graphic)

    text_shape = doc.createInstance("com.sun.star.drawing.TextShape")
    page.add(text_shape)
    text_shape.setString("Hola mundo")
    tc = text_shape.createTextCursor()
    tc.gotoStart(False)
    tc.gotoEnd(True)
    tc.setPropertyValue("CharLocale", _uno_locale("es", "ES"))

    assert _resolve_locale_candidates(ctx, doc, graphic)[0] == "es-ES"


@native_test
@with_native_doc("writer", reuse=False)
def test_discover_vision_images_preserves_graphic_name_whitespace_uno(ctx: Any, doc: Any) -> None:
    g1 = insert_image_at_locator(ctx, doc, logo_32_path(), width_mm=20, height_mm=20)
    g2 = insert_image_at_locator(ctx, doc, logo_32_path(), width_mm=20, height_mm=20)
    assert g1 is not None and g2 is not None
    g1.setName(" Photo ")
    g2.setName("Photo")

    doc.getCurrentController().select(g1)

    assert [name for name, _obj in discover_vision_images(doc)] == [" Photo "]


def _two_half_png_bytes(width: int, height: int, left_rgb: tuple[int, int, int], right_rgb: tuple[int, int, int]) -> bytes:
    """RGB PNG with *left_rgb* on the left half and *right_rgb* on the right half."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    half = width // 2
    row = b"\x00" + bytes(left_rgb) * half + bytes(right_rgb) * (width - half)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b"")


def _decode_image_rgb(ctx: Any, data: bytes) -> tuple[int, int, list[tuple[int, int, int]]]:
    """Decode exported image bytes via GraphicProvider BMP store -> (width, height, RGB pixels)."""
    fd, tmp_bmp = tempfile.mkstemp(suffix=".bmp")
    os.close(fd)
    try:
        graphic = graphic_from_bytes(ctx, data)
        assert graphic is not None
        provider = ctx.ServiceManager.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
        provider.storeGraphic(
            graphic,
            (
                create_property_value("URL", uno.systemPathToFileUrl(tmp_bmp)),
                create_property_value("MimeType", "image/x-MS-bmp"),
            ),
        )
        with open(tmp_bmp, "rb") as fh:
            bmp = fh.read()
        assert bmp[:2] == b"BM"
        offset = struct.unpack_from("<I", bmp, 10)[0]
        width = struct.unpack_from("<i", bmp, 18)[0]
        height = abs(struct.unpack_from("<i", bmp, 22)[0])
        bpp = struct.unpack_from("<H", bmp, 28)[0]
        step = bpp // 8
        stride = (width * step + 3) & ~3
        pixels = [
            (bmp[offset + y * stride + x * step + 2], bmp[offset + y * stride + x * step + 1], bmp[offset + y * stride + x * step])
            for y in range(height)
            for x in range(width)
        ]
        return width, height, pixels
    finally:
        try:
            os.unlink(tmp_bmp)
        except OSError:
            pass


@native_test
@with_native_doc("writer", reuse=False)
def test_resolve_vision_image_exports_visible_crop_only_uno(ctx: Any, doc: Any) -> None:
    png = _two_half_png_bytes(40, 20, (255, 0, 0), (0, 0, 255))
    fd, tmp_png = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        with open(tmp_png, "wb") as fh:
            fh.write(png)
        graphic = insert_image_at_locator(ctx, doc, tmp_png, width_mm=20, height_mm=10)
        assert graphic is not None
        doc.getCurrentController().select(graphic)

        _obj, uncropped_bytes = resolve_vision_image(ctx, doc, "")
        w_full, h_full, px_full = _decode_image_rgb(ctx, uncropped_bytes)
        assert (w_full, h_full) == (40, 20)
        assert any(r > 200 and b < 50 for r, _g, b in px_full)
        assert any(b > 200 and r < 50 for r, _g, b in px_full)

        actual_size = graphic.getPropertyValue("ActualSize")
        crop = GraphicCrop()
        crop.Right = actual_size.Width // 2
        graphic.setPropertyValue("GraphicCrop", crop)

        _obj, cropped_bytes = resolve_vision_image(ctx, doc, "")
        w_crop, h_crop, px_crop = _decode_image_rgb(ctx, cropped_bytes)
        assert (w_crop, h_crop) == (20, 20)
        assert any(r > 200 and b < 50 for r, _g, b in px_crop)
        assert all(b < 50 for _r, _g, b in px_crop)
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass


@native_test
@with_native_doc("writer", reuse=False)
def test_resolve_vision_image_flipped_cropped_exports_whole_picture_uno(ctx: Any, doc: Any) -> None:
    png = _two_half_png_bytes(40, 20, (255, 0, 0), (0, 0, 255))
    fd, tmp_png = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        with open(tmp_png, "wb") as fh:
            fh.write(png)
        graphic = insert_image_at_locator(ctx, doc, tmp_png, width_mm=20, height_mm=10)
        assert graphic is not None
        doc.getCurrentController().select(graphic)

        actual_size = graphic.getPropertyValue("ActualSize")
        crop = GraphicCrop()
        crop.Right = actual_size.Width // 2
        graphic.setPropertyValue("GraphicCrop", crop)
        graphic.setPropertyValue("HoriMirroredOnEvenPages", True)
        graphic.setPropertyValue("HoriMirroredOnOddPages", True)

        _obj, exported = resolve_vision_image(ctx, doc, "")
        w, h, px = _decode_image_rgb(ctx, exported)
        assert (w, h) == (40, 20)
        assert any(r > 200 and b < 50 for r, _g, b in px)
        assert any(b > 200 and r < 50 for r, _g, b in px)

        graphic.setPropertyValue("HoriMirroredOnEvenPages", False)
        graphic.setPropertyValue("HoriMirroredOnOddPages", False)
        crop_v = GraphicCrop()
        crop_v.Top = actual_size.Height // 2
        graphic.setPropertyValue("GraphicCrop", crop_v)
        graphic.setPropertyValue("VertMirrored", True)

        _obj, exported_v = resolve_vision_image(ctx, doc, "")
        wv, hv, pxv = _decode_image_rgb(ctx, exported_v)
        assert (wv, hv) == (40, 20)
        assert any(r > 200 and b < 50 for r, _g, b in pxv)
        assert any(b > 200 and r < 50 for r, _g, b in pxv)
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass


def _jpeg_segments(data: bytes) -> list[tuple[int, bytes]]:
    assert data[:2] == b"\xff\xd8"
    out: list[tuple[int, bytes]] = []
    pos = 2
    while pos + 2 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker == 0xDA:
            break
        seg_len = int.from_bytes(data[pos + 2 : pos + 4], "big")
        out.append((marker, data[pos + 4 : pos + 2 + seg_len]))
        pos += 2 + seg_len
    return out


@native_test
@with_native_doc("writer", reuse=False)
def test_resolve_vision_image_jpeg_passthrough_and_quality_85_uno(ctx: Any, doc: Any) -> None:
    with open(logo_32_path(), "rb") as fh:
        logo_graphic = graphic_from_bytes(ctx, fh.read())
    provider = ctx.ServiceManager.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
    fd, tmp_jpg = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        provider.storeGraphic(
            logo_graphic,
            (
                create_property_value("URL", uno.systemPathToFileUrl(tmp_jpg)),
                create_property_value("MimeType", "image/jpeg"),
            ),
        )
        with open(tmp_jpg, "rb") as fh:
            jpg_bytes = fh.read()
        assert all(marker not in (0xE1, 0xE2) for marker, _payload in _jpeg_segments(jpg_bytes))

        graphic = insert_image_at_locator(ctx, doc, tmp_jpg, width_mm=20, height_mm=20)
        assert graphic is not None
        doc.getCurrentController().select(graphic)

        obj, exported = resolve_vision_image(ctx, doc, "")
        # Pixel scan is the original JPEG; JFIF density is rewritten to 72 DPI.
        assert exported[exported.index(b"\xff\xda") :] == jpg_bytes[jpg_bytes.index(b"\xff\xda") :]
        jfif = next(payload for marker, payload in _jpeg_segments(exported) if marker == 0xE0 and payload[:5] == b"JFIF\0")
        assert jfif[7] == 1
        assert int.from_bytes(jfif[8:10], "big") == 72
        assert int.from_bytes(jfif[10:12], "big") == 72

        default_dqt = next(payload for marker, payload in _jpeg_segments(jpg_bytes) if marker == 0xDB)
        fallback = export_graphic_object_to_bytes(ctx, obj, jpeg_fallback_max_bytes=1)
        assert fallback is not None
        dqt_payload = next(payload for marker, payload in _jpeg_segments(fallback) if marker == 0xDB)
        # First 4 zigzag luminance quantization values (IJG Annex K): quality 85 gives (5, 3, 4, 4); default 75 gives (8, 6, 6, 7).
        assert tuple(dqt_payload[1:5]) == (5, 3, 4, 4)
        assert tuple(dqt_payload[1:5]) != tuple(default_dqt[1:5])

        crop = GraphicCrop()
        crop.Right = obj.ActualSize.Width // 2
        obj.setPropertyValue("GraphicCrop", crop)
        doc.getCurrentController().select(obj)
        _cropped_obj, cropped = resolve_vision_image(ctx, doc, "")
        assert cropped[:2] == b"\xff\xd8"
        cropped_dqt = next(payload for marker, payload in _jpeg_segments(cropped) if marker == 0xDB)
        assert tuple(cropped_dqt[1:5]) == (5, 3, 4, 4)
        cropped_size = graphic_from_bytes(ctx, cropped).SizePixel
        assert (cropped_size.Width, cropped_size.Height) == (16, 35)
    finally:
        try:
            os.unlink(tmp_jpg)
        except OSError:
            pass
