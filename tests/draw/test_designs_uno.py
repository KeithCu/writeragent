# WriterAgent — native UNO tests for Impress list/apply design (M1′)
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prove PathSettings list, current-doc master import, and that the hidden design source is a separate scratch document."""

from __future__ import annotations

import json
import os
import tempfile

import uno
from com.sun.star.awt import Point, Size

from plugin.draw.designs import enumerate_impress_designs
from plugin.draw.masters import iter_masters
from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from tests.draw.draw_tool_helpers import settled_shape, settled_shapes
from tests.edit_checks.impress import open_draw_doc
try:
    from plugin.tests.testing_utils import (  # ty: ignore[unresolved-import]
        TestingFactory,
        close_draw_family_doc,
        logo_32_path,
        settle_after_draw_family_close,
        with_native_doc,
    )
except ImportError:
    from tests.testing_utils import (
        TestingFactory,
        close_draw_family_doc,
        logo_32_path,
        settle_after_draw_family_close,
        with_native_doc,
    )


def _exec(doc, ctx, name, args, doc_type="impress"):
    res = TestingFactory.execute_tool(doc, ctx, name, args, doc_type=doc_type)
    return res if isinstance(res, dict) else json.loads(res)


def _pick_known_design(listed):
    designs = listed.get("designs") or []
    for d in designs:
        name = "%s %s" % (d.get("id") or "", d.get("name") or "")
        if "metropolis" in name.lower():
            return d
    return designs[0] if designs else None


@native_test
@with_native_doc("impress")
def test_list_designs_finds_metropolis(ctx, doc):
    listed = _exec(doc, ctx, "design_list", {})
    assert listed.get("status") == "ok", listed
    assert listed.get("count", 0) >= 1, listed
    ids = [str(d.get("id") or "") for d in listed.get("designs") or []]
    names = [str(d.get("name") or "") for d in listed.get("designs") or []]
    blob = " ".join(ids + names).lower()
    assert "metropolis" in blob, "design_list did not find Metropolis: %s" % listed
    for d in listed.get("designs") or []:
        assert d.get("path"), d
        assert d.get("url", "").startswith("file:"), d
        assert "look" in d, d
    metro = next((d for d in listed.get("designs") or [] if "metropolis" in str(d.get("id") or "").lower()), None)
    assert metro is not None, listed
    look = str(metro.get("look") or "")
    assert "dark" in look.lower(), metro
    assert "blue" in look.lower(), metro


@native_test
@with_native_doc("impress")
def test_apply_design_current_doc_metropolis(ctx, doc):
    """Hidden .otp master clone + MasterPage assign restyles the open deck.

    Pollutes the system clipboard first: headed #791 DiaMode Paste pulled
    desktop junk instead of the Hidden template. Clone must ignore that.
    """
    from plugin.chatbot.dialogs import copy_to_clipboard

    copy_to_clipboard(ctx, "SPREADSHEET_AUDIT_JUNK_SHOULD_NOT_APPEAR")
    listed = _exec(doc, ctx, "design_list", {})
    design = _pick_known_design(listed)
    assert design, listed
    added = _exec(doc, ctx, "slide_add", {})
    assert added.get("status") == "ok", added
    layout0 = _exec(doc, ctx, "slide_set_layout", {"page": 0, "layout": "text"})
    assert layout0.get("status") == "ok", layout0
    title0 = _exec(doc, ctx, "placeholder_set_text", {"page": 0, "role": "title", "text": "Keep Title 0"})
    if title0.get("status") != "ok":
        title0 = _exec(doc, ctx, "placeholder_set_text", {"page": 0, "index": 0, "text": "Keep Title 0"})
    assert title0.get("status") == "ok", title0
    title1 = _exec(
        doc, ctx, "placeholder_set_text", {"page": 1, "role": "title", "text": "Keep Title 1"}
    )
    body1 = _exec(doc, ctx, "placeholder_set_text", {"page": 1, "role": "body", "text": "Keep Body 1"})
    assert title1.get("status") == "ok", title1
    assert body1.get("status") == "ok", body1
    before_count = doc.getDrawPages().getCount()
    assert before_count >= 2, before_count

    out = _exec(doc, ctx, "design_apply", {"design": design["id"]})
    assert out.get("status") == "ok", out
    assert out.get("import_method") == "clone_master", out
    assert out.get("blank_master") is False, out
    applied = str(out.get("applied_master") or "")
    assert applied, out
    assert applied.lower() != "default", out
    assert int(out.get("applied_master_shape_count") or 0) >= 6, out
    assert int(out.get("slides_updated") or 0) == before_count, out
    assert isinstance(out.get("clone_warnings"), list), out
    assert isinstance(out.get("clone_warning_count"), int), out
    pages = doc.getDrawPages()
    assert pages.getCount() == before_count, "slide count changed: %s out=%s" % (
        pages.getCount(),
        out,
    )
    title_w = None
    has_graphic = False
    for i in range(pages.getCount()):
        master = pages.getByIndex(i).MasterPage
        name = master.Name if hasattr(master, "Name") else ""
        assert name == applied, "slide %s master=%s applied=%s out=%s" % (i, name, applied, out)
        shapes = 0
        try:
            shapes = int(master.getCount())
        except Exception:
            shapes = 0
        assert shapes >= 6, "slide %s master shape_count=%s out=%s" % (i, shapes, out)
        for sh in settled_shapes(master):
            st = str(getattr(sh, "ShapeType", "") or "")
            if "GraphicObject" in st:
                has_graphic = True
            if "TitleText" in st:
                try:
                    title_w = int(sh.Size.Width)
                except Exception:
                    title_w = None
    assert has_graphic, "cloned master missing GraphicObjectShape chrome: %s" % out
    if "metropolis" in str(design.get("id") or "").lower() and title_w is not None:
        # Probe: factory Default title is 25200; Metropolis chrome is 14800.
        assert title_w == 14800, "Metropolis title width %s (not cloned geom) out=%s" % (
            title_w,
            out,
        )

    kept0 = _exec(doc, ctx, "placeholder_get_text", {"page": 0, "role": "title"})
    if kept0.get("status") != "ok":
        kept0 = _exec(doc, ctx, "placeholder_get_text", {"page": 0, "index": 0})
    kept1 = _exec(doc, ctx, "placeholder_get_text", {"page": 1, "role": "title"})
    kept_body = _exec(doc, ctx, "placeholder_get_text", {"page": 1, "role": "body"})
    assert "Keep Title 0" in str(kept0.get("text") or ""), kept0
    assert "Keep Title 1" in str(kept1.get("text") or ""), kept1
    assert "Keep Body 1" in str(kept_body.get("text") or ""), kept_body
    junk_blob = "%s %s %s %s" % (kept0, kept1, kept_body, out)
    for i in range(pages.getCount()):
        page = pages.getByIndex(i)
        for sh in settled_shapes(page):
            try:
                junk_blob += " " + str(sh.String or "")
            except Exception:
                continue
    assert "SPREADSHEET_AUDIT_JUNK" not in junk_blob, junk_blob


@native_test
@with_native_doc("impress")
def test_design_source_is_a_separate_scratch_document_uno(ctx, doc):
    from plugin.draw.designs import (
        _blank_master_signal,
        _master_entries,
        open_design_source_hidden,
    )
    from plugin.framework.scratch_writer import close_scratch_document, is_scratch_document
    from plugin.framework.uno_context import get_runtime_uid

    listed = _exec(doc, ctx, "design_list", {})
    design = _pick_known_design(listed)
    assert design, listed
    factory = doc.getMasterPages().getByIndex(0)
    factory_name = factory.Name if hasattr(factory, "Name") else ""

    src1 = open_design_source_hidden(ctx, design)
    src2 = None
    try:
        src2 = open_design_source_hidden(ctx, design)
        assert get_runtime_uid(src1) != get_runtime_uid(src2)
        assert src1.getURL() == ""
        assert src2.getURL() == ""
        assert is_scratch_document(src1)
        assert is_scratch_document(src2)
        masters = _master_entries(src1)
        assert _blank_master_signal(masters) is False, masters
        open_master = doc.getMasterPages().getByIndex(0)
        open_name = open_master.Name if hasattr(open_master, "Name") else ""
        assert open_name == factory_name, "open deck master changed: %s vs %s" % (
            open_name,
            factory_name,
        )
    finally:
        if src2 is not None:
            close_scratch_document(src2)
        close_scratch_document(src1)


@native_test
@with_native_doc("draw")
def test_apply_design_draw_not_impress(ctx, doc):
    out = _exec(doc, ctx, "design_apply", {"design": "Metropolis"}, doc_type="draw")
    assert out.get("status") == "error", out
    assert out.get("code") == "UNSUPPORTED_DOC_TYPE", out


@native_test(nightly=True)
@with_native_doc("impress")
def test_apply_design_clones_shipped_template_chrome(ctx, doc):
    from plugin.draw.designs import open_design_source_hidden
    from plugin.framework.scratch_writer import close_scratch_document

    listed = _exec(doc, ctx, "design_list", {})
    designs_by_id = {d["id"]: d for d in (listed.get("designs") or [])}

    # Sunset
    if "sunset" in designs_by_id:
        hidden_doc = open_design_source_hidden(ctx, designs_by_id["sunset"])
        try:
            expected_bg_color = None
            src_m = hidden_doc.getMasterPages().getByIndex(0)
            if hasattr(src_m, "Background") and hasattr(src_m.Background, "FillColor"):
                expected_bg_color = src_m.Background.FillColor
        finally:
            close_scratch_document(hidden_doc)

        out_sunset = _exec(doc, ctx, "design_apply", {"design": "sunset"})
        assert out_sunset.get("status") == "ok", out_sunset
        master = doc.getDrawPages().getByIndex(0).MasterPage
        if expected_bg_color is not None and hasattr(master, "Background") and hasattr(master.Background, "FillColor"):
            assert master.Background.FillColor == expected_bg_color
        has_group_with_children = False
        for sh in settled_shapes(master):
            if "GroupShape" in str(getattr(sh, "ShapeType", "") or ""):
                if int(sh.getCount()) > 0:
                    has_group_with_children = True
                    break
        assert has_group_with_children, "Sunset cloned master missing populated GroupShape"

        # Reapply Sunset: verify cleanup of previous same-named master
        out_reapply = _exec(doc, ctx, "design_apply", {"design": "sunset"})
        assert out_reapply.get("status") == "ok", out_reapply
        sunset_masters = [
            doc.getMasterPages().getByIndex(k)
            for k in range(doc.getMasterPages().getCount())
            if str(getattr(doc.getMasterPages().getByIndex(k), "Name", "") or "").lower() == "sunset"
        ]
        assert len(sunset_masters) == 1

    # Beehive
    if "beehive" in designs_by_id:
        out_bee = _exec(doc, ctx, "design_apply", {"design": "beehive"})
        assert out_bee.get("status") == "ok", out_bee
        master = doc.getDrawPages().getByIndex(0).MasterPage
        has_bee_group = False
        for sh in settled_shapes(master):
            if "GroupShape" in str(getattr(sh, "ShapeType", "") or ""):
                # On macOS LibreOffice, some shapes with GroupShape in ShapeType
                # raise com.sun.star.uno.RuntimeException on getCount() or lack it;
                # treat them as unpopulated groups and keep looking for the cloned group chrome.
                try:
                    count = int(sh.getCount()) if hasattr(sh, "getCount") else 0
                except Exception:
                    count = 0
                if count > 0:
                    has_bee_group = True
                    break
        assert has_bee_group, "Beehive cloned master missing populated GroupShape"

    # Vivid
    if "vivid" in designs_by_id:
        out_vivid = _exec(doc, ctx, "design_apply", {"design": "vivid"})
        assert out_vivid.get("status") == "ok", out_vivid
        master = doc.getDrawPages().getByIndex(0).MasterPage
        has_geom = False
        for sh in settled_shapes(master):
            if "CustomShape" in str(getattr(sh, "ShapeType", "") or ""):
                geom = getattr(sh, "CustomShapeGeometry", None)
                if geom:
                    has_geom = True
                    break
        assert has_geom, "Vivid cloned master missing non-empty CustomShapeGeometry"

    # Grey Elegant
    if "grey_elegant" in designs_by_id or "grey-elegant" in designs_by_id:
        did = "grey_elegant" if "grey_elegant" in designs_by_id else "grey-elegant"
        out_grey = _exec(doc, ctx, "design_apply", {"design": did})
        assert out_grey.get("status") == "ok", out_grey
        applied = str(out_grey.get("applied_master") or "").lower()
        assert "grey" in applied and "elegant" in applied


@native_test(nightly=True)
@with_native_doc("impress")
def test_apply_design_aspect_ratio_selection(ctx, doc):
    listed = _exec(doc, ctx, "design_list", {})
    available_ids = [d["id"] for d in (listed.get("designs") or [])]
    if "beehive" not in available_ids:
        return

    # Set page 0 to 4:3 (28000 x 21000)
    p0 = doc.getDrawPages().getByIndex(0)
    p0.Width = 28000
    p0.Height = 21000

    out = _exec(doc, ctx, "design_apply", {"design": "beehive"})
    assert out.get("status") == "ok", out
    master = p0.MasterPage
    mw = getattr(master, "Width", 0)
    mh = getattr(master, "Height", 0)
    if mw and mh:
        ratio = float(mw) / float(mh)
        assert abs(ratio - (4.0 / 3.0)) < 0.05, f"Expected 4:3 master ratio, got {mw}x{mh} ({ratio})"


@native_test
@with_native_doc("impress")
def test_apply_design_growing_liberty_fallback(ctx, doc):
    listed = _exec(doc, ctx, "design_list", {})
    available_ids = [d["id"] for d in (listed.get("designs") or [])]
    target_id = next((i for i in available_ids if "growing" in i and "liberty" in i), None)
    if not target_id:
        return

    out = _exec(doc, ctx, "design_apply", {"design": target_id})
    assert out.get("status") == "ok", out
    assert "Title" in str(out.get("source_master") or ""), out
    assert out.get("selection") == "fallback", out
    warnings = out.get("clone_warnings") or []
    assert any("no master name matched" in str(w) for w in warnings), out
    applied = str(out.get("applied_master") or "").lower()
    assert "growing" in applied and "liberty" in applied, out


@native_test
def test_design_apply_and_slide_set_master_relayout_placeholders_and_keep_hand_moved(ctx):
    """design_apply and slide_set_master move auto placeholders to match reopen while keeping hand-moved and blank slides."""
    with open_draw_doc(ctx, "impress") as doc:
        listed = _exec(doc, ctx, "design_list", {})
        available = {d["id"]: d for d in (listed.get("designs") or [])}
        design_id = next((k for k in ("blue_curve", "beehive", "sunset") if k in available), None)
        assert design_id is not None, available

        pages = doc.getDrawPages()
        assert _exec(doc, ctx, "slide_set_layout", {"page": 0, "layout": "title"}).get("status") == "ok"
        assert _exec(doc, ctx, "placeholder_set_text", {"page": 0, "role": "title", "text": "Cover Title"}).get("status") == "ok"
        assert _exec(doc, ctx, "placeholder_set_text", {"page": 0, "role": "subtitle", "text": "Cover Sub"}).get("status") == "ok"

        assert _exec(doc, ctx, "slide_add", {"layout": "text", "activate": False}).get("status") == "ok"
        assert _exec(doc, ctx, "placeholder_set_text", {"page": 1, "role": "title", "text": "Hand Moved"}).get("status") == "ok"
        assert _exec(doc, ctx, "placeholder_set_text", {"page": 1, "role": "body", "text": "Keep Body"}).get("status") == "ok"
        p1 = pages.getByIndex(1)
        hand_pos = Point(5000, 6000)
        hand_size = Size(10000, 2000)
        title_shp = p1.getByIndex(0)
        title_shp.setPosition(hand_pos)
        title_shp.setSize(hand_size)

        assert _exec(doc, ctx, "slide_add", {"layout": "blank", "activate": False}).get("status") == "ok"
        p2 = pages.getByIndex(2)
        rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
        rect.setPosition(Point(2000, 2000))
        rect.setSize(Size(4000, 3000))
        p2.add(rect)

        assert _exec(doc, ctx, "slide_add", {"layout": "text", "activate": False}).get("status") == "ok"
        assert _exec(doc, ctx, "placeholder_set_text", {"page": 3, "role": "title", "text": "Body Deleted"}).get("status") == "ok"
        p3 = pages.getByIndex(3)
        p3.remove(p3.getByIndex(1))
        pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
        p3.add(pic)
        pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
        pic.setPosition(Point(3000, 7000))
        pic.setSize(Size(4000, 3000))

        def _boxes(page):
            rows = []
            for shp in settled_shapes(page):
                pos = shp.getPosition()
                sz = shp.getSize()
                rows.append((
                    str(shp.getShapeType() or "").rsplit(".", 1)[-1],
                    (pos.X, pos.Y),
                    (sz.Width, sz.Height),
                    shp.getString() if hasattr(shp, "getString") else "",
                ))
            return rows

        before_s0 = _boxes(pages.getByIndex(0))
        before_s3 = _boxes(pages.getByIndex(3))
        default_master_name = str(pages.getByIndex(0).MasterPage.Name or "")
        um = doc.getUndoManager()
        um.clear()

        out = _exec(doc, ctx, "design_apply", {"design": design_id})
        assert out.get("status") == "ok", out
        design_titles = tuple(um.getAllUndoActionTitles() or ())
        assert len(design_titles) == 1, design_titles
        assert "Apply design" in design_titles[0]

        after_s0 = _boxes(pages.getByIndex(0))
        after_s1 = _boxes(pages.getByIndex(1))
        after_s2 = _boxes(pages.getByIndex(2))
        after_s3 = _boxes(pages.getByIndex(3))

        # Slide 0 title moved from Default's placement; slide 1 hand-moved title stayed;
        # slide 2 blank stayed intact; slide 3 title moved while its picture stayed and deleted body stayed absent.
        assert after_s0[0][1:3] != before_s0[0][1:3], f"title did not move on design_apply: {after_s0}"
        assert after_s1[0][1:3] == ((5000, 6000), (10000, 2000)), after_s1
        assert after_s1[0][3] == "Hand Moved" and after_s1[1][3] == "Keep Body"
        assert after_s2 == [("RectangleShape", (2000, 2000), (4000, 3000), "")]
        assert len(after_s3) == 2 and after_s3[0][3] == "Body Deleted", after_s3
        assert after_s3[0][1:3] != before_s3[0][1:3], f"slide 3 title did not move on design_apply: {after_s3}"
        assert after_s3[1] == ("GraphicObjectShape", (3000, 7000), (4000, 3000), ""), after_s3
        assert pages.getByIndex(3).getByIndex(1).getPropertyValue("IsPlaceholderDependent") is False

        # Live placeholder placement must match saving and reopening the .odp.
        with tempfile.TemporaryDirectory() as td:
            url = uno.systemPathToFileUrl(os.path.join(td, "designed.odp"))
            doc.storeToURL(url, (create_property_value("FilterName", "impress8"),))
            desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            reopened = desktop.loadComponentFromURL(url, "_blank", 0, (create_property_value("Hidden", True),))
            try:
                rpages = reopened.getDrawPages()
                assert _boxes(rpages.getByIndex(0)) == after_s0
                assert _boxes(rpages.getByIndex(1)) == after_s1
                assert _boxes(rpages.getByIndex(2)) == after_s2
                assert _boxes(rpages.getByIndex(3)) == after_s3
            finally:
                close_draw_family_doc(reopened)
                settle_after_draw_family_close()

        # slide_set_master back to Default moves slide 0's and slide 3's titles back,
        # keeps slide 3's picture intact, and leaves no stray delete-placeholder undo.
        um.clear()
        back0 = _exec(doc, ctx, "slide_set_master", {"page": 0, "master": default_master_name})
        assert back0.get("status") == "ok", back0
        assert _boxes(pages.getByIndex(0))[0][1:3] == before_s0[0][1:3]

        back3 = _exec(doc, ctx, "slide_set_master", {"page": 3, "master": default_master_name})
        assert back3.get("status") == "ok", back3
        master_titles = tuple(um.getAllUndoActionTitles() or ())
        assert len(master_titles) == 2, master_titles
        assert all("Assign slide master" in t for t in master_titles), master_titles
        after_back3 = _boxes(pages.getByIndex(3))
        assert len(after_back3) == 2, after_back3
        assert after_back3[0][1:3] == before_s3[0][1:3], after_back3
        assert after_back3[1] == ("GraphicObjectShape", (3000, 7000), (4000, 3000), ""), after_back3

        # Undo and Redo of slide_set_master restore both master and placeholder placement.
        um.undo()
        assert _boxes(pages.getByIndex(3))[0][1:3] == after_s3[0][1:3]
        assert pages.getByIndex(3).MasterPage.Name == out["applied_master"]
        um.redo()
        assert _boxes(pages.getByIndex(3))[0][1:3] == before_s3[0][1:3]
        assert pages.getByIndex(3).MasterPage.Name == default_master_name

        # No-op slide_set_master leaves no undo step.
        before_noop = tuple(um.getAllUndoActionTitles() or ())
        noop = _exec(doc, ctx, "slide_set_master", {"page": 3, "master": default_master_name})
        assert noop.get("status") == "ok", noop
        assert tuple(um.getAllUndoActionTitles() or ()) == before_noop


def _title_position(page):
    """Read the title position after URP wrapper releases settle; a raced read returns (0, 0)."""
    pos = settled_shape(page, 0).getPosition()
    return pos.X, pos.Y


@native_test(nightly=True)
def test_design_apply_and_reapply_undo_redo_uno(ctx):
    """design_apply and reapplying the same design each record one undo step with full Undo and Redo."""
    designs = enumerate_impress_designs(ctx, include_look=False)
    beehive = next((d for d in designs if "beehive" in d["id"].lower()), None)
    assert beehive is not None, "Shipped Beehive design not found"
    design_id = beehive["id"]

    with TestingFactory.native_doc(ctx, doc_type="impress") as doc:
        pages = doc.getDrawPages()
        p0 = pages.getByIndex(0)
        p0.Layout = 1
        um = doc.getUndoManager()
        um.clear()

        default_master = str(p0.MasterPage.Name or "")
        title_before = _title_position(p0)
        masters_before = [m_name for _i, _m, m_name in iter_masters(doc)]

        first = _exec(doc, ctx, "design_apply", {"design": design_id})
        assert first.get("status") == "ok", first
        applied_name = first["applied_master"]
        assert len(tuple(um.getAllUndoActionTitles() or ())) == 1
        assert p0.MasterPage.Name == applied_name
        title_after = _title_position(p0)

        um.undo()
        assert [m_name for _i, _m, m_name in iter_masters(doc)] == masters_before
        assert p0.MasterPage.Name == default_master
        assert _title_position(p0) == title_before

        um.redo()
        assert p0.MasterPage.Name == applied_name
        assert _title_position(p0) == title_after

        # Reapplying the same design replaces the old master in one undo step; Undo/Redo keep master count intact.
        um.clear()
        masters_before_second = [m_name for _i, _m, m_name in iter_masters(doc)]
        second = _exec(doc, ctx, "design_apply", {"design": design_id})
        assert second.get("status") == "ok", second
        assert len(tuple(um.getAllUndoActionTitles() or ())) == 1
        assert [m_name for _i, _m, m_name in iter_masters(doc)] == masters_before_second

        um.undo()
        assert [m_name for _i, _m, m_name in iter_masters(doc)] == masters_before_second
        assert p0.MasterPage.Name == applied_name

        um.redo()
        assert [m_name for _i, _m, m_name in iter_masters(doc)] == masters_before_second
        assert p0.MasterPage.Name == applied_name
