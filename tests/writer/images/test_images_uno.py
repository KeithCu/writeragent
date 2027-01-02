# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests: ImageList preserves the view cursor position."""

from __future__ import annotations

import os
import tempfile
from unittest.mock import patch

import uno

from plugin.doc.compound_undo import undo_titles
from plugin.doc.text_helpers import clone_text_range, iter_elements, paragraph_cursor
from plugin.framework.i18n import _ as tr
from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    logo_32_path,
    pinned_writer_tool_context,
    TestingFactory,
    with_native_doc,
    writer_services_tool_context,
)
from plugin.writer.images.image_tools import insert_image_at_locator
from plugin.writer.images.images import ImageDelete, ImageGetInfo, ImageInsert, ImageList, ImageSetProperties
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING, _scan_region_content
from plugin.draw.shapes import DeleteShape
from tests.writer.doc_builders import accept_all_changes, list_redline_types, list_redlines, reject_all_changes
from tests.writer.docx_objects_fixture import build_docx_objects_doc
from com.sun.star.awt import Size
from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.HoriOrientation import CENTER, RIGHT
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER


# com.sun.star.style.ParagraphAdjust.RIGHT; the ParaAdjust property reads back as this short.
PARA_RIGHT = 1


@native_test
@with_native_doc("writer")
def test_image_list_preserves_view_cursor(ctx, doc):
    logo = logo_32_path()

    text = doc.getText()
    text.setString("")
    cursor = text.createTextCursor()
    text.insertString(cursor, "First paragraph\n", False)
    text.insertString(cursor, "Second paragraph to park on\n", False)
    text.insertString(cursor, "Third paragraph\n", False)

    # Insert two graphics
    g1 = insert_image_at_locator(ctx, doc, logo, width_mm=15, height_mm=15)
    g2 = insert_image_at_locator(ctx, doc, logo, width_mm=15, height_mm=15)
    assert g1 is not None and g2 is not None

    # Park view cursor on the second paragraph
    search = doc.createSearchDescriptor()
    search.setSearchString("Second paragraph to park on")
    found = doc.findFirst(search)
    assert found is not None

    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(found.getStart(), False)
    saved_pos = clone_text_range(vc)

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ImageList().execute(tctx)
    assert res.get("status") == "ok"
    assert len(res.get("images", [])) >= 2

    # View cursor must remain on the parked paragraph
    assert text.compareRegionStarts(vc.getStart(), saved_pos.getStart()) == 0
    doc_svc = tctx.services.document
    para_ranges = doc_svc.get_paragraph_ranges(doc)
    p_idx_vc = doc_svc.find_paragraph_for_range(vc, para_ranges, text)
    p_idx_saved = doc_svc.find_paragraph_for_range(saved_pos, para_ranges, text)
    assert p_idx_vc == p_idx_saved


@native_test
@with_native_doc("writer", reuse=False)
def test_docx_rotated_pictures_listed_and_deleted_uno(ctx, doc):
    reloaded, docx_path = build_docx_objects_doc(ctx, doc)
    try:
        tctx = TestingFactory.create_context(doc=reloaded, ctx=ctx, env="native")
        listed = ImageList().execute(tctx)
        assert listed.get("status") == "ok", listed
        imgs = listed["images"]

        img11 = [i for i in imgs if i["name"] == "Image 11"]
        assert len(img11) == 1, imgs
        assert isinstance(img11[0].get("shape_index"), int), img11[0]

        img1s = [i for i in imgs if i["name"] == "Image 1"]
        assert len(img1s) == 2, imgs
        assert all(isinstance(i.get("shape_index"), int) for i in img1s), img1s

        info = ImageGetInfo().execute(tctx, name="Image 11")
        assert info.get("status") == "ok", info

        ambig = ImageDelete().execute(tctx, name="Image 1")
        assert ambig.get("status") == "error", ambig
        assert ambig.get("code") == "AMBIGUOUS_NAME", ambig
        assert "shape_delete" in ambig.get("message", ""), ambig

        dp = reloaded.getDrawPage()
        # Bind each shape once (docs/framework/uno-test-lifecycle.md): a late release of a dropped
        # proxy can detach the next one, and a detached shape reports no GraphicObjectShape service.
        shapes = [dp.getByIndex(i) for i in range(dp.getCount())]
        assert [s.getName() for s in shapes].count("Image 1") == 2
        assert reloaded.getGraphicObjects().hasByName("Image 1")

        refused = ImageDelete().execute(tctx, name="Image 11")
        assert refused.get("status") == "error", refused
        assert refused.get("code") == "IMAGE_DELETE_NOT_TRACKABLE", refused
        # Fetch again: this checks the page after the refused delete.
        shapes = [dp.getByIndex(i) for i in range(dp.getCount())]
        assert "Image 11" in [s.getName() for s in shapes]

        reloaded.setPropertyValue("RecordChanges", False)
        del11 = ImageDelete().execute(tctx, name="Image 11")
        assert del11.get("status") == "ok", del11
        shapes = [dp.getByIndex(i) for i in range(dp.getCount())]
        assert "Image 11" not in [s.getName() for s in shapes]

        # Draw-page index of the GraphicObjectShape "Image 1" (not the FrameShape fly).
        draw_img1_idx = next(
            i
            for i, s in enumerate(shapes)
            if s.getName() == "Image 1" and s.supportsService("com.sun.star.drawing.GraphicObjectShape")
        )
        del_shape = DeleteShape().execute(tctx, index=draw_img1_idx)
        assert del_shape.get("status") == "ok", del_shape
        assert reloaded.getGraphicObjects().hasByName("Image 1")
        shapes = [dp.getByIndex(i) for i in range(dp.getCount())]
        assert not any(
            s.getName() == "Image 1" and s.supportsService("com.sun.star.drawing.GraphicObjectShape") for s in shapes
        )
    finally:
        TestingFactory.close_doc(reloaded)
        if os.path.exists(docx_path):
            os.unlink(docx_path)


def _verify_recorded_insert(doc, ctx, insert_fn, text_obj, *, undo_redo=False):
    """Run *insert_fn* while recording, verify 1 Insert redline, Reject, Accept, and optional Undo/Redo."""
    expected_text = text_obj.getString()
    before_graphics = doc.getGraphicObjects().getCount()
    assert insert_fn() is not None
    assert list_redline_types(doc) == ["Insert"]
    assert "x" not in text_obj.getString()

    if undo_redo:
        um = doc.getUndoManager()
        um.undo()
        assert doc.getRedlines().getCount() == 0
        assert text_obj.getString() == expected_text
        um.redo()
        assert list_redline_types(doc) == ["Insert"]

    reject_all_changes(doc, ctx)
    assert doc.getRedlines().getCount() == 0
    assert text_obj.getString() == expected_text
    assert doc.getGraphicObjects().getCount() == before_graphics

    assert insert_fn() is not None
    assert list_redline_types(doc) == ["Insert"]
    accept_all_changes(doc, ctx)
    assert doc.getRedlines().getCount() == 0
    assert doc.getGraphicObjects().getCount() == before_graphics + 1
    assert "x" not in text_obj.getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_image_insert_and_delete_tracked_uno(ctx, doc):
    """Embedded image_insert records an Insert redline (Reject removes, Accept keeps, Undo/Redo exact); Record mode tags comments."""
    import shutil
    import tempfile
    from plugin.framework.config import get_config, save

    logo = logo_32_path()
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_logo = os.path.join(tmpdir, "logo.png")
        shutil.copyfile(logo, tmp_logo)
        tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
        text = doc.getText()

        # Body middle, empty paragraph, header, and table cell while recording

        text.setString("")
        setup_cur = text.createTextCursor()
        text.insertString(setup_cur, "BeforeAfter", False)
        text.insertControlCharacter(setup_cur, PARAGRAPH_BREAK, False)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getEnd(), tbl, False)
        tbl.setName("CellImgTbl")
        cell = tbl.getCellByName("A1")
        doc.setPropertyValue("RecordChanges", True)
        try:
            def _ins_mid():
                cur = text.createTextCursor()
                cur.gotoStart(False)
                cur.goRight(6, False)
                return insert_image_at_locator(ctx, doc, tmp_logo, width_mm=10, height_mm=10, text_cursor=cur)

            _verify_recorded_insert(doc, ctx, _ins_mid, text, undo_redo=True)

            def _ins_empty():
                cur_empty = text.createTextCursor()
                cur_empty.gotoStart(False)
                cur_empty.goRight(len("BeforeAfter") + 1, False)
                return insert_image_at_locator(ctx, doc, tmp_logo, width_mm=10, height_mm=10, text_cursor=cur_empty)

            _verify_recorded_insert(doc, ctx, _ins_empty, text, undo_redo=True)

            # Header insert
            hdr_text = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")

            def _ins_hdr():
                res_hdr = ImageInsert().execute(
                    tctx, path=tmp_logo, target="header", style="Standard", auto_height=True, width_mm=10, height_mm=10
                )
                assert res_hdr["status"] == "ok", res_hdr
                return res_hdr["image_name"]

            res_hdr0 = ImageInsert().execute(
                tctx, path=tmp_logo, target="header", style="Standard", auto_height=True, width_mm=10, height_mm=10
            )
            assert res_hdr0["status"] == "ok", res_hdr0
            assert res_hdr0["pending_review"] is True
            assert "review_mode" not in res_hdr0
            assert res_hdr0.get("style_unreviewed") is True
            assert list_redline_types(doc) == ["Insert"]
            header_obj = hdr_text.getPropertyValue("HeaderText")
            assert "x" not in header_obj.getString()
            reject_all_changes(doc, ctx)
            assert header_obj.getString() == ""
            assert doc.getGraphicObjects().getCount() == 2

            _verify_recorded_insert(doc, ctx, _ins_hdr, header_obj)

            # Cell insert (via view cursor, matching ImageInsert at cursor)
            def _ins_cell():
                doc.getCurrentController().getViewCursor().gotoRange(cell.getEnd(), False)
                return insert_image_at_locator(ctx, doc, tmp_logo, width_mm=10, height_mm=10)

            _verify_recorded_insert(doc, ctx, _ins_cell, cell)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        # Record mode: image_insert and image_delete carry wa-review: comments
        prev = get_config("doc.agent_edit_review_mode")
        save({"doc.agent_edit_review_mode": "record"})
        try:
            res_ins = ImageInsert().execute(
                tctx, path=tmp_logo, target="body", style="Standard", auto_height=True, width_mm=10, height_mm=10
            )
            assert res_ins["status"] == "ok" and res_ins.get("pending_review") is True
            comments = [rl["RedlineComment"] for rl in list_redlines(doc)]
            assert any("wa-review:" in c for c in comments), comments
            accept_all_changes(doc, ctx)

            res_del = ImageDelete().execute(tctx, name=res_ins["image_name"])
            assert res_del["status"] == "ok" and res_del.get("tracked") is True
            comments_del = [rl["RedlineComment"] for rl in list_redlines(doc)]
            assert any("wa-review:" in c for c in comments_del), comments_del
            accept_all_changes(doc, ctx)
        finally:
            save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer")
def test_insert_frame_while_recording_accept_and_reject_uno(ctx, doc):
    from plugin.writer.images.image_tools import insert_image

    logo = logo_32_path()
    doc.setPropertyValue("RecordChanges", True)
    try:
        insert_image(ctx, doc, logo, width_px=64, height_px=64, title="Cap", description="", add_frame=True)
        assert doc.getTextFrames().getCount() == 1
        assert doc.getGraphicObjects().getCount() == 1
        reject_all_changes(doc, ctx)
        assert doc.getTextFrames().getCount() == 0
        assert doc.getGraphicObjects().getCount() == 0

        insert_image(ctx, doc, logo, width_px=64, height_px=64, title="Cap", description="", add_frame=True)
        accept_all_changes(doc, ctx)
        assert doc.getTextFrames().getCount() == 1
        assert doc.getGraphicObjects().getCount() == 1
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_image_insert_uses_pinned_selection_uno(ctx, doc):
    from unittest.mock import patch
    from plugin.doc.text_helpers import selection_cursor_snapshot
    from plugin.framework.tool import SelectionPin

    text = doc.getText()
    controller = doc.getCurrentController()
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    for linked in (False, True):
        text.setString("First paragraph\nSecond paragraph")
        first_end = text.createTextCursor()
        first_end.gotoStart(False)
        first_end.gotoEndOfParagraph(False)
        controller.select(first_end)
        tctx.selection_pin = SelectionPin(selection_cursor_snapshot(doc), doc=doc)

        # Move the live caret to the end of the second paragraph; image_insert must
        # still land at the pinned selection in the first paragraph.
        controller.getViewCursor().gotoEnd(False)

        with patch("plugin.writer.images.image_tools._should_link_image_path", return_value=linked):
            res = ImageInsert().execute(
                tctx, path=logo_32_path(), target="body", style="Standard", auto_height=True, width_mm=10, height_mm=10
            )
        assert res["status"] == "ok", res
        graphic = doc.getGraphicObjects().getByName(res["image_name"])
        anchor = graphic.getAnchor()
        para = text.createTextCursorByRange(anchor.getStart())
        para.gotoStartOfParagraph(False)
        para.gotoEndOfParagraph(True)
        assert "First paragraph" in para.getString()


@native_test
@with_native_doc("writer")
def test_image_generate_uses_pinned_selection_after_slow_generate_uno(ctx, doc):
    from unittest.mock import patch
    from plugin.writer.images.images import ImageGenerate

    text = doc.getText()
    text.setString("First paragraph\nSecond paragraph")
    first_end = text.createTextCursor()
    first_end.gotoStart(False)
    first_end.gotoEndOfParagraph(False)
    controller = doc.getCurrentController()
    controller.select(first_end)

    def _slow_generate(*args, **kwargs):
        # Simulate user moving the caret while image generation is in flight.
        controller.getViewCursor().gotoEnd(False)
        return ([logo_32_path()], None)

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with (
        patch("plugin.writer.images.images.ImageService") as svc_cls,
        patch("plugin.writer.images.images.unlink_temp_paths"),
        patch("plugin.writer.images.images.get_config", side_effect=lambda k: 60 if k == "request_timeout" else (512 if k == "image_base_size" else ("square" if k == "image_default_aspect" else False))),
        patch("plugin.writer.images.images.get_image_model", return_value=""),
    ):
        svc_cls.return_value.generate_image.side_effect = _slow_generate
        res = ImageGenerate().execute(tctx, prompt="test diagram")

    assert res["status"] == "ok", res
    assert doc.getGraphicObjects().getCount() == 1
    graphic = doc.getGraphicObjects().getByIndex(0)
    anchor = graphic.getAnchor()
    para = text.createTextCursorByRange(anchor.getStart())
    para.gotoStartOfParagraph(False)
    para.gotoEndOfParagraph(True)
    assert "First paragraph" in para.getString()


@native_test
@with_native_doc("writer")
def test_image_generate_edits_selected_graphic_uno(ctx, doc):
    from unittest.mock import patch
    from plugin.writer.images.images import ImageGenerate

    insert_image_at_locator(ctx, doc, logo_32_path(), width_mm=15, height_mm=15)
    assert doc.getGraphicObjects().getCount() == 1
    graphic = doc.getGraphicObjects().getByIndex(0)
    doc.getCurrentController().select(graphic)

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with (
        patch("plugin.writer.images.images.ImageService") as svc_cls,
        patch("plugin.writer.images.images.unlink_temp_paths"),
    ):
        svc_cls.return_value.generate_image.return_value = ([logo_32_path()], None)
        res = ImageGenerate().execute(tctx, prompt="make it blue")

    assert res["status"] == "ok", res
    assert doc.getGraphicObjects().getCount() == 1


@native_test
@with_native_doc("writer")
def test_image_insert_with_graphic_selected_uno(ctx, doc):
    from unittest.mock import patch

    insert_image_at_locator(ctx, doc, logo_32_path(), width_mm=15, height_mm=15)
    graphic = doc.getGraphicObjects().getByIndex(0)
    doc.getCurrentController().select(graphic)

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with patch("plugin.writer.images.image_tools._should_link_image_path", return_value=False):
        res = ImageInsert().execute(
            tctx, path=logo_32_path(), target="body", style="Standard", auto_height=True, width_mm=10, height_mm=10
        )
    assert res["status"] == "ok", res
    assert doc.getGraphicObjects().getCount() == 2


@native_test
@with_native_doc("writer")
def test_image_insert_linked_with_text_selected_preserves_text_uno(ctx, doc):
    from unittest.mock import patch

    text = doc.getText()
    text.setString("keep me")
    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEnd(True)
    doc.getCurrentController().select(sel)

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with patch("plugin.writer.images.image_tools._should_link_image_path", return_value=True):
        res = ImageInsert().execute(
            tctx, path=logo_32_path(), target="body", style="Standard", auto_height=True, width_mm=10, height_mm=10
        )
    assert res["status"] == "ok", res
    assert doc.getGraphicObjects().getCount() == 1
    assert "keep me" in text.getString()


@native_test
@with_native_doc("writer")
def test_image_generate_frame_uses_pinned_selection_uno(ctx, doc):
    from unittest.mock import patch
    from plugin.writer.images.images import ImageGenerate

    text = doc.getText()
    text.setString("First paragraph\nSecond paragraph")
    first_end = text.createTextCursor()
    first_end.gotoStart(False)
    first_end.gotoEndOfParagraph(False)
    controller = doc.getCurrentController()
    controller.select(first_end)

    tctx = pinned_writer_tool_context(doc, ctx)

    def _slow_generate(*args, **kwargs):
        controller.getViewCursor().gotoEnd(False)
        return ([logo_32_path()], None)

    def _cfg(key):
        if key == "request_timeout":
            return 60
        if key == "image_base_size":
            return 512
        if key == "image_default_aspect":
            return "square"
        if key == "image_insert_frame":
            return True
        return False

    with (
        patch("plugin.writer.images.images.ImageService") as svc_cls,
        patch("plugin.writer.images.images.unlink_temp_paths"),
        patch("plugin.writer.images.images.get_config", side_effect=_cfg),
        patch("plugin.writer.images.images.get_image_model", return_value=""),
    ):
        svc_cls.return_value.generate_image.side_effect = _slow_generate
        res = ImageGenerate().execute(tctx, prompt="framed diagram")

    assert res["status"] == "ok", res
    assert doc.getTextFrames().getCount() == 1
    frame = doc.getTextFrames().getByIndex(0)
    anchor = frame.getAnchor()
    para = text.createTextCursorByRange(anchor.getStart())
    para.gotoStartOfParagraph(False)
    para.gotoEndOfParagraph(True)
    assert "First paragraph" in para.getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_image_insert_header_keeps_undo_history_unless_it_turns_the_header_on_uno(ctx, doc):
    """A header already on with auto height takes no page-style write: earlier edits stay undoable and
    one Undo removes the picture. Turning the header on empties the undo stack, and the result says so."""
    import shutil
    import tempfile
    from plugin.framework.config import get_config, save

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    um = doc.getUndoManager()
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_logo = os.path.join(tmpdir, "logo.png")
            shutil.copyfile(logo_32_path(), tmp_logo)
            style.setPropertyValue("HeaderIsOn", True)
            style.setPropertyValue("HeaderIsDynamicHeight", True)
            style.setPropertyValue("HeaderDynamicSpacing", True)
            um.clear()
            for word in ("one", "two", "three"):
                text.insertString(text.getEnd(), " " + word, False)
            user_steps = len(um.getAllUndoActionTitles())

            res = ImageInsert().execute(
                tctx, path=tmp_logo, target="header", style="Standard", auto_height=True, width_mm=10, height_mm=10
            )
            assert res["status"] == "ok", res
            assert "warning" not in res, res
            assert len(um.getAllUndoActionTitles()) == user_steps + 1
            assert doc.getGraphicObjects().getCount() == 1

            um.undo()
            assert doc.getGraphicObjects().getCount() == 0
            assert len(um.getAllUndoActionTitles()) == user_steps

            style.setPropertyValue("HeaderIsOn", False)
            res_on = ImageInsert().execute(
                tctx, path=tmp_logo, target="header", style="Standard", auto_height=True, width_mm=10, height_mm=10
            )
            assert res_on["status"] == "ok", res_on
            assert res_on.get("warning"), res_on
            # What the warning describes: the page-style write emptied the whole stack.
            assert um.getAllUndoActionTitles() == ()
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_image_insert_header_failure_warns_when_undo_was_cleared_uno(ctx, doc):
    """A failed header image_insert warns when turning the header on already cleared earlier undo history,
    and does not warn when no page-style write ran. A failed insert turns a header that was off back off."""
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", False)
    text.insertString(text.getEnd(), "earlier edit", False)
    assert undo_titles(doc), "body edit should populate the undo stack"

    with patch(
        "plugin.writer.images.image_tools._insert_embedded_at_writer_cursor",
        side_effect=RuntimeError("boom"),
    ):
        res_cleared = ImageInsert().execute_safe(
            tctx,
            path=logo_32_path(),
            target="header",
            style="Standard",
            auto_height=True,
            width_mm=10,
            height_mm=10,
        )
        assert res_cleared["status"] == "error", res_cleared
        assert res_cleared.get("code") == "ROLLBACK_FAILED", res_cleared
        assert "boom" in res_cleared.get("message", ""), res_cleared
        assert undo_titles(doc) == ()
        assert res_cleared.get("warning") == tr(PAGE_STYLE_UNDO_CLEARED_WARNING), res_cleared
        # A failed insert turns a header that was off back off.
        assert style.getPropertyValue("HeaderIsOn") is False

        # Header and auto height on: a second failure makes no page-style write.
        style.setPropertyValue("HeaderIsOn", True)
        style.setPropertyValue("HeaderIsDynamicHeight", True)
        style.setPropertyValue("HeaderDynamicSpacing", True)
        text.insertString(text.getEnd(), " second edit", False)
        before_second = undo_titles(doc)
        assert before_second
        res_kept = ImageInsert().execute_safe(
            tctx,
            path=logo_32_path(),
            target="header",
            style="Standard",
            auto_height=True,
            width_mm=10,
            height_mm=10,
        )
        assert res_kept["status"] == "error", res_kept
        assert "boom" in res_kept.get("message", ""), res_kept
        assert undo_titles(doc) == before_second
        assert "warning" not in res_kept, res_kept
        assert style.getPropertyValue("HeaderIsOn") is True


def _header_images(doc, style):
    if not style.getPropertyValue("HeaderIsOn"):
        return []
    return list(_scan_region_content(doc, style.getPropertyValue("HeaderText")).get("images") or [])


@native_test
@with_native_doc("writer", reuse=False)
def test_image_insert_header_omitted_style_follows_pages_in_use_uno(ctx, doc):
    """Omitted header image_insert follows pages in use, same as the page tools."""
    from plugin.app import get_tools

    styles = doc.getStyleFamilies().getByName("PageStyles")
    tctx = writer_services_tool_context(doc, ctx)
    tools = get_tools()
    logo = logo_32_path()

    def insert_header():
        return tools.execute(
            "image_insert",
            tctx,
            path=logo,
            target="header",
            width_mm=10,
            height_mm=10,
        )

    text = doc.getText()
    text.setString("Body")
    wrote = insert_header()
    assert wrote["status"] == "ok", wrote
    assert wrote["style_name"] == "Standard", wrote
    assert _header_images(doc, styles.getByName("Standard"))

    # The only paragraph starts on its own page style, so Standard lays out no page.
    text.setString("Only")
    text.createTextCursor().setPropertyValue("PageDescName", "First Page")
    assert not styles.getByName("Standard").isInUse()
    assert styles.getByName("First Page").isInUse()
    styles.getByName("Standard").setPropertyValue("HeaderIsOn", False)
    wrote = insert_header()
    assert wrote["status"] == "ok", wrote
    assert wrote["style_name"] == "First Page", wrote
    assert _header_images(doc, styles.getByName("First Page"))
    assert not _header_images(doc, styles.getByName("Standard"))


@native_test
@with_native_doc("writer")
def test_image_in_table_cell_found_in_body_selection_and_listed_at_table_index_uno(ctx, doc):
    """An image anchored inside a table cell belongs to the enclosing body selection and gets the table's slot index."""
    from plugin.doc.visual_helpers import graphic_objects_in_selection

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Before table", False)
    text.insertControlCharacter(cur, 0, False)

    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cur, table, False)

    cur.gotoEnd(False)
    text.insertString(cur, "After table", False)

    cell = table.getCellByName("A1")
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(cell.getStart(), False)

    inserted = insert_image_at_locator(ctx, doc, logo_32_path(), width_mm=10, height_mm=10)
    assert inserted is not None
    img_name = inserted.getName()

    span = text.createTextCursor()
    span.gotoStart(False)
    span.gotoEnd(True)
    doc.getCurrentController().select(span)
    selected = graphic_objects_in_selection(doc)
    assert [name for name, _gfx in selected] == [img_name], selected

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    listed = ImageList().execute(tctx)
    assert listed["status"] == "ok", listed
    matches = [entry for entry in listed["images"] if entry["name"] == img_name]
    assert len(matches) == 1, listed
    assert matches[0]["paragraph_index"] == 1, matches[0]


def _inline_picture(ctx, doc, host, position, name):
    """Insert a 10 mm ``AS_CHARACTER`` picture into *host* at *position*."""
    provider = ctx.getServiceManager().createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
    url = uno.systemPathToFileUrl(logo_32_path())
    picture = doc.createInstance("com.sun.star.text.TextGraphicObject")
    picture.setPropertyValue("Graphic", provider.queryGraphic((create_property_value("URL", url),)))
    picture.setPropertyValue("AnchorType", AS_CHARACTER)
    picture.setPropertyValue("Width", 1000)
    picture.setPropertyValue("Height", 1000)
    host.insertTextContent(position, picture, False)
    picture.setName(name)
    return picture


def _paragraph_adjust(picture):
    anchor = picture.getAnchor()
    return paragraph_cursor(anchor.getText(), anchor).getPropertyValue("ParaAdjust")


@native_test
@with_native_doc("writer", reuse=False)
def test_hori_orient_aligns_paragraph_of_lone_inline_picture_uno(ctx, doc):
    """A lone inline picture in the body, a header and a table cell moves with its paragraph's alignment."""
    text = doc.getText()
    text.setString("")
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(text.getEnd(), table, False)

    hosts = {
        "body": text,
        "header": style.getPropertyValue("HeaderText"),
        "cell": table.getCellByName("A1"),
    }
    pictures = {where: _inline_picture(ctx, doc, host, host.getEnd(), where) for where, host in hosts.items()}

    um = doc.getUndoManager()
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    for where, picture in pictures.items():
        res = ImageSetProperties().execute(tctx, name=where, hori_orient="right")
        assert res["status"] == "ok", res
        assert res["updated"] == ["paragraph_alignment"], res
        assert "aligned right" in res["message"], res
        assert _paragraph_adjust(picture) == PARA_RIGHT, where
        um.undo()
        assert _paragraph_adjust(doc.getGraphicObjects().getByName(where)) != PARA_RIGHT, where
        um.redo()

    fd, path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    reloaded = None
    try:
        url = uno.systemPathToFileUrl(path)
        doc.storeToURL(url, (create_property_value("FilterName", "MS Word 2007 XML"),))
        desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        reloaded = desktop.loadComponentFromURL(url, "_blank", 0, (create_property_value("Hidden", True),))
        saved = reloaded.getGraphicObjects()
        adjusts = [_paragraph_adjust(saved.getByName(n)) for n in saved.getElementNames()]
        # LibreOffice 26.2 and later import Word's right alignment as ParagraphAdjust END (6),
        # which is right in these left-to-right paragraphs.
        assert len(adjusts) == 3 and set(adjusts) <= {PARA_RIGHT, 6}, adjusts
    finally:
        if reloaded is not None:
            TestingFactory.close_doc(reloaded)
        os.unlink(path)


@native_test
@with_native_doc("writer", reuse=False)
def test_hori_orient_refuses_inline_picture_between_words_uno(ctx, doc):
    text = doc.getText()
    text.setString("before after")
    cursor = text.createTextCursor()
    cursor.goRight(7, False)
    picture = _inline_picture(ctx, doc, text, cursor, "between")

    um = doc.getUndoManager()
    um.clear()
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ImageSetProperties().execute(tctx, name="between", hori_orient="right", title="Logo")
    assert res["status"] == "error", res
    assert res["code"] == "OBJECT_IN_TEXT_LINE", res
    assert picture.getPropertyValue("Title") == ""
    assert _paragraph_adjust(picture) != PARA_RIGHT
    assert not um.isUndoPossible()

    # Changing the anchor in the same call floats the picture, so HoriOrient applies to it.
    res = ImageSetProperties().execute(tctx, name="between", hori_orient="right", anchor_type=0)
    assert res["status"] == "ok", res
    assert res["updated"] == ["anchor_type", "hori_orient"], res
    assert picture.getPropertyValue("HoriOrient") == RIGHT

    # A floating picture keeps the plain property write.
    res = ImageSetProperties().execute(tctx, name="between", hori_orient="center")
    assert res["updated"] == ["hori_orient"], res
    assert picture.getPropertyValue("HoriOrient") == CENTER


@native_test
@with_native_doc("writer", reuse=False)
def test_hori_orient_counts_only_what_stands_in_the_line_uno(ctx, doc):
    """Content controls are looked into; at-character floats and spaces do not share the line."""
    text = doc.getText()
    text.setString("")
    for _idx in range(3):
        text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)

    def paragraph(index):
        return list(iter_elements(text.createEnumeration()))[index]

    def wrap_in_control(index):
        cursor = text.createTextCursorByRange(paragraph(index).getStart())
        cursor.gotoEndOfParagraph(True)
        control = doc.createInstance("com.sun.star.text.ContentControl")
        control.setPropertyValue("Picture", True)
        text.insertTextContent(cursor, control, True)

    _inline_picture(ctx, doc, text, paragraph(0).getEnd(), "wrapped")
    wrap_in_control(0)
    _inline_picture(ctx, doc, text, paragraph(1).getEnd(), "in_control")
    wrap_in_control(1)
    _inline_picture(ctx, doc, text, paragraph(1).getEnd(), "beside_control")
    _inline_picture(ctx, doc, text, paragraph(2).getEnd(), "beside_float")
    floating = _inline_picture(ctx, doc, text, paragraph(2).getStart(), "float")
    floating.setPropertyValue("AnchorType", AT_CHARACTER)
    _inline_picture(ctx, doc, text, paragraph(3).getEnd(), "spaced")
    text.insertString(paragraph(3).getEnd(), " ", False)

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    for name in ("wrapped", "beside_float", "spaced"):
        res = ImageSetProperties().execute(tctx, name=name, hori_orient="right")
        assert res.get("updated") == ["paragraph_alignment"], (name, res)
        assert _paragraph_adjust(doc.getGraphicObjects().getByName(name)) == PARA_RIGHT, name
    res = ImageSetProperties().execute(tctx, name="beside_control", hori_orient="right")
    assert res.get("code") == "OBJECT_IN_TEXT_LINE", res


@native_test
@with_native_doc("writer", reuse=False)
def test_image_list_reports_page_with_picture_or_cell_block_selected(ctx, doc):
    """image_list reports page and preserves selection when a picture or cell block is selected."""
    logo = logo_32_path()
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Page 1 text", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    text.insertTextContent(cur, tbl, False)
    tbl.getCellByName("A1").setString("a1")
    tbl.getCellByName("B2").setString("b2")

    cur.gotoEnd(False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.setPropertyValue("BreakType", PAGE_BEFORE)
    text.insertString(cur, "Page 2 text", False)
    cur.gotoEnd(False)

    ctrl = doc.getCurrentController()
    ctrl.getViewCursor().gotoRange(cur.getEnd(), False)
    pic = insert_image_at_locator(ctx, doc, logo, width_mm=15, height_mm=15)
    assert pic is not None
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    ctrl.select(pic)
    res_pic = ImageList().execute(tctx)
    assert res_pic["status"] == "ok", res_pic
    assert res_pic["images"][0]["page"] == 1, res_pic["images"]
    sel_after_pic = ctrl.getSelection()
    assert sel_after_pic.supportsService("com.sun.star.text.TextGraphicObject")
    assert sel_after_pic.getName() == pic.getName()

    cc = tbl.createCursorByCellName("A1")
    cc.gotoCellByName("B2", True)
    ctrl.select(cc)
    res_tbl = ImageList().execute(tctx)
    assert res_tbl["status"] == "ok", res_tbl
    assert res_tbl["images"][0]["page"] == 1, res_tbl["images"]
    sel_after_tbl = ctrl.getSelection()
    assert sel_after_tbl.supportsService("com.sun.star.text.TextTableCursor")
    assert sel_after_tbl.getRangeName() == "A1:B2"

    sd = doc.createSearchDescriptor()
    sd.setSearchString("text")
    ctrl.select(doc.findAll(sd))
    res_multi = ImageList().execute(tctx)
    assert res_multi["status"] == "ok", res_multi
    assert res_multi["images"][0]["page"] == 1, res_multi["images"]
    assert ctrl.getSelection().getCount() == 2

    # Run shape selection last: in headless UNO, select(text) after select(shape)
    # still leaves getSelection() reporting SvxShapeCollection.
    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shape.setSize(Size(3000, 2000))
    shape_cur = text.createTextCursor()
    shape_cur.gotoStart(False)
    text.insertTextContent(shape_cur, shape, False)
    ctrl.select(shape)
    res_shape = ImageList().execute(tctx)
    assert res_shape["status"] == "ok", res_shape
    assert "page" not in res_shape["images"][0], res_shape["images"]
    assert ctrl.getSelection().supportsService("com.sun.star.drawing.ShapeCollection")
