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
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock, patch
from plugin.framework.errors import ToolExecutionError
from plugin.framework.i18n import _ as tr
from plugin.writer.page import PAGE_STYLE_UNDO_CLEARED_WARNING, PageGetStyleProperties
from plugin.doc.text_helpers import _STYLE_KEEPALIVE
from plugin.writer.styles import (
    StyleList, StyleGetInfo,
    StyleCreate, StyleClone, StyleImport, StyleUpdate,
    close_style_names,
)
from plugin.tests.testing_utils import DisposedException, TestingFactory, WriterDocStub
from tests.uno_fakes import FakeLineSpacing


@pytest.fixture(autouse=True)
def _fill_style_tool_defaults(monkeypatch):
    """Inject schema defaults for direct tool.execute() calls in unit tests."""
    for cls in (StyleImport,):
        orig = cls.execute
        props = (cls.parameters or {}).get("properties", {})
        defaults = {k: v["default"] for k, v in props.items() if "default" in v}

        def _wrapped(self, ctx, _orig=orig, _defaults=defaults, **kwargs):
            return _orig(self, ctx, **{**_defaults, **kwargs})

        monkeypatch.setattr(cls, "execute", _wrapped)


def create_mock_style(name, display_name=None, is_in_use=False, is_user_defined=False, is_physical=True, is_hidden=False, category=None):
    style = MagicMock()
    style.isInUse.return_value = is_in_use
    style.isUserDefined.return_value = is_user_defined

    props = {
        "DisplayName": display_name or name,
        "IsPhysical": is_physical,
        "Hidden": is_hidden,
        "ParentStyle": "Default",
        "Category": category if category is not None else 0,  # Default to TEXT
    }
    style.getPropertyValue.side_effect = lambda p: props.get(p)
    return style


def _style_family(styles_data=None, *, exists=True):
    """MagicMock XNameAccess style family seeded into WriterDocStub.items."""
    family = MagicMock()
    if styles_data is not None:
        family.getElementNames.return_value = list(styles_data.keys())
        family.getByName.side_effect = lambda n: styles_data[n]
        family.hasByName.side_effect = lambda n: n in styles_data
    else:
        family.hasByName.return_value = exists
    return family


def _ctx_with_families(**families):
    """Build ToolContext with WriterDocStub style families (name → family mock)."""
    doc = WriterDocStub(items=families)
    return TestingFactory.create_context(doc=doc, doc_type="writer")


@pytest.fixture
def mock_ctx():
    ctx = TestingFactory.create_context(doc_type="writer")
    ctx.doc.getUndoManager = MagicMock()
    return ctx


def test_list_styles_filtering():
    styles_data = {
        "Heading 1": create_mock_style("Heading 1", is_in_use=True, is_physical=True, category=1),
        "Text body": create_mock_style("Text body", is_in_use=False, is_physical=True, category=0),
        "Heading 2": create_mock_style("Heading 2", is_in_use=False, is_physical=False, category=1),
        "Heading 6": create_mock_style("Heading 6", is_in_use=False, is_physical=False, category=1),
        "Heading": create_mock_style("Heading", is_in_use=False, is_physical=True, category=1),
        "List 1": create_mock_style("List 1", is_in_use=False, is_physical=True, category=2),
        "Salutation": create_mock_style("Salutation", is_in_use=False, is_physical=True, category=0),
        "Obscure": create_mock_style("Obscure", is_in_use=False, is_physical=False, category=3),
        "Hidden": create_mock_style("Hidden", is_hidden=True, is_physical=True, category=0),
        "MyStyle": create_mock_style("MyStyle", is_user_defined=True, is_physical=True, category=0),
        "Standard": create_mock_style("Standard", is_in_use=True, is_physical=True, category=0),
        "Default Paragraph Style": create_mock_style("Default Paragraph Style", is_in_use=False, is_physical=True, category=0),
    }
    mock_ctx = _ctx_with_families(
        ParagraphStyles=_style_family(styles_data),
        CharacterStyles=_style_family({}),
        PageStyles=_style_family({}),
    )

    tool = StyleList()

    res = tool.execute(mock_ctx, family="")
    assert "ParagraphStyles" in res["families"]
    assert "CharacterStyles" in res["families"]
    # PageStyles is reported: the page tools take a page-style NAME, and a converted .docx rarely
    # uses "Standard" — without this the only way to learn the real names was to guess and read
    # them off the error message.
    assert "PageStyles" in res["families"]

    res = tool.execute(mock_ctx, family="ParagraphStyles")
    assert res["status"] == "ok"
    names = [s["name"] for s in res["styles"]]
    assert "Heading 1" in names
    assert "Text body" in names
    assert "Heading 2" in names
    assert "MyStyle" in names
    assert "Heading" not in names
    assert "List 1" not in names
    assert "Heading 6" not in names
    assert "Salutation" not in names
    assert "Obscure" not in names
    assert "Hidden" not in names
    assert "Standard" not in names
    assert "Default Paragraph Style" not in names
    assert res["count"] == 4


def test_list_styles_filters_hidden_style():
    """Styles with UNO property Hidden=True must be filtered out by the auto filter."""
    visible = create_mock_style("VisibleStyle", is_in_use=True)
    hidden = create_mock_style("HiddenStyle", is_in_use=True, is_hidden=True)
    mock_ctx = _ctx_with_families(
        ParagraphStyles=_style_family({"VisibleStyle": visible, "HiddenStyle": hidden}),
        CharacterStyles=_style_family({}),
        PageStyles=_style_family({}),
    )
    res = StyleList().execute(mock_ctx, family="ParagraphStyles")
    assert res["status"] == "ok"
    names = [s["name"] for s in res["styles"]]
    assert "VisibleStyle" in names
    assert "HiddenStyle" not in names


def test_list_character_styles():
    styles_data = {
        "Standard": create_mock_style("Standard", display_name="No Character Style", is_in_use=False, is_physical=False),
        "Source Text": create_mock_style("Source Text", is_in_use=False, is_physical=False),
        "Emphasis": create_mock_style("Emphasis", is_in_use=False, is_physical=False),
        "Rubies": create_mock_style("Rubies", is_in_use=False, is_physical=False),
    }
    mock_ctx = _ctx_with_families(CharacterStyles=_style_family(styles_data))

    tool = StyleList()
    res = tool.execute(mock_ctx, family="CharacterStyles")

    assert res["status"] == "ok"
    names = [s["name"] for s in res["styles"]]
    assert "No Character Style" in names
    assert "Source Text" in names
    assert "Emphasis" not in names
    assert "Rubies" not in names
    assert res["count"] == 2


def test_get_style_info():
    style = create_mock_style("Emphasis", is_in_use=True)
    family = _style_family({"Emphasis": style})
    mock_ctx = _ctx_with_families(CharacterStyles=family)

    tool = StyleGetInfo()
    res = tool.execute(mock_ctx, style="Emphasis", family="CharacterStyles")

    assert res["status"] == "ok"
    assert res["name"] == "Emphasis"
    assert res["is_in_use"] is True


def test_get_style_info_para_adjust_is_word():
    """Inspect must use the same ParaAdjust words as style_update."""
    style = create_mock_style("Text body", is_in_use=True)
    props = {
        "DisplayName": "Text body",
        "IsPhysical": True,
        "IsHidden": False,
        "ParentStyle": "Default",
        "Category": 0,
        "ParaAdjust": 2,
    }
    style.getPropertyValue.side_effect = lambda p: props.get(p)
    style.getParentStyle.return_value = "Default"
    family = _style_family({"Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleGetInfo().execute(mock_ctx, style="Text body", family="ParagraphStyles")

    assert res["status"] == "ok"
    assert res["ParaAdjust"] == "justify"


@pytest.mark.parametrize(
    "raw_adjust, expected",
    [
        (5, "start"),
        (6, "end"),
        (MagicMock(value="START"), "start"),
        (MagicMock(value="END"), "end"),
    ],
)
def test_get_style_info_para_adjust_start_and_end(raw_adjust, expected):
    """ParaAdjust START (5) and END (6) read back as 'start'/'end', and write back as 5/6."""
    from plugin.writer.style_values import para_adjust_to_uno

    style = create_mock_style("Standard", is_in_use=True)
    props = {
        "DisplayName": "Standard",
        "IsPhysical": True,
        "IsHidden": False,
        "ParentStyle": "Default",
        "Category": 0,
        "ParaAdjust": raw_adjust,
    }
    style.getPropertyValue.side_effect = lambda p: props.get(p)
    style.getParentStyle.return_value = "Default"
    family = _style_family({"Standard": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleGetInfo().execute(mock_ctx, style="Standard", family="ParagraphStyles")

    assert res["status"] == "ok"
    assert res["ParaAdjust"] == expected
    assert para_adjust_to_uno("start") == 5
    assert para_adjust_to_uno("end") == 6


def _page_style_for_info():
    """Page-style mock with the UNO properties get_page_style_properties reads."""
    style = MagicMock()
    props = {
        "Width": 21000,
        "Height": 29700,
        "IsLandscape": False,
        "LeftMargin": 2000,
        "RightMargin": 2000,
        "TopMargin": 2500,
        "BottomMargin": 2000,
        "GutterMargin": 0,
        "HeaderIsOn": True,
        "FooterIsOn": False,
        "HeaderIsShared": True,
        "FooterIsShared": True,
        "HeaderHeight": 500,
        "FooterHeight": 500,
        "HeaderBodyDistance": 500,
        "FooterBodyDistance": 500,
        "BackColor": 16777215,
        "BackTransparent": True,
        "NumberingType": 4,
        "FootnoteHeight": 0,
        "RegisterParagraphStyle": "",
        "FirstIsShared": False,
        "PageStyleLayout": MagicMock(value="ALL"),
    }
    style.getPropertyValue.side_effect = lambda n: props[n]
    return style


def test_get_style_info_page_styles_returns_page_properties():
    """style_get_info(PageStyles) must answer in-process, not error-bounce to the page tool."""
    style = _page_style_for_info()
    mock_ctx = _ctx_with_families(PageStyles=_style_family({"Standard": style}))

    res = StyleGetInfo().execute(mock_ctx, style="Standard", family="PageStyles")

    assert res["status"] == "ok"
    assert res["family"] == "PageStyles"
    assert res["properties"]["left_margin_mm"] == 20.0
    assert res["properties"]["top_margin_mm"] == 25.0
    assert res["properties"]["header_is_on"] is True
    assert res["properties"]["footer_is_on"] is False
    assert res["properties"]["first_is_shared"] is False
    page = PageGetStyleProperties().execute(mock_ctx, style="Standard")
    assert page["status"] == "ok"
    assert page["properties"] == res["properties"]


def test_update_style_rejects_para_adjust_integer():
    style = MagicMock()
    family = _style_family({"MyStyle": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleUpdate().execute(mock_ctx, style="MyStyle", family="ParagraphStyles", property_updates={"ParaAdjust": 2})

    assert res["status"] == "error"
    assert "left" in res["message"]
    style.setPropertyValue.assert_not_called()


def test_close_style_names_prefers_exact_then_shortest_prefix():
    """Exact case-insensitive hit wins; otherwise shortest prefix, then substring."""
    names = ["Body Text Indent 2", "Body Text", "Text body"]
    assert close_style_names("body text", names) == ["Body Text"]
    assert close_style_names("body", names) == ["Body Text", "Body Text Indent 2"]
    assert close_style_names("indent", names) == ["Body Text Indent 2"]
    assert close_style_names("nope", names) == []


def test_update_style_unknown_suggests_close_name():
    style = MagicMock()
    family = _style_family({"Heading 1": style, "Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleUpdate().execute(mock_ctx, style="heading 1", family="ParagraphStyles", property_updates={"CharWeight": 150})

    assert res["status"] == "error"
    assert "Did you mean 'Heading 1'" in res["message"]
    assert "Heading 1" in res["details"]["similar"]
    assert "style_list" in res["details"]["hint"]


def test_style_get_info_unknown_uses_missing_style_error():
    style = MagicMock()
    family = _style_family({"Heading 1": style, "Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleGetInfo().execute(mock_ctx, style="heading 1", family="ParagraphStyles")

    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert "Did you mean 'Heading 1'" in res["message"]
    assert "Heading 1" in res["details"]["similar"]
    assert "style_list" in res["details"]["hint"]


def test_create_style_parent_not_found_suggests():
    family = _style_family({"Standard": MagicMock(), "Heading 1": MagicMock()})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleCreate().execute(mock_ctx, style="NewStyle", family="ParagraphStyles", parent_style="heading 1")

    assert res["status"] == "error"
    assert "Did you mean 'Heading 1'" in res["message"]
    family.insertByName.assert_not_called()


def test_create_style_rejects_para_adjust_integer():
    family = _style_family({"Standard": MagicMock()})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleCreate().execute(
        mock_ctx, style="NewStyle", family="ParagraphStyles", parent_style="Standard", property_updates={"ParaAdjust": 3})

    assert res["status"] == "error"
    assert "justify" in res["message"] or "center" in res["message"]
    family.insertByName.assert_not_called()


def test_create_style_conditional_failure_rolls_back():
    from plugin.writer import styles as styles_mod

    family = _style_family({"Standard": MagicMock(), "Heading 1": MagicMock()})

    mock_ctx = _ctx_with_families(ParagraphStyles=family)
    new_style = MagicMock()
    mock_ctx.doc._created["com.sun.star.style.ConditionalParagraphStyle"] = new_style

    # Track inserted styles so hasByName returns True during the rollback check,
    # but False during the initial check.
    inserted_styles = set()
    original_has_by_name = family.hasByName.side_effect

    def _has_by_name(n):
        if n in inserted_styles:
            return True
        return original_has_by_name(n)

    family.hasByName.side_effect = _has_by_name

    def _insert_by_name(n, s):
        inserted_styles.add(n)

    family.insertByName.side_effect = _insert_by_name

    nv_instance = MagicMock()

    tool = StyleCreate()
    rules = [{"context": "Table", "target_style": "Heading 1"}]
    with (
        patch.object(styles_mod.uno, "createUnoStruct", return_value=nv_instance),
        patch.object(styles_mod.uno, "invoke", side_effect=RuntimeError("Boom")),
        patch.object(styles_mod.uno, "Any", side_effect=lambda t, v: (t, v)),
    ):
        res = tool.execute(mock_ctx, style="CondStyle", family="ParagraphStyles", conditional_rules=rules)

    assert res["status"] == "error"
    assert "Boom" in res["message"]
    family.insertByName.assert_called_once_with("CondStyle", new_style)
    family.removeByName.assert_called_once_with("CondStyle")


def test_clone_style_requires_names():
    family = _style_family({"Src": MagicMock()})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    missing_style = StyleClone().execute(mock_ctx, style="", new_style="Dst")
    assert missing_style["status"] == "error"
    assert "style is required" in missing_style["message"]

    missing_new = StyleClone().execute(mock_ctx, style="Src", new_style="")
    assert missing_new["status"] == "error"
    assert "new_style is required" in missing_new["message"]

    same = StyleClone().execute(mock_ctx, style="Src", new_style="Src")
    assert same["status"] == "error"
    assert "different name" in same["message"]
    family.insertByName.assert_not_called()


def test_clone_style_rejects_unknown_family_and_existing_name():
    family = _style_family({"Src": MagicMock(), "Dst": MagicMock()})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    ok, err = StyleClone().validate({"style": "Src", "new_style": "Other", "family": "FrameStyles"})
    assert ok is False
    assert err is not None and "Invalid value for family" in err

    collision = StyleClone().execute(mock_ctx, style="Src", new_style="Dst", family="ParagraphStyles")
    assert collision["status"] == "error"
    assert "already exists" in collision["message"]
    family.insertByName.assert_not_called()


def test_clone_style_missing_source_suggests_close_name():
    family = _style_family({"Heading 1": MagicMock()})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleClone().execute(mock_ctx, style="heading 1", new_style="Dst", family="ParagraphStyles")

    assert res["status"] == "error"
    assert "Did you mean 'Heading 1'" in res["message"]
    family.insertByName.assert_not_called()


def test_clone_paragraph_style_copies_parent_follow_and_direct():
    """Sibling clone: parent, FollowStyle even if we also skip it in the direct walk, one override."""
    from types import SimpleNamespace

    source = MagicMock()
    source.getParentStyle.return_value = "Heading"
    values = {"FollowStyle": "Text body", "CharWeight": 150.0, "CharDiffHeight": 1}
    source.getPropertyValue.side_effect = lambda name: values[name]
    source.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")
    source.getPropertySetInfo.return_value.getProperties.return_value = (
        SimpleNamespace(Name="Name", Attributes=0),
        SimpleNamespace(Name="ParentStyle", Attributes=0),
        SimpleNamespace(Name="FollowStyle", Attributes=0),
        SimpleNamespace(Name="CharWeight", Attributes=0),
        SimpleNamespace(Name="CharDiffHeight", Attributes=0),
    )
    family = _style_family({"Src": source})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)
    new_style = MagicMock()
    mock_ctx.doc._created["com.sun.star.style.ParagraphStyle"] = new_style

    # conftest's uno mock swallows uno.invoke, so forward calls straight to the fake style.
    with patch("uno.invoke", side_effect=lambda target, method, args: getattr(target, method)(*args)):
        res = StyleClone().execute(mock_ctx, style="Src", new_style="Dst", family="ParagraphStyles")

    assert res["status"] == "ok", res
    assert res["family"] == "ParagraphStyles"
    assert res["source_style"] == "Src"
    assert res["new_style"] == "Dst"
    assert res["properties_copied"] == 1
    assert res["shapes_copied"] == 0
    new_style.setParentStyle.assert_called_once_with("Heading")
    # FollowStyle is set singly, and the direct values arrive through setPropertyValues.
    set_names = [call.args[0] for call in new_style.setPropertyValue.call_args_list]
    set_names += [n for call in new_style.setPropertyValues.call_args_list for n in call.args[0]]
    assert set_names.count("FollowStyle") == 1
    assert "CharWeight" in set_names
    # Read-only diff height is excluded, not copied and not reported as a failed set.
    assert "CharDiffHeight" not in set_names
    assert "CharDiffHeight" not in res["skipped_properties"]
    family.insertByName.assert_called_once_with("Dst", new_style)
    assert _STYLE_KEEPALIVE[-1] is new_style


# ---- 8) recoverable error messages ----------------------------------------------

def test_style_color_par_back_and_automatic():
    style = MagicMock()
    fam = _style_family({"MyStyle": style})
    ctx = _ctx_with_families(ParagraphStyles=fam)

    res = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", property_updates={"ParaBackColor": "#00FF00"})
    assert res["status"] == "ok"
    style.setPropertyValue.assert_any_call("ParaBackColor", 0x00FF00)

    style.reset_mock()
    res = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", property_updates={"ParaBackColor": -1})
    assert res["status"] == "ok"
    style.setPropertyValue.assert_any_call("ParaBackColor", -1)

    style.reset_mock()
    res = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", property_updates={"ParaBackColor": "transparent"})
    assert res["status"] == "ok"
    style.setPropertyValue.assert_any_call("ParaBackColor", -1)

    style.reset_mock()
    res = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", property_updates={"ParaBackColor": "not-a-color"})
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert res["message"] == "Failed to apply any updates."
    assert "ParaBackColor" in res.get("failed_properties", {})
    style.setPropertyValue.assert_not_called()


def test_style_update_char_posture_range():
    style = MagicMock()
    fam = _style_family({"MyStyle": style})
    ctx = _ctx_with_families(ParagraphStyles=fam)

    res = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", property_updates={"CharPosture": 2})
    assert res["status"] == "ok"
    style.setPropertyValue.assert_any_call("CharPosture", 2)

    res = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", property_updates={"CharPosture": 1})
    assert res["status"] == "ok"
    style.setPropertyValue.assert_any_call("CharPosture", 1)

    style.reset_mock()
    res = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", property_updates={"CharPosture": "italic"})
    assert "CharPosture" in res.get("failed_properties", {})

    res = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", property_updates={"CharPosture": True})
    assert "CharPosture" in res.get("failed_properties", {})
    style.setPropertyValue.assert_not_called()


def test_style_get_info_char_posture_and_line_spacing():
    from types import SimpleNamespace
    style = MagicMock()
    enum_slant = SimpleNamespace(value="ITALIC", __module__="uno")
    spacing_struct = FakeLineSpacing()
    spacing_struct.Mode = 0
    spacing_struct.Height = 150

    def get_prop(p):
        if p == "CharPosture":
            return enum_slant
        if p == "ParaLineSpacing":
            return spacing_struct
        return None

    style.getPropertyValue.side_effect = get_prop
    fam = _style_family({"MyStyle": style})
    ctx = _ctx_with_families(ParagraphStyles=fam)

    res = StyleGetInfo().execute(ctx, style="MyStyle", family="ParagraphStyles")
    assert res["status"] == "ok"
    assert res["CharPosture"] == 2
    assert res["ParaLineSpacing"] == {"Mode": "prop", "Height": 150}

    # Also assert int path for CharPosture
    style.getPropertyValue.side_effect = lambda p: 1 if p == "CharPosture" else None
    res2 = StyleGetInfo().execute(ctx, style="MyStyle", family="ParagraphStyles")
    assert res2["CharPosture"] == 1


def test_create_style_does_not_insert_when_a_property_fails():
    fam = _style_family({})
    ctx = _ctx_with_families(ParagraphStyles=fam)
    style_instance = MagicMock()
    def fail_prop(k, v):
        if k == "CharWeight":
            raise RuntimeError("UNO error setting CharWeight")
    style_instance.setPropertyValue.side_effect = fail_prop
    ctx.doc.createInstance = MagicMock(return_value=style_instance)

    res = StyleCreate().execute(ctx, style="NewStyle", family="ParagraphStyles", property_updates={"CharWeight": 150})
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert "CharWeight" in res.get("failed_properties", {})
    fam.insertByName.assert_not_called()
    assert style_instance not in _STYLE_KEEPALIVE


def test_create_style_bad_conditional_rule_inserts_nothing():
    fam = _style_family({})
    ctx = _ctx_with_families(ParagraphStyles=fam)
    style_instance = MagicMock()
    ctx.doc.createInstance = MagicMock(return_value=style_instance)

    # Missing target_style
    res1 = StyleCreate().execute(ctx, style="CondStyle", family="ParagraphStyles", conditional_rules=[{"context": "Table"}])
    assert res1["status"] == "error"
    fam.insertByName.assert_not_called()

    # target_style does not exist in family
    res2 = StyleCreate().execute(ctx, style="CondStyle", family="ParagraphStyles", conditional_rules=[{"context": "Table", "target_style": "Missing"}])
    assert res2["status"] == "error"
    fam.insertByName.assert_not_called()


def test_create_style_character_conditional_rules_error():
    fam = _style_family({})
    ctx = _ctx_with_families(CharacterStyles=fam)

    res = StyleCreate().execute(ctx, style="CharCond", family="CharacterStyles", conditional_rules=[{"context": "Table", "target_style": "Standard"}])
    assert res["status"] == "error"
    assert "ParagraphStyles" in res["message"]
    fam.insertByName.assert_not_called()


def test_create_style_wraps_insert_in_one_undo_step():
    fam = _style_family({})
    ctx = _ctx_with_families(ParagraphStyles=fam)
    new_style = MagicMock()
    ctx.doc.createInstance = MagicMock(return_value=new_style)
    um = ctx.doc.getUndoManager()
    events: list[str] = []
    orig_enter = um.enterUndoContext
    orig_leave = um.leaveUndoContext
    um.enterUndoContext = lambda title: (events.append(f"enter:{title}"), orig_enter(title))
    um.leaveUndoContext = lambda: (events.append("leave"), orig_leave())
    fam.insertByName.side_effect = lambda name, _style: events.append(f"insert:{name}")

    res = StyleCreate().execute(ctx, style="GroupedStyle", family="ParagraphStyles", property_updates={"CharWeight": 150})
    assert res["status"] == "ok", res
    assert len(events) == 3
    assert events[0].startswith("enter:")
    assert events[1] == "insert:GroupedStyle"
    assert events[2] == "leave"


def test_style_update_rejects_nondict_and_empty():
    from types import SimpleNamespace
    from plugin.framework.tool import prepare_tool_call

    ctx = _ctx_with_families(ParagraphStyles=_style_family({"MyStyle": MagicMock()}))

    prep = prepare_tool_call(
        StyleUpdate(), SimpleNamespace(doc_type="writer", caller="test"), "style_update",
        {"style": "MyStyle", "family": "ParagraphStyles", "property_updates": ["CharWeight"]},
    )
    assert prep.error is not None
    assert "property_updates" in prep.error["message"]

    res2 = StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles")
    assert res2["status"] == "error"
    assert "Nothing to update" in res2["message"]


def test_no_character_style_token_is_not_a_style_object():
    char_fam = _style_family({"Standard": MagicMock()})
    ctx = _ctx_with_families(CharacterStyles=char_fam)

    res_get = StyleGetInfo().execute(ctx, style="No Character Style", family="CharacterStyles")
    assert res_get["status"] == "error"
    assert "No Character Style is the apply_style token" in res_get["message"]

    res_up = StyleUpdate().execute(ctx, style="No Character Style", family="CharacterStyles", property_updates={"CharWeight": 150})
    assert res_up["status"] == "error"
    assert "No Character Style is the apply_style token" in res_up["message"]

    res_cl = StyleClone().execute(ctx, style="No Character Style", new_style="Clone", family="CharacterStyles")
    assert res_cl["status"] == "error"
    assert "No Character Style is the apply_style token" in res_cl["message"]

    char_fam.hasByName.assert_not_called()


def test_import_styles_rejects_relative_and_missing(mock_ctx):
    tool = StyleImport()
    # Relative path
    res1 = tool.execute(mock_ctx, path="template.ott")
    assert res1["status"] == "error"
    assert "path must be an absolute filesystem path" in res1["message"]
    assert len(mock_ctx.doc._load_styles_calls) == 0

    # Absolute but non-existent
    with patch("os.path.isfile", return_value=False):
        # abspath adds a drive letter on Windows, where "/nonexistent/..." alone is not absolute.
        res2 = tool.execute(mock_ctx, path=os.path.abspath("/nonexistent/template.ott"))
        assert res2["status"] == "error"
        assert "path does not exist" in res2["message"]
        assert len(mock_ctx.doc._load_styles_calls) == 0


@pytest.mark.parametrize("overwrite", [True, False])
@patch("os.path.isfile", return_value=True)
def test_import_styles_rejects_all_categories_false(mock_isfile, mock_ctx, overwrite):
    res = StyleImport().execute(
        mock_ctx,
        path=os.path.abspath("/path/to/doc.ott"),
        overwrite=overwrite,
        load_paragraph_styles=False,
        load_page_styles=False,
        load_frame_styles=False,
        load_numbering_styles=False,
    )
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "at least one style type" in res["message"]
    assert len(mock_ctx.doc._load_styles_calls) == 0


@pytest.mark.parametrize("ext", [".txt", ".doc", ".fodt", ".DOCX"])
@patch("os.path.isfile", return_value=True)
def test_import_styles_rejects_unsupported_extension(mock_isfile, mock_ctx, ext):
    res = StyleImport().execute(
        mock_ctx,
        path=os.path.abspath(f"/path/to/template{ext}"),
    )
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert ".odt and .ott" in res["message"]
    assert len(mock_ctx.doc._load_styles_calls) == 0


def test_style_get_info_unreadable_property_is_none_and_dispose_raises():
    from plugin.framework.errors import DocumentDisposedError

    style = MagicMock()
    style.getParentStyle.return_value = "Standard"

    def get_prop(name):
        if name == "CharHidden":
            raise RuntimeError("no such property")
        return None

    style.getPropertyValue.side_effect = get_prop
    fam = _style_family({"MyStyle": style})
    ctx = _ctx_with_families(ParagraphStyles=fam)
    res = StyleGetInfo().execute(ctx, style="MyStyle", family="ParagraphStyles")
    assert res["status"] == "ok"
    assert "CharHidden" in res and res["CharHidden"] is None

    style.getPropertyValue.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        StyleGetInfo().execute(ctx, style="MyStyle", family="ParagraphStyles")


def test_installed_font_names_cached_after_success_not_after_none():
    from plugin.writer import styles as styles_mod

    styles_mod._installed_font_names_cache = None
    ctx = MagicMock()
    font = MagicMock()
    font.Name = "Liberation Serif"
    device = MagicMock()
    device.getFontDescriptors.return_value = [font]
    toolkit = MagicMock()
    toolkit.createScreenCompatibleDevice.return_value = device
    try:
        with patch("plugin.writer.styles.get_toolkit", return_value=None):
            assert styles_mod._installed_font_names(ctx) is None
        with patch("plugin.writer.styles.get_toolkit", return_value=toolkit):
            assert styles_mod._installed_font_names(ctx) == {"liberation serif"}
            assert styles_mod._installed_font_names(ctx) == {"liberation serif"}
        toolkit.createScreenCompatibleDevice.assert_called_once()
    finally:
        styles_mod._installed_font_names_cache = None


def test_clone_text_style_parent_read_reraises_disposed():
    from plugin.writer.styles import _clone_text_style

    source = MagicMock()
    source.getParentStyle.side_effect = DisposedException("gone")
    doc = MagicMock()
    doc.createInstance.return_value = MagicMock()
    with pytest.raises(DisposedException):
        _clone_text_style(doc, "CharacterStyles", source, "New", MagicMock())


def test_style_update_snapshot_reraises_disposed():
    style = MagicMock()
    style.getParentStyle.side_effect = DisposedException("gone")
    fam = _style_family({"MyStyle": style, "Standard": MagicMock()})
    ctx = _ctx_with_families(ParagraphStyles=fam)
    with pytest.raises(DisposedException):
        StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", parent_style="Standard", property_updates={})

    style = MagicMock()
    style.getParentStyle.side_effect = ["Standard", DisposedException("gone")]
    fam = _style_family({"MyStyle": style, "Standard": MagicMock()})
    ctx = _ctx_with_families(ParagraphStyles=fam)
    with pytest.raises(DisposedException):
        StyleUpdate().execute(ctx, style="MyStyle", family="ParagraphStyles", parent_style="Standard", property_updates={})


def test_style_list_reraises_disposed_on_category_and_parent():
    from plugin.framework.errors import DocumentDisposedError

    def get_prop(name):
        if name == "Category":
            raise DisposedException("gone")
        return {"IsPhysical": True, "Hidden": False}.get(name)

    style = MagicMock()
    style.isInUse.return_value = False
    style.isUserDefined.return_value = False
    style.getPropertyValue.side_effect = get_prop
    ctx = _ctx_with_families(ParagraphStyles=_style_family({"StyleA": style}))
    with pytest.raises(DocumentDisposedError):
        StyleList().execute(ctx, family="ParagraphStyles")

    style = create_mock_style("StyleB", is_in_use=True)
    style.getParentStyle.side_effect = DisposedException("gone")
    ctx = _ctx_with_families(CharacterStyles=_style_family({"StyleB": style}))
    with pytest.raises(DisposedException):
        StyleList().execute(ctx, family="CharacterStyles")


@pytest.mark.xdist_group("styles_disposed_helpers")
def test_read_helpers_reraise_disposed():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.styles import _get_style_prop, missing_style_error
    from plugin.writer.style_values import _struct_to_json

    obj = MagicMock()
    obj.getPropertyValue.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        _get_style_prop(obj, "Hidden")

    obj.getPropertyValue.side_effect = RuntimeError("no such property")
    assert _get_style_prop(obj, "Hidden", True) is True

    fam = MagicMock()
    fam.getElementNames.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        missing_style_error(StyleUpdate(), "X", "ParagraphStyles", fam)

    class _BoomStruct:
        @property
        def Color(self):
            raise DisposedException("gone")

    with pytest.raises(DocumentDisposedError):
        _struct_to_json("com.sun.star.table.BorderLine2", _BoomStruct())


def test_style_list_calc_omit_returns_cell_styles_only():
    families = MagicMock()
    families.hasByName.return_value = True
    doc = MagicMock()
    doc.getStyleFamilies.return_value = families
    ctx = TestingFactory.create_context(doc=doc, doc_type="calc")
    res = StyleList().execute(ctx)
    assert res["families"] == ["CellStyles"]


def test_style_list_calc_paragraph_family_errors_with_available():
    families = MagicMock()
    families.hasByName.return_value = True
    doc = MagicMock()
    doc.getStyleFamilies.return_value = families
    ctx = TestingFactory.create_context(doc=doc, doc_type="calc")
    res = StyleList().execute(ctx, family="ParagraphStyles")
    assert res["status"] == "error"
    assert res.get("details", {}).get("similar") == ["CellStyles"]


def test_style_list_calc_cell_styles_returns_entries():
    cell_style = create_mock_style("Good", is_in_use=True)
    ctx = _ctx_with_families(CellStyles=_style_family({"Good": cell_style}))
    ctx.doc_type = "calc"
    res = StyleList().execute(ctx, family="CellStyles")
    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["styles"][0]["name"] == "Good"


def test_missing_style_error_attaches_replay_only_for_single_close_name():
    from plugin.writer.style_apply import ApplyStyle
    from plugin.writer.styles import missing_style_error

    tool = ApplyStyle()
    style_family = MagicMock()

    # Case 1: single close match with replay -> attaches suggested_call
    style_family.getElementNames.return_value = ["Heading 1", "Text body"]
    replay = {"style": "heading 1", "target": "search", "old_content": "x"}
    res = missing_style_error(tool, "heading 1", "ParagraphStyles", style_family, replay=replay)
    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert res.get("suggested_call") == {
        "tool": "apply_style",
        "arguments": {"style": "Heading 1", "target": "search", "old_content": "x"},
    }

    # Case 2: replay is None -> no suggested_call
    res_no_replay = missing_style_error(tool, "heading 1", "ParagraphStyles", style_family, replay=None)
    assert "suggested_call" not in res_no_replay

    # Case 3: multiple close matches -> no suggested_call
    style_family.getElementNames.return_value = ["Heading 1", "Heading 10"]
    res_multi = missing_style_error(tool, "Heading", "ParagraphStyles", style_family, replay=replay)
    assert "suggested_call" not in res_multi


def test_style_update_maps_para_adjust_start_to_left_when_enum_missing():
    import sys

    runtime_exc = sys.modules["com.sun.star.uno"].RuntimeException
    props = {"ParaAdjust": 3}
    style = MagicMock()
    style.getPropertyValue.side_effect = lambda n: props.get(n)
    style.getParentStyle.return_value = "Standard"
    style.setPropertyValue.side_effect = lambda n, v: props.__setitem__(n, v)
    family = _style_family({"MyStyle": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)
    with patch.object(sys.modules["uno"], "Enum", side_effect=runtime_exc("unknown", None)):
        res = StyleUpdate().execute(
            mock_ctx,
            style="MyStyle",
            family="ParagraphStyles",
            property_updates={"ParaAdjust": "start"},
        )
    assert res["status"] == "ok"
    style.setPropertyValue.assert_called_once_with("ParaAdjust", 0)
    assert res["after"]["ParaAdjust"] == "left"


def test_style_clone_page_style_warns_when_undo_cleared():
    page_family = _style_family({"Standard": MagicMock()})
    ctx = _ctx_with_families(PageStyles=page_family)
    um = MagicMock()
    um.isLocked.return_value = True
    ctx.doc.getUndoManager = MagicMock(return_value=um)

    stats = {"properties_copied": 5, "skipped_properties": [], "shapes_copied": 0, "skipped_shapes": []}

    um.getAllUndoActionTitles.side_effect = [("Typing",), ()]
    with patch("plugin.writer.styles.copy_page_style", return_value=stats):
        res = StyleClone().execute(ctx, style="Standard", new_style="Copy1", family="PageStyles")
    assert res["status"] == "ok"
    assert res["warning"] == tr(PAGE_STYLE_UNDO_CLEARED_WARNING)

    um.getAllUndoActionTitles.side_effect = [(), ()]
    with patch("plugin.writer.styles.copy_page_style", return_value=stats):
        res_empty = StyleClone().execute(ctx, style="Standard", new_style="Copy2", family="PageStyles")
    assert res_empty["status"] == "ok"
    assert "warning" not in res_empty

    # A page-style clone that fails partway after clearing undo still warns and preserves ToolExecutionError code.
    um.getAllUndoActionTitles.side_effect = [("Typing",), ()]
    with patch("plugin.writer.styles.copy_page_style", side_effect=RuntimeError("boom")):
        res_fail = StyleClone().execute(ctx, style="Standard", new_style="CopyFail", family="PageStyles")
    assert res_fail["status"] == "error"
    assert res_fail["code"] == "TOOL_EXECUTION_ERROR"
    assert "boom" in res_fail["message"]
    assert res_fail["warning"] == tr(PAGE_STYLE_UNDO_CLEARED_WARNING)

    um.getAllUndoActionTitles.side_effect = [("Typing",), ()]
    with patch(
        "plugin.writer.styles.copy_page_style",
        side_effect=ToolExecutionError("locked", code="UNDO_UNAVAILABLE", details={"k": "v"}),
    ):
        res_code = StyleClone().execute(ctx, style="Standard", new_style="CopyCode", family="PageStyles")
    assert res_code["status"] == "error"
    assert res_code["code"] == "UNDO_UNAVAILABLE"
    assert res_code["details"] == {"k": "v"}
    assert res_code["warning"] == tr(PAGE_STYLE_UNDO_CLEARED_WARNING)

    um.getAllUndoActionTitles.side_effect = [("Typing",), ()]
    with patch("plugin.writer.styles.copy_page_style", side_effect=DisposedException("gone")):
        with pytest.raises(DisposedException):
            StyleClone().execute(ctx, style="Standard", new_style="CopyDisp", family="PageStyles")


@patch("os.path.isfile", return_value=True)
def test_style_import_warns_no_undo_locks_and_reports_lost_header(_mock_isfile):
    header_text = MagicMock()
    header_text.getString.return_value = "Quarterly Board Confidential Header " + ("X" * 50)
    state = {"HeaderIsOn": True, "HeaderText": header_text, "FirstIsShared": True, "HeaderIsShared": True}
    std_style = MagicMock()
    std_style.getPropertyValue.side_effect = lambda p: state.get(p)

    page_family = _style_family({"Standard": std_style})
    ctx = _ctx_with_families(PageStyles=page_family)
    families = ctx.doc.getStyleFamilies()
    ctx.doc.getStyleFamilies = lambda: families
    um = MagicMock()
    um.isLocked.return_value = False
    um.getAllUndoActionTitles.side_effect = [("Prior edit",), ()]
    ctx.doc.getUndoManager = MagicMock(return_value=um)

    # Non-page import locks undo to prevent a no-op "Insert file" step and warns Undo won't revert styles.
    res_para = StyleImport().execute(
        ctx,
        path=os.path.abspath("/tmp/tpl.odt"),
        overwrite=True,
        load_paragraph_styles=True,
        load_page_styles=False,
    )
    assert res_para["status"] == "ok"
    assert "Undo" in res_para["warning"]
    um.lock.assert_called_once()
    um.unlock.assert_called_once()

    # Overwriting page styles when a header goes away names the page style and shortened lost text.
    orig_load = ctx.doc.getStyleFamilies().loadStylesFromURL

    def _wipe_header(url, opts):
        orig_load(url, opts)
        state["HeaderIsOn"] = False

    ctx.doc.getStyleFamilies().loadStylesFromURL = _wipe_header
    res_page = StyleImport().execute(
        ctx,
        path=os.path.abspath("/tmp/tpl.odt"),
        overwrite=True,
        load_paragraph_styles=False,
        load_page_styles=True,
    )
    assert res_page["status"] == "ok"
    assert "Undo" in res_page["warning"]
    assert "Standard" in res_page["warning"]
    assert "Quarterly Board Confidential Header" in res_page["warning"]
    assert "..." in res_page["warning"]


def test_style_update_char_color_clears_char_color_theme():
    style = MagicMock()
    style.getPropertyState.return_value = MagicMock(value="DIRECT_VALUE")
    style.getPropertyValue.return_value = 0xCC3300
    info = MagicMock()
    info.hasPropertyByName.side_effect = lambda name: name == "CharColorTheme"
    style.getPropertySetInfo.return_value = info
    ctx = _ctx_with_families(ParagraphStyles=_style_family({"Heading 1": style}))

    res = StyleUpdate().execute(
        ctx,
        style="Heading 1",
        family="ParagraphStyles",
        property_updates={"CharColor": "#CC3300"},
    )
    assert res["status"] == "ok"
    style.setPropertyValue.assert_any_call("CharColor", 0xCC3300)
    style.setPropertyValue.assert_any_call("CharColorTheme", -1)

    # An explicit CharColorTheme must win even when passed before CharColor.
    style.reset_mock()
    res_theme = StyleUpdate().execute(
        ctx,
        style="Heading 1",
        family="ParagraphStyles",
        property_updates={"CharColorTheme": 5, "CharColor": "#ED7D31"},
    )
    assert res_theme["status"] == "ok"
    style.setPropertyValue.assert_any_call("CharColorTheme", 5)
    style.setPropertyValue.assert_any_call("CharColor", 0xED7D31)
    assert not any(c.args == ("CharColorTheme", -1) for c in style.setPropertyValue.call_args_list)


def test_style_update_reports_wrapped_target_exception_message():
    class _Wrapped(Exception):
        TargetException = type("_Target", (Exception,), {"Message": "Unknown property: ParaTabStops"})()

    style = MagicMock()
    style.getPropertyState.side_effect = RuntimeError("unknown")
    ctx = _ctx_with_families(CharacterStyles=_style_family({"Emphasis": style}))
    tab_stop = SimpleNamespace(Position=0, Alignment=None, FillChar=" ", DecimalChar=".")

    with (
        patch("uno.createUnoStruct", return_value=tab_stop),
        patch("uno.invoke", side_effect=_Wrapped("")),
    ):
        res = StyleUpdate().execute(
            ctx,
            style="Emphasis",
            family="CharacterStyles",
            property_updates={"ParaTabStops": [{"Position": 2000, "Alignment": "right", "FillChar": "."}]},
        )

    assert res["status"] == "error"
    assert "Unknown property: ParaTabStops" in res["failed_properties"]["ParaTabStops"]
