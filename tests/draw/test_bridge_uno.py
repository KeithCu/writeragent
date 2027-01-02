# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native checks for slide insert index and chat-context page identity."""

import gc
import json
from unittest.mock import patch

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.drawing.FillStyle import SOLID
from com.sun.star.util import DateTime

from plugin.draw.bridge import DrawBridge, _draw_view_mode_name, _is_slide_sorter, _settle_view_switch, iter_page_annotations
from plugin.framework.uno_context import execute_dispatch, uno_same
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, logo_32_path, with_native_doc
from tests.draw.draw_tool_helpers import settled_shapes
from tests.edit_checks.impress import (
    _run_on_vcl_main,
    guard_draw_page_exchange,
    guard_page_comment_mutations,
    open_draw_doc,
)


def _exec(doc, ctx, name, args, doc_type="impress"):
    res = TestingFactory.execute_tool(doc, ctx, name, args, doc_type=doc_type)
    return res if isinstance(res, dict) else json.loads(res)


def _names(pages):
    return [pages.getByIndex(i).Name for i in range(pages.getCount())]


def _rename(page, name):
    page.Name = name


@native_test
@with_native_doc("impress")
def test_add_slide_page_zero_shifts_existing_and_reports_zero(ctx, doc):
    """slide_add(page=0) must occupy index 0 and point follow-up tools there."""
    pages = doc.getDrawPages()
    first = pages.getByIndex(0)
    _rename(first, "KEEP")
    marker = doc.createInstance("com.sun.star.drawing.RectangleShape")
    marker.setPosition(Point(100, 100))
    marker.setSize(Size(1000, 800))
    first.add(marker)
    marker.Name = "MARKER"
    kept_shapes = first.getCount()

    added = _exec(doc, ctx, "slide_add", {"page": 0, "layout": "blank"})
    assert added.get("status") == "ok", added
    assert added.get("active_page_index") == 0, added
    assert pages.getCount() == 2
    assert pages.getByIndex(1).Name == "KEEP"
    assert pages.getByIndex(1).getCount() == kept_shapes
    new_page = pages.getByIndex(0)
    assert new_page.Name != "KEEP"

    def _has_marker(page) -> bool:
        return any(getattr(shape, "Name", "") == "MARKER" for shape in settled_shapes(page))

    assert _has_marker(pages.getByIndex(1)), "existing slide lost its shape during insert at 0"
    assert not _has_marker(new_page), "new slide at 0 took the previous slide's shape"

    current = doc.getCurrentController().getCurrentPage()
    assert current is not None
    # Follow-up tools use the controller page. It must be the new slide.
    from plugin.framework.uno_context import uno_same

    assert uno_same(current, new_page), "controller stayed on the pre-insert slide"
    shaped = _exec(
        doc,
        ctx,
        "shape_upsert",
        {"action": "create", "shape_type": "rectangle", "x": 200, "y": 200, "width": 1000, "height": 500},
    )
    assert shaped.get("status") == "ok", shaped
    assert shaped.get("page") == 0, shaped
    assert _has_marker(pages.getByIndex(1))
    assert not _has_marker(pages.getByIndex(0))
    assert pages.getByIndex(0).getCount() == shaped.get("shape_count_after")


@native_test
@with_native_doc("impress")
def test_add_slide_middle_index_matches_reported_active_page(ctx, doc):
    pages = doc.getDrawPages()
    _rename(pages.getByIndex(0), "A")
    _exec(doc, ctx, "slide_add", {"layout": "blank"})
    _rename(pages.getByIndex(1), "B")
    _exec(doc, ctx, "slide_add", {"layout": "blank"})
    _rename(pages.getByIndex(2), "C")

    added = _exec(doc, ctx, "slide_add", {"page": 1, "layout": "blank"})
    assert added.get("status") == "ok", added
    assert added.get("active_page_index") == 1, added
    assert _names(pages)[0] == "A"
    assert _names(pages)[2] == "B"
    assert _names(pages)[3] == "C"
    assert _names(pages)[1] not in ("A", "B", "C")
    from plugin.framework.uno_context import uno_same

    current = doc.getCurrentController().getCurrentPage()
    assert uno_same(current, pages.getByIndex(1))


@native_test
@with_native_doc("impress")
def test_insert_slide_from_master_uses_real_index(ctx, doc):
    """Insert after slide 0 on a two-slide deck must sit at index 1, not the end."""
    from plugin.draw.bridge import DrawBridge

    pages = doc.getDrawPages()
    _rename(pages.getByIndex(0), "A")
    bridge = DrawBridge(doc)
    _page, idx = bridge.insert_slide_from_master(after_index=0, switch=True)
    assert idx == 1
    _rename(pages.getByIndex(1), "NEW")
    assert _names(pages) == ["A", "NEW"]


@native_test
@with_native_doc("impress")
def test_draw_context_active_slide_index_matches_controller(ctx, doc):
    from plugin.draw.bridge import DrawBridge, get_draw_context_for_chat
    from plugin.framework.uno_context import uno_same

    pages = doc.getDrawPages()
    bridge = DrawBridge(doc)
    bridge.create_slide(None, switch=True)
    current = doc.getCurrentController().getCurrentPage()
    real = -1
    for i in range(pages.getCount()):
        if uno_same(pages.getByIndex(i), current):
            real = i
            break
    assert real >= 0
    text = get_draw_context_for_chat(doc, 8000)
    assert "Active Slide Index: %d" % real in text
    assert "Active Slide Index: -1" not in text
    assert "Slide Size: width=" in text
    assert "(1/100 mm)" in text


@native_test
@with_native_doc("impress")
def test_move_and_front_insert_keep_unnamed_slides_unnamed(ctx, doc):
    from plugin.draw.bridge import DrawBridge

    pages = doc.getDrawPages()
    while pages.getCount() < 4:
        pages.insertNewByIndex(pages.getCount() - 1)
    _rename(pages.getByIndex(1), "Named")

    bridge = DrawBridge(doc)
    assert bridge.move_slide(0, 3) is True
    bridge.create_slide(0, switch=False)
    pages.insertNewByIndex(0)

    assert _names(pages) == ["page1", "page2", "Named", "page4", "page5", "page6"]


@native_test
@with_native_doc("impress")
def test_shape_text_and_has_text_on_impress_shapes(ctx, doc):
    """Pin shape_has_text and shape_text against real Impress UNO shapes."""
    from plugin.draw.bridge import find_notes_shape, shape_has_text, shape_text

    page = doc.getDrawPages().getByIndex(0)

    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    rect.setPosition(Point(1000, 1000))
    rect.setSize(Size(3000, 1500))
    page.add(rect)
    rect.setString("hello")
    assert shape_has_text(rect) is True
    assert shape_text(rect) == "hello"

    line = doc.createInstance("com.sun.star.drawing.LineShape")
    line.setPosition(Point(1000, 3000))
    line.setSize(Size(3000, 0))
    page.add(line)
    assert shape_has_text(line) is True
    assert shape_text(line) == ""

    measure = doc.createInstance("com.sun.star.drawing.MeasureShape")
    measure.setPosition(Point(1000, 3500))
    measure.setSize(Size(3000, 500))
    page.add(measure)
    assert shape_has_text(measure) is True
    measure_text = shape_text(measure)
    assert isinstance(measure_text, str) and measure_text != ""

    group = doc.createInstance("com.sun.star.drawing.GroupShape")
    page.add(group)
    assert shape_has_text(group) is False
    assert shape_text(group) is None

    table = doc.createInstance("com.sun.star.drawing.TableShape")
    table.setPosition(Point(1000, 4000))
    table.setSize(Size(4000, 2000))
    page.add(table)
    assert shape_has_text(table) is False
    assert shape_text(table) is None

    ctrl = doc.createInstance("com.sun.star.drawing.ControlShape")
    ctrl.setPosition(Point(6000, 1000))
    ctrl.setSize(Size(3000, 1000))
    ctrl.setControl(doc.createInstance("com.sun.star.form.component.TextField"))
    page.add(ctrl)
    assert shape_has_text(ctrl) is False
    assert shape_text(ctrl) is None

    notes_page = page.getNotesPage()
    notes_shape = find_notes_shape(notes_page)
    assert notes_shape is not None
    assert shape_has_text(notes_shape) is True
    assert shape_text(notes_shape) == ""

    page_shapes = [
        notes_page.getByIndex(i)
        for i in range(notes_page.getCount())
        if notes_page.getByIndex(i).getShapeType() == "com.sun.star.presentation.PageShape"
    ]
    assert page_shapes, "expected a PageShape on the Impress notes page"
    assert shape_has_text(page_shapes[0]) is False
    assert shape_text(page_shapes[0]) is None


def _page_comments(page):
    from plugin.draw.bridge import iter_page_annotations

    out = []
    for ann in iter_page_annotations(page):
        dt = ann.DateTime
        out.append((ann.Author, (dt.Year, dt.Month, dt.Day, dt.Hours, dt.Minutes), ann.TextRange.getString()))
    return out


def _add_comment(ctx, page, author: str, text: str):
    def _insert():
        ann = page.createAndInsertAnnotation()
        ann.Author = author
        ann.DateTime = DateTime(0, 0, 15, 10, 25, 12, 2026, False)
        ann.TextRange.setString(text)

    _run_on_vcl_main(ctx, _insert)


def _set_solid_bg(doc, page, color: int):
    bg = doc.createInstance("com.sun.star.drawing.Background")
    bg.setPropertyValue("FillStyle", SOLID)
    bg.setPropertyValue("FillColor", color)
    page.setPropertyValue("Background", bg)


def _bg_color(page):
    bg = page.getPropertyValue("Background")
    return None if bg is None else int(bg.getPropertyValue("FillColor"))


def _add_shape_animation(ctx, doc, page):
    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    rect.setPosition(Point(500, 500))
    rect.setSize(Size(2000, 1000))
    page.add(rect)
    smgr = ctx.getServiceManager()
    seq = smgr.createInstanceWithContext("com.sun.star.animations.SequenceTimeContainer", ctx)
    anim = smgr.createInstanceWithContext("com.sun.star.animations.AnimateSet", ctx)
    anim.Target = rect
    anim.AttributeName = "Visibility"
    anim.To = True
    seq.appendChild(anim)
    page.getAnimationNode().appendChild(seq)


@native_test
@with_native_doc("impress")
def test_slide_move_keeps_comment_background_footer_hidden_and_animation(ctx, doc):
    """Moving a slide keeps comments, footer/date/number, red background, hidden flag, notes, transition, and animation."""
    from plugin.draw.bridge import notes_text, set_notes_text

    pages = doc.getDrawPages()
    while pages.getCount() < 3:
        pages.insertNewByIndex(pages.getCount() - 1)
    p0 = pages.getByIndex(0)
    _add_comment(ctx, p0, "Alice", "Slide 1 note")
    p0.setPropertyValue("FooterText", "Footer One")
    p0.setPropertyValue("IsFooterVisible", True)
    p0.setPropertyValue("DateTimeText", "2026-12-25")
    p0.setPropertyValue("IsDateTimeVisible", True)
    p0.setPropertyValue("IsDateTimeFixed", True)
    p0.setPropertyValue("IsPageNumberVisible", True)
    p0.setPropertyValue("Visible", False)
    _set_solid_bg(doc, p0, 0xFF0000)
    set_notes_text(p0, "Speaker note 1")
    p0.setPropertyValue("Effect", 1)
    _add_shape_animation(ctx, doc, p0)

    moved = _exec(doc, ctx, "slide_move", {"from_page": 0, "to_page": 2})
    assert moved.get("status") == "ok", moved

    dest = pages.getByIndex(2)
    assert _page_comments(dest) == [("Alice", (2026, 12, 25, 10, 15), "Slide 1 note")]
    assert dest.getPropertyValue("FooterText") == "Footer One"
    assert dest.getPropertyValue("IsFooterVisible") is True
    assert dest.getPropertyValue("DateTimeText") == "2026-12-25"
    assert dest.getPropertyValue("IsDateTimeVisible") is True
    assert dest.getPropertyValue("IsDateTimeFixed") is True
    assert dest.getPropertyValue("IsPageNumberVisible") is True
    assert dest.getPropertyValue("Visible") is False
    assert _bg_color(dest) == 0xFF0000
    assert notes_text(dest) == "Speaker note 1"
    assert dest.getAnimationNode().hasElements() is True

    first = pages.getByIndex(0)
    assert _page_comments(first) == []
    assert first.getPropertyValue("FooterText") == ""
    assert first.getPropertyValue("Visible") is True
    assert _bg_color(first) is None
    assert first.getAnimationNode().hasElements() is False


@native_test
@with_native_doc("impress")
def test_slide_add_page_zero_keeps_existing_comment_background_footer_and_hidden(ctx, doc):
    """Inserting a slide at index 0 shifts the old first slide's comment, footer, background, and hidden mark to index 1."""
    pages = doc.getDrawPages()
    first = pages.getByIndex(0)
    _add_comment(ctx, first, "Bob", "Keep on original")
    first.setPropertyValue("FooterText", "Original footer")
    first.setPropertyValue("IsFooterVisible", True)
    first.setPropertyValue("Visible", False)
    _set_solid_bg(doc, first, 0xCC0000)

    added = _exec(doc, ctx, "slide_add", {"page": 0, "layout": "blank"})
    assert added.get("status") == "ok", added
    assert added.get("active_page_index") == 0, added

    new_first = pages.getByIndex(0)
    assert _page_comments(new_first) == []
    assert new_first.getPropertyValue("FooterText") == ""
    assert new_first.getPropertyValue("Visible") is True
    assert _bg_color(new_first) is None

    shifted = pages.getByIndex(1)
    assert _page_comments(shifted) == [("Bob", (2026, 12, 25, 10, 15), "Keep on original")]
    assert shifted.getPropertyValue("FooterText") == "Original footer"
    assert shifted.getPropertyValue("IsFooterVisible") is True
    assert shifted.getPropertyValue("Visible") is False
    assert _bg_color(shifted) == 0xCC0000


@native_test
def test_slide_move_fallback_carries_comments_footer_and_visible(ctx):
    """When native move is unavailable, fallback exchange carries comments, footer/date/number, and Visible."""
    from plugin.draw.bridge import DrawBridge, SlideMoveUnsupportedError

    with guard_draw_page_exchange(ctx), open_draw_doc(ctx, "impress") as doc:
        pages = doc.getDrawPages()
        while pages.getCount() < 3:
            pages.insertNewByIndex(pages.getCount() - 1)
        p0 = pages.getByIndex(0)
        _add_comment(ctx, p0, "Carol", "Fallback comment")
        p0.setPropertyValue("FooterText", "Fallback footer")
        p0.setPropertyValue("IsFooterVisible", True)
        p0.setPropertyValue("DateTimeText", "2026-12-25")
        p0.setPropertyValue("IsDateTimeVisible", True)
        p0.setPropertyValue("IsDateTimeFixed", True)
        p0.setPropertyValue("IsPageNumberVisible", True)
        p0.setPropertyValue("Visible", False)
        p0.setPropertyValue("IsBackgroundVisible", False)
        p0.setPropertyValue("IsBackgroundObjectsVisible", False)
        p0.setPropertyValue("TransitionType", 1)
        p0.setPropertyValue("TransitionSubtype", 2)
        p0.setPropertyValue("TransitionDirection", False)
        p0.setPropertyValue("TransitionFadeColor", 0x123456)
        p0.setPropertyValue("HighResDuration", 2.5)
        p0.setPropertyValue("LoopSound", True)

        bridge = DrawBridge(doc, ctx=ctx)
        with patch.object(bridge, "_try_native_move", return_value=False):
            assert bridge.move_slide(0, 2) is True

        dest = pages.getByIndex(2)
        assert _page_comments(dest) == [("Carol", (2026, 12, 25, 10, 15), "Fallback comment")]
        assert dest.getPropertyValue("FooterText") == "Fallback footer"
        assert dest.getPropertyValue("IsFooterVisible") is True
        assert dest.getPropertyValue("DateTimeText") == "2026-12-25"
        assert dest.getPropertyValue("IsDateTimeVisible") is True
        assert dest.getPropertyValue("IsDateTimeFixed") is True
        assert dest.getPropertyValue("IsPageNumberVisible") is True
        assert dest.getPropertyValue("Visible") is False
        assert dest.getPropertyValue("IsBackgroundVisible") is False
        assert dest.getPropertyValue("IsBackgroundObjectsVisible") is False
        assert dest.getPropertyValue("TransitionType") == 1
        assert dest.getPropertyValue("TransitionSubtype") == 2
        assert dest.getPropertyValue("TransitionDirection") is False
        assert dest.getPropertyValue("TransitionFadeColor") == 0x123456
        assert dest.getPropertyValue("HighResDuration") == 2.5
        assert dest.getPropertyValue("LoopSound") is True
        first = pages.getByIndex(0)
        assert _page_comments(first) == []
        assert first.getPropertyValue("FooterText") == ""
        assert first.getPropertyValue("Visible") is True
        assert first.getPropertyValue("IsBackgroundVisible") is True
        assert first.getPropertyValue("IsBackgroundObjectsVisible") is True
        assert first.getPropertyValue("TransitionFadeColor") == 0
        assert first.getPropertyValue("LoopSound") is False

        # Also pin fallback refusal for animations on Impress.
        _add_shape_animation(ctx, doc, pages.getByIndex(0))
        refused = False
        with patch.object(bridge, "_try_native_move", return_value=False):
            try:
                bridge.move_slide(0, 1)
            except SlideMoveUnsupportedError as exc:
                refused = "animations" in str(exc)
        assert refused, "fallback must refuse moving a slide with animations"


@native_test
def test_draw_fallback_carries_comments_and_refuses_background(ctx):
    """Headless Draw uses fallback: comments move along, while a custom background refuses the move."""
    with guard_draw_page_exchange(ctx), open_draw_doc(ctx, "draw") as doc:
        pages = doc.getDrawPages()
        pages.insertNewByIndex(0)
        p0 = pages.getByIndex(0)
        p0.Name = "One"
        pages.getByIndex(1).Name = "Two"
        _add_comment(ctx, p0, "Dana", "Draw comment")

        moved = TestingFactory.execute_tool(doc, ctx, "slide_move", {"from_page": 0, "to_page": 1}, doc_type="draw")
        moved_data = moved if isinstance(moved, dict) else json.loads(moved)
        assert moved_data.get("status") == "ok", moved_data
        assert _page_comments(pages.getByIndex(1)) == [("Dana", (2026, 12, 25, 10, 15), "Draw comment")]
        assert _page_comments(pages.getByIndex(0)) == []

        _set_solid_bg(doc, pages.getByIndex(1), 0x0088FF)
        refused = TestingFactory.execute_tool(doc, ctx, "slide_move", {"from_page": 1, "to_page": 0}, doc_type="draw")
        refused_data = refused if isinstance(refused, dict) else json.loads(refused)
        assert refused_data.get("status") == "error", refused_data
        assert "background" in (refused_data.get("message") or "").lower(), refused_data
        assert "pane" in (refused_data.get("message") or "").lower(), refused_data
        assert _names(pages) == ["Two", "One"]
        assert _bg_color(pages.getByIndex(1)) == 0x0088FF


@native_test
@with_native_doc("impress", hidden=False)
def test_slide_move_after_deleting_first_slide_under_drain_owner(ctx, doc):
    """Deleting slide 0 leaves a stale pane selection entry; hopping pages keeps native move working."""
    from plugin.framework import async_drain_guard
    from plugin.framework.vcl_pumping import process_events_to_idle

    pages = doc.getDrawPages()
    while pages.getCount() < 4:
        pages.insertNewByIndex(pages.getCount() - 1)
    for idx, name in enumerate(("A", "B", "C", "D")):
        _rename(pages.getByIndex(idx), name)
    _set_solid_bg(doc, pages.getByIndex(2), 0xFF0000)

    try:
        with async_drain_guard.drain_owner_scope("stream"):
            deleted = _exec(doc, ctx, "slide_delete", {"page": 0})
            assert deleted.get("status") == "ok", deleted
            moved = _exec(doc, ctx, "slide_move", {"from_page": 0, "to_page": 2})
            assert moved.get("status") == "ok", moved

        assert _names(pages) == ["C", "D", "B"]
        assert _bg_color(pages.getByIndex(0)) == 0xFF0000
        assert _bg_color(pages.getByIndex(2)) is None
    finally:
        # Flush the visible Slide Pane's queued selection/preview events before closing the frame.
        process_events_to_idle(ctx, rounds=2, force=True)


@native_test
@with_native_doc("impress", hidden=False)
def test_slide_move_after_duplicate_and_delete_under_drain_owner(ctx, doc):
    """Duplicate then delete slide 0 leaves the pane remembering index 1; hopping twice clears selection."""
    from plugin.framework import async_drain_guard
    from plugin.framework.vcl_pumping import process_events_to_idle

    pages = doc.getDrawPages()
    while pages.getCount() < 4:
        pages.insertNewByIndex(pages.getCount() - 1)
    for idx, name in enumerate(("A", "B", "C", "D")):
        _rename(pages.getByIndex(idx), name)

    try:
        with async_drain_guard.drain_owner_scope("stream"):
            duplicated = _exec(doc, ctx, "slide_duplicate", {"page": 0})
            assert duplicated.get("status") == "ok", duplicated
            _rename(pages.getByIndex(1), "x")
            deleted = _exec(doc, ctx, "slide_delete", {"page": 0})
            assert deleted.get("status") == "ok", deleted
            moved = _exec(doc, ctx, "slide_move", {"from_page": 0, "to_page": 1})
            assert moved.get("status") == "ok", moved

        assert _names(pages) == ["B", "x", "C", "D"]
    finally:
        # Flush the visible Slide Pane's queued selection/preview events before closing the frame.
        process_events_to_idle(ctx, rounds=2, force=True)


@native_test
@with_native_doc("impress")
def test_slide_move_fallback_preserves_named_transition_duration_and_stop_sound(ctx, doc):
    """Fallback keeps named transition (Effect/Transition*), TransitionDuration, and Sound=True stop flag."""
    from plugin.draw.bridge import DrawBridge

    pages = doc.getDrawPages()
    while pages.getCount() < 3:
        pages.insertNewByIndex(pages.getCount() - 1)
    p0 = pages.getByIndex(0)
    applied = _exec(doc, ctx, "slide_set_transition", {"page": 0, "effect": "dissolve", "speed": "slow"})
    assert applied.get("status") == "ok", applied
    p0.setPropertyValue("TransitionDuration", 1.5)
    p0.setPropertyValue("Sound", True)

    bridge = DrawBridge(doc, ctx=ctx)
    with patch.object(bridge, "_try_native_move", return_value=False):
        assert bridge.move_slide(0, 2) is True

    dest = pages.getByIndex(2)
    neighbour = pages.getByIndex(0)
    assert dest.getPropertyValue("Effect").value == "DISSOLVE"
    assert dest.getPropertyValue("TransitionDuration") == 1.5
    assert dest.getPropertyValue("Sound") is True
    assert neighbour.getPropertyValue("Effect").value == "NONE"
    assert neighbour.getPropertyValue("TransitionDuration") != 1.5
    assert neighbour.getPropertyValue("Sound") == ""


@native_test
@with_native_doc("impress")
def test_slide_move_and_front_add_are_each_one_undo_step(ctx, doc):
    """Multi-command slide_move is one undo step, and so is slide_add(page=0) with a native or fallback move."""
    pages = doc.getDrawPages()
    while pages.getCount() < 4:
        pages.insertNewByIndex(pages.getCount() - 1)
    for idx, name in enumerate(("A", "B", "C", "D")):
        _rename(pages.getByIndex(idx), name)

    um = doc.getUndoManager()
    um.clear()

    moved = _exec(doc, ctx, "slide_move", {"from_page": 0, "to_page": 2})
    assert moved.get("status") == "ok", moved
    assert _names(pages) == ["B", "C", "A", "D"]
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, f"expected 1 undo step after slide_move(0, 2), got {titles!r}"

    um.undo()
    assert _names(pages) == ["A", "B", "C", "D"]
    assert tuple(um.getAllUndoActionTitles() or ()) == ()

    for native in (True, False):
        um.clear()
        if native:
            added = _exec(doc, ctx, "slide_add", {"page": 0, "layout": "blank"})
        else:
            with patch.object(DrawBridge, "_try_native_move", return_value=False):
                added = _exec(doc, ctx, "slide_add", {"page": 0, "layout": "blank"})
        assert added.get("status") == "ok", added
        assert pages.getCount() == 5
        assert pages.getByIndex(1).Name == "A"
        titles = tuple(um.getAllUndoActionTitles() or ())
        assert len(titles) == 1, f"expected 1 undo step after slide_add(page=0), native={native}, got {titles!r}"
        assert "Insert slide" in titles[0], titles

        um.undo()
        assert _names(pages) == ["A", "B", "C", "D"], native
        um.redo()
        assert pages.getCount() == 5
        assert pages.getByIndex(1).Name == "A"
        um.undo()
        assert _names(pages) == ["A", "B", "C", "D"], native


@native_test
@with_native_doc("impress")
def test_slide_move_native_rollback_restores_deck_and_undo_stack(ctx, doc):
    """A failed second MovePage dispatch rolls back cleanly at top level and inside an outer undo group."""
    import plugin.draw.bridge as bridge_mod
    from plugin.doc.compound_undo import WriterCompoundUndo

    pages = doc.getDrawPages()
    while pages.getCount() < 4:
        pages.insertNewByIndex(pages.getCount() - 1)
    for idx, name in enumerate(("A", "B", "C", "D")):
        _rename(pages.getByIndex(idx), name)

    real_dispatch = bridge_mod.execute_dispatch

    def _fail_second_move():
        seen = [0]

        def _flaky(uno_ctx, controller, cmd, args=()):
            if cmd.startswith(".uno:MovePage") and bridge_mod._is_slide_sorter(controller):
                seen[0] += 1
                if seen[0] == 2:
                    raise RuntimeError("second dispatch fails")
            return real_dispatch(uno_ctx, controller, cmd, args)

        return seen, _flaky

    um = doc.getUndoManager()
    bridge = bridge_mod.DrawBridge(doc, ctx=ctx)

    # Top level: failed second command rolls back via undo, leaving ABCD with empty undo and redo stacks.
    um.clear()
    seen_top, flaky_top = _fail_second_move()
    with patch.object(bridge_mod, "execute_dispatch", side_effect=flaky_top):
        assert bridge._try_native_move(0, 2) is False
    assert seen_top[0] >= 2
    assert _names(pages) == ["A", "B", "C", "D"]
    assert tuple(um.getAllUndoActionTitles() or ()) == ()
    assert tuple(um.getAllRedoActionTitles() or ()) == ()

    # Inside an outer undo group: rollback_if_top defers to the outer group, so the reverse move
    # must be recorded too; one Undo after the outer group closes must still leave ABCD.
    um.clear()
    seen_nested, flaky_nested = _fail_second_move()
    with patch.object(bridge_mod, "execute_dispatch", side_effect=flaky_nested):
        with WriterCompoundUndo(doc, "outer"):
            assert bridge._try_native_move(0, 2) is False
    assert seen_nested[0] >= 2
    assert _names(pages) == ["A", "B", "C", "D"]
    assert um.isUndoPossible()
    um.undo()
    assert _names(pages) == ["A", "B", "C", "D"]


def _shape_types(page):
    return [str(page.getByIndex(i).getShapeType()).rsplit(".", 1)[-1] for i in range(page.getCount())]


@native_test
def test_slide_add_is_one_undo_step_uno(ctx):
    """insert_slide_with_undo records one step, keeps shape selection with activate=False, and round-trips undo/redo."""
    with open_draw_doc(ctx, "impress") as doc:
        pages = doc.getDrawPages()
        _rename(pages.getByIndex(0), "A")
        pages.insertNewByIndex(0)
        _rename(pages.getByIndex(1), "B")
        marker = doc.createInstance("com.sun.star.drawing.RectangleShape")
        marker.setPosition(Point(1000, 1000))
        marker.setSize(Size(2000, 1000))
        pages.getByIndex(0).add(marker)
        controller = doc.getCurrentController()
        controller.setCurrentPage(pages.getByIndex(0))
        controller.select(marker)

        um = doc.getUndoManager()
        um.clear()

        added = _exec(doc, ctx, "slide_add", {"page": 1, "layout": "title_only", "activate": False})
        assert added.get("status") == "ok", added
        assert pages.getCount() == 3
        assert _names(pages)[0] == "A"
        assert _names(pages)[2] == "B"
        assert "TitleTextShape" in _shape_types(pages.getByIndex(1))
        assert uno_same(controller.getCurrentPage(), pages.getByIndex(0))
        sel = controller.getSelection()
        assert sel is not None and sel.getCount() == 1 and uno_same(sel.getByIndex(0), marker)
        titles = tuple(um.getAllUndoActionTitles() or ())
        assert len(titles) == 1, titles

        um.undo()
        assert _names(pages) == ["A", "B"]

        um.redo()
        assert pages.getCount() == 3
        assert _names(pages)[0] == "A"
        assert _names(pages)[2] == "B"
        assert "TitleTextShape" in _shape_types(pages.getByIndex(1))


@native_test
def test_slide_add_survives_native_edits_through_undo_redo_uno(ctx):
    """Native edits on an added slide survive undo x2 and redo x2 without losing the page."""
    with open_draw_doc(ctx, "impress") as doc:
        pages = doc.getDrawPages()
        _rename(pages.getByIndex(0), "Base")
        um = doc.getUndoManager()
        um.clear()

        added = _exec(doc, ctx, "slide_add", {"layout": "title_only"})
        assert added.get("status") == "ok", added
        assert pages.getCount() == 2
        new_page = pages.getByIndex(1)
        assert new_page.getCount() >= 1
        placeholder = new_page.getByIndex(0)
        placeholder.Name = "RenamedTitle"
        assert len(tuple(um.getAllUndoActionTitles() or ())) == 2

        um.undo()
        um.undo()
        assert _names(pages) == ["Base"]

        um.redo()
        um.redo()
        assert pages.getCount() == 2
        assert pages.getByIndex(1).getByIndex(0).Name == "RenamedTitle"


@native_test
def test_slide_duplicate_is_one_undo_step_uno(ctx):
    """duplicate_slide_with_undo records one step and round-trips through undo and redo."""
    with open_draw_doc(ctx, "impress") as doc:
        pages = doc.getDrawPages()
        _rename(pages.getByIndex(0), "A")
        pages.insertNewByIndex(0)
        _rename(pages.getByIndex(1), "B")
        box = doc.createInstance("com.sun.star.drawing.RectangleShape")
        box.setPosition(Point(1000, 1000))
        box.setSize(Size(2000, 1000))
        pages.getByIndex(0).add(box)
        box.setString("BoxA")

        um = doc.getUndoManager()
        um.clear()

        dup = _exec(doc, ctx, "slide_duplicate", {"page": 0, "activate": True})
        assert dup.get("status") == "ok", dup
        assert pages.getCount() == 3
        assert len(tuple(um.getAllUndoActionTitles() or ())) == 1
        assert any(s.getString() == "BoxA" for s in settled_shapes(pages.getByIndex(1)))

        um.undo()
        assert _names(pages) == ["A", "B"]

        um.redo()
        assert pages.getCount() == 3
        assert any(s.getString() == "BoxA" for s in settled_shapes(pages.getByIndex(1)))


@native_test
def test_slide_duplicate_one_slide_deck_uno(ctx):
    """_select_only_slide handles a one-slide deck for duplicate_slide_with_undo."""
    with open_draw_doc(ctx, "impress") as doc:
        pages = doc.getDrawPages()
        assert pages.getCount() == 1
        box = doc.createInstance("com.sun.star.drawing.RectangleShape")
        box.setPosition(Point(1000, 1000))
        box.setSize(Size(2000, 1000))
        pages.getByIndex(0).add(box)
        box.setString("SoloBox")

        um = doc.getUndoManager()
        um.clear()

        dup = _exec(doc, ctx, "slide_duplicate", {"page": 0, "activate": True})
        assert dup.get("status") == "ok", dup
        assert pages.getCount() == 2
        assert len(tuple(um.getAllUndoActionTitles() or ())) == 1
        assert any(s.getString() == "SoloBox" for s in settled_shapes(pages.getByIndex(1)))

        um.undo()
        assert pages.getCount() == 1

        um.redo()
        assert pages.getCount() == 2
        assert any(s.getString() == "SoloBox" for s in settled_shapes(pages.getByIndex(1)))


@native_test
def test_slide_set_layout_undo_restores_layout_and_placeholders_uno(ctx):
    """assign_layout_with_undo records one step that restores layout id and placeholders."""
    with open_draw_doc(ctx, "impress") as doc:
        added = _exec(doc, ctx, "slide_add", {"layout": "text"})
        assert added.get("status") == "ok", added
        idx = added["active_page_index"]
        page = doc.getDrawPages().getByIndex(idx)
        assert page.Layout == 1
        assert _shape_types(page) == ["TitleTextShape", "OutlinerShape"]

        um = doc.getUndoManager()
        um.clear()

        res = _exec(doc, ctx, "slide_set_layout", {"page": idx, "layout": "two_column_text"})
        assert res.get("status") == "ok", res
        assert len(tuple(um.getAllUndoActionTitles() or ())) == 1
        assert page.Layout == 3
        assert _shape_types(page) == ["TitleTextShape", "OutlinerShape", "OutlinerShape"]

        um.undo()
        assert page.Layout == 1
        assert _shape_types(page) == ["TitleTextShape", "OutlinerShape"]

        um.redo()
        assert page.Layout == 3
        assert _shape_types(page) == ["TitleTextShape", "OutlinerShape", "OutlinerShape"]


@native_test
@with_native_doc("impress", hidden=False)
def test_slide_set_layout_in_notes_view_leaves_notes_page_uno(ctx, doc):
    """In Notes view, _shows_slides skips .uno:AssignLayout so the notes page keeps layout 21."""
    controller = doc.getCurrentController()
    page = doc.getDrawPages().getByIndex(0)
    try:
        execute_dispatch(ctx, controller, ".uno:NotesMode")
        process_events_to_idle(ctx, rounds=2, force=True)
        mode = controller.getPropertyValue("DrawViewMode")
        assert str(getattr(mode, "value", mode)) == "NOTES"
        assert page.getNotesPage().Layout == 21

        res = _exec(doc, ctx, "slide_set_layout", {"page": 0, "layout": "title_only"})
        assert res.get("status") == "ok", res
        assert page.Layout == 19
        assert page.getNotesPage().Layout == 21
    finally:
        execute_dispatch(ctx, controller, ".uno:NormalMultiPaneGUI")
        if _is_slide_sorter(controller):
            _settle_view_switch(ctx, controller, want_sorter=False)
        process_events_to_idle(ctx, rounds=2, force=True)


@native_test
@with_native_doc("impress", hidden=False)
def test_get_active_page_index_in_notes_view_uno(ctx, doc):
    """In Notes view, get_active_page_index() reports the slide whose notes page is shown."""
    pages = doc.getDrawPages()
    while pages.getCount() < 3:
        pages.insertNewByIndex(pages.getCount())
    controller = doc.getCurrentController()
    bridge = DrawBridge(doc, ctx=ctx)
    try:
        controller.setCurrentPage(pages.getByIndex(2))
        process_events_to_idle(ctx, rounds=2, force=True)
        assert bridge.get_active_page_index() == 2

        execute_dispatch(ctx, controller, ".uno:NotesMode")
        process_events_to_idle(ctx, rounds=2, force=True)
        assert _draw_view_mode_name(controller) == "NOTES"
        assert bridge.get_active_page_index() == 2

        controller.setCurrentPage(pages.getByIndex(1))
        process_events_to_idle(ctx, rounds=2, force=True)
        assert bridge.get_active_page_index() == 1

        controller.setCurrentPage(pages.getByIndex(0).getNotesPage())
        process_events_to_idle(ctx, rounds=2, force=True)
        assert bridge.get_active_page_index() == 0

        controller.setCurrentPage(pages.getByIndex(2).getNotesPage())
        process_events_to_idle(ctx, rounds=2, force=True)
        execute_dispatch(ctx, controller, ".uno:NotesMasterPage")
        process_events_to_idle(ctx, rounds=2, force=True)
        assert controller.getPropertyValue("IsMasterPageMode") is True
        assert bridge.get_active_page_index() == 0
    finally:
        execute_dispatch(ctx, controller, ".uno:NormalMultiPaneGUI")
        if _is_slide_sorter(controller):
            _settle_view_switch(ctx, controller, want_sorter=False)
        process_events_to_idle(ctx, rounds=2, force=True)


@native_test
def test_slide_add_does_not_copy_source_footer_or_transition_uno(ctx):
    """Native slide_add resets header/footer, transition, advance, and notes settings copied by CreatePage."""
    with open_draw_doc(ctx, "impress") as doc:
        pages = doc.getDrawPages()
        src = pages.getByIndex(0)
        assert _exec(
            doc,
            ctx,
            "slide_set_header_footer",
            {"page": 0, "footer": "Confidential", "page_number_visible": True, "date_time": "2026-12-25"},
        ).get("status") == "ok"
        assert _exec(
            doc,
            ctx,
            "slide_set_transition",
            {"page": 0, "effect": "dissolve", "speed": "slow", "duration": 5, "advance": "auto"},
        ).get("status") == "ok"
        src_notes = src.getNotesPage()
        src_notes.setPropertyValue("HeaderText", "NotesHdr")
        src_notes.setPropertyValue("FooterText", "NotesFtr")
        src_notes.setPropertyValue("IsPageNumberVisible", True)

        um = doc.getUndoManager()
        um.clear()

        added = _exec(doc, ctx, "slide_add", {"layout": "title_only", "activate": False})
        assert added.get("status") == "ok", added
        assert pages.getCount() == 2
        assert len(tuple(um.getAllUndoActionTitles() or ())) == 1

        def _assert_fresh(slide):
            assert slide.getPropertyValue("FooterText") == ""
            assert slide.getPropertyValue("IsFooterVisible") is True
            assert slide.getPropertyValue("IsPageNumberVisible") is False
            assert slide.getPropertyValue("DateTimeText") == ""
            assert slide.getPropertyValue("DateTimeFormat") == 4
            assert slide.getPropertyValue("Effect").value == "NONE"
            assert slide.getPropertyValue("Speed").value == "MEDIUM"
            assert slide.getPropertyValue("Change") == 0
            assert slide.getPropertyValue("Duration") == 1
            assert slide.getPropertyValue("HighResDuration") == 1.0
            notes = slide.getNotesPage()
            assert notes.getPropertyValue("HeaderText") == ""
            assert notes.getPropertyValue("FooterText") == ""
            assert notes.getPropertyValue("IsPageNumberVisible") is False

        _assert_fresh(pages.getByIndex(1))

        um.undo()
        assert pages.getCount() == 1

        um.redo()
        assert pages.getCount() == 2
        _assert_fresh(pages.getByIndex(1))


@native_test
def test_draw_slide_move_preserves_duplicated_shapes_table_rotation_comment_and_single_undo(ctx):
    """Moving a Draw page made by slide_duplicate keeps shapes (including lines/polygons/measure), table, one comment, and one undo step."""
    with guard_page_comment_mutations(ctx), guard_draw_page_exchange(ctx), open_draw_doc(ctx, "draw") as doc:
        pages = doc.getDrawPages()
        p0 = pages.getByIndex(0)
        p0.Name = "Source"

        rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
        rect.setPosition(Point(2000, 3000))
        rect.setSize(Size(3000, 2000))
        p0.add(rect)
        rect.Name = "Box30x20"

        rot = doc.createInstance("com.sun.star.drawing.RectangleShape")
        rot.setPosition(Point(7000, 3000))
        rot.setSize(Size(4000, 2000))
        p0.add(rot)
        rot.Name = "Tilted"
        rot.setPropertyValue("RotateAngle", 4500)

        line = doc.createInstance("com.sun.star.drawing.LineShape")
        line.setPosition(Point(1000, 1000))
        line.setSize(Size(5000, 2500))
        p0.add(line)
        line.Name = "DiagLine"

        rline = doc.createInstance("com.sun.star.drawing.LineShape")
        rline.setPosition(Point(1000, 15000))
        rline.setSize(Size(5000, 2500))
        p0.add(rline)
        rline.Name = "RotLine"
        rline.setPropertyValue("RotateAngle", 2000)

        poly = doc.createInstance("com.sun.star.drawing.PolyPolygonShape")
        p0.add(poly)
        poly.Name = "Triangle"
        uno.invoke(
            poly,
            "setPropertyValue",
            ("PolyPolygon", uno.Any("[][]com.sun.star.awt.Point", ((Point(4000, 4000), Point(9000, 4000), Point(6500, 8000)),))),
        )

        pline = doc.createInstance("com.sun.star.drawing.PolyLineShape")
        p0.add(pline)
        pline.Name = "ZigZag"
        uno.invoke(
            pline,
            "setPropertyValue",
            (
                "PolyPolygon",
                uno.Any(
                    "[][]com.sun.star.awt.Point",
                    ((Point(11000, 6000), Point(13000, 8000), Point(15000, 6500), Point(17000, 9500)),),
                ),
            ),
        )

        measure = doc.createInstance("com.sun.star.drawing.MeasureShape")
        p0.add(measure)
        measure.Name = "DimLine"
        measure.setPropertyValue("StartPosition", Point(14000, 13000))
        measure.setPropertyValue("EndPosition", Point(19000, 14500))

        tbl_res = _exec(
            doc,
            ctx,
            "table_insert",
            {"page": 0, "rows": 2, "columns": 2, "x": 2000, "y": 8000, "width": 12000, "height": 5000},
            doc_type="draw",
        )
        assert tbl_res.get("status") == "ok", tbl_res
        comm_res = _exec(
            doc,
            ctx,
            "page_comment_add",
            {"page": 0, "author": "Dana", "text": "Check page geometry"},
            doc_type="draw",
        )
        assert comm_res.get("status") == "ok", comm_res

        # Duplicate page 0 so every shape on page 1 comes from duplicate() (mxCreatedObj == nullptr).
        dup_res = _exec(doc, ctx, "slide_duplicate", {"page": 0}, doc_type="draw")
        assert dup_res.get("status") == "ok", dup_res
        pages.getByIndex(1).Name = "Duplicated"
        add_res = _exec(doc, ctx, "slide_add", {"activate": False}, doc_type="draw")
        assert add_res.get("status") == "ok", add_res
        pages.getByIndex(2).Name = "Target"

        def _page_geometry(page):
            items = []
            ann_pins = 0
            for idx in range(int(page.getCount())):
                shp = page.getByIndex(idx)
                stype = str(shp.getShapeType() or "")
                if stype == "com.sun.star.drawing.AnnotationShape":
                    ann_pins += 1
                    continue
                pos = shp.getPosition()
                sz = shp.getSize()
                angle = shp.getPropertyValue("RotateAngle") if shp.getPropertySetInfo().hasPropertyByName("RotateAngle") else None
                items.append((stype, shp.Name, (pos.X, pos.Y), (sz.Width, sz.Height), angle))
            anns = [(a.Author, a.TextRange.getString()) for a in iter_page_annotations(page)]
            return items, anns, ann_pins

        before_items, before_anns, _before_pins = _page_geometry(pages.getByIndex(1))
        assert len(before_items) == 8, before_items
        assert before_anns == [("Dana", "Check page geometry")]

        um = doc.getUndoManager()
        um.clear()

        moved = _exec(doc, ctx, "slide_move", {"from_page": 1, "to_page": 2}, doc_type="draw")
        assert moved.get("status") == "ok", moved
        assert _names(pages) == ["Source", "Target", "Duplicated"]

        after_items, after_anns, after_pins = _page_geometry(pages.getByIndex(2))
        assert after_items == before_items, f"moved geometry changed:\nbefore={before_items}\nafter={after_items}"
        assert after_anns == [("Dana", "Check page geometry")]
        assert after_pins <= 1, f"expected at most 1 comment pin, got {after_pins}"
        # Old slot must have neither shapes nor comments left behind.
        old_items, old_anns, old_pins = _page_geometry(pages.getByIndex(1))
        assert old_items == [] and old_anns == [] and old_pins == 0

        titles = tuple(um.getAllUndoActionTitles() or ())
        assert len(titles) == 1, f"expected 1 undo step, got {titles!r}"

        um.undo()
        assert _names(pages) == ["Source", "Duplicated", "Target"]
        undone_items, undone_anns, _undone_pins = _page_geometry(pages.getByIndex(1))
        assert undone_items == before_items
        assert undone_anns == [("Dana", "Check page geometry")]


@native_test
def test_draw_slide_add_front_keeps_line_size(ctx):
    """Inserting a page at index 0 in Draw keeps a line's size on the shifted page even with a fresh UNO wrapper."""
    with open_draw_doc(ctx, "draw") as doc:
        pages = doc.getDrawPages()
        p0 = pages.getByIndex(0)
        p0.Name = "Original"
        line = doc.createInstance("com.sun.star.drawing.LineShape")
        line.setPosition(Point(1000, 1000))
        line.setSize(Size(5000, 2500))
        p0.add(line)
        line.Name = "FrontLine"
        del line
        gc.collect()

        added = _exec(doc, ctx, "slide_add", {"page": 0, "activate": False}, doc_type="draw")
        assert added.get("status") == "ok", added
        assert int(pages.getCount()) == 2
        shifted = pages.getByIndex(1)
        assert shifted.Name == "Original"
        assert int(shifted.getCount()) == 1
        moved_line = shifted.getByIndex(0)
        pos, sz = moved_line.getPosition(), moved_line.getSize()
        assert (pos.X, pos.Y) == (1000, 1000)
        assert (sz.Width, sz.Height) == (5000, 2500)


@native_test
def test_impress_fallback_move_keeps_picture_hand_moved_title_and_auto_placeholder_link(ctx):
    """Impress fallback move across layouts keeps hand-moved titles, pictures, and auto placeholder dependence."""
    from plugin.draw.bridge import DrawBridge

    with guard_draw_page_exchange(ctx), open_draw_doc(ctx, "impress") as doc:
        pages = doc.getDrawPages()
        assert _exec(doc, ctx, "slide_set_layout", {"page": 0, "layout": "text"}).get("status") == "ok"
        assert _exec(doc, ctx, "placeholder_set_text", {"page": 0, "role": "title", "text": "Moved Title"}).get("status") == "ok"
        p0 = pages.getByIndex(0)
        p0.Name = "PicSlide"
        title = p0.getByIndex(0)
        title.setPosition(Point(5000, 6000))
        title.setSize(Size(10000, 2000))
        p0.remove(p0.getByIndex(1))
        pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
        p0.add(pic)
        pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
        pic.setPosition(Point(3000, 7000))
        pic.setSize(Size(4000, 3000))

        assert _exec(doc, ctx, "slide_add", {"layout": "blank", "activate": False}).get("status") == "ok"
        pages.getByIndex(1).Name = "BlankSlide"

        assert _exec(doc, ctx, "slide_add", {"layout": "text", "activate": False}).get("status") == "ok"
        assert _exec(doc, ctx, "placeholder_set_text", {"page": 2, "role": "body", "text": "Auto Body"}).get("status") == "ok"
        pages.getByIndex(2).Name = "AutoSlide"

        assert p0.getByIndex(0).getPropertyValue("IsPlaceholderDependent") is False
        assert pages.getByIndex(2).getByIndex(1).getPropertyValue("IsPlaceholderDependent") is True

        def _box(shape):
            pos, sz = shape.getPosition(), shape.getSize()
            return ((pos.X, pos.Y), (sz.Width, sz.Height))

        um = doc.getUndoManager()
        um.clear()

        bridge = DrawBridge(doc, ctx=ctx)
        with patch.object(bridge, "_try_native_move", return_value=False):
            assert bridge.move_slide(0, 2) is True

        assert _names(pages) == ["BlankSlide", "AutoSlide", "PicSlide"]
        moved_pic_slide = pages.getByIndex(2)
        assert int(moved_pic_slide.getCount()) == 2
        assert _box(moved_pic_slide.getByIndex(0)) == ((5000, 6000), (10000, 2000))
        assert moved_pic_slide.getByIndex(0).getPropertyValue("IsPlaceholderDependent") is False
        assert _box(moved_pic_slide.getByIndex(1)) == ((3000, 7000), (4000, 3000))
        assert moved_pic_slide.getByIndex(1).getPropertyValue("IsPlaceholderDependent") is False
        assert pages.getByIndex(1).getByIndex(1).getPropertyValue("IsPlaceholderDependent") is True

        um.undo()
        assert _names(pages) == ["PicSlide", "BlankSlide", "AutoSlide"]
        undone_pic_slide = pages.getByIndex(0)
        assert int(undone_pic_slide.getCount()) == 2
        assert _box(undone_pic_slide.getByIndex(0)) == ((5000, 6000), (10000, 2000))
        assert undone_pic_slide.getByIndex(0).getPropertyValue("IsPlaceholderDependent") is False
        assert _box(undone_pic_slide.getByIndex(1)) == ((3000, 7000), (4000, 3000))
        assert undone_pic_slide.getByIndex(1).getPropertyValue("IsPlaceholderDependent") is False
        assert pages.getByIndex(2).getByIndex(1).getPropertyValue("IsPlaceholderDependent") is True


@native_test
def test_user_edits_text_false_in_normal_and_outline_views(ctx):
    """user_edits_text is False when nothing is open for typing in Normal or Outline view."""
    from plugin.draw.bridge import _OUTLINE_VIEW_IMPL

    with open_draw_doc(ctx, "impress") as doc:
        ctrl = doc.getCurrentController()
        bridge = DrawBridge(doc, ctx=ctx)
        assert bridge.user_edits_text() is False

        execute_dispatch(ctx, ctrl, ".uno:OutlineMode")
        for _idx in range(5):
            process_events_to_idle(ctx, rounds=1, force=True)
            sub = ctrl.getPropertyValue("SubController")
            if sub is not None and sub.getImplementationName() == _OUTLINE_VIEW_IMPL:
                break
        sub = ctrl.getPropertyValue("SubController")
        assert sub is not None and sub.getImplementationName() == _OUTLINE_VIEW_IMPL
        assert bridge.user_edits_text() is False


@native_test
def test_fallback_slide_move_keeps_flipped_shape_geometry(ctx):
    """Fallback slide_add(page=0) and slide_move keep flipped and rotated custom shapes in place."""
    from plugin.draw.tree import shape_geometry

    def _geoms(page):
        return {
            page.getByIndex(i).Name: shape_geometry(page.getByIndex(i))
            for i in range(page.getCount())
            if page.getByIndex(i).Name in ("FY", "FXY", "FX_ROT")
        }

    with guard_draw_page_exchange(ctx), open_draw_doc(ctx, "draw") as doc:
        for name, extra in (
            ("FY", {"y": 6000, "flip_v": True}),
            ("FXY", {"y": 10000, "flip_h": True, "flip_v": True}),
            ("FX_ROT", {"y": 7000, "flip_h": True, "rotation_angle": 30}),
        ):
            res = _exec(
                doc,
                ctx,
                "shape_upsert",
                {"action": "create", "shape_type": "isosceles-triangle", "name": name, "x": 3000, "width": 4000, "height": 2000, **extra},
                doc_type="draw",
            )
            assert res.get("status") == "ok", res

        before = _geoms(doc.getDrawPages().getByIndex(0))
        assert set(before) == {"FY", "FXY", "FX_ROT"}

        added = _exec(doc, ctx, "slide_add", {"page": 0, "layout": "blank"}, doc_type="draw")
        assert added.get("status") == "ok", added
        after_add = _geoms(doc.getDrawPages().getByIndex(1))
        for name in ("FY", "FXY", "FX_ROT"):
            for key in ("x", "y", "width", "height"):
                assert after_add[name][key] == before[name][key], (name, key, before[name], after_add[name])

        moved = _exec(doc, ctx, "slide_move", {"from_page": 1, "to_page": 0}, doc_type="draw")
        assert moved.get("status") == "ok", moved
        after_move = _geoms(doc.getDrawPages().getByIndex(0))
        for name in ("FY", "FXY", "FX_ROT"):
            for key in ("x", "y", "width", "height"):
                assert after_move[name][key] == before[name][key], (name, key, before[name], after_move[name])
