# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests: Writer image insert (plain body, table cell, first-page letterhead)."""

from __future__ import annotations

import os
import shutil
import tempfile

from com.sun.star.text.TextContentAnchorType import AS_CHARACTER

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import linked_logo_for_test, logo_32_path, TestingFactory, with_native_doc
from plugin.doc.visual_helpers import GENERATED_IMAGE_MAX_DISPLAY_MM, px_to_units
from plugin.framework.errors import ToolExecutionError
from plugin.writer.images.image_tools import (
    _should_link_image_path,
    insert_image,
    insert_image_at_locator,
    insert_image_into_header_footer,
)
from plugin.writer.page import _scan_region_content


def _standard_style(doc):
    return doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")


def _graphic_count(doc) -> int:
    return len(doc.getGraphicObjects().getElementNames())


def _assert_graphic_in_first_not_shared(doc, style, first_prop, shared_prop, graphic):
    first = style.getPropertyValue(first_prop)
    shared = style.getPropertyValue(shared_prop)
    first_scan = _scan_region_content(doc, first)
    shared_scan = _scan_region_content(doc, shared)
    assert first_scan["images"], "expected graphic in %s, scan=%r" % (first_prop, first_scan)
    assert not shared_scan["images"], (
        "graphic leaked into shared %s: first=%r shared=%r" % (shared_prop, first_scan, shared_scan)
    )
    assert graphic.getPropertyValue("AnchorType") == AS_CHARACTER


@native_test
@with_native_doc("writer")
def test_insert_image_header_first_not_shared_header(ctx, doc):
    """FirstIsShared=False: header_first writes HeaderTextFirst, not HeaderText.

    Shared HeaderText never reaches a different-first-page letterhead, so a
    logo inserted with target=header would repeat on every page and miss page 1.
    """
    logo = logo_32_path()
    style = _standard_style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FirstIsShared", False)
    placed = insert_image_into_header_footer(
        doc, logo, "header_first", width_mm=20, height_mm=20, ctx=ctx,
    )
    assert placed["graphic"] is not None
    assert placed["region"] == "header_first"
    assert placed["auto_height"] is True
    assert style.getPropertyValue("HeaderIsDynamicHeight") is True
    _assert_graphic_in_first_not_shared(
        doc, style, "HeaderTextFirst", "HeaderText", placed["graphic"],
    )


@native_test
@with_native_doc("writer")
def test_insert_image_footer_first_not_shared_footer(ctx, doc):
    logo = logo_32_path()
    style = _standard_style(doc)
    style.setPropertyValue("FooterIsOn", True)
    style.setPropertyValue("FirstIsShared", False)
    placed = insert_image_into_header_footer(
        doc, logo, "footer_first", width_mm=20, height_mm=20, ctx=ctx,
    )
    assert placed["graphic"] is not None
    assert placed["region"] == "footer_first"
    assert style.getPropertyValue("FooterIsDynamicHeight") is True
    _assert_graphic_in_first_not_shared(
        doc, style, "FooterTextFirst", "FooterText", placed["graphic"],
    )


@native_test
@with_native_doc("writer")
def test_insert_image_header_first_refused_when_shared(ctx, doc):
    """HeaderIsOn=True, FirstIsShared=True: refuse header_first instead of writing HeaderText."""
    logo = logo_32_path()
    style = _standard_style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FooterIsOn", False)
    style.setPropertyValue("FirstIsShared", True)
    try:
        insert_image_into_header_footer(
            doc, logo, "header_first", width_mm=20, height_mm=20, ctx=ctx,
        )
    except ToolExecutionError as err:
        assert err.code == "INVALID_PARAM"
    else:
        raise AssertionError("expected ToolExecutionError for shared header_first")
    shared_scan = _scan_region_content(doc, style.getPropertyValue("HeaderText"))
    assert not shared_scan["images"], "graphic leaked into shared HeaderText: %r" % (shared_scan,)


@native_test
@with_native_doc("writer")
def test_insert_image_header_first_refused_when_header_off(ctx, doc):
    """HeaderIsOn=False: enabling turns FirstIsShared on, so refuse without toggling HeaderIsOn."""
    logo = logo_32_path()
    style = _standard_style(doc)
    style.setPropertyValue("HeaderIsOn", False)
    style.setPropertyValue("FooterIsOn", False)
    style.setPropertyValue("FirstIsShared", False)
    try:
        insert_image_into_header_footer(
            doc, logo, "header_first", width_mm=20, height_mm=20, ctx=ctx,
        )
    except ToolExecutionError as err:
        assert err.code == "INVALID_PARAM"
    else:
        raise AssertionError("expected ToolExecutionError when header is off")
    assert style.getPropertyValue("HeaderIsOn") is False


@native_test
@with_native_doc("writer")
def test_insert_image_plain_writer_body(ctx, doc):
    """Regression: clone_text_range(ViewCursor) raises RuntimeException on body.

    PR #796 switched body insert to createTextCursorByRange(view_cursor).
    That fails on a plain Writer body with a bare UNO RuntimeException that
    execute_safe used to map to DOCUMENT_DISPOSED. Body insert must use
    getStart() and land a graphic on a still-live document.
    """
    logo = logo_32_path()
    before = _graphic_count(doc)
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoStart(False)
    insert_image(ctx, doc, logo, 64, 64, add_to_gallery=False, add_frame=False)
    assert _graphic_count(doc) == before + 1
    assert doc.getImplementationName() == "SwXTextDocument"
    assert vc.getPropertyValue("TextTable") is None


@native_test
@with_native_doc("writer")
def test_insert_image_in_table_cell(ctx, doc):
    """Nested XText: insert at a cell view cursor must still land a graphic."""
    logo = logo_32_path()
    text = doc.getText()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    text.insertTextContent(text.getEnd(), tbl, False)
    cell = tbl.getCellByName("A1")
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(cell, False)
    before = _graphic_count(doc)
    insert_image(ctx, doc, logo, 64, 64, add_to_gallery=False, add_frame=False)
    assert _graphic_count(doc) == before + 1
    restored = vc.getPropertyValue("TextTable")
    assert restored is not None
    assert restored.getName() == tbl.getName()


@native_test
@with_native_doc("writer")
def test_insert_image_compound_undo(ctx, doc):
    """Frame insert is multi-step UNO; one undo must remove the whole insert."""
    logo = logo_32_path()
    before = _graphic_count(doc)
    insert_image(ctx, doc, logo, 64, 64, add_to_gallery=False, add_frame=True)
    assert _graphic_count(doc) == before + 1

    um = doc.getUndoManager()
    assert um is not None
    um.undo()
    assert _graphic_count(doc) == before, "single undo should remove framed insert"


@native_test
@with_native_doc("writer")
def test_insert_image_caps_1024_display_size(ctx, doc):
    """1024px at 96 DPI is ~10.7\"; insert must stay at the 135mm longer-edge cap."""
    logo = logo_32_path()
    raw_w, raw_h = px_to_units(1024, 1024)
    assert max(raw_w, raw_h) > GENERATED_IMAGE_MAX_DISPLAY_MM * 100
    before = set(doc.getGraphicObjects().getElementNames())
    insert_image(ctx, doc, logo, 1024, 1024, add_to_gallery=False, add_frame=False)
    names = [n for n in doc.getGraphicObjects().getElementNames() if n not in before]
    assert names, "expected an inserted graphic"
    graphic = doc.getGraphicObjects().getByName(names[0])
    width = int(graphic.getPropertyValue("Width"))
    height = int(graphic.getPropertyValue("Height"))
    # LO can report cap+1 after setSize (13500 set → Width 13501).
    assert max(width, height) <= GENERATED_IMAGE_MAX_DISPLAY_MM * 100 + 2
    assert max(width, height) >= 13000
    assert max(width, height) < min(raw_w, raw_h)


@native_test
@with_native_doc("writer")
def test_image_get_info_reads_hyperlink_url(ctx, doc):
    """draw:a around a graphic is HyperLinkURL. image_get_info must return it."""
    logo = logo_32_path()
    before = set(doc.getGraphicObjects().getElementNames())
    insert_image(ctx, doc, logo, 64, 64, add_to_gallery=False, add_frame=False)
    names = [n for n in doc.getGraphicObjects().getElementNames() if n not in before]
    assert names, "expected an inserted graphic"
    graphic = doc.getGraphicObjects().getByName(names[0])
    bare = TestingFactory.execute_tool(doc, ctx, "image_get_info", {"name": names[0]}, doc_type="writer")
    assert bare.get("status") == "ok", bare
    assert bare.get("hyperlink_url") == ""
    graphic.setPropertyValue("HyperLinkURL", "#ÍNDEX")
    linked = TestingFactory.execute_tool(doc, ctx, "image_get_info", {"name": names[0]}, doc_type="writer")
    assert linked.get("status") == "ok", linked
    assert linked.get("hyperlink_url") == "#ÍNDEX"


@native_test
@with_native_doc("writer")
def test_writer_graphic_object_get_size_uno(ctx, doc):
    """XShape.getSize() on a Writer GraphicObjectShape returns its Size (REPORT37 I2)."""
    logo = logo_32_path()
    before = set(doc.getGraphicObjects().getElementNames())
    insert_image(ctx, doc, logo, 64, 64, add_to_gallery=False, add_frame=False)
    names = [n for n in doc.getGraphicObjects().getElementNames() if n not in before]
    assert names, "expected an inserted graphic"
    graphic = doc.getGraphicObjects().getByName(names[0])
    try:
        size = graphic.getSize()
        assert size.Width > 0
        assert size.Height > 0
    finally:
        # Pooled doc: do not leave the image for later tests.
        graphic.dispose()


@native_test
@with_native_doc("calc")
def test_calc_insert_image_anchors_to_selection_top_left_uno(ctx, doc):
    """Embedded Calc picture insert anchors to selection top-left, moves on row insert, and uses A1 on another sheet."""
    sheet0 = doc.getSheets().getByIndex(0)
    draw_page0 = sheet0.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet0)

    tmp_dir = tempfile.mkdtemp(prefix="wa_calc_img_")
    tmp_png = os.path.join(tmp_dir, "logo.png")
    shutil.copyfile(logo_32_path(), tmp_png)
    inserted_row = False
    added_sheet = False
    try:
        c5_e7 = sheet0.getCellRangeByPosition(2, 4, 4, 6)
        controller.select(c5_e7)
        before = draw_page0.getCount()
        # Hold the returned shape wrapper instead of re-fetching via draw_page.getByIndex;
        # dropping it queues an async URP ~SvxShape release (unoshape.cxx) that can detach
        # a new wrapper and make ScShapeObj::getPropertyValue("Anchor") (shapeuno.cxx) return None.
        shape = insert_image_at_locator(ctx, doc, tmp_png, width_mm=30, height_mm=20)
        assert shape is not None, "sheet0 embedded insert_image_at_locator returned None"
        assert draw_page0.getCount() == before + 1, (
            f"sheet0 draw_page count after insert: expected {before + 1}, got {draw_page0.getCount()}"
        )

        c5 = sheet0.getCellByPosition(2, 4)
        anchor_obj = shape.getPropertyValue("Anchor")
        assert anchor_obj is not None, f"sheet0 embedded shape Anchor is None (name={shape.getName()!r})"
        anchor = anchor_obj.getCellAddress()
        assert (anchor.Column, anchor.Row) == (2, 4), (
            f"sheet0 embedded shape anchor: expected (2, 4), got ({anchor.Column}, {anchor.Row})"
        )
        assert (shape.getPosition().X, shape.getPosition().Y) == (c5.Position.X, c5.Position.Y)
        assert (shape.getSize().Width, shape.getSize().Height) == (3000, 2000)
        assert shape.getPropertyValue("ResizeWithCell") is False
        assert shape.getName().startswith("Picture ")

        sheet0.getRows().insertByIndex(0, 1)
        inserted_row = True
        c6 = sheet0.getCellByPosition(2, 5)
        assert shape.getPosition().Y == c6.Position.Y
        assert (shape.getSize().Width, shape.getSize().Height) == (3000, 2000)

        doc.getSheets().insertNewByName("SecondSheet", 1)
        added_sheet = True
        sheet1 = doc.getSheets().getByIndex(1)
        draw_page1 = sheet1.getDrawPage()
        shape1 = insert_image_at_locator(ctx, doc, tmp_png, width_mm=30, height_mm=20, page_index=1)
        assert shape1 is not None, "SecondSheet embedded insert_image_at_locator returned None"
        assert draw_page1.getCount() == 1, (
            f"SecondSheet draw_page count after insert: expected 1, got {draw_page1.getCount()}"
        )
        anchor1_obj = shape1.getPropertyValue("Anchor")
        assert anchor1_obj is not None, f"SecondSheet embedded shape Anchor is None (name={shape1.getName()!r})"
        anchor1 = anchor1_obj.getCellAddress()
        assert (anchor1.Sheet, anchor1.Column, anchor1.Row) == (1, 0, 0), (
            f"SecondSheet embedded shape anchor: expected (1, 0, 0), got ({anchor1.Sheet}, {anchor1.Column}, {anchor1.Row})"
        )
        assert shape1.getName().startswith("Picture ")
        assert shape1.getName() != shape.getName()
    finally:
        while draw_page0.getCount():
            draw_page0.remove(draw_page0.getByIndex(0))
        if added_sheet:
            doc.getSheets().removeByName("SecondSheet")
        if inserted_row:
            sheet0.getRows().removeByIndex(0, 1)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@native_test
@with_native_doc("calc")
def test_calc_insert_linked_image_is_one_anchored_picture_uno(ctx, doc):
    """Linked Calc insert creates one linked shape at requested size, anchored to the selected cell."""
    import uno

    logo = logo_32_path()
    linked_logo, cleanup_dir = linked_logo_for_test(logo)
    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    c5 = sheet.getCellByPosition(2, 4)
    controller.select(c5)

    before = draw_page.getCount()
    try:
        shape = insert_image_at_locator(ctx, doc, linked_logo, width_mm=30, height_mm=20)
        assert shape is not None, "linked Calc insert_image_at_locator returned None"
        assert draw_page.getCount() == before + 1, (
            f"linked Calc draw_page count after insert: expected {before + 1}, got {draw_page.getCount()}"
        )
        anchor_obj = shape.getPropertyValue("Anchor")
        assert anchor_obj is not None, f"linked Calc shape Anchor is None (name={shape.getName()!r})"
        anchor = anchor_obj.getCellAddress()
        assert (anchor.Column, anchor.Row) == (2, 4), (
            f"linked Calc shape anchor: expected (2, 4), got ({anchor.Column}, {anchor.Row})"
        )
        assert (shape.getSize().Width, shape.getSize().Height) == (3000, 2000)
        expected_url = uno.systemPathToFileUrl(os.path.abspath(linked_logo))
        assert shape.getPropertyValue("Graphic").OriginURL == expected_url
    finally:
        while draw_page.getCount() > before:
            draw_page.remove(draw_page.getByIndex(draw_page.getCount() - 1))
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)


@native_test
@with_native_doc("calc")
def test_calc_insert_image_rtl_right_edge_on_cell_uno(ctx, doc):
    """On an RTL sheet (TableLayout=1), inserted picture's right edge aligns with the cell's right edge."""
    sheet = doc.getSheets().getByIndex(0)
    draw_page = sheet.getDrawPage()
    controller = doc.getCurrentController()
    controller.setActiveSheet(sheet)
    orig_layout = sheet.TableLayout

    tmp_dir = tempfile.mkdtemp(prefix="wa_calc_rtl_")
    tmp_png = os.path.join(tmp_dir, "logo.png")
    shutil.copyfile(logo_32_path(), tmp_png)
    before = draw_page.getCount()
    try:
        sheet.TableLayout = 1
        c5 = sheet.getCellByPosition(2, 4)
        controller.select(c5)
        shape = insert_image_at_locator(ctx, doc, tmp_png, width_mm=30, height_mm=20)
        assert shape is not None, "RTL Calc insert_image_at_locator returned None"
        assert draw_page.getCount() == before + 1, (
            f"RTL Calc draw_page count after insert: expected {before + 1}, got {draw_page.getCount()}"
        )
        pos = shape.getPosition()
        width = shape.getSize().Width
        assert pos.X + width == c5.Position.X + c5.Size.Width, (
            f"RTL right edge mismatch: shape right={pos.X + width}, cell right={c5.Position.X + c5.Size.Width}"
        )
    finally:
        sheet.TableLayout = orig_layout
        while draw_page.getCount() > before:
            draw_page.remove(draw_page.getByIndex(draw_page.getCount() - 1))
        shutil.rmtree(tmp_dir, ignore_errors=True)


@native_test
@with_native_doc("writer", reuse=False)
def test_linked_insert_while_recording_puts_the_caret_back_uno(ctx, doc):
    # .uno:InsertGraphic leaves the new picture selected; with the caret gone the user's next
    # single-change review of the picture could not place the view cursor.
    from plugin.framework.config import get_config, save
    from plugin.writer.images.images import ImageInsert
    from plugin.writer.inline_review import agent_tokens, resolve_change_at_cursor, scan_redline_view
    from tests.writer.doc_builders import find_first, reset_body

    linked_logo, cleanup_dir = linked_logo_for_test(logo_32_path())
    assert _should_link_image_path(linked_logo), "the repo logo must take the linked .uno:InsertGraphic path"
    reset_body(doc, ctx, "Alpha one.", "Beta two.", "Gamma three.")
    controller = doc.getCurrentController()
    controller.getViewCursor().gotoRange(find_first(doc, "Beta").getEnd(), False)
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        res = ImageInsert().execute(
            TestingFactory.create_context(doc=doc, ctx=ctx, env="native"),
            path=linked_logo, target="body", style="Standard", width_mm=10, height_mm=10,
        )
    finally:
        save({"doc.agent_edit_review_mode": prev})
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
    assert res.get("status") == "ok" and res.get("tracked") is True, res
    assert not controller.getSelection().supportsService("com.sun.star.text.TextGraphicObject")

    (token,) = agent_tokens(scan_redline_view(doc))
    ok, msg = resolve_change_at_cursor(doc, ctx, False, token=token)
    assert ok, msg
    assert _graphic_count(doc) == 0


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_images_get_unique_names_and_unnamed_are_usable_uno(ctx, doc):
    """Inserted slide pictures get unique names; pre-existing unnamed ones remain usable."""
    from plugin.writer.images.images import ImageDelete, ImageInsert, ImageList, ImageReplace, ImageSetProperties

    logo = logo_32_path()
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="impress")

    ins1 = ImageInsert().execute(tctx, path=logo, width_mm=20, height_mm=20, target="body", style="Standard")
    ins2 = ImageInsert().execute(tctx, path=logo, width_mm=20, height_mm=20, target="body", style="Standard")
    assert ins1.get("status") == "ok" and ins1.get("image_name"), ins1
    assert ins2.get("status") == "ok" and ins2.get("image_name"), ins2
    name1, name2 = ins1["image_name"], ins2["image_name"]
    assert name1 != name2

    page = doc.getDrawPages().getByIndex(0)
    preexisting = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    page.add(preexisting)
    assert preexisting.getName() == ""

    listed = ImageList().execute(tctx)
    assert listed.get("status") == "ok", listed
    names = [img["name"] for img in listed["images"]]
    assert len(names) == 3
    assert all(names) and len(set(names)) == 3, names
    assert name1 in names and name2 in names
    pre_name = next(n for n in names if n not in (name1, name2))
    # image_list stores the name it reports, so the name keeps pointing at this picture.
    assert preexisting.getName() == pre_name

    set_res = ImageSetProperties().execute(tctx, name=name1, width_mm=30)
    assert set_res.get("status") == "ok", set_res
    rep_res = ImageReplace().execute(tctx, name=name2, path=logo, width_mm=25)
    assert rep_res.get("status") == "ok", rep_res
    pre_set = ImageSetProperties().execute(tctx, name=pre_name, width_mm=15)
    assert pre_set.get("status") == "ok", pre_set

    # Delete the unnamed picture before the named ones to confirm it works directly.
    del_pre = ImageDelete().execute(tctx, name=pre_name)
    assert del_pre.get("status") == "ok", del_pre
    del1 = ImageDelete().execute(tctx, name=name1)
    assert del1.get("status") == "ok", del1
    del2 = ImageDelete().execute(tctx, name=name2)
    assert del2.get("status") == "ok", del2
    assert ImageList().execute(tctx)["count"] == 0


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_delete_first_two_unnamed_keeps_third_uno(ctx, doc):
    """Deleting two unnamed pictures from one listing keeps the third picture's listed name."""
    from plugin.writer.images.images import ImageDelete, ImageList

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="impress")
    page = doc.getDrawPages().getByIndex(0)
    for title in ("A", "B", "C"):
        pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
        page.add(pic)
        pic.setPropertyValue("Title", title)

    listed = ImageList().execute(tctx)["images"]
    names = [img["name"] for img in listed]
    assert len(names) == 3 and all(names) and len(set(names)) == 3, listed
    assert ImageDelete().execute(tctx, name=names[0]).get("status") == "ok"
    assert ImageDelete().execute(tctx, name=names[1]).get("status") == "ok"

    remaining = ImageList().execute(tctx)["images"]
    assert [(img["name"], img["title"]) for img in remaining] == [(names[2], "C")]


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_insert_does_not_collide_with_unnamed_and_adds_one_undo_step_uno(ctx, doc):
    """A listed name never collides with an inserted picture's name, and embedded insert adds one undo step."""
    from plugin.writer.images.images import ImageDelete, ImageInsert, ImageList

    logo = logo_32_path()
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="impress")
    pages = doc.getDrawPages()
    pages.insertNewByIndex(0)
    old = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    pages.getByIndex(1).add(old)
    old.setPropertyValue("Title", "OLD")

    listed_before = ImageList().execute(tctx)["images"]
    old_name = listed_before[0]["name"]
    assert old_name == "Picture 1", listed_before
    assert old.getName() == old_name

    um = doc.getUndoManager()
    undo_before = list(um.getAllUndoActionTitles())
    ins = ImageInsert().execute(tctx, path=logo, page=0, width_mm=20, height_mm=20, target="body", style="Standard")
    assert ins.get("status") == "ok", ins
    assert ins["image_name"] != old_name, ins
    assert len(um.getAllUndoActionTitles()) == len(undo_before) + 1

    assert ImageDelete().execute(tctx, name=old_name).get("status") == "ok"
    remaining = ImageList().execute(tctx)["images"]
    assert [img["name"] for img in remaining] == [ins["image_name"]]
    assert all(img["title"] != "OLD" for img in remaining)


def _unnamed_pictures(doc, page, titles):
    pics = []
    for title in titles:
        pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
        page.add(pic)
        pic.setPropertyValue("Title", title)
        pics.append(pic)
    return pics


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_listed_names_survive_shape_and_slide_edits_uno(ctx, doc):
    """A name from image_list still means the same picture after shape_delete, z-order and slide changes."""
    from plugin.draw.shapes import DeleteShape, UpsertShape
    from plugin.writer.images.images import ImageList

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="impress")
    pages = doc.getDrawPages()
    page = pages.getByIndex(0)
    while page.getCount():
        page.remove(page.getByIndex(0))
    _unnamed_pictures(doc, page, "ABC")

    um = doc.getUndoManager()
    undo_before = list(um.getAllUndoActionTitles())
    doc.setModified(False)
    listed = {img["title"]: img["name"] for img in ImageList().execute(tctx)["images"]}
    assert len(set(listed.values())) == 3 and all(listed.values()), listed
    assert not doc.isModified()
    assert list(um.getAllUndoActionTitles()) == undo_before

    assert UpsertShape().execute(tctx, action="edit", page=0, index=1, z="front")["status"] == "ok"
    assert DeleteShape().execute(tctx, page=0, index=0)["status"] == "ok"
    pages.insertNewByIndex(0)
    _unnamed_pictures(doc, pages.getByIndex(1), "D")
    after = {img["title"]: img["name"] for img in ImageList().execute(tctx)["images"]}
    assert (after["B"], after["C"]) == (listed["B"], listed["C"]), (listed, after)


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_picture_names_skip_other_shapes_uno(ctx, doc):
    """Listed and inserted picture names never repeat the Name of another shape, grouped or not."""
    from plugin.draw.shapes import GroupShapes
    from plugin.writer.images.images import ImageInsert, ImageList

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="impress")
    page = doc.getDrawPages().getByIndex(0)
    while page.getCount():
        page.remove(page.getByIndex(0))
    for name in ("Picture 1", "Other", "Picture 2"):
        rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
        page.add(rect)
        rect.setName(name)
    assert GroupShapes().execute(tctx, page=0, indices=[0, 1])["status"] == "ok"
    _unnamed_pictures(doc, page, "A")

    assert [img["name"] for img in ImageList().execute(tctx)["images"]] == ["Picture 3"]
    ins = ImageInsert().execute(tctx, path=logo_32_path(), page=0, width_mm=20, height_mm=20, target="body", style="Standard")
    assert ins.get("image_name") == "Picture 4", ins


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_refused_insert_leaves_names_alone_uno(ctx, doc):
    """image_insert with a missing page changes nothing on the existing pictures."""
    from plugin.writer.images.images import ImageInsert

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="impress")
    (pic,) = _unnamed_pictures(doc, doc.getDrawPages().getByIndex(0), "A")
    res = ImageInsert().execute(tctx, path=logo_32_path(), page=999, width_mm=20, height_mm=20, target="body", style="Standard")
    assert res.get("code") == "INVALID_PARAM", res
    assert pic.getName() == ""
