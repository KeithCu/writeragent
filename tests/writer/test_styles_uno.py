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
import tempfile

import uno
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER

from plugin.doc.compound_undo import undo_titles
from plugin.doc.text_helpers import keep_style_alive, set_para_props
from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from plugin.writer.style_apply import StyleFormatText
from plugin.writer.styles import StyleClone, StyleCreate, StyleGetInfo, StyleImport, StyleList, StyleUpdate
from plugin.tests.testing_utils import TestingFactory, png_bytes, with_native_doc
from tests.writer.roundtrip import roundtrip


@native_test
@with_native_doc("writer")
@roundtrip
def test_create_paragraph_style_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    style_name = "AgentCustomPara"
    tool = StyleCreate()
    res = tool.execute(tool_ctx, style=style_name, family="ParagraphStyles", parent_style="Standard", property_updates={"CharWeight": 150.0, "CharColor": "#FF0000"})

    assert res["status"] == "ok", f"Tool failed: {res.get('message') or res}"

    # Verify via UNO
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    assert para_styles.hasByName(style_name)

    style = para_styles.getByName(style_name)
    assert style.getParentStyle() == "Standard"
    assert style.getPropertyValue("CharWeight") == 150.0
    assert int(style.getPropertyValue("CharColor")) == 0xFF0000


@native_test
@with_native_doc("writer")
@roundtrip
def test_create_conditional_style_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    style_name = "AgentCondPara"
    rules = [{"context": "Table", "target_style": "Heading 1"}]
    tool = StyleCreate()
    res = tool.execute(tool_ctx, style=style_name, family="ParagraphStyles", conditional_rules=rules)

    assert res["status"] == "ok", f"Tool failed: {res.get('message') or res}"
    style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName(style_name)
    conds = style.getPropertyValue("ParaStyleConditions")
    assert any(nv.Name == "Table" and nv.Value == "Heading 1" for nv in conds), conds


@native_test
@with_native_doc("writer")
@roundtrip
def test_update_style_parent_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    # Create a style first
    style_name = "UpdateParentTest"
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    created = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName(style_name, created)

    tool = StyleUpdate()
    res = tool.execute(tool_ctx, style=style_name, family="ParagraphStyles", parent_style="Heading 1")

    assert res["status"] == "ok", f"Tool failed: {res.get('message') or res}"
    style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName(style_name)
    assert style.getParentStyle() == "Heading 1"


@native_test
@with_native_doc("writer")
@roundtrip
def test_update_style_para_adjust_and_missing_font_uno(ctx, doc):
    """ParaAdjust words write the UNO integer; a missing font is stored with a warning."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    style_name = "AgentAdjustFont"
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    created = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName(style_name, created)

    res = StyleUpdate().execute(
        tool_ctx, style=style_name, family="ParagraphStyles",
        property_updates={"ParaAdjust": "center", "CharFontName": "DefinitelyMissingFontXYZ"},
    )
    assert res["status"] == "ok", f"Tool failed: {res.get('message') or res}"
    style = para_styles.getByName(style_name)
    assert int(style.getPropertyValue("ParaAdjust")) == 3
    assert res["after"]["ParaAdjust"] == "center"
    assert style.getPropertyValue("CharFontName") == "DefinitelyMissingFontXYZ"
    assert "DefinitelyMissingFontXYZ" in (res.get("warning") or "")


@native_test
@with_native_doc("writer")
@roundtrip
def test_list_styles_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    tool = StyleList()
    res = tool.execute(tool_ctx, family="ParagraphStyles")

    assert res["status"] == "ok", f"Tool failed: {res.get('message') or res}"
    assert len(res["styles"]) > 0

    # Should contain core styles
    names = [s["name"] for s in res["styles"]]
    assert "Heading 1" in names
    assert "Text body" in names

    char_res = tool.execute(tool_ctx, family="CharacterStyles")
    assert char_res["status"] == "ok", char_res
    assert "No Character Style" in [s["name"] for s in char_res["styles"]]


def _drop_style(family, name):
    """Pooled native docs keep user styles across tests. Drop leftovers first."""
    if family.hasByName(name):
        family.removeByName(name)


@native_test
@with_native_doc("writer")
@roundtrip
def test_clone_paragraph_style_uno(ctx, doc):
    """Sibling paragraph clone keeps parent, FollowStyle, and a direct override (probe C9)."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    para = doc.getStyleFamilies().getByName("ParagraphStyles")
    _drop_style(para, "CloneSrcPara")
    _drop_style(para, "CloneDstPara")
    src = doc.createInstance("com.sun.star.style.ParagraphStyle")
    src.setParentStyle("Heading 1")
    para.insertByName("CloneSrcPara", src)
    src.setPropertyValue("FollowStyle", "Text body")
    src.setPropertyValue("CharWeight", 150.0)
    src.setPropertyValue("ParaTopMargin", 400)

    res = StyleClone().execute(tool_ctx, style="CloneSrcPara", new_style="CloneDstPara", family="ParagraphStyles")

    assert res["status"] == "ok", res
    assert res["properties_copied"] >= 1
    dst = para.getByName("CloneDstPara")
    assert dst.getParentStyle() == "Heading 1"
    assert dst.getPropertyValue("FollowStyle") == "Text body"
    assert float(dst.getPropertyValue("CharWeight")) == 150.0
    assert int(dst.getPropertyValue("ParaTopMargin")) == 400


@native_test
@with_native_doc("writer")
def test_clone_paragraph_style_with_typed_sequences_uno(ctx, doc):
    """Tab stops and a theme grab bag, as Word files carry them, survive the clone."""
    family = doc.getStyleFamilies().getByName("ParagraphStyles")
    source_name = "Clone Typed Source"
    clone_name = "Clone Typed Copy"
    _drop_style(family, clone_name)
    _drop_style(family, source_name)
    source = doc.createInstance("com.sun.star.style.ParagraphStyle")
    family.insertByName(source_name, source)
    keep_style_alive(source)
    tab = uno.createUnoStruct("com.sun.star.style.TabStop")
    tab.Position = 3000
    tab.FillChar = " "
    tab.DecimalChar = "."
    set_para_props(source, {
        "ParaTabStops": (tab,),
        "CharInteropGrabBag": (create_property_value("CharThemeColor", "accent1"),),
    })
    try:
        res = StyleClone().execute(
            TestingFactory.create_context(doc, ctx),
            style=source_name, new_style=clone_name, family="ParagraphStyles",
        )
        assert res["status"] == "ok", res
        clone = family.getByName(clone_name)
        tabs = [[(t.Position, t.Alignment.value) for t in s.getPropertyValue("ParaTabStops")] for s in (source, clone)]
        assert tabs[1] == tabs[0] == [(3000, "LEFT")], tabs
        bags = [[(v.Name, v.Value) for v in s.getPropertyValue("CharInteropGrabBag")] for s in (source, clone)]
        assert bags[1] == bags[0] == [("CharThemeColor", "accent1")], bags
    finally:
        _drop_style(family, clone_name)
        _drop_style(family, source_name)


@native_test
@with_native_doc("writer")
@roundtrip
def test_clone_character_style_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    fam = doc.getStyleFamilies().getByName("CharacterStyles")
    _drop_style(fam, "CloneSrcChar")
    _drop_style(fam, "CloneDstChar")
    src = doc.createInstance("com.sun.star.style.CharacterStyle")
    fam.insertByName("CloneSrcChar", src)
    src.setPropertyValue("CharWeight", 150.0)
    parent = src.getParentStyle()

    res = StyleClone().execute(
        tool_ctx, style="CloneSrcChar", new_style="CloneDstChar", family="CharacterStyles",
    )

    assert res["status"] == "ok", res
    dst = fam.getByName("CloneDstChar")
    assert dst.getParentStyle() == parent
    assert float(dst.getPropertyValue("CharWeight")) == 150.0


@native_test
@with_native_doc("writer")
@roundtrip
def test_clone_page_style_uno(ctx, doc):
    """Page clone is an independent style. FollowStyle stays the clone's own name (probe C3)."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    pages = doc.getStyleFamilies().getByName("PageStyles")
    _drop_style(pages, "ClonePageSrc")
    _drop_style(pages, "ClonePageDst")
    src = doc.createInstance("com.sun.star.style.PageStyle")
    pages.insertByName("ClonePageSrc", src)
    src.setPropertyValue("LeftMargin", 1234)

    res = StyleClone().execute(
        tool_ctx, style="ClonePageSrc", new_style="ClonePageDst", family="PageStyles",
    )

    assert res["status"] == "ok", res
    dst = pages.getByName("ClonePageDst")
    assert dst.getPropertyValue("FollowStyle") == "ClonePageDst"
    # Twip rounding: 1234 can read back as 1235 (probe C3). Compare to the source read-back.
    assert abs(int(dst.getPropertyValue("LeftMargin")) - int(src.getPropertyValue("LeftMargin"))) <= 2


@native_test
@with_native_doc("writer")
@roundtrip
def test_para_back_color_hex_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    style_name = "AgentBackColorTest"
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    _drop_style(fam, style_name)

    res = StyleCreate().execute(
        tool_ctx, style=style_name, family="ParagraphStyles",
        property_updates={"ParaBackColor": "#00FF00"},
    )
    assert res["status"] == "ok", f"Tool failed: {res}"
    style = fam.getByName(style_name)
    assert int(style.getPropertyValue("ParaBackColor")) == 0x00FF00

    res2 = StyleUpdate().execute(
        tool_ctx, style=style_name, family="ParagraphStyles",
        property_updates={"ParaBackColor": -1},
    )
    assert res2["status"] == "ok", f"Tool failed: {res2}"
    assert int(style.getPropertyValue("ParaBackColor")) == -1


@native_test
@with_native_doc("writer")
@roundtrip
def test_char_posture_roundtrip_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    style_name = "AgentPostureTest"
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    _drop_style(fam, style_name)

    res = StyleCreate().execute(
        tool_ctx, style=style_name, family="ParagraphStyles",
        property_updates={"CharPosture": 2},
    )
    assert res["status"] == "ok", f"Tool failed: {res}"

    info = StyleGetInfo().execute(tool_ctx, style=style_name, family="ParagraphStyles")
    assert info["status"] == "ok"
    assert info["CharPosture"] == 2

    style = fam.getByName(style_name)
    uno_val = style.getPropertyValue("CharPosture")
    if hasattr(uno_val, "value"):
        assert uno_val.value == "ITALIC"
    else:
        assert int(uno_val) == 2


@native_test
@with_native_doc("writer")
@roundtrip
def test_style_update_char_color_int_and_minus_one_uno(ctx, doc):
    from plugin.framework.tool import prepare_tool_call

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    tool = StyleUpdate()
    style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard")

    prep_blue = prepare_tool_call(
        tool,
        tool_ctx,
        "style_update",
        {"style": "Standard", "property_updates": {"CharColor": 255}},
    )
    assert prep_blue.error is None, prep_blue.error
    res_blue = tool.execute(tool_ctx, **prep_blue.kwargs)
    assert res_blue.get("status") == "ok", res_blue
    assert int(style.getPropertyValue("CharColor")) == 255

    prep_auto = prepare_tool_call(
        tool,
        tool_ctx,
        "style_update",
        {"style": "Standard", "property_updates": {"CharColor": -1}},
    )
    assert prep_auto.error is None, prep_auto.error
    res_auto = tool.execute(tool_ctx, **prep_auto.kwargs)
    assert res_auto.get("status") == "ok", res_auto
    assert int(style.getPropertyValue("CharColor")) == -1


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_tab_stop_words_reach_the_document_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()
    text.setString("Paragraph with tab stops")

    style_name = "AgentTabStopStyle"
    res_create = StyleCreate().execute(
        tool_ctx,
        style=style_name,
        family="ParagraphStyles",
        property_updates={"ParaTabStops": [{"Position": 2000, "Alignment": "right", "FillChar": "."}]},
    )
    assert res_create["status"] == "ok", res_create

    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    style = para_styles.getByName(style_name)
    stops = style.getPropertyValue("ParaTabStops")
    assert len(stops) == 1
    assert stops[0].Position == 2000
    assert stops[0].Alignment.value == "RIGHT"
    assert stops[0].FillChar.value == "."

    res_fmt = StyleFormatText().execute(
        tool_ctx,
        target="full_document",
        properties={"ParaTabStops": [{"Position": 3000, "Alignment": "center", "FillChar": "_"}]},
        all_matches=False,
    )
    assert res_fmt["status"] == "ok", res_fmt
    para = text.createEnumeration().nextElement()
    para_stops = para.getPropertyValue("ParaTabStops")
    assert len(para_stops) == 1
    assert para_stops[0].Position == 3000
    assert para_stops[0].Alignment.value == "CENTER"
    assert para_stops[0].FillChar.value == "_"

    res_bad = StyleUpdate().execute(
        tool_ctx,
        style=style_name,
        family="ParagraphStyles",
        property_updates={"ParaTabStops": [{"Position": 1000, "Alignment": "SIDEWAYS"}]},
    )
    assert res_bad["status"] == "error", res_bad
    assert res_bad["code"] == "INVALID_PARAM"
    stops_after = style.getPropertyValue("ParaTabStops")
    assert len(stops_after) == 1
    assert stops_after[0].Position == 2000
    assert stops_after[0].Alignment.value == "RIGHT"
    assert stops_after[0].FillChar.value == "."


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_loads_template_styles_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    fd, path = tempfile.mkstemp(suffix=".odt")
    os.close(fd)
    try:
        src = desktop.loadComponentFromURL(
            "private:factory/swriter",
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
        try:
            src_para_styles = src.getStyleFamilies().getByName("ParagraphStyles")
            imported_style = src.createInstance("com.sun.star.style.ParagraphStyle")
            src_para_styles.insertByName("AgentImported", imported_style)
            imported_style.setPropertyValue("CharWeight", 150.0)
            src_para_styles.getByName("Heading 1").setPropertyValue("CharColor", 0x00AA00)
            src.storeToURL(uno.systemPathToFileUrl(path), ())

            text = doc.getText()
            text.setString("Heading para")
            para = text.createEnumeration().nextElement()
            para.setPropertyValue("ParaStyleName", "Heading 1")
            before = int(para.getPropertyValue("CharColor"))

            res_merge = StyleImport().execute(tool_ctx, path=path, overwrite=False, load_paragraph_styles=True, load_page_styles=False, load_frame_styles=False, load_numbering_styles=False)
            assert res_merge["status"] == "ok", res_merge
            dst_para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
            assert dst_para_styles.hasByName("AgentImported")
            assert dst_para_styles.getByName("AgentImported").getPropertyValue("CharWeight") == 150.0
            assert int(para.getPropertyValue("CharColor")) == before

            res_overwrite = StyleImport().execute(tool_ctx, path=path, overwrite=True, load_paragraph_styles=True, load_page_styles=False, load_frame_styles=False, load_numbering_styles=False)
            assert res_overwrite["status"] == "ok", res_overwrite
            assert int(para.getPropertyValue("CharColor")) == 0x00AA00
        finally:
            TestingFactory.close_doc(src)
    finally:
        os.remove(path)

@native_test
@with_native_doc("writer", reuse=False)
def test_style_update_after_get_info_preserves_inherited_properties_uno(ctx, doc):
    """Echoing style_get_info output into style_update does not pin inherited DEFAULT_VALUE properties."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    h1 = para_styles.getByName("Heading 1")
    assert h1.getPropertyState("CharFontName").value == "DEFAULT_VALUE"

    info = StyleGetInfo().execute(tool_ctx, style="Heading 1", family="ParagraphStyles")
    assert info["status"] == "ok", info
    skip = {"status", "name", "family", "is_user_defined", "is_in_use", "ParentStyle"}
    updates = {k: v for k, v in info.items() if k not in skip}

    res = StyleUpdate().execute(
        tool_ctx,
        style="Heading 1",
        family="ParagraphStyles",
        property_updates=updates,
    )
    assert res["status"] == "ok", res
    assert "CharFontName" in res.get("unchanged_inherited", []), res
    assert h1.getPropertyState("CharFontName").value == "DEFAULT_VALUE"


@native_test
@with_native_doc("writer", reuse=False)
def test_style_update_is_one_undo_step_uno(ctx, doc):
    """Updating multiple properties in style_update lands in one undo step."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    created = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName("UndoStyleTest", created)
    style = para_styles.getByName("UndoStyleTest")

    orig_weight = style.getPropertyValue("CharWeight")
    orig_color = int(style.getPropertyValue("CharColor"))
    orig_adjust = int(style.getPropertyValue("ParaAdjust"))

    um = doc.getUndoManager()
    um.clear()
    res = StyleUpdate().execute(
        tool_ctx,
        style="UndoStyleTest",
        family="ParagraphStyles",
        property_updates={"CharWeight": 150.0, "CharColor": "#FF0000", "ParaAdjust": "center"},
    )
    assert res["status"] == "ok", res
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    um.undo()
    assert style.getPropertyValue("CharWeight") == orig_weight
    assert int(style.getPropertyValue("CharColor")) == orig_color
    assert int(style.getPropertyValue("ParaAdjust")) == orig_adjust


@native_test
@with_native_doc("writer", reuse=False)
def test_style_update_parent_is_one_undo_step_uno(ctx, doc):
    """style_update records parent_style changes in the undo step, both with properties and alone."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.getText().setString("earlier")
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    created = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName("UndoParentTest", created)
    style = para_styles.getByName("UndoParentTest")
    assert style.getParentStyle() == ""

    um = doc.getUndoManager()
    before = undo_titles(doc) or ()

    # Parent + property: one undo reverts both.
    res = StyleUpdate().execute(
        tool_ctx,
        style="UndoParentTest",
        family="ParagraphStyles",
        parent_style="Heading",
        property_updates={"CharWeight": 150.0},
    )
    assert res["status"] == "ok", res
    assert len(undo_titles(doc) or ()) == len(before) + 1, undo_titles(doc)
    assert style.getParentStyle() == "Heading"
    assert style.getPropertyValue("CharWeight") == 150.0

    um.undo()
    assert style.getParentStyle() == ""
    assert style.getPropertyState("CharWeight").value == "DEFAULT_VALUE"
    assert (undo_titles(doc) or ()) == before

    um.redo()
    assert style.getParentStyle() == "Heading"
    assert style.getPropertyValue("CharWeight") == 150.0
    um.undo()

    # Parent only (from ''): one undo reverts parent without touching earlier typing.
    before_parent = undo_titles(doc) or ()
    res_only = StyleUpdate().execute(
        tool_ctx,
        style="UndoParentTest",
        family="ParagraphStyles",
        parent_style="Text body",
    )
    assert res_only["status"] == "ok", res_only
    after_parent = undo_titles(doc) or ()
    assert len(after_parent) == len(before_parent) + 1, after_parent
    assert style.getParentStyle() == "Text body"

    # No-op repeat with the same parent adds no undo step.
    res_noop = StyleUpdate().execute(
        tool_ctx,
        style="UndoParentTest",
        family="ParagraphStyles",
        parent_style="Text body",
    )
    assert res_noop["status"] == "ok", res_noop
    assert (undo_titles(doc) or ()) == after_parent

    um.undo()
    assert style.getParentStyle() == ""
    assert doc.getText().getString() == "earlier"
    assert (undo_titles(doc) or ()) == before_parent

    um.redo()
    assert style.getParentStyle() == "Text body"


@native_test
@with_native_doc("writer", reuse=False)
def test_style_create_with_properties_is_one_undo_step_uno(ctx, doc):
    """style_create with property_updates leaves one undo step whose Undo removes the style."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()
    families = doc.getStyleFamilies()

    for family, style_name in (
        ("ParagraphStyles", "AgentUndoParaCreate"),
        ("CharacterStyles", "AgentUndoCharCreate"),
    ):
        fam = families.getByName(family)
        _drop_style(fam, style_name)
        before = undo_titles(doc) or ()

        res = StyleCreate().execute(
            tool_ctx,
            style=style_name,
            family=family,
            property_updates={"CharWeight": 150.0, "CharHeight": 14.0},
        )
        assert res["status"] == "ok", res
        assert fam.hasByName(style_name)
        assert fam.getByName(style_name).getPropertyValue("CharWeight") == 150.0
        assert len(undo_titles(doc) or ()) == len(before) + 1, undo_titles(doc)

        um.undo()
        assert not fam.hasByName(style_name), f"{family}/{style_name} remained after one Undo"
        assert (undo_titles(doc) or ()) == before


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_undo_warning_and_lost_header_uno(ctx, doc):
    """style_import leaves no no-op Insert file undo step, warns Undo won't revert, and reports lost headers."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    with tempfile.TemporaryDirectory() as tmp:
        tpl_path = os.path.join(tmp, "tpl.odt")
        src = desktop.loadComponentFromURL(
            "private:factory/swriter", "_blank", 0, (create_property_value("Hidden", True),)
        )
        try:
            src.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1").setPropertyValue("CharColor", 0x112233)
            src.storeToURL(uno.systemPathToFileUrl(tpl_path), ())
        finally:
            TestingFactory.close_doc(src)

        um = doc.getUndoManager()
        um.enterUndoContext("Prior edit")
        doc.getText().setString("Body text")
        um.leaveUndoContext()
        before_undo = undo_titles(doc)

        res_para = StyleImport().execute(
            tool_ctx,
            path=tpl_path,
            overwrite=True,
            load_paragraph_styles=True,
            load_page_styles=False,
            load_frame_styles=False,
            load_numbering_styles=False,
        )
        assert res_para["status"] == "ok", res_para
        assert "Undo" in res_para["warning"], res_para
        assert undo_titles(doc) == before_undo

        std = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        std.setPropertyValue("HeaderIsOn", True)
        std.getPropertyValue("HeaderText").setString("Company Letterhead Header")

        res_page = StyleImport().execute(
            tool_ctx,
            path=tpl_path,
            overwrite=True,
            load_paragraph_styles=False,
            load_page_styles=True,
            load_frame_styles=False,
            load_numbering_styles=False,
        )
        assert res_page["status"] == "ok", res_page
        assert "Undo" in res_page["warning"], res_page
        assert "Standard" in res_page["warning"], res_page
        assert "Company Letterhead Header" in res_page["warning"], res_page
        assert doc.getStyleFamilies().getByName("PageStyles").getByName("Standard").getPropertyValue("HeaderIsOn") is False

        # A header that holds only a logo has no text, and is still reported when it goes.
        std = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        std.setPropertyValue("HeaderIsOn", True)
        header = std.getPropertyValue("HeaderText")
        img_path = os.path.join(tmp, "logo.png")
        with open(img_path, "wb") as f:
            f.write(png_bytes(4, 4, (20, 80, 200)))
        logo = doc.createInstance("com.sun.star.text.TextGraphicObject")
        logo.setName("OldLogo")
        logo.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        logo.setPropertyValue("AnchorType", AS_CHARACTER)
        logo.setPropertyValue("Width", 500)
        logo.setPropertyValue("Height", 500)
        header.insertTextContent(header.createTextCursor(), logo, False)

        res_logo = StyleImport().execute(
            tool_ctx,
            path=tpl_path,
            overwrite=True,
            load_paragraph_styles=False,
            load_page_styles=True,
            load_frame_styles=False,
            load_numbering_styles=False,
        )
        assert res_logo["status"] == "ok", res_logo
        assert 'Standard (header: picture "OldLogo")' in res_logo["warning"], res_logo


def _standard_header(target):
    """Turn on the Standard page style's header and return it."""
    std = target.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    std.setPropertyValue("HeaderIsOn", True)
    return std.getPropertyValue("HeaderText")


def _add_header_logo(target, tmp: str, size: int):
    """Put a picture named Image1, *size* square, in the Standard header."""
    img_path = os.path.join(tmp, "logo.png")
    with open(img_path, "wb") as f:
        f.write(png_bytes(4, 4, (20, 80, 200)))
    header = _standard_header(target)
    logo = target.createInstance("com.sun.star.text.TextGraphicObject")
    logo.setName("Image1")
    logo.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
    logo.setPropertyValue("AnchorType", AS_CHARACTER)
    logo.setPropertyValue("Width", size)
    logo.setPropertyValue("Height", size)
    header.insertTextContent(header.createTextCursor(), logo, False)
    return logo


def _save_template(ctx, tmp: str, fill) -> str:
    """Save a template built by *fill* from an empty Writer document; return its path."""
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    path = os.path.join(tmp, "tpl.odt")
    src = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, (create_property_value("Hidden", True),))
    try:
        fill(src)
        src.storeToURL(uno.systemPathToFileUrl(path), ())
    finally:
        TestingFactory.close_doc(src)
    return path


def _import_page_styles(ctx, doc, tpl_path: str) -> dict:
    result = StyleImport().execute(
        TestingFactory.create_context(doc=doc, ctx=ctx, env="native"),
        path=tpl_path,
        overwrite=True,
        load_paragraph_styles=False,
        load_page_styles=True,
        load_frame_styles=False,
        load_numbering_styles=False,
    )
    assert result["status"] == "ok", result
    return result


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_reports_logo_replaced_under_the_same_name_uno(ctx, doc):
    """Two header logos with one name but different sizes are different pictures."""
    with tempfile.TemporaryDirectory() as tmp:
        tpl_path = _save_template(ctx, tmp, lambda src: _add_header_logo(src, tmp, 2000))
        _add_header_logo(doc, tmp, 500)

        swapped = _import_page_styles(ctx, doc, tpl_path)
        assert 'picture "Image1"' in swapped["warning"], swapped

        # Loading the same logo again removes nothing.
        again = _import_page_styles(ctx, doc, tpl_path)
        assert "picture" not in again["warning"], again


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_ignores_margin_resize_of_relative_width_logo_uno(ctx, doc):
    """A logo sized relative to the page is the same logo under other margins."""
    with tempfile.TemporaryDirectory() as tmp:

        def add_relative_logo(target) -> None:
            _add_header_logo(target, tmp, 500).setPropertyValue("RelativeWidth", 50)

        def fill_template(src) -> None:
            add_relative_logo(src)
            src.getStyleFamilies().getByName("PageStyles").getByName("Standard").setPropertyValue("LeftMargin", 4000)

        tpl_path = _save_template(ctx, tmp, fill_template)
        add_relative_logo(doc)

        result = _import_page_styles(ctx, doc, tpl_path)

        assert "removed header/footer content" not in result["warning"], result


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_reports_relative_width_logo_of_another_height_uno(ctx, doc):
    """Two logos with one relative width but different fixed heights are different pictures."""

    def add_relative_logo(target, tmp: str, height: int) -> None:
        logo = _add_header_logo(target, tmp, 500)
        logo.setPropertyValue("RelativeWidth", 50)
        logo.setPropertyValue("Height", height)

    with tempfile.TemporaryDirectory() as tmp:
        tpl_path = _save_template(ctx, tmp, lambda src: add_relative_logo(src, tmp, 1500))
        add_relative_logo(doc, tmp, 500)

        result = _import_page_styles(ctx, doc, tpl_path)

        assert 'picture "Image1"' in result["warning"], result


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_ignores_margin_resize_of_synced_logo_uno(ctx, doc):
    """A side that follows a relative one changes with the page, and the logo is the same."""
    with tempfile.TemporaryDirectory() as tmp:

        def add_synced_logos(target) -> None:
            tall = _add_header_logo(target, tmp, 500)
            tall.setName("Image2")
            tall.setPropertyValue("RelativeHeight", 10)
            tall.setPropertyValue("IsSyncWidthToHeight", True)
            wide = _add_header_logo(target, tmp, 500)
            wide.setPropertyValue("RelativeWidth", 50)
            wide.setPropertyValue("IsSyncHeightToWidth", True)

        def fill_template(src) -> None:
            add_synced_logos(src)
            std = src.getStyleFamilies().getByName("PageStyles").getByName("Standard")
            std.setPropertyValue("LeftMargin", 4000)
            std.setPropertyValue("Height", 20000)

        tpl_path = _save_template(ctx, tmp, fill_template)
        add_synced_logos(doc)

        result = _import_page_styles(ctx, doc, tpl_path)

        assert "removed header/footer content" not in result["warning"], result


def _add_header_frame(target, height: int, **props) -> None:
    """Put a text frame named Address in the Standard header, then set *props* on it."""
    header = _standard_header(target)
    frame = target.createInstance("com.sun.star.text.TextFrame")
    frame.setName("Address")
    frame.setPropertyValue("AnchorType", AS_CHARACTER)
    frame.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 4000, height))
    header.insertTextContent(header.getEnd(), frame, False)
    for name, value in props.items():
        frame.setPropertyValue(name, value)


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_ignores_height_of_automatic_height_frame_uno(ctx, doc):
    """A frame sized to its text is the same frame, though its height is not saved."""

    def add_frame(target) -> None:
        _add_header_frame(target, 600, RelativeWidth=50, FrameIsAutomaticHeight=True)

    with tempfile.TemporaryDirectory() as tmp:
        tpl_path = _save_template(ctx, tmp, add_frame)
        add_frame(doc)

        result = _import_page_styles(ctx, doc, tpl_path)

        assert "removed header/footer content" not in result["warning"], result


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_reports_minimum_height_frame_of_another_height_uno(ctx, doc):
    """A minimum height is saved with the frame, so frames that differ in it are different."""
    min_size_type = uno.getConstantByName("com.sun.star.text.SizeType.MIN")
    with tempfile.TemporaryDirectory() as tmp:
        tpl_path = _save_template(ctx, tmp, lambda src: _add_header_frame(src, 1500, SizeType=min_size_type))
        _add_header_frame(doc, 600, SizeType=min_size_type)

        result = _import_page_styles(ctx, doc, tpl_path)

        assert 'object "Address"' in result["warning"], result


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_reports_one_of_two_empty_header_tables_uno(ctx, doc):
    """Losing one of two empty header tables is reported, though a table is left."""

    def add_tables(target, count: int) -> None:
        header = _standard_header(target)
        for _idx in range(count):
            table = target.createInstance("com.sun.star.text.TextTable")
            table.initialize(1, 1)
            header.insertTextContent(header.getEnd(), table, False)

    with tempfile.TemporaryDirectory() as tmp:
        tpl_path = _save_template(ctx, tmp, lambda src: add_tables(src, 1))
        add_tables(doc, 2)

        first = _import_page_styles(ctx, doc, tpl_path)
        assert "Standard (header: table)" in first["warning"], first

        # Loading the same template again removes nothing.
        again = _import_page_styles(ctx, doc, tpl_path)
        assert "removed header/footer content" not in again["warning"], again


@native_test
@with_native_doc("writer", reuse=False)
def test_style_import_reports_replaced_header_table_and_frame_uno(ctx, doc):
    """Text in a header table is compared, and a lost shape that is no picture is not called one."""

    def add_table(target, cell_text: str) -> None:
        header = _standard_header(target)
        table = target.createInstance("com.sun.star.text.TextTable")
        table.initialize(1, 1)
        header.insertTextContent(header.createTextCursor(), table, False)
        table.getCellByName("A1").setString(cell_text)

    with tempfile.TemporaryDirectory() as tmp:
        tpl_path = _save_template(ctx, tmp, lambda src: add_table(src, "Template Corp"))
        add_table(doc, "ACME Ltd, 1 Main St")
        header = _standard_header(doc)
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setName("Letterbox")
        frame.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 2000, 500))
        header.insertTextContent(header.getEnd(), frame, False)

        result = _import_page_styles(ctx, doc, tpl_path)

        assert 'Standard (header: "ACME Ltd, 1 Main St", object "Letterbox")' in result["warning"], result
