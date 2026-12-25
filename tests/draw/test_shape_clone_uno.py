# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import tempfile
from typing import Any

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import PropertyValue

from plugin.draw import shape_clone
from plugin.draw.shape_clone import clone_shape
from plugin.testing_runner import native_test
from tests.testing_utils import close_draw_family_doc, settle_after_draw_family_close, with_native_doc


@native_test
@with_native_doc("impress")
def test_shape_graphic_fallback_and_clone(ctx: Any, doc: Any) -> None:
    pages = doc.getDrawPages()
    assert pages.getCount() >= 1
    page = pages.getByIndex(0)

    # 1. Non-graphic shape (RectangleShape): clone_shape does not set Graphic.
    rect_shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    page.add(rect_shape)
    cloned_rect = clone_shape(doc, page, rect_shape, uno_ctx=ctx)
    assert cloned_rect.graphic_shapes == 0
    assert cloned_rect.graphic_reimports == 0

    # 2. GraphicObjectShape: with uno_ctx=None, leaves Graphic unset
    # rather than aliasing the source pool.
    graphic_shape = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    page.add(graphic_shape)
    cloned_graphic = clone_shape(doc, page, graphic_shape, uno_ctx=None)
    assert cloned_graphic.graphic_shapes == 1
    assert cloned_graphic.graphic_reimports == 0


@native_test
@with_native_doc("impress")
def test_clone_shape_removes_partial_clone_on_failure(ctx: Any, doc: Any) -> None:
    pages = doc.getDrawPages()
    page = pages.getByIndex(0)

    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    page.add(rect)
    group = doc.createInstance("com.sun.star.drawing.GroupShape")
    page.add(group)
    child = doc.createInstance("com.sun.star.drawing.RectangleShape")
    group.add(child)

    orig_copy_prop = shape_clone.copy_prop

    def fail_on_position(dest: Any, src: Any, prop: str) -> str:
        if prop == "Position":
            raise RuntimeError("injected Position failure")
        return orig_copy_prop(dest, src, prop)

    shape_clone.copy_prop = fail_on_position
    try:
        for label, target in (("rect", rect), ("group", group)):
            count_before = page.getCount()
            caught: RuntimeError | None = None
            try:
                clone_shape(doc, page, target, uno_ctx=ctx)
            except RuntimeError as exc:
                caught = exc
            if caught is None:
                raise AssertionError(f"expected RuntimeError for {label}")
            assert "injected Position failure" in str(caught), f"unexpected error for {label}: {caught}"
            assert page.getCount() == count_before
    finally:
        shape_clone.copy_prop = orig_copy_prop


@native_test
@with_native_doc("impress", reuse=False)
def test_clone_shape_colors_survive_pptx_roundtrip_uno(ctx: Any, doc: Any) -> None:
    """Cloned shapes clear theme ComplexColor so .pptx export keeps copied FillColor and LineColor."""
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    src_doc = desktop.loadComponentFromURL(
        "private:factory/simpress",
        "_blank",
        0,
        (PropertyValue(Name="Hidden", Value=True),),
    )
    try:
        src_page = src_doc.getDrawPages().getByIndex(0)
        src_rect = src_doc.createInstance("com.sun.star.drawing.RectangleShape")
        src_page.add(src_rect)
        src_rect.setPosition(Point(1000, 1000))
        src_rect.setSize(Size(4000, 2500))
        src_rect.Name = "ClonedColorBox"
        src_rect.setPropertyValue("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", "SOLID"))
        src_rect.setPropertyValue("FillColor", 0xCC3300)
        src_rect.setPropertyValue("LineStyle", uno.Enum("com.sun.star.drawing.LineStyle", "SOLID"))
        src_rect.setPropertyValue("LineColor", 0x0055AA)

        dest_page = doc.getDrawPages().getByIndex(0)
        clone_shape(doc, dest_page, src_rect, uno_ctx=ctx)
    finally:
        src_rect = src_page = None
        close_draw_family_doc(src_doc)
        src_doc = None
        settle_after_draw_family_close()

    with tempfile.TemporaryDirectory() as tmpdir:
        pptx_path = os.path.join(tmpdir, "clone_color_check.pptx")
        url = uno.systemPathToFileUrl(pptx_path)
        doc.storeToURL(url, (PropertyValue(Name="FilterName", Value="Impress MS PowerPoint 2007 XML"),))
        reloaded = desktop.loadComponentFromURL(url, "_blank", 0, (PropertyValue(Name="Hidden", Value=True),))
        try:
            rpage = reloaded.getDrawPages().getByIndex(0)
            # Fetch each shape once and hold the list alive: calling getByIndex(i)
            # twice drops the first proxy, whose async URP ~SvxShape release can
            # detach the second wrapper (svx/source/unodraw/unoshape.cxx:SvxShape::~SvxShape).
            rshapes = [rpage.getByIndex(i) for i in range(rpage.getCount())]
            by_name = {s.Name: s for s in rshapes}
            cloned = by_name["ClonedColorBox"]
            fill_color = cloned.getPropertyValue("FillColor")
            line_color = cloned.getPropertyValue("LineColor")
            assert fill_color == 0xCC3300, f"expected FillColor=0xCC3300, got {fill_color!r}"
            assert line_color == 0x0055AA, f"expected LineColor=0x0055AA, got {line_color!r}"
        finally:
            cloned = by_name = rshapes = rpage = None
            close_draw_family_doc(reloaded)
            reloaded = None
            settle_after_draw_family_close()
