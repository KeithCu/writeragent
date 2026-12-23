# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live UNO tests for host-side OCR language inference from nearby document text."""

from __future__ import annotations

from typing import Any

import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import logo_32_path, with_native_doc
from plugin.vision.vision_runner import _resolve_locale_candidates, discover_vision_images
from plugin.writer.images.image_tools import graphic_from_bytes, insert_image_at_locator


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
