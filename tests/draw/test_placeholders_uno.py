# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO assertions for slide_add default layout + placeholder fill.

``insertNewByIndex`` alone leaves Layout=20 with no shapes, so
placeholder_list/placeholder_set_text would see available=[]. A default
slide_add applies layout 'text' (id 1) synchronously, and these tests pin
the Title and Content placeholders that gives.
"""

from typing import Any

from com.sun.star.text.ControlCharacter import LINE_BREAK, PARAGRAPH_BREAK
import uno

from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.draw.draw_tool_helpers import exec_tool


@native_test
@with_native_doc("impress")
def test_add_slide_default_text_layout_placeholders_and_roles(ctx, doc):
    """Fresh slide_add (no blank) gets Title+Content placeholders; role set works."""
    added = exec_tool(doc, ctx, "slide_add", {})
    assert added.get("status") == "ok", added
    assert added.get("layout") == "text", added
    page_idx = added["active_page_index"]
    assert page_idx == doc.getDrawPages().getCount() - 1, added
    page = doc.getDrawPages().getByIndex(page_idx)
    assert page.Layout == 1, "Layout=%s page_idx=%s added=%s" % (page.Layout, page_idx, added)
    assert page.getCount() >= 2

    listed = exec_tool(doc, ctx, "placeholder_list", {"page": page_idx})
    assert listed.get("status") == "ok", listed
    assert listed.get("count") >= 2, listed

    title = exec_tool(
        doc, ctx, "placeholder_set_text", {"page": page_idx, "role": "title", "text": "Probe Title"}
    )
    assert title.get("status") == "ok", title
    body = exec_tool(
        doc, ctx, "placeholder_set_text", {"page": page_idx, "role": "body", "text": "Probe Body"}
    )
    assert body.get("status") == "ok", body
    assert title.get("index") != body.get("index")

    read_title = exec_tool(doc, ctx, "placeholder_get_text", {"page": page_idx, "role": "title"})
    read_body = exec_tool(doc, ctx, "placeholder_get_text", {"page": page_idx, "role": "body"})
    assert read_title.get("text") == "Probe Title", read_title
    assert read_body.get("text") == "Probe Body", read_body


@native_test
@with_native_doc("impress")
def test_add_slide_blank_and_none_escape_empty(ctx, doc):
    """layout=blank / none keep the empty-page contract."""
    for layout_name in ("blank", "none"):
        added = exec_tool(doc, ctx, "slide_add", {"layout": layout_name})
        assert added.get("status") == "ok", added
        assert added.get("layout") == "blank", added
        page_idx = added["active_page_index"]
        assert page_idx == doc.getDrawPages().getCount() - 1, added
        page = doc.getDrawPages().getByIndex(page_idx)
        # blank/none assign AUTOLAYOUT_NONE (20); id 11 would be an OLE layout.
        assert page.Layout == 20, "Layout=%s added=%s" % (page.Layout, added)
        assert page.getCount() == 0, "shapes=%s Layout=%s added=%s" % (page.getCount(), page.Layout, added)
        listed = exec_tool(doc, ctx, "placeholder_list", {"page": page_idx})
        assert listed.get("status") == "ok", listed
        assert listed.get("count") == 0, listed
        miss = exec_tool(
            doc, ctx, "placeholder_set_text", {"page": page_idx, "role": "title", "text": "nope"}
        )
        assert miss.get("status") == "error", miss
        details = miss.get("details") or {}
        assert details.get("available") == [], miss
        assert details.get("suggest_layout") == "text", miss
        assert details.get("shape_text_count") == 0, miss
        assert miss.get("suggested_call") == {
            "tool": "delegate_to_subagent",
            "arguments": {"domain": "slide_layouts", "task": f"set layout 'text' on page {page_idx}"},
        }, miss


@native_test
@with_native_doc("impress")
def test_slide_layout_set_text_creates_placeholders_synchronously(ctx, doc):
    """Root-cause path: Layout=1 instantiates placeholders with no event loop."""
    added = exec_tool(doc, ctx, "slide_add", {"layout": "blank"})
    page_idx = added["active_page_index"]
    listed = exec_tool(doc, ctx, "placeholder_list", {"page": page_idx})
    assert listed.get("count") == 0, listed

    applied = exec_tool(doc, ctx, "slide_set_layout", {"page": page_idx, "layout": "text"})
    assert applied.get("status") == "ok", applied
    assert applied.get("layout") == "text"
    page = doc.getDrawPages().getByIndex(page_idx)
    assert page.Layout == 1
    assert page.getCount() >= 2
    listed = exec_tool(doc, ctx, "placeholder_list", {"page": page_idx})
    assert listed.get("count") >= 2, listed


@native_test
@with_native_doc("impress", reuse=False)
def test_placeholder_set_text_rich_undo_redo_uno(ctx, doc):
    """Replacing rich body text (mixed bullets, bold, link, soft break, Asian run, overline/relief, empty para) restores everything on Undo."""
    page = doc.getDrawPages().getByIndex(0)
    page.Layout = 1
    body = next(
        page.getByIndex(i)
        for i in range(page.getCount())
        if "OutlinerShape" in page.getByIndex(i).getShapeType()
    )
    xtext = body.getText()
    cur = xtext.createTextCursor()

    # Paragraph 0: bullet OFF, bold word, URL hyperlink, and soft LINE_BREAK inside same paragraph.
    p0_start = xtext.createTextCursorByRange(cur)
    xtext.insertString(cur, "Lead ", False)
    cur.collapseToEnd()
    bold_start = xtext.createTextCursorByRange(cur)
    xtext.insertString(cur, "strong", False)
    bold_rng = xtext.createTextCursorByRange(bold_start)
    bold_rng.gotoRange(cur.getEnd(), True)
    bold_rng.setPropertyValue("CharWeight", 150.0)
    cur.collapseToEnd()
    plain_start = xtext.createTextCursorByRange(cur)
    xtext.insertString(cur, " ", False)
    plain_rng = xtext.createTextCursorByRange(plain_start)
    plain_rng.gotoRange(cur.getEnd(), True)
    plain_rng.setPropertyValue("CharWeight", 100.0)
    cur.collapseToEnd()
    url_field = doc.createInstance("com.sun.star.text.TextField.URL")
    url_field.setPropertyValue("URL", "https://example.org/spec")
    url_field.setPropertyValue("Representation", "Spec")
    xtext.insertTextContent(cur, url_field, False)
    cur.collapseToEnd()
    xtext.insertControlCharacter(cur, LINE_BREAK, False)
    cur.collapseToEnd()
    xtext.insertString(cur, "same para line 2", False)
    p0_rng = xtext.createTextCursorByRange(p0_start)
    p0_rng.gotoRange(cur.getEnd(), True)
    p0_rng.setPropertyValue("NumberingIsNumber", False)

    # Paragraph 1: bullet ON at level 1, italic + Asian run + overline/relief run.
    cur.collapseToEnd()
    xtext.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.collapseToEnd()
    sub_start = xtext.createTextCursorByRange(cur)
    xtext.insertString(cur, "Nested ", False)
    sub_rng = xtext.createTextCursorByRange(sub_start)
    sub_rng.gotoRange(cur.getEnd(), True)
    sub_rng.setPropertyValue("NumberingLevel", 1)
    sub_rng.setPropertyValue("NumberingIsNumber", True)
    sub_rng.setPropertyValue("CharPosture", uno.Enum("com.sun.star.awt.FontSlant", "ITALIC"))
    cur.collapseToEnd()
    cjk_start = xtext.createTextCursorByRange(cur)
    xtext.insertString(cur, "日本語", False)
    cjk_rng = xtext.createTextCursorByRange(cjk_start)
    cjk_rng.gotoRange(cur.getEnd(), True)
    cjk_rng.setPropertyValue("CharHeightAsian", 60.0)
    cjk_rng.setPropertyValue("CharWeightAsian", 150.0)
    cur.collapseToEnd()
    ov_start = xtext.createTextCursorByRange(cur)
    xtext.insertString(cur, " themed", False)
    ov_rng = xtext.createTextCursorByRange(ov_start)
    ov_rng.gotoRange(cur.getEnd(), True)
    ov_rng.setPropertyValue("CharHeightAsian", 32.0)
    ov_rng.setPropertyValue("CharWeightAsian", 100.0)
    ov_rng.setPropertyValue("CharOverline", 1)
    ov_rng.setPropertyValue("CharRelief", 1)

    # Paragraph 2: empty paragraph with custom CharHeight=44.0.
    cur.collapseToEnd()
    xtext.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.collapseToEnd()
    xtext.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.collapseToEnd()
    xtext.insertString(cur, "Tail", False)
    penum_setup = body.createEnumeration()
    paras_setup = []
    while enum_has_more(penum_setup):
        paras_setup.append(penum_setup.nextElement())
    paras_setup[2].setPropertyValue("CharHeight", 44.0)

    def _inspect() -> list[tuple[Any, Any, list[tuple[str, str, float, float, str, float, float, int, int, str | None]]]]:
        out = []
        penum = body.createEnumeration()
        while enum_has_more(penum):
            para = penum.nextElement()
            is_num = bool(para.getPropertyValue("NumberingIsNumber"))
            level = para.getPropertyValue("NumberingLevel")
            runs = []
            renum = para.createEnumeration()
            while enum_has_more(renum):
                port = renum.nextElement()
                ptype = port.getPropertyValue("TextPortionType")
                url = port.getPropertyValue("TextField").getPropertyValue("URL") if ptype == "TextField" else None
                runs.append((
                    ptype,
                    port.getString(),
                    float(port.getPropertyValue("CharHeight")),
                    float(port.getPropertyValue("CharWeight")),
                    str(port.getPropertyValue("CharPosture").value),
                    float(port.getPropertyValue("CharHeightAsian")),
                    float(port.getPropertyValue("CharWeightAsian")),
                    int(port.getPropertyValue("CharOverline")),
                    int(port.getPropertyValue("CharRelief")),
                    url,
                ))
            out.append((is_num, level, runs))
        return out

    before = _inspect()
    assert len(before) == 4, before
    assert before[0][0] is False and before[1][0] is True
    assert any(r[1] == "\n" for r in before[0][2]), before[0][2]
    assert before[2][2][0][2] == 44.0, before[2]
    um = doc.getUndoManager()
    um.clear()

    res = exec_tool(doc, ctx, "placeholder_set_text", {"page": 0, "role": "body", "text": "Plain replacement"})
    assert res.get("status") == "ok", res
    assert body.getString() == "Plain replacement"
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, titles

    # No-op write leaves no extra step.
    res_same = exec_tool(doc, ctx, "placeholder_set_text", {"page": 0, "role": "body", "text": "Plain replacement"})
    assert res_same.get("status") == "ok", res_same
    assert tuple(um.getAllUndoActionTitles() or ()) == titles

    um.undo()
    assert _inspect() == before

    um.redo()
    assert body.getString() == "Plain replacement"
