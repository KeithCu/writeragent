# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
import zipfile

import uno

from plugin.doc.text_helpers import writable_char_names
from plugin.framework.uno_context import create_property_value, enum_has_more, get_desktop
from plugin.testing_runner import native_test
from plugin.writer import review_authors
from plugin.writer.edit_locks import enclosing_index
from plugin.writer.specialized.indexes import IndexesCreate
from plugin.writer.style_apply import ApplyStyle, StyleFormatText, target_cursors
from plugin.writer.styles import StyleUpdate
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from tests.writer.doc_builders import (
    accept_all_changes,
    body_paragraphs,
    body_texts,
    find_first,
    insert_named_table,
    list_redline_types,
    list_redlines,
    recording_as,
    reject_all_changes,
    reset_body,
    review_mode,
    strike_substring,
)
from tests.writer.roundtrip import roundtrip
from com.sun.star.awt.FontSlant import ITALIC
from com.sun.star.style.BreakType import PAGE_BEFORE


def _portion_fonts(text_obj):
    """Collect (text, font_props) for every non-empty Text portion in *text_obj*, descending into tables."""
    out = []
    para_enum = text_obj.createEnumeration()
    while enum_has_more(para_enum):
        el = para_enum.nextElement()
        if el.supportsService("com.sun.star.text.TextTable"):
            for cname in el.getCellNames():
                out.extend(_portion_fonts(el.getCellByName(cname).getText()))
            continue
        if not el.supportsService("com.sun.star.text.Paragraph"):
            continue
        p_enum = el.createEnumeration()
        while enum_has_more(p_enum):
            portion = p_enum.nextElement()
            if portion.getPropertyValue("TextPortionType") != "Text":
                continue
            s = portion.getString()
            if not s:
                continue
            out.append((s, {
                "CharFontName": str(portion.getPropertyValue("CharFontName")),
                "CharFontNameAsian": str(portion.getPropertyValue("CharFontNameAsian")),
                "CharFontNameComplex": str(portion.getPropertyValue("CharFontNameComplex")),
                "CharHeight": float(portion.getPropertyValue("CharHeight")),
                "CharWeight": float(portion.getPropertyValue("CharWeight")),
                "ParaLeftMargin": int(el.getPropertyValue("ParaLeftMargin")),
            }))
    return out


def _insert_table(doc, text, cur, rows=2, cols=2):
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(rows, cols)
    text.insertTextContent(cur, tbl, False)
    return tbl


@native_test
@with_native_doc("writer")
def test_style_format_text_full_document_reaches_tables_keeps_other_formatting_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("ParaLeftMargin", 1000)
    cur.setPropertyValue("CharFontName", "Liberation Serif")
    cur.setPropertyValue("CharHeight", 14.0)
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "Body text", False)

    tbl = _insert_table(doc, text, cur)
    c_a1 = tbl.getCellByName("A1").getText().createTextCursor()
    c_a1.setPropertyValue("CharFontName", "Liberation Mono")
    tbl.getCellByName("A1").getText().insertString(c_a1, "Cell A1", False)

    nested = _insert_table(doc, tbl.getCellByName("B2").getText(), tbl.getCellByName("B2").getText().createTextCursor(), 1, 1)
    c_n = nested.getCellByName("A1").getText().createTextCursor()
    c_n.setPropertyValue("CharFontName", "Liberation Mono")
    nested.getCellByName("A1").getText().insertString(c_n, "Nested", False)

    before = dict(_portion_fonts(text))
    res = StyleFormatText().execute(tool_ctx, properties={"CharFontName": "Arial"}, target="full_document", all_matches=False)
    assert res["status"] == "ok", res
    after = dict(_portion_fonts(text))
    for label in ("Body text", "Cell A1", "Nested"):
        assert after[label]["CharFontName"] == "Arial"
        assert after[label]["CharFontNameAsian"] == before[label]["CharFontNameAsian"]
        assert after[label]["CharFontNameComplex"] == before[label]["CharFontNameComplex"]
    assert after["Body text"]["CharHeight"] == 14.0
    assert after["Body text"]["CharWeight"] == 150.0
    assert after["Body text"]["ParaLeftMargin"] == 1000


@native_test
@with_native_doc("writer")
def test_style_format_text_asian_and_complex_slots_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharFontName", "Liberation Serif")
    text.insertString(cur, "Latin 日本語 عربي", False)

    res_asian = StyleFormatText().execute(
        tool_ctx, properties={"CharFontNameAsian": "Noto Sans CJK JP"}, target="full_document",
        all_matches=False,
    )
    assert res_asian["status"] == "ok", res_asian
    fonts = _portion_fonts(text)[0][1]
    assert fonts["CharFontName"] == "Liberation Serif"
    assert fonts["CharFontNameAsian"] == "Noto Sans CJK JP"

    res_complex = StyleFormatText().execute(
        tool_ctx, properties={"CharFontNameComplex": "Noto Sans Arabic"}, target="full_document",
        all_matches=False,
    )
    assert res_complex["status"] == "ok", res_complex
    fonts = _portion_fonts(text)[0][1]
    assert fonts["CharFontName"] == "Liberation Serif"
    assert fonts["CharFontNameAsian"] == "Noto Sans CJK JP"
    assert fonts["CharFontNameComplex"] == "Noto Sans Arabic"

    res_all = StyleFormatText().execute(
        tool_ctx,
        properties={
            "CharFontName": "Arial",
            "CharFontNameAsian": "Arial",
            "CharFontNameComplex": "Arial",
        },
        target="full_document",
        all_matches=False,
    )
    assert res_all["status"] == "ok", res_all
    fonts = _portion_fonts(text)[0][1]
    assert fonts["CharFontName"] == "Arial"
    assert fonts["CharFontNameAsian"] == "Arial"
    assert fonts["CharFontNameComplex"] == "Arial"


@native_test
@with_native_doc("writer")
def test_style_format_text_reset_shows_style_font_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharFontName", "Liberation Serif")
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "Body", False)

    tbl = _insert_table(doc, text, cur, 1, 1)
    c_a1 = tbl.getCellByName("A1").getText().createTextCursor()
    c_a1.setPropertyValue("CharFontName", "Liberation Serif")
    tbl.getCellByName("A1").getText().insertString(c_a1, "Cell", False)

    su = StyleUpdate().execute(
        tool_ctx, style="Standard", family="ParagraphStyles",
        property_updates={"CharFontName": "DejaVu Sans"},
    )
    assert su["status"] == "ok", su

    res = StyleFormatText().execute(tool_ctx, reset=["CharFontName"], target="full_document", all_matches=False)
    assert res["status"] == "ok", res
    assert res["after"]["CharFontName"] == "DejaVu Sans"
    after = dict(_portion_fonts(text))
    assert after["Body"]["CharFontName"] == "DejaVu Sans"
    assert after["Body"]["CharWeight"] == 150.0
    assert after["Cell"]["CharFontName"] == "DejaVu Sans"


@native_test
@with_native_doc("writer")
def test_style_format_text_search_all_matches_leaves_neighbours_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharFontName", "Liberation Serif")
    text.insertString(cur, "alpha beta", False)

    tbl = _insert_table(doc, text, cur, 1, 1)
    c_a1 = tbl.getCellByName("A1").getText().createTextCursor()
    c_a1.setPropertyValue("CharFontName", "Liberation Serif")
    tbl.getCellByName("A1").getText().insertString(c_a1, "alpha beta", False)

    res = StyleFormatText().execute(
        tool_ctx, properties={"CharFontName": "Arial"}, target="search", old_content="beta", all_matches=True,
    )
    assert res["status"] == "ok", res
    assert res["applied_count"] == 2
    portions = _portion_fonts(text)
    beta_fonts = [p[1]["CharFontName"] for p in portions if "beta" in p[0]]
    alpha_fonts = [p[1]["CharFontName"] for p in portions if "alpha" in p[0]]
    assert beta_fonts == ["Arial", "Arial"]
    assert alpha_fonts == ["Liberation Serif", "Liberation Serif"]


@native_test
@with_native_doc("writer")
def test_style_format_text_record_mode_format_redlines_reject_restores_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharFontName", "Liberation Serif")
    text.insertString(cur, "Body", False)

    tbl = _insert_table(doc, text, cur, 1, 1)
    c_a1 = tbl.getCellByName("A1").getText().createTextCursor()
    c_a1.setPropertyValue("CharFontName", "Liberation Mono")
    tbl.getCellByName("A1").getText().insertString(c_a1, "Cell", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = StyleFormatText().execute(tool_ctx, properties={"CharFontName": "Arial"}, target="full_document", all_matches=False)
        assert res["status"] == "ok", res
        assert res["tracked"] is True

        # Empty paragraphs change font without a redline (zero-length ranges carry no redline).
        redline_types = []
        rl_enum = doc.getRedlines().createEnumeration()
        while enum_has_more(rl_enum):
            redline_types.append(str(rl_enum.nextElement().getPropertyValue("RedlineType")))
        assert redline_types and all(t == "Format" for t in redline_types), redline_types

        reject_all_changes(doc, ctx)

        restored = dict(_portion_fonts(text))
        assert restored["Body"]["CharFontName"] == "Liberation Serif"
        assert restored["Cell"]["CharFontName"] == "Liberation Mono"

        count_before_reset = doc.getRedlines().getCount()
        res_reset = StyleFormatText().execute(tool_ctx, reset=["CharFontName"], target="full_document", all_matches=False)
        assert res_reset["status"] == "ok", res_reset
        assert res_reset["tracked"] is True
        assert "style_unreviewed" not in res_reset
        assert doc.getRedlines().getCount() > count_before_reset
        style_font = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard").getPropertyValue("CharFontName")
        after_reset = dict(_portion_fonts(text))
        assert after_reset["Body"]["CharFontName"] == style_font
        assert after_reset["Cell"]["CharFontName"] == style_font
        reject_all_changes(doc, ctx)
        restored_after_reset = dict(_portion_fonts(text))
        assert restored_after_reset["Body"]["CharFontName"] == "Liberation Serif"
        assert restored_after_reset["Cell"]["CharFontName"] == "Liberation Mono"
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_style_format_text_selection_in_table_cell_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharFontName", "Liberation Serif")
    text.insertString(cur, "Body", False)

    tbl = _insert_table(doc, text, cur, 1, 2)
    for cname, label in (("A1", "CellOne"), ("B1", "CellTwo")):
        c_cur = tbl.getCellByName(cname).getText().createTextCursor()
        c_cur.setPropertyValue("CharFontName", "Liberation Serif")
        tbl.getCellByName(cname).getText().insertString(c_cur, label, False)

    a1_cur = tbl.getCellByName("A1").getText().createTextCursor()
    a1_cur.gotoStart(False)
    a1_cur.gotoEnd(True)
    doc.getCurrentController().select(a1_cur)

    res = StyleFormatText().execute(tool_ctx, properties={"CharFontName": "Arial"}, target="selection", all_matches=False)
    assert res["status"] == "ok", res
    after = dict(_portion_fonts(text))
    assert after["CellOne"]["CharFontName"] == "Arial"
    assert after["CellTwo"]["CharFontName"] == "Liberation Serif"
    assert after["Body"]["CharFontName"] == "Liberation Serif"


@native_test
@with_native_doc("writer")
@roundtrip
def test_style_format_text_paragraph_props_cover_paragraph_and_reset_in_one_undo_step_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "First target word here\rSecond paragraph stays", False)

    paras = []
    para_enum = text.createEnumeration()
    while enum_has_more(para_enum):
        paras.append(para_enum.nextElement())
    assert len(paras) == 2
    orig_adjust_0 = paras[0].getPropertyValue("ParaAdjust")
    orig_margin_0 = int(paras[0].getPropertyValue("ParaLeftMargin"))
    orig_adjust_1 = paras[1].getPropertyValue("ParaAdjust")
    orig_margin_1 = int(paras[1].getPropertyValue("ParaLeftMargin"))

    res = StyleFormatText().execute(
        tool_ctx,
        properties={"ParaAdjust": "center", "ParaLeftMargin": 1000, "CharWeight": 150.0},
        target="search",
        old_content="target",
        all_matches=False,
    )
    assert res["status"] == "ok", res
    assert paras[0].getPropertyValue("ParaAdjust") == 3
    assert int(paras[0].getPropertyValue("ParaLeftMargin")) == 1000
    assert paras[1].getPropertyValue("ParaAdjust") == orig_adjust_1
    assert int(paras[1].getPropertyValue("ParaLeftMargin")) == orig_margin_1

    portions = _portion_fonts(text)
    target_weights = [p[1]["CharWeight"] for p in portions if "target" in p[0]]
    other_weights = [p[1]["CharWeight"] for p in portions if "First" in p[0] or "Second" in p[0]]
    assert target_weights == [150.0]
    assert all(w == 100.0 for w in other_weights)

    undo_mgr = doc.getUndoManager()
    undo_before = len(undo_mgr.getAllUndoActionTitles())
    res_reset = StyleFormatText().execute(
        tool_ctx,
        reset=["ParaAdjust", "ParaLeftMargin", "CharWeight"],
        target="search",
        old_content="target",
        all_matches=False,
    )
    assert res_reset["status"] == "ok", res_reset
    assert len(undo_mgr.getAllUndoActionTitles()) == undo_before + 1
    assert paras[0].getPropertyValue("ParaAdjust") == orig_adjust_0
    assert int(paras[0].getPropertyValue("ParaLeftMargin")) == orig_margin_0
    assert all(p[1]["CharWeight"] == 100.0 for p in _portion_fonts(text))


@native_test
@with_native_doc("writer")
@roundtrip
def test_style_format_text_unknown_name_leaves_document_unchanged_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Keep plain", False)

    res = StyleFormatText().execute(
        tool_ctx, properties={"CharWeight": 150.0, "Bogus": 1}, target="full_document",
        all_matches=False,
    )
    assert res["status"] == "error"
    assert res["code"] == "UNKNOWN_PROPERTY"
    assert all(p[1]["CharWeight"] == 100.0 for p in _portion_fonts(text))


@native_test
@with_native_doc("writer")
def test_style_format_text_bad_value_leaves_document_unchanged_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharFontName", "Liberation Serif")
    text.insertString(cur, "Keep font", False)

    undo_mgr = doc.getUndoManager()
    undo_before = len(undo_mgr.getAllUndoActionTitles())
    res = StyleFormatText().execute_safe(
        tool_ctx, properties={"CharFontName": "Arial", "CharWeight": "bold"}, target="full_document"
    )
    assert res["status"] == "error"
    assert "CharFontName" in res["message"] and "CharWeight" in res["message"]
    assert all(p[1]["CharFontName"] == "Liberation Serif" for p in _portion_fonts(text))
    assert len(undo_mgr.getAllUndoActionTitles()) == undo_before


@native_test
@with_native_doc("writer", reuse=False)
def test_style_format_text_mixed_set_and_reset_including_unrecordable_uno(ctx, doc):
    from plugin.framework.config import get_config, save

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharFontName", "Liberation Mono")
    text.insertString(cur, "Mixed", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = StyleFormatText().execute(
            tool_ctx,
            properties={"CharWeight": 150.0, "BreakType": PAGE_BEFORE},
            reset=["CharFontName", "CharStyleName"],
            target="full_document",
            all_matches=False,
        )
        assert res["status"] == "ok", res
        assert res["tracked"] is True
        assert res["style_unreviewed"] is True
        assert doc.getRedlines().getCount() > 0

        doc.getUndoManager().undo()
        restored = dict(_portion_fonts(text))
        assert restored["Mixed"]["CharFontName"] == "Liberation Mono"
        assert restored["Mixed"]["CharWeight"] == 100.0
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_style_format_text_reset_accept_leaves_style_font_also_after_style_edit_uno(ctx, doc):
    from plugin.framework.config import get_config, save

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharFontName", "Liberation Mono")
    text.insertString(cur, "Styled", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = StyleFormatText().execute(tool_ctx, reset=["CharFontName"], target="full_document", all_matches=False)
        assert res["status"] == "ok", res
        assert res["tracked"] is True
        accept_all_changes(doc, ctx)

        std = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard")
        assert dict(_portion_fonts(text))["Styled"]["CharFontName"] == std.getPropertyValue("CharFontName")

        std.setPropertyValue("CharFontName", "DejaVu Sans")
        assert dict(_portion_fonts(text))["Styled"]["CharFontName"] == "DejaVu Sans"
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_style_format_text_para_reset_is_tracked_and_rejectable_uno(ctx, doc):
    from plugin.framework.config import get_config, save

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("ParaLeftMargin", 1000)
    text.insertString(cur, "Indented", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        before = doc.getRedlines().getCount()
        res = StyleFormatText().execute(tool_ctx, reset=["ParaLeftMargin"], target="full_document", all_matches=False)
        assert res["status"] == "ok", res
        assert res["tracked"] is True
        assert "style_unreviewed" not in res
        redlines = doc.getRedlines()
        assert redlines.getCount() == before + 1
        assert redlines.getByIndex(before).getPropertyValue("RedlineType") == "ParagraphFormat"

        reject_all_changes(doc, ctx)
        para = text.createEnumeration().nextElement()
        assert abs(para.getPropertyValue("ParaLeftMargin") - 1000) <= 2
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer")
@roundtrip
def test_style_format_text_reset_para_adjust_uno(ctx, doc):
    """Resetting ParaAdjust reports the resolved paragraph alignment ('left' or 'start')."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Centered text", False)
    para_cur = text.createTextCursor()
    para_cur.gotoStart(False)
    para_cur.gotoEndOfParagraph(True)
    para_cur.setPropertyValue("ParaAdjust", 3)

    res = StyleFormatText().execute(tool_ctx, reset=["ParaAdjust"], target="full_document", all_matches=False)
    assert res["status"] == "ok", res
    para = text.createEnumeration().nextElement()
    raw = int(para.getPropertyValue("ParaAdjust"))
    assert res["after"]["ParaAdjust"] == {0: "left", 5: "start"}[raw]


@native_test
@with_native_doc("writer")
def test_apply_no_character_style_clears_visible_style_uno(ctx, doc):
    """Applying 'No Character Style' clears CharStyleName, keeps direct italic, and records a Format redline."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "alpha beta gamma", False)

    beta = text.createTextCursor()
    beta.gotoStart(False)
    beta.goRight(6, False)
    beta.goRight(4, True)
    beta.setPropertyValue("CharStyleName", "Strong Emphasis")
    beta.setPropertyValue("CharPosture", ITALIC)

    res = ApplyStyle().execute(
        tool_ctx,
        style="No Character Style",
        family="CharacterStyles",
        target="search",
        old_content="beta",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res["status"] == "ok", res

    def _beta_portion():
        para = text.createEnumeration().nextElement()
        portions = para.createEnumeration()
        while enum_has_more(portions):
            p = portions.nextElement()
            if p.getString() == "beta":
                return p
        raise AssertionError("beta portion not found")

    p = _beta_portion()
    assert p.getPropertyValue("CharStyleName") == ""
    assert float(p.getPropertyValue("CharWeight")) == 100.0
    assert p.getPropertyValue("CharPosture") == ITALIC

    # With RecordChanges on, clearing records one Format redline and Reject All restores Strong Emphasis.
    beta2 = text.createTextCursor()
    beta2.gotoStart(False)
    beta2.goRight(6, False)
    beta2.goRight(4, True)
    beta2.setPropertyValue("CharStyleName", "Strong Emphasis")

    doc.setPropertyValue("RecordChanges", True)
    try:
        rec_res = ApplyStyle().execute(
            tool_ctx,
            style="No Character Style",
            family="CharacterStyles",
            target="search",
            old_content="beta",
            all_matches=False,
            clear_direct='style_props',
        )
        assert rec_res["status"] == "ok", rec_res
        redlines = doc.getRedlines()
        assert redlines.getCount() == 1
        assert redlines.getByIndex(0).getPropertyValue("RedlineType") == "Format"

        reject_all_changes(doc, ctx)
        assert float(_beta_portion().getPropertyValue("CharWeight")) == 150.0
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_style_format_text_reset_char_style_name_is_rejectable_uno(ctx, doc):
    from plugin.framework.config import get_config, save

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharStyleName", "Source Text")
    text.insertString(cur, "code ", False)
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "bold", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = StyleFormatText().execute(tool_ctx, reset=["CharStyleName"], target="full_document", all_matches=False)
        assert res["status"] == "ok", res
        assert res["tracked"] is True
        assert "style_unreviewed" not in res
        assert doc.getRedlines().getCount() > 0

        reject_all_changes(doc, ctx)
        para = text.createEnumeration().nextElement()
        penum = para.createEnumeration()
        portions = {}
        while enum_has_more(penum):
            p = penum.nextElement()
            if p.getPropertyValue("TextPortionType") == "Text":
                portions[p.getString()] = (
                    p.getPropertyValue("CharStyleName"),
                    p.getPropertyValue("CharWeight"),
                )
        assert portions["code "] == ("Source Text", 100.0)
        assert portions["bold"] == ("Source Text", 150.0)
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_apply_style_single_target_is_one_undo_step_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "one ", False)
    cur.setPropertyValue("CharWeight", 100.0)
    text.insertString(cur, "two ", False)
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "three", False)

    undo = doc.getUndoManager()
    undo.clear()
    res = ApplyStyle().execute(tool_ctx, style="Heading 1", target="full_document", clear_direct="style_props", family='ParagraphStyles', all_matches=False)
    assert res["status"] == "ok", res
    assert len(list(undo.getAllUndoActionTitles())) == 1

    undo.undo()
    para = text.createEnumeration().nextElement()
    assert para.getPropertyValue("ParaStyleName") == "Standard"
    p_enum = para.createEnumeration()
    assert enum_has_more(p_enum)
    portion = p_enum.nextElement()
    names = writable_char_names(portion)
    assert names
    # Live check that the batched Char* read used by _capture_direct_char_overrides
    # succeeds instead of silently falling back to slow per-property reads.
    assert len(portion.getPropertyValues(names)) == len(names)
    portions = dict(_portion_fonts(text))
    assert portions["one "]["CharWeight"] == 150.0
    assert portions["two "]["CharWeight"] == 100.0
    assert portions["three"]["CharWeight"] == 150.0


@native_test
@with_native_doc("writer")
@roundtrip
def test_style_format_text_para_adjust_start_uno(ctx, doc):
    from plugin.tests.testing_utils import libreoffice_version

    text = doc.getText()
    text.setString("Alignment check")
    cur = text.createTextCursor()
    cur.gotoRange(text.getStart(), False)
    cur.gotoRange(text.getEnd(), True)
    cur.setPropertyValue("ParaAdjust", 3)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = StyleFormatText().execute(tool_ctx, properties={"ParaAdjust": "start"}, target="full_document", all_matches=False)

    para = text.createEnumeration().nextElement()
    effective = para.getPropertyValue("ParaAdjust")
    assert res["status"] == "ok", res
    if libreoffice_version(ctx) >= (26, 2):
        assert res["after"]["ParaAdjust"] == "start"
        assert effective == 5
    else:
        assert res["after"]["ParaAdjust"] == "left"
        assert effective == 0


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_style_format_text_para_back_color_reaches_tables_persists_and_resets_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    para_styles.getByName("Standard").setPropertyValue("ParaBackColor", 0x00FF00)

    text = doc.getText()
    text.setString("Body para")
    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(1, 1)
    text.insertTextContent(text.getEnd(), outer, False)
    outer_cell = outer.getCellByName("A1")
    outer_cell.setString("Outer cell")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    outer_cell.insertTextContent(outer_cell.getEnd(), inner, False)
    inner.getCellByName("A1").setString("Inner cell")

    def _all_paras(d):
        body_items = list(iter_elements(d.getText().createEnumeration()))
        res = [el for el in body_items if el.supportsService("com.sun.star.text.Paragraph")]
        tbl = d.getTextTables().getByIndex(0)
        oc = tbl.getCellByName("A1")
        for el in iter_elements(oc.createEnumeration()):
            if el.supportsService("com.sun.star.text.Paragraph"):
                res.append(el)
            elif el.supportsService("com.sun.star.text.TextTable"):
                ic = el.getCellByName("A1")
                res.extend(
                    p for p in iter_elements(ic.createEnumeration())
                    if p.supportsService("com.sun.star.text.Paragraph")
                )
        return res

    body_items = list(iter_elements(doc.getText().createEnumeration()))
    assert len(body_items) == 3
    assert body_items[1].supportsService("com.sun.star.text.TextTable")
    assert body_items[2].supportsService("com.sun.star.text.Paragraph")
    assert body_items[2].getString() == ""

    res_set = StyleFormatText().execute(
        tool_ctx, properties={"ParaBackColor": "#FFE4C4"}, target="full_document",
        all_matches=False,
    )
    assert res_set["status"] == "ok", res_set
    assert res_set["after"]["ParaBackColor"] == 0xFFE4C4
    for p in _all_paras(doc):
        assert int(p.getPropertyValue("ParaBackColor")) == 0xFFE4C4

    with tempfile.TemporaryDirectory() as tmpdir:
        reloaded = None
        try:
            path = os.path.join(tmpdir, "bg_test.odt")
            url = uno.systemPathToFileUrl(path)
            doc.storeToURL(url, ())
            desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            reloaded = desktop.loadComponentFromURL(
                url, "_blank", 0, (create_property_value("Hidden", True),)
            )
            for p in _all_paras(reloaded):
                assert int(p.getPropertyValue("ParaBackColor")) == 0xFFE4C4
        finally:
            if reloaded is not None:
                TestingFactory.close_doc(reloaded)

    res_reset = StyleFormatText().execute(
        tool_ctx, reset=["ParaBackColor"], target="full_document",
        all_matches=False,
    )
    assert res_reset["status"] == "ok", res_reset
    assert res_reset["after"]["ParaBackColor"] == 0x00FF00
    for p in _all_paras(doc):
        assert int(p.getPropertyValue("ParaBackColor")) == 0x00FF00

    res_trans = StyleFormatText().execute(
        tool_ctx, properties={"ParaBackColor": "transparent"}, target="full_document",
        all_matches=False,
    )
    assert res_trans["status"] == "ok", res_trans
    assert res_trans["after"]["ParaBackColor"] == -1
    for p in _all_paras(doc):
        assert int(p.getPropertyValue("ParaBackColor")) == -1

    doc.getUndoManager().undo()
    for p in _all_paras(doc):
        assert int(p.getPropertyValue("ParaBackColor")) == 0x00FF00

    res_search = StyleFormatText().execute(
        tool_ctx,
        properties={"ParaBackColor": "#123456"},
        target="search",
        old_content="Outer cell",
        all_matches=False,
    )
    assert res_search["status"] == "ok", res_search
    paras_after = _all_paras(doc)
    colored = [p for p in paras_after if int(p.getPropertyValue("ParaBackColor")) == 0x123456]
    assert len(colored) == 1
    assert colored[0].getString() == "Outer cell"
    for p in paras_after:
        if p is not colored[0]:
            assert int(p.getPropertyValue("ParaBackColor")) == 0x00FF00


@native_test
@with_native_doc("writer")
def test_apply_char_style_crossing_deletion_recording_vs_off_uno(ctx, doc):
    from plugin.doc.text_helpers import visible_range_text

    text = doc.getText()
    text.setString("Word OLD here")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(len("Word "), False)
    cur.goRight(len("OLD "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.setPropertyValue("RecordChanges", True)
    try:
        refused = ApplyStyle().execute(
            tool_ctx, style="Emphasis", family="CharacterStyles", target="search", old_content="Word here",
            all_matches=False,
            clear_direct='style_props',
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert refused["status"] == "error" and refused["code"] == "MATCH_CROSSES_DELETION", refused
    assert list_redline_types(doc) == ["Delete"]

    # Paragraph styles turn recording off for the write and record only ParagraphFormat, leaving Delete intact.
    doc.setPropertyValue("RecordChanges", True)
    try:
        para_ok = ApplyStyle().execute(
            tool_ctx, style="Heading 1", family="ParagraphStyles", target="search", old_content="Word here",
            all_matches=False,
            clear_direct='style_props',
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert para_ok["status"] == "ok", para_ok
    assert visible_range_text(doc, text) == "Word here"
    assert "Delete" in list_redline_types(doc)

    applied = ApplyStyle().execute(
        tool_ctx, style="Emphasis", family="CharacterStyles", target="search", old_content="Word here",
        all_matches=False,
        clear_direct='style_props',
    )
    assert applied["status"] == "ok", applied
    assert visible_range_text(doc, text) == "Word here"
    types = list_redline_types(doc)
    assert types.count("Delete") == 1, types

    # Multi-paragraph needle across a deletion is also refused while recording.
    text.setString("First OLD\rSecond")
    strike_substring(doc, text, "OLD")
    doc.setPropertyValue("RecordChanges", True)
    try:
        multi_refused = ApplyStyle().execute(
            tool_ctx, style="Emphasis", family="CharacterStyles", target="search", old_content="First\nSecond",
            all_matches=False,
            clear_direct='style_props',
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert multi_refused["status"] == "error" and multi_refused["code"] == "MATCH_CROSSES_DELETION", multi_refused
    assert list_redline_types(doc) == ["Delete"]


def _para_portion_snapshot(para):
    portions = []
    p_enum = para.createEnumeration()
    while enum_has_more(p_enum):
        portion = p_enum.nextElement()
        if str(portion.getPropertyValue("TextPortionType")) != "Text":
            continue
        portions.append((
            portion.getString(),
            float(portion.getPropertyValue("CharHeight")),
            float(portion.getPropertyValue("CharWeight")),
            str(portion.getPropertyValue("CharStyleName")),
        ))
    return portions


def _redline_records(doc):
    records = []
    r_enum = doc.getRedlines().createEnumeration()
    while enum_has_more(r_enum):
        rl = r_enum.nextElement()
        records.append((
            str(rl.getPropertyValue("RedlineType")),
            str(rl.getPropertyValue("RedlineIdentifier")),
        ))
    return records


def _para_format_snapshot(doc):
    return [
        (
            _para_portion_snapshot(p),
            str(p.getPropertyValue("ParaStyleName")),
            int(p.getPropertyValue("ParaAdjust")),
        )
        for p in body_paragraphs(doc.getText())
    ]


@native_test
def test_style_tools_refuse_while_undo_is_locked_uno(ctx):
    from plugin.framework.config import get_config, save

    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    prev_review = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    cases = [
        ("apply_para", lambda tc: ApplyStyle().execute(tc, style="Heading 2", target="search", old_content="rest of clause", family='ParagraphStyles', all_matches=False, clear_direct='style_props')),
        ("apply_char", lambda tc: ApplyStyle().execute(tc, style="Source Text", family="CharacterStyles", target="search", old_content="rest of clause", all_matches=False, clear_direct='style_props')),
        ("format_text", lambda tc: StyleFormatText().execute(tc, properties={"CharHeight": 20.0}, target="search", old_content="rest of clause", all_matches=False)),
    ]
    try:
        for recording in (False, True):
            for kind, call_tool in cases:
                doc = desktop.loadComponentFromURL(
                    "private:factory/swriter", "_blank", 0, (create_property_value("Hidden", True),)
                )
                try:
                    text = doc.getText()
                    cur = text.createTextCursor()
                    cur.setPropertyValue("ParaAdjust", 2)  # BLOCK (justified)
                    cur.setPropertyValue("CharHeight", 9.0)
                    cur.setPropertyValue("CharWeight", 150.0)
                    text.insertString(cur, "First", False)
                    cur.setPropertyValue("CharWeight", 100.0)
                    text.insertString(cur, " rest of clause", False)
                    text.insertControlCharacter(cur, 0, False)
                    text.insertString(cur, " TYPED", False)

                    doc.setPropertyValue("RecordChanges", recording)
                    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
                    um = doc.getUndoManager()

                    snap_paras = _para_format_snapshot(doc)
                    snap_redlines = _redline_records(doc)
                    snap_titles = tuple(um.getAllUndoActionTitles() or ())
                    snap_rec = bool(doc.getPropertyValue("RecordChanges"))

                    um.lock()
                    try:
                        res_locked = call_tool(tool_ctx)
                    finally:
                        um.unlock()
                    assert res_locked["status"] == "error", (recording, kind, res_locked)
                    assert res_locked["code"] == "UNDO_UNAVAILABLE", (recording, kind, res_locked)

                    assert _para_format_snapshot(doc) == snap_paras
                    assert _redline_records(doc) == snap_redlines
                    assert tuple(um.getAllUndoActionTitles() or ()) == snap_titles
                    assert bool(doc.getPropertyValue("RecordChanges")) == snap_rec

                    res_ok = call_tool(tool_ctx)
                    assert res_ok["status"] == "ok", (recording, kind, res_ok)
                    assert len(um.getAllUndoActionTitles() or ()) == len(snap_titles) + 1

                    p0 = body_paragraphs(doc.getText())[0]
                    if kind == "apply_para":
                        assert str(p0.getPropertyValue("ParaStyleName")) == "Heading 2"
                        assert _para_portion_snapshot(p0) != snap_paras[0][0]
                    elif kind == "apply_char":
                        assert any(cs == "Source Text" for _, _, _, cs in _para_portion_snapshot(p0))
                    else:
                        assert any(h == 20.0 for _, h, _, _ in _para_portion_snapshot(p0))
                    if recording:
                        assert doc.getRedlines().getCount() == 1

                    um.undo()
                    assert _para_format_snapshot(doc) == snap_paras, (
                        recording,
                        kind,
                        _para_format_snapshot(doc),
                        snap_paras,
                    )

                    um.undo()
                    assert "TYPED" not in doc.getText().getString()
                finally:
                    TestingFactory.close_doc(doc)
    finally:
        save({"doc.agent_edit_review_mode": prev_review})


@native_test
def test_apply_style_word_contract_one_undo_keeps_redlines_uno(ctx):
    from plugin.framework.config import get_config, save

    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    prev_review = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "contract.docx")
            docx_url = uno.systemPathToFileUrl(docx_path)

            src = desktop.loadComponentFromURL(
                "private:factory/swriter", "_blank", 0, (create_property_value("Hidden", True),)
            )
            try:
                text = src.getText()
                cur = text.createTextCursor()
                for idx, body in enumerate(("Clause one.", "Clause two target.", "Clause three.")):
                    if idx > 0:
                        text.insertControlCharacter(cur, 0, False)
                    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
                    cur.setPropertyValue("ParaAdjust", 2)
                    text.insertString(cur, body, False)

                src.setPropertyValue("RecordChanges", True)
                sd = src.createSearchDescriptor()
                sd.SearchString = "one"
                r1 = src.findFirst(sd)
                r1.collapseToEnd()
                text.insertString(r1, " inserted", False)

                sd.SearchString = "three"
                r3 = src.findFirst(sd)
                r3.setString("revised")
                src.setPropertyValue("RecordChanges", False)

                src.storeToURL(docx_url, (create_property_value("FilterName", "MS Word 2007 XML"),))
            finally:
                TestingFactory.close_doc(src)

            for recording in (False, True):
                doc = desktop.loadComponentFromURL(
                    docx_url, "_blank", 0, (create_property_value("Hidden", True),)
                )
                try:
                    um = doc.getUndoManager()
                    assert um.isLocked() is False
                    doc.setPropertyValue("RecordChanges", recording)

                    paras_before = body_paragraphs(doc.getText())
                    snap = [
                        (
                            str(p.getPropertyValue("ListLabelString")),
                            int(p.getPropertyValue("ParaAdjust")),
                            str(p.getPropertyValue("ParaStyleName")),
                            _para_portion_snapshot(p),
                        )
                        for p in paras_before
                    ]
                    redlines_before = _redline_records(doc)
                    before_types = [t for t, _ in redlines_before]
                    assert before_types.count("Insert") == 2 and before_types.count("Delete") == 1
                    titles_before = tuple(um.getAllUndoActionTitles() or ())

                    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
                    res = ApplyStyle().execute(
                        tool_ctx, style="Heading 1", target="search", old_content="Clause two target.",
                        family='ParagraphStyles',
                        all_matches=False,
                        clear_direct='style_props',
                    )
                    assert res["status"] == "ok", res
                    assert len(um.getAllUndoActionTitles() or ()) == len(titles_before) + 1

                    p1_after = body_paragraphs(doc.getText())[1]
                    assert str(p1_after.getPropertyValue("ParaStyleName")) == "Heading 1"
                    assert _para_portion_snapshot(p1_after) != snap[1][3]
                    assert int(p1_after.getPropertyValue("ParaAdjust")) != snap[1][1]
                    redlines_after = _redline_records(doc)
                    for orig in redlines_before:
                        assert orig in redlines_after, (recording, orig, redlines_after)
                    if recording:
                        assert any(t == "ParagraphFormat" for t, _ in redlines_after)

                    um.undo()
                    paras_undone = body_paragraphs(doc.getText())
                    assert len(paras_undone) == len(snap)
                    for idx, p in enumerate(paras_undone):
                        got = (
                            str(p.getPropertyValue("ListLabelString")),
                            int(p.getPropertyValue("ParaAdjust")),
                            str(p.getPropertyValue("ParaStyleName")),
                            _para_portion_snapshot(p),
                        )
                        assert got == snap[idx], (recording, idx, got, snap[idx])
                    redlines_undone = _redline_records(doc)
                    for orig in redlines_before:
                        assert orig in redlines_undone, (recording, orig, redlines_undone)
                finally:
                    TestingFactory.close_doc(doc)
    finally:
        save({"doc.agent_edit_review_mode": prev_review})


@native_test
@with_native_doc("writer", reuse=False)
def test_style_format_text_nested_failure_does_not_claim_nothing_changed_uno(ctx, doc):
    from plugin.doc.compound_undo import WriterCompoundUndo

    text = doc.getText()
    text.setString("Some clause")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    with patch("plugin.writer.style_apply.set_paragraph_background", side_effect=RuntimeError("second step")):
        res_alone = StyleFormatText().execute(
            tool_ctx,
            properties={"CharWeight": 150.0, "ParaBackColor": "#FFE4C4"},
            target="full_document",
            all_matches=False,
        )
        assert res_alone["status"] == "error", res_alone
        assert "the change was rolled back" in res_alone["message"]
        cursor = text.createTextCursor()
        cursor.gotoStart(False)
        cursor.gotoEnd(True)
        assert float(cursor.getPropertyValue("CharWeight")) == 100.0

        outer = WriterCompoundUndo(doc, "Outer")
        assert outer.entered
        try:
            res_nested = StyleFormatText().execute(
                tool_ctx,
                properties={"CharWeight": 150.0, "ParaBackColor": "#FFE4C4"},
                target="full_document",
                all_matches=False,
            )
        finally:
            outer.close()

    assert res_nested["status"] == "error", res_nested
    assert res_nested.get("code") != "ROLLBACK_FAILED"
    assert "rolled back" not in res_nested["message"]
    assert "second step" in res_nested["message"]
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    assert float(cursor.getPropertyValue("CharWeight")) == 150.0


@native_test
@with_native_doc("writer", reuse=False)
def test_style_format_text_full_document_covers_leading_tables_uno(ctx, doc):
    text = doc.getText()
    t1 = _insert_table(doc, text, text.getStart(), rows=2, cols=3)
    t1.getCellByName("A1").setString("Lead1")
    # B1 stays empty.
    t1.getCellByName("C1").setString("MergedCell")
    cur = t1.createCursorByCellName("C1")
    cur.goDown(1, True)
    cur.mergeRange()
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    host = t1.getCellByName("A2")
    host.insertTextContent(host.getStart(), nested, False)
    nested.getCellByName("A1").setString("NestedLead")

    t2 = _insert_table(doc, text, text.getEnd(), rows=1, cols=1)
    t2.getCellByName("A1").setString("Lead2")
    text.insertString(text.getEnd(), "Body text", False)

    body_enum = text.createEnumeration()
    assert body_enum.nextElement().supportsService("com.sun.star.text.TextTable")
    assert body_enum.nextElement().supportsService("com.sun.star.text.TextTable")
    assert host.getText().createEnumeration().nextElement().supportsService("com.sun.star.text.TextTable")

    before_fonts = {s: p["CharFontName"] for s, p in _portion_fonts(text)}
    undo_mgr = doc.getUndoManager()
    undo_before = len(undo_mgr.getAllUndoActionTitles())

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = StyleFormatText().execute(
        tool_ctx,
        properties={"CharFontName": "Arial", "ParaLeftMargin": 400},
        target="full_document",
        all_matches=False,
    )
    assert res["status"] == "ok", res
    assert len(undo_mgr.getAllUndoActionTitles()) == undo_before + 1

    portions = _portion_fonts(text)
    assert {s for s, _ in portions} >= {"Lead1", "MergedCell", "NestedLead", "Lead2", "Body text"}
    for s, props in portions:
        assert props["CharFontName"] == "Arial", (s, props)
        assert abs(props["ParaLeftMargin"] - 400) <= 2, (s, props)

    b1_enum = t1.getCellByName("B1").getText().createEnumeration()
    b1_para = b1_enum.nextElement()
    assert b1_para.getPropertyValue("CharFontName") == "Arial"

    undo_mgr.undo()
    assert {s: p["CharFontName"] for s, p in _portion_fonts(text)} == before_fonts

    res_set = StyleFormatText().execute(
        tool_ctx,
        properties={"CharFontName": "Arial"},
        target="full_document",
        all_matches=False,
    )
    assert res_set["status"] == "ok", res_set
    res_reset = StyleFormatText().execute(
        tool_ctx,
        reset=["CharFontName"],
        target="full_document",
        all_matches=False,
    )
    assert res_reset["status"] == "ok", res_reset
    assert {s: p["CharFontName"] for s, p in _portion_fonts(text)} == before_fonts


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_style_format_text_full_document_leading_table_tracked_uno(ctx, doc):
    text = doc.getText()
    t1 = _insert_table(doc, text, text.getStart(), rows=1, cols=2)
    t1.getCellByName("A1").setString("TrackedLead")
    # B1 stays empty so an empty leading cell does not clear para_complete.
    text.insertString(text.getEnd(), "TrackedBody", False)
    assert text.createEnumeration().nextElement().supportsService("com.sun.star.text.TextTable")

    before = {s: (p["CharFontName"], p["ParaLeftMargin"]) for s, p in _portion_fonts(text)}
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = StyleFormatText().execute(
            tool_ctx,
            properties={"CharFontName": "Arial", "ParaLeftMargin": 400},
            target="full_document",
            all_matches=False,
        )
        assert res["status"] == "ok" and res.get("tracked") is True, res
        assert "style_unreviewed" not in res, res
        assert "Not fully recorded" not in (res.get("warning") or ""), res
        for s, props in _portion_fonts(text):
            assert props["CharFontName"] == "Arial", (s, props)
            assert abs(props["ParaLeftMargin"] - 400) <= 2, (s, props)

        reject_all_changes(doc, ctx)
        after_reject = {s: (p["CharFontName"], p["ParaLeftMargin"]) for s, p in _portion_fonts(text)}
        assert after_reject == before
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_style_format_text_full_document_table_in_leading_section_uno(ctx, doc):
    text = doc.getText()
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("LeadSec")
    text.insertTextContent(text.getStart(), sec, False)
    sec_anchor = sec.getAnchor()
    tbl = _insert_table(doc, sec_anchor.getText(), sec_anchor.getStart(), rows=1, cols=1)
    tbl.getCellByName("A1").setString("SecLead")
    text.insertString(text.getEnd(), "AfterSec", False)
    first_el = text.createEnumeration().nextElement()
    assert first_el.supportsService("com.sun.star.text.TextTable")
    assert first_el.getPropertyValue("TextSection") is not None

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = StyleFormatText().execute(
        tool_ctx,
        properties={"CharFontName": "Arial"},
        target="full_document",
        all_matches=False,
    )
    assert res["status"] == "ok", res
    portions = _portion_fonts(text)
    assert {s for s, _ in portions} >= {"SecLead", "AfterSec"}
    for s, props in portions:
        assert props["CharFontName"] == "Arial", (s, props)


@native_test
@with_native_doc("writer")
def test_style_format_text_flags_link_retarget_and_foreign_insertion_uno(ctx, doc):
    """While recording, a new target for an existing link and a format over Alice's insertion are flagged unreviewed."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    text.setString("Beta two plain text.")
    sd = doc.createSearchDescriptor()
    sd.setSearchString("two")
    doc.findFirst(sd).setPropertyValue("HyperLinkURL", "http://old.example/")

    doc.setPropertyValue("RecordChanges", True)
    try:
        relinked = StyleFormatText().execute(
            tool_ctx, properties={"HyperLinkURL": "http://changed.example/"}, target="search", old_content="two",
        )
        prior = review_authors.begin(ctx)
        try:
            assert review_authors.set_office_author(ctx, "Alice") is True
            text.insertString(text.getEnd(), " ALICE", False)
        finally:
            review_authors.end(ctx, prior)
        foreign = StyleFormatText().execute(
            tool_ctx, properties={"CharWeight": 150.0}, target="search", old_content="text. ALICE",
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert relinked["status"] == "ok", relinked
    assert relinked.get("style_unreviewed") is True and "HyperLinkURL" in relinked.get("warning", ""), relinked
    assert foreign["status"] == "ok", foreign
    assert foreign.get("style_unreviewed") is True and "another author" in foreign.get("warning", ""), foreign


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_selection_format_refuses_recorded_format_over_deletion_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.writer import review_authors

    prev_mode = get_config("doc.agent_edit_review_mode")
    prev_author = review_authors.begin(ctx)
    save({"doc.agent_edit_review_mode": "off"})
    try:
        review_authors.set_office_author(ctx, "Alice")
        text = doc.getText()
        text.setString("Beta two plain text.")

        doc.setPropertyValue("RecordChanges", True)
        try:
            del_cur = text.createTextCursor()
            del_cur.gotoStart(False)
            del_cur.goRight(len("Beta two "), False)
            del_cur.goRight(len("plain "), True)
            del_cur.setString("")
        finally:
            doc.setPropertyValue("RecordChanges", False)

        sel_cur = text.createTextCursor()
        sel_cur.gotoStart(False)
        sel_cur.goRight(len("Beta "), False)
        sel_cur.goRight(len("two plain text"), True)
        doc.getCurrentController().select(sel_cur)

        tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
        doc.setPropertyValue("RecordChanges", True)
        try:
            fmt_refused = StyleFormatText().execute(
                tool_ctx, target="selection", properties={"CharPosture": 2}
            )
            assert fmt_refused.get("status") == "error", fmt_refused
            assert fmt_refused.get("code") == "MATCH_CROSSES_DELETION", fmt_refused

            style_refused = ApplyStyle().execute(
                tool_ctx, family="CharacterStyles", style="Emphasis", target="selection"
            )
            assert style_refused.get("status") == "error", style_refused
            assert style_refused.get("code") == "MATCH_CROSSES_DELETION", style_refused
        finally:
            doc.setPropertyValue("RecordChanges", False)

        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Delete", "Alice")]

        # With RecordChanges off, formatting does not add a Format redline over the deletion.
        unrec_ok = StyleFormatText().execute(
            tool_ctx, target="selection", properties={"CharPosture": 2}
        )
        assert unrec_ok.get("status") == "ok", unrec_ok
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Delete", "Alice")]

        accept_all_changes(doc, ctx)
        assert text.getString() == "Beta two text."
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prev_author)
        save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer", reuse=False)
def test_style_format_text_warns_that_list_level_cannot_be_undone_uno(ctx, doc):
    """Undo does not restore NumberingLevel, so the result warns in every review mode; other properties do not warn."""
    from plugin.framework.config import get_config, save

    text = doc.getText()
    text.setString("")
    cursor = text.createTextCursor()
    for i, item in enumerate(("Apple", "Banana", "Cherry")):
        if i:
            text.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
        text.insertString(cursor, item, False)
    whole = text.createTextCursor()
    whole.gotoStart(False)
    whole.gotoEnd(True)
    whole.setPropertyValue("NumberingStyleName", "Numbering 123")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        res = StyleFormatText().execute(
            tool_ctx, properties={"NumberingLevel": 1}, target="search", old_content="Cherry", all_matches=False,
        )
        assert res["status"] == "ok", res
        cherry = body_paragraphs(text)[2]
        assert cherry.getPropertyValue("NumberingLevel") == 1

        doc.getUndoManager().undo()
        assert cherry.getPropertyValue("NumberingLevel") == 1, "LibreOffice now undoes NumberingLevel; drop the warning"
        assert "NumberingLevel" in res.get("warning", ""), res

        res_plain = StyleFormatText().execute(
            tool_ctx, properties={"CharWeight": 150.0}, target="search", old_content="Apple", all_matches=False,
        )
        assert res_plain["status"] == "ok", res_plain
        assert "warning" not in res_plain, res_plain

        # A numbering restart is undoable (SwUndoNumRuleStart), so it gets no warning and one Undo restores it.
        banana = body_paragraphs(text)[1]
        res_restart = StyleFormatText().execute(
            tool_ctx, properties={"ParaIsNumberingRestart": True}, target="search", old_content="Banana", all_matches=False,
        )
        assert res_restart["status"] == "ok", res_restart
        assert "warning" not in res_restart, res_restart
        assert banana.getPropertyValue("ParaIsNumberingRestart") is True
        doc.getUndoManager().undo()
        assert banana.getPropertyValue("ParaIsNumberingRestart") is False
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_format_while_recording_leaves_pending_deletions_uno(ctx, doc):
    """Recorded full_document formatting skips pending deletions (including whole-paragraph, across breaks, and in tables)."""
    reset_body(doc, ctx, "Alpha one DEL1 here.", "Beta two plain DEL2", "DEL3 three.", "Gone para.", "Before table.")
    text = doc.getText()
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    text.insertTextContent(text.getEnd(), table, False)
    table.getCellByName("A1").setString("cell keep DELCELL")
    table.getCellByName("B1").setString("other cell")
    tail = text.createTextCursor()
    tail.gotoEnd(False)
    text.insertString(tail, "Tail para. DEL4 end.", False)

    strike_substring(doc, text, "DEL1 ", ctx=ctx, author="Alice")
    with recording_as(doc, ctx, "Alice"):
        del_start = find_first(doc, "DEL2")
        del_end = find_first(doc, "DEL3 ")
        cross_break = text.createTextCursorByRange(del_start.getStart())
        cross_break.gotoRange(del_end.getEnd(), True)
        cross_break.setString("")
        gone = find_first(doc, "Gone para.")
        after_gone = find_first(doc, "Before table.")
        whole_del = text.createTextCursorByRange(gone.getStart())
        whole_del.gotoRange(after_gone.getStart(), True)
        whole_del.setString("")
    strike_substring(doc, table.getCellByName("A1"), "DELCELL", ctx=ctx, author="Alice")
    strike_substring(doc, text, "DEL4 ", ctx=ctx, author="Alice")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with review_mode("record"):
        res = StyleFormatText().execute(tool_ctx, target="full_document", properties={"CharPosture": 2})
    assert res.get("status") == "ok", res
    alice_deletes = [r for r in list_redlines(doc) if r["RedlineAuthor"] == "Alice" and r["type"] == "Delete"]
    assert len(alice_deletes) == 5, list_redlines(doc)

    accept_all_changes(doc, ctx)
    assert body_texts(text) == ["Alpha one here.", "Beta two plain three.", "Before table.", "Tail para. end."], body_texts(text)
    assert table.getCellByName("A1").getString() == "cell keep "
    for para in body_paragraphs(text):
        p_enum = para.createEnumeration()
        while enum_has_more(p_enum):
            portion = p_enum.nextElement()
            if portion.getPropertyValue("TextPortionType") == "Text":
                assert portion.getPropertyValue("CharPosture").value == "ITALIC"
    for cell_name in ("A1", "B1"):
        cell_cursor = table.getCellByName(cell_name).createTextCursor()
        cell_cursor.gotoStart(False)
        cell_cursor.gotoEnd(True)
        assert cell_cursor.getPropertyValue("CharPosture").value == "ITALIC"


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_char_style_while_recording_leaves_pending_deletion_uno(ctx, doc):
    """Recorded full_document character apply_style leaves pending deletions intact."""
    reset_body(doc, ctx, "Alpha DEL1 here.")
    strike_substring(doc, doc.getText(), "DEL1 ", ctx=ctx, author="Alice")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with review_mode("record"):
        res = ApplyStyle().execute(
            tool_ctx, style="Emphasis", family="CharacterStyles", target="full_document"
        )
    assert res.get("status") == "ok", res
    assert any(r["RedlineAuthor"] == "Alice" and r["type"] == "Delete" for r in list_redlines(doc))
    accept_all_changes(doc, ctx)
    assert body_texts(doc.getText()) == ["Alpha here."]


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_format_refuses_fully_struck_body_while_recording_uno(ctx, doc):
    """Recorded full_document formatting refuses MATCH_CROSSES_DELETION when all text is struck."""
    reset_body(doc, ctx, "All struck.")
    strike_substring(doc, doc.getText(), "All struck.", ctx=ctx, author="Alice")
    before = list_redlines(doc)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with review_mode("record"):
        res = StyleFormatText().execute(tool_ctx, target="full_document", properties={"CharPosture": 2})
    assert res.get("code") == "MATCH_CROSSES_DELETION", res
    assert list_redlines(doc) == before


@native_test
@with_native_doc("writer", reuse=False)
def test_all_matches_style_tools_report_skipped_crossing_matches_uno(ctx, doc):
    """Recorded all_matches style tools report how many matches were skipped for crossing a deletion."""
    reset_body(doc, ctx, "WoOLDrd here.", "Word here again.")
    strike_substring(doc, doc.getText(), "OLD", ctx=ctx, author="Alice")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with review_mode("record"):
        fmt_res = StyleFormatText().execute(
            tool_ctx, target="search", old_content="Word", all_matches=True, properties={"CharWeight": 150.0}
        )
        sty_res = ApplyStyle().execute(
            tool_ctx, style="Emphasis", family="CharacterStyles", target="search", old_content="Word", all_matches=True
        )
    assert fmt_res.get("status") == "ok", fmt_res
    assert fmt_res.get("applied_count") == 1, fmt_res
    assert "1 more match(es)" in fmt_res.get("message", ""), fmt_res
    assert sty_res.get("status") == "ok", sty_res
    assert sty_res.get("applied_count") == 1, sty_res
    assert "1 more match(es)" in sty_res.get("message", ""), sty_res

    with review_mode("off"):
        off_res = StyleFormatText().execute(
            tool_ctx, target="search", old_content="Word", all_matches=True, properties={"CharWeight": 150.0}
        )
    assert off_res.get("status") == "ok", off_res
    assert off_res.get("applied_count") == 2, off_res
    assert "more match(es)" not in off_res.get("message", ""), off_res


@native_test
@with_native_doc("writer", reuse=False)
def test_style_tools_refuse_protected_content_uno(ctx, doc):
    """apply_style and style_format_text refuse protected sections/cells and skip them on all_matches."""
    reset_body(doc, ctx, "Seller one.", "Seller two.", "After.")
    ps = body_paragraphs(doc.getText())
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("Locked")
    sec_cur = doc.getText().createTextCursorByRange(ps[1])
    doc.getText().insertTextContent(sec_cur, sec, True)
    sec.setPropertyValue("IsProtected", True)

    tbl = insert_named_table(doc, "T", 1, 1, {"A1": "CellText"})
    tbl.getCellByName("A1").setPropertyValue("IsProtected", True)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    try:
        # 1. Single search match inside protected section is refused
        before_style = ps[1].getPropertyValue("ParaStyleName")
        sty_res = ApplyStyle().execute(
            tool_ctx, style="Heading 1", family="ParagraphStyles", target="search", old_content="Seller two"
        )
        assert sty_res.get("status") == "error", sty_res
        assert sty_res.get("code") == "PROTECTED_SECTION", sty_res
        assert ps[1].getPropertyValue("ParaStyleName") == before_style

        # 2. all_matches formats outside match, skips inside, and notes 'Locked'
        fmt_res = StyleFormatText().execute(
            tool_ctx,
            target="search",
            old_content="Seller",
            all_matches=True,
            properties={"CharWeight": 150.0},
        )
        assert fmt_res.get("status") == "ok", fmt_res
        assert fmt_res.get("applied_count") == 1, fmt_res
        assert "'Locked'" in fmt_res.get("message", ""), fmt_res
        outside_cur = doc.getText().createTextCursorByRange(ps[0].getStart())
        outside_cur.goRight(6, True)
        inside_cur = doc.getText().createTextCursorByRange(ps[1].getStart())
        inside_cur.goRight(6, True)
        assert outside_cur.getPropertyValue("CharWeight") == 150.0
        assert inside_cur.getPropertyValue("CharWeight") != 150.0

        # 3. Match inside protected table cell is refused
        cell_res = StyleFormatText().execute(
            tool_ctx, target="search", old_content="CellText", properties={"CharWeight": 150.0}
        )
        assert cell_res.get("status") == "error", cell_res
        assert cell_res.get("code") == "CELLS_PROTECTED", cell_res

        # 4. target="beginning" inside a protected first section is refused
        first_sec = doc.createInstance("com.sun.star.text.TextSection")
        first_sec.setName("FirstLocked")
        first_cur = doc.getText().createTextCursorByRange(ps[0])
        doc.getText().insertTextContent(first_cur, first_sec, True)
        first_sec.setPropertyValue("IsProtected", True)
        try:
            beg_res = ApplyStyle().execute(
                tool_ctx, style="Heading 1", family="ParagraphStyles", target="beginning"
            )
            assert beg_res.get("status") == "error", beg_res
            assert beg_res.get("code") == "PROTECTED_SECTION", beg_res

            # 5. target="full_document" is exempted even when the document opens with a protected section
            full_res = StyleFormatText().execute(
                tool_ctx, target="full_document", properties={"CharWeight": 150.0}
            )
            assert full_res.get("status") == "ok", full_res
        finally:
            first_sec.setPropertyValue("IsProtected", False)
    finally:
        sec.setPropertyValue("IsProtected", False)
        tbl.getCellByName("A1").setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_target_cursors_splits_locked_matches_and_refuses_when_all_locked_uno(ctx, doc):
    """all_matches keeps cursors for the free matches and returns the locks; all matches locked is a refusal."""
    from plugin.writer.search_normalize import MatchMode

    reset_body(doc, ctx, "Seller one.", "Seller two.", "Seller three.")
    ps = body_paragraphs(doc.getText())
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("Locked")
    sec_cur = doc.getText().createTextCursorByRange(ps[1].getStart())
    sec_cur.gotoRange(ps[2].getEnd(), True)
    doc.getText().insertTextContent(sec_cur, sec, True)
    sec.setPropertyValue("IsProtected", True)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    try:
        cursors, err, mode, skipped, locks = target_cursors(
            tool_ctx, {"target": "search", "old_content": "Seller", "all_matches": True}
        )
        assert err is None, err
        assert [c.getString() for c in cursors] == ["Seller"]
        assert doc.getText().compareRegionStarts(cursors[0], ps[0]) == 0
        assert skipped == 0
        assert [(lock.code, lock.subject) for lock in locks] == [("PROTECTED_SECTION", "Locked")] * 2, locks
        assert mode == MatchMode(True, False)

        cursors_all, err_all, mode_all, skipped_all, locks_all = target_cursors(
            tool_ctx, {"target": "search", "old_content": "Seller t", "all_matches": True}
        )
        assert cursors_all == []
        assert locks_all == []
        assert skipped_all == 0
        assert mode_all == MatchMode(True, False)
        assert err_all == {
            "status": "error",
            "code": "PROTECTED_SECTION",
            "message": locks[0].message,
            "applied": False,
            "matched": True,
            "matched_case_sensitive": True,
            "matched_folded": False,
        }, err_all
    finally:
        sec.setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_style_tools_record_mode_change_is_one_tagged_change_uno(ctx, doc):
    from plugin.writer import inline_review
    from plugin.writer.review_scan import is_agent_token

    reset_body(doc, ctx, "First alpha beta.", "Second paragraph here.", "Third formatted line.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    orig_para_style = body_paragraphs(doc.getText())[1].getPropertyValue("ParaStyleName")
    orig_weight = find_first(doc, "Third formatted line.").getPropertyValue("CharWeight")

    with review_mode("record"):
        res_char = ApplyStyle().execute(
            tool_ctx, style="Emphasis", family="CharacterStyles", target="search", old_content="alpha"
        )
        rls_1 = list_redlines(doc)
        assert rls_1 and all(is_agent_token(r["RedlineComment"]) for r in rls_1), rls_1
        tokens_1 = {r["RedlineComment"] for r in rls_1}
        assert res_char["tracked"] is True and res_char["pending_review"] is True, res_char
        assert res_char["review_mode"] == "record", res_char
        assert len(tokens_1) == 1, rls_1

        res_para = ApplyStyle().execute(
            tool_ctx, style="Heading 2", family="ParagraphStyles", target="search", old_content="Second paragraph here."
        )
        rls_2 = list_redlines(doc)
        assert len(rls_2) > len(rls_1) and all(is_agent_token(r["RedlineComment"]) for r in rls_2), rls_2
        tokens_2 = {r["RedlineComment"] for r in rls_2} - tokens_1
        assert res_para["tracked"] is True and res_para["pending_review"] is True, res_para
        assert res_para["review_mode"] == "record", res_para
        assert len(tokens_2) == 1, rls_2

        res_fmt = StyleFormatText().execute(
            tool_ctx,
            properties={"CharWeight": 150.0, "ParaAdjust": "center"},
            target="search",
            old_content="Third formatted line.",
        )
        rls_3 = list_redlines(doc)
        assert len(rls_3) > len(rls_2) and all(is_agent_token(r["RedlineComment"]) for r in rls_3), rls_3
        tokens_3 = {r["RedlineComment"] for r in rls_3} - tokens_1 - tokens_2
        assert res_fmt["tracked"] is True and res_fmt["pending_review"] is True, res_fmt
        assert res_fmt["review_mode"] == "record", res_fmt
        assert len(tokens_3) == 1, rls_3

    assert doc.getPropertyValue("RecordChanges") is False
    tok_char = next(iter(tokens_1))
    tok_para = next(iter(tokens_2))
    tok_fmt = next(iter(tokens_3))
    assert len({tok_char, tok_para, tok_fmt}) == 3

    for tok in (tok_char, tok_para, tok_fmt):
        outcome, _view = inline_review.resolve_agent_change(doc, ctx, tok, accept=False)
        assert outcome.status == inline_review.ResolveStatus.RESOLVED, (tok, outcome)

    assert find_first(doc, "alpha").getPropertyValue("CharStyleName") == ""
    assert body_paragraphs(doc.getText())[1].getPropertyValue("ParaStyleName") == orig_para_style
    assert find_first(doc, "Third formatted line.").getPropertyValue("CharWeight") == orig_weight
    assert list_redlines(doc) == []


@native_test
@with_native_doc("writer", reuse=False)
def test_style_format_text_record_mode_flags_unrecorded_para_props_on_list_item_uno(ctx, doc):
    """A list item gets no ParagraphFormat redline, so ParaAdjust is named as unrecorded beside the tracked CharWeight."""
    text = doc.getText()
    reset_body(doc, ctx, "Apple", "Banana", "Cherry")
    whole = text.createTextCursor()
    whole.gotoStart(False)
    whole.gotoEnd(True)
    whole.setPropertyValue("NumberingStyleName", "Numbering 123")
    assert doc.getPropertyValue("RecordChanges") is False

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with review_mode("record"):
        res = StyleFormatText().execute(
            tool_ctx,
            properties={"CharWeight": 150.0, "ParaAdjust": "center"},
            target="search",
            old_content="Cherry",
        )
        assert doc.getPropertyValue("RecordChanges") is False
    assert res["status"] == "ok", res
    assert res["tracked"] is True, res
    assert res["style_unreviewed"] is True, res
    assert res["pending_review"] is True, res
    assert res["review_mode"] == "record", res
    assert "ParaAdjust" in res["warning"], res

    cherry = body_paragraphs(text)[2]
    assert int(cherry.getPropertyValue("ParaAdjust")) == 3  # ParagraphAdjust CENTER
    assert find_first(doc, "Cherry").getPropertyValue("CharWeight") == 150.0
    assert sorted(set(list_redline_types(doc))) == ["Format"], list_redlines(doc)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_char_style_over_own_pending_insertion_folds_in_record_mode_uno(ctx, doc):
    reset_body(doc, ctx, "Prefix ")
    office_author = review_authors.office_author(ctx)
    with recording_as(doc, ctx, office_author):
        text = doc.getText()
        end_cur = text.createTextCursor()
        end_cur.gotoEnd(False)
        text.insertString(end_cur, "INS ", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    with review_mode("record"):
        res = ApplyStyle().execute(
            tool_ctx,
            style="Emphasis",
            family="CharacterStyles",
            target="search",
            old_content="INS",
            all_matches=False,
        )
        assert res["status"] == "ok", res

    assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Insert", office_author)]
    assert find_first(doc, "INS").getPropertyValue("CharStyleName") == "Emphasis"
    reject_all_changes(doc, ctx)
    assert doc.getText().getString() == "Prefix "


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_style_tools_mid_batch_failure_rolls_back_in_off_and_record_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    office_author = review_authors.office_author(ctx)
    orig_apply_one = ApplyStyle._apply_one

    for mode in ("off", "record"):
        reset_body(doc, ctx, "Target one and Target two.")
        doc.getUndoManager().clear()
        calls = 0

        def failing_apply_one(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ValueError("boom")
            return orig_apply_one(self, *args, **kwargs)

        with review_mode(mode), patch.object(ApplyStyle, "_apply_one", failing_apply_one):
            res = ApplyStyle().execute(
                tool_ctx,
                style="Emphasis",
                family="CharacterStyles",
                target="search",
                old_content="Target",
                all_matches=True,
            )

        assert res["status"] == "error", (mode, res)
        assert res["code"] == "TOOL_EXECUTION_ERROR", (mode, res)
        assert res["message"].startswith(
            "Failed to apply style 'Emphasis'; the change was rolled back"
        ), (mode, res)
        assert list_redlines(doc) == [], mode
        assert tuple(doc.getUndoManager().getAllUndoActionTitles() or ()) == (), mode
        assert doc.getPropertyValue("RecordChanges") is False, mode
        if mode == "record":
            assert review_authors.office_author(ctx) == office_author

        sd = doc.createSearchDescriptor()
        sd.SearchString = "Target"
        matches = doc.findAll(sd)
        assert matches.getCount() == 2
        for idx in range(2):
            assert matches.getByIndex(idx).getPropertyValue("CharStyleName") == "", (mode, idx)


@native_test
@with_native_doc("writer", reuse=False)
def test_apply_style_full_document_covers_leading_table_uno(ctx, doc):
    """apply_style with target='full_document' styles cells of a leading table as well as body text."""
    text = doc.getText()
    t1 = _insert_table(doc, text, text.getStart(), rows=1, cols=2)
    t1.getCellByName("A1").setString("LeadCell")
    text.insertString(text.getEnd(), "BodyPara", False)
    assert text.createEnumeration().nextElement().supportsService("com.sun.star.text.TextTable")

    a1_para = t1.getCellByName("A1").createEnumeration().nextElement()
    before_a1 = a1_para.getPropertyValue("ParaStyleName")
    undo_mgr = doc.getUndoManager()
    undo_before = len(undo_mgr.getAllUndoActionTitles())

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyStyle().execute(
        tool_ctx,
        style="Quotations",
        family="ParagraphStyles",
        target="full_document",
        clear_direct="style_props",
    )
    assert res["status"] == "ok", res
    assert len(undo_mgr.getAllUndoActionTitles()) == undo_before + 1
    assert t1.getCellByName("A1").createEnumeration().nextElement().getPropertyValue("ParaStyleName") == "Quotations"
    assert body_paragraphs(text)[-1].getPropertyValue("ParaStyleName") == "Quotations"

    undo_mgr.undo()
    assert t1.getCellByName("A1").createEnumeration().nextElement().getPropertyValue("ParaStyleName") == before_a1

    res_char = ApplyStyle().execute(
        tool_ctx,
        style="Emphasis",
        family="CharacterStyles",
        target="full_document",
        clear_direct="none",
    )
    assert res_char["status"] == "ok", res_char
    a1_portion = t1.getCellByName("A1").createEnumeration().nextElement().createEnumeration().nextElement()
    assert a1_portion.getPropertyValue("CharStyleName") == "Emphasis"


@native_test
@with_native_doc("writer", reuse=False)
def test_apply_style_search_skips_table_of_contents_uno(ctx, doc):
    """apply_style target='search' skips TOC rows even when the TOC is unprotected."""
    reset_body(doc, ctx, "Budget plan", "Text.")
    heading = body_paragraphs(doc.getText())[0]
    heading.setPropertyValue("ParaStyleName", "Heading 1")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    assert IndexesCreate().execute(tool_ctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"
    doc.getDocumentIndexes().getByIndex(0).setPropertyValue("IsProtected", False)

    toc_paras = [p for p in body_paragraphs(doc.getText()) if enclosing_index(p) is not None]
    toc_title = next(p for p in toc_paras if "Table of Contents" in p.getString())
    toc_row = next(p for p in toc_paras if "Budget plan" in p.getString())
    title_style_before = toc_title.getPropertyValue("ParaStyleName")

    res = ApplyStyle().execute(
        tool_ctx,
        style="Heading 2",
        family="ParagraphStyles",
        target="search",
        old_content="Budget plan",
        occurrence=0,
    )
    assert res["status"] == "ok", res
    assert heading.getPropertyValue("ParaStyleName") == "Heading 2"
    assert toc_row.getPropertyValue("ParaStyleName") == "Contents 1"

    miss = ApplyStyle().execute(
        tool_ctx,
        style="Heading 2",
        family="ParagraphStyles",
        target="search",
        old_content="Table of Contents",
        occurrence=0,
    )
    assert miss["status"] == "error", miss
    assert miss["code"] == "OLD_CONTENT_NOT_FOUND", miss
    assert toc_title.getPropertyValue("ParaStyleName") == title_style_before


@native_test
@with_native_doc("writer", reuse=False)
def test_style_format_text_break_type_name_number_and_error_uno(ctx, doc):
    """style_format_text accepts BreakType by name (any case) and number, and lists valid names on error."""
    reset_body(doc, ctx, "First paragraph", "Second paragraph")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    second = body_paragraphs(doc.getText())[1]

    res_name = StyleFormatText().execute(
        tool_ctx,
        target="search",
        old_content="Second paragraph",
        properties={"BreakType": "PAGE_BEFORE"},
    )
    assert res_name["status"] == "ok", res_name
    assert res_name["properties"]["BreakType"] == "PAGE_BEFORE"
    assert res_name["after"]["BreakType"] == "PAGE_BEFORE"
    assert second.getPropertyValue("BreakType").value == "PAGE_BEFORE"

    res_lower = StyleFormatText().execute(
        tool_ctx,
        target="search",
        old_content="Second paragraph",
        properties={"BreakType": "page_after"},
    )
    assert res_lower["status"] == "ok", res_lower
    assert res_lower["after"]["BreakType"] == "PAGE_AFTER"
    assert second.getPropertyValue("BreakType").value == "PAGE_AFTER"

    res_num = StyleFormatText().execute(
        tool_ctx,
        target="search",
        old_content="Second paragraph",
        properties={"BreakType": 0},
    )
    assert res_num["status"] == "ok", res_num
    assert res_num["properties"]["BreakType"] == "NONE"
    assert res_num["after"]["BreakType"] == "NONE"
    assert second.getPropertyValue("BreakType").value == "NONE"

    res_num_pb = StyleFormatText().execute(
        tool_ctx,
        target="search",
        old_content="Second paragraph",
        properties={"BreakType": 4},
    )
    assert res_num_pb["status"] == "ok", res_num_pb
    assert res_num_pb["after"]["BreakType"] == "PAGE_BEFORE"
    assert second.getPropertyValue("BreakType").value == "PAGE_BEFORE"

    res_bad = StyleFormatText().execute(
        tool_ctx,
        target="search",
        old_content="Second paragraph",
        properties={"BreakType": "SIDEWAYS"},
    )
    assert res_bad["status"] == "error", res_bad
    assert res_bad["code"] == "INVALID_PARAM", res_bad
    for expected in ("NONE", "COLUMN_BEFORE", "COLUMN_AFTER", "COLUMN_BOTH", "PAGE_BEFORE", "PAGE_AFTER", "PAGE_BOTH"):
        assert expected in res_bad["message"], res_bad["message"]


def _write_theme_color_docx(path: Path) -> None:
    """Minimal .docx with Heading 1 and body run 'TargetWord' both using w:themeColor='accent1'."""
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '<Override PartName="/word/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>"
        ),
        "word/_rels/document.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>'
            "</Relationships>"
        ),
        "word/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
            '<w:style w:type="paragraph" w:styleId="Heading1">'
            '<w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
            '<w:rPr><w:color w:val="4472C4" w:themeColor="accent1"/></w:rPr>'
            "</w:style></w:styles>"
        ),
        "word/document.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Heading Title</w:t></w:r></w:p>'
            '<w:p><w:r><w:rPr><w:color w:val="4472C4" w:themeColor="accent1"/></w:rPr><w:t>TargetWord</w:t></w:r></w:p>'
            "</w:body></w:document>"
        ),
        "word/theme/theme1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office">'
            '<a:themeElements><a:clrScheme name="Office">'
            '<a:dk1><a:srgbClr val="000000"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
            '<a:dk2><a:srgbClr val="44546A"/></a:dk2><a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>'
            '<a:accent1><a:srgbClr val="4472C4"/></a:accent1><a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
            '<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3><a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
            '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5><a:accent6><a:srgbClr val="70AD47"/></a:accent6>'
            '<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink>'
            "</a:clrScheme>"
            '<a:fontScheme name="Office"><a:majorFont><a:latin typeface="Calibri"/></a:majorFont>'
            '<a:minorFont><a:latin typeface="Calibri"/></a:minorFont></a:fontScheme>'
            '<a:fmtScheme name="Office"><a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
            '<a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
            "<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>"
            '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst></a:fmtScheme>'
            "</a:themeElements></a:theme>"
        ),
    }
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)


@native_test
def test_theme_color_cleared_for_word_and_heading_style_docx_uno(ctx):
    """style_format_text and style_update drop w:themeColor on changed runs/styles and undo in one step."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        src_path = Path(tmp_dir) / "themed.docx"
        out_path = Path(tmp_dir) / "saved.docx"
        _write_theme_color_docx(src_path)
        desktop = get_desktop(ctx)
        doc = desktop.loadComponentFromURL(
            src_path.resolve().as_uri(),
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
        try:
            doc.setPropertyValue("RecordChanges", False)
            tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
            h1 = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
            word = find_first(doc, "TargetWord")
            assert h1.getPropertyValue("CharColorTheme") == 4
            assert word.getPropertyValue("CharColorTheme") == 4

            res_word = StyleFormatText().execute(
                tool_ctx,
                target="search",
                old_content="TargetWord",
                properties={"CharColor": "#CC3300"},
            )
            assert res_word["status"] == "ok", res_word

            res_style = StyleUpdate().execute(
                tool_ctx,
                style="Heading 1",
                family="ParagraphStyles",
                property_updates={"CharColor": "#CC3300"},
            )
            assert res_style["status"] == "ok", res_style

            doc.storeToURL(
                out_path.resolve().as_uri(),
                (create_property_value("FilterName", "MS Word 2007 XML"),),
            )
            with zipfile.ZipFile(out_path) as zf:
                doc_xml = zf.read("word/document.xml").decode("utf-8")
                styles_xml = zf.read("word/styles.xml").decode("utf-8")
            assert "CC3300" in doc_xml.upper(), doc_xml
            assert "w:themeColor" not in doc_xml, doc_xml
            assert "CC3300" in styles_xml.upper(), styles_xml
            assert "w:themeColor" not in styles_xml, styles_xml

            undo_mgr = doc.getUndoManager()
            undo_mgr.undo()
            assert h1.getPropertyValue("CharColorTheme") == 4
            assert h1.getPropertyValue("CharColor") == 0x4472C4

            undo_mgr.undo()
            word_after = find_first(doc, "TargetWord")
            assert word_after.getPropertyValue("CharColorTheme") == 4
            assert word_after.getPropertyValue("CharColor") == 0x4472C4
        finally:
            TestingFactory.close_doc(doc)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_style_format_text_full_document_over_1000_nodes_keeps_color_uno(ctx, doc):
    """Batching CharColor and CharColorTheme avoids GetCursorAttr's 1000-node black reset."""
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    # SwXText::setString splits on CR into real SwTextNode paragraphs (LF makes line breaks in one node).
    text.setString("\r".join(f"P{i}" for i in range(1001)))

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = StyleFormatText().execute(
        tool_ctx,
        target="full_document",
        properties={"CharColor": "#CC3300"},
    )
    assert res["status"] == "ok", res

    paras = body_paragraphs(text)
    assert len(paras) == 1001
    for para in (paras[0], paras[-1]):
        cur = text.createTextCursorByRange(para)
        assert cur.getPropertyValue("CharColor") == 0xCC3300
        assert cur.getPropertyValue("CharColorTheme") == -1
