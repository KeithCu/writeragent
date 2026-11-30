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
import itertools
import os
from contextlib import contextmanager

import pytest
from plugin.writer.search import MatchMode
from unittest.mock import MagicMock, patch
from plugin.writer.page import PageGetStyleProperties
from plugin.writer import styles
from plugin.writer.styles import (
    StyleList, StyleGetInfo, ApplyStyle, StyleFormatText,
    StyleCreate, StyleClone, StyleImport, StyleUpdate,
    _close_style_names, _STYLE_KEEPALIVE,
)
from plugin.framework.send_cancellation import SendCancellation
from plugin.tests.testing_utils import DisposedException, TestingFactory, WriterDocStub


@pytest.fixture(autouse=True)
def _fill_style_tool_defaults(monkeypatch):
    """Inject schema defaults for direct tool.execute() calls in unit tests."""
    for cls in (ApplyStyle, StyleFormatText, StyleImport):
        orig = cls.execute
        props = (cls.parameters or {}).get("properties", {})
        defaults = {k: v["default"] for k, v in props.items() if "default" in v}

        def _wrapped(self, ctx, _orig=orig, _defaults=defaults, **kwargs):
            return _orig(self, ctx, **{**_defaults, **kwargs})

        monkeypatch.setattr(cls, "execute", _wrapped)
    monkeypatch.setattr(styles, "edit_lock", lambda _doc, _range: None)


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
    from plugin.writer.styles import para_adjust_to_uno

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


def test_apply_style_clear_direct_schema_default_matches_runtime():
    """Small models read the schema; schema default must match the ParagraphStyles runtime default."""
    default = ApplyStyle.parameters["properties"]["clear_direct"]["default"]
    assert ApplyStyle._resolve_clear_direct("ParagraphStyles", default) == "style_props"


def test_resolve_clear_direct_defaults():
    assert ApplyStyle._resolve_clear_direct("ParagraphStyles", "style_props") == "style_props"
    assert ApplyStyle._resolve_clear_direct("ParagraphStyles", "none") == "none"
    assert ApplyStyle._resolve_clear_direct("ParagraphStyles", "all") == "all"
    assert ApplyStyle._resolve_clear_direct("CharacterStyles", "style_props") == "none"
    assert ApplyStyle._resolve_clear_direct("CharacterStyles", "none") == "none"
    assert ApplyStyle._resolve_clear_direct("CharacterStyles", "all") == "all"


@patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.styles.resolve_target_cursor")
def test_apply_style_paragraph(mock_resolve, mock_preserve, mock_ctx):
    cursor = MagicMock()
    mock_resolve.return_value = cursor

    tool = ApplyStyle()
    res = tool.execute(mock_ctx, style="Heading 1", target="selection")

    assert res["status"] == "ok"
    assert res["family"] == "ParagraphStyles"
    assert mock_preserve.call_args.args[1] is cursor
    assert mock_preserve.call_args.args[2:] == ("Heading 1", "style_props")
    cursor.setPropertyValue.assert_not_called()


@patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.styles.resolve_target_cursor")
def test_apply_style_clear_direct_is_forwarded(mock_resolve, mock_preserve, mock_ctx):
    """clear_direct reaches the apply helper, which decides what happens to direct formatting."""
    mock_resolve.return_value = MagicMock()
    mock_preserve.return_value = {"direct_formatting": "cleared", "clear_direct": "style_props",
                                  "removed_char_overrides": {"CharFontName": "Times New Roman"},
                                  "cleared_char_properties": ["CharFontName", "CharHeight"],
                                  "cleared_paragraph_properties": ["ParaLeftMargin"]}

    res = ApplyStyle().execute(mock_ctx, style="Heading 1", target="selection", clear_direct="style_props")

    assert res["status"] == "ok"
    assert mock_preserve.call_args[0][3] == "style_props"
    assert res["removed_char_overrides"] == {"CharFontName": "Times New Roman"}
    assert res["cleared_char_properties"] == ["CharFontName", "CharHeight"]
    assert res["cleared_paragraph_properties"] == ["ParaLeftMargin"]
    assert "hint" not in res  # nothing was preserved -> nothing to warn about


@patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.styles.resolve_target_cursor")
def test_apply_style_explicit_none_reports_overrides_without_retry_hint(mock_resolve, mock_preserve, mock_ctx):
    """clear_direct='none' still echoes what was kept. No retry-with-style_props hint: that
    dance was for the old default=none no-op; default already shows the house font."""
    mock_resolve.return_value = MagicMock()
    mock_preserve.return_value = {"direct_formatting": "preserved", "clear_direct": "none",
                                  "preserved_char_overrides": {"CharFontName": "Times New Roman", "CharHeight": 12.0}}

    res = ApplyStyle().execute(mock_ctx, style="Standard", target="selection", clear_direct="none")

    assert res["preserved_char_overrides"]["CharHeight"] == 12.0
    assert "hint" not in res


@patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.styles.resolve_target_cursor")
def test_apply_style_forwards_walk_cap_warning(mock_resolve, mock_preserve, mock_ctx):
    """Portion-capture truncate must reach the tool result, not stay a silent log line."""
    mock_resolve.return_value = MagicMock()
    mock_preserve.return_value = {
        "direct_formatting": "preserved",
        "clear_direct": "none",
        "warning": "Walk stopped after 50000 text portions (cap 50000). Later content was not read, so formatting may be incomplete.",
    }

    res = ApplyStyle().execute(mock_ctx, style="Standard", target="selection")

    assert "incomplete" in res["warning"]


@patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.styles.resolve_target_cursor")
def test_apply_style_default_allowed_on_full_document(mock_resolve, mock_preserve, mock_ctx):
    """Default style_props is allowed on full_document so house font shows without a flag."""
    mock_resolve.return_value = MagicMock()
    mock_preserve.return_value = {"direct_formatting": "cleared", "clear_direct": "style_props"}

    res = ApplyStyle().execute(mock_ctx, style="Standard", target="full_document")

    assert res["status"] == "ok"
    assert mock_preserve.call_args[0][3] == "style_props"


@patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.styles.resolve_target_cursor")
def test_apply_style_clear_direct_all_rejected_on_full_document(mock_resolve, mock_preserve, mock_ctx):
    """Ctrl+M on the whole document would wipe emphasis; force the per-range path."""
    mock_resolve.return_value = MagicMock()

    res = ApplyStyle().execute(mock_ctx, style="Standard", target="full_document", clear_direct="all")

    assert res["status"] == "error"
    assert "full_document" in res["message"]
    mock_preserve.assert_not_called()


@patch("plugin.writer.styles.resolve_target_cursor")
def test_apply_style_clear_direct_rejected_for_character_styles(mock_resolve, mock_ctx):
    """Character styles do not go through the paragraph apply path, so the flag would be a no-op."""
    mock_resolve.return_value = MagicMock()

    res = ApplyStyle().execute(mock_ctx, style="Source Text", family="CharacterStyles",
                               target="selection", clear_direct="all")

    assert res["status"] == "error"
    assert "ParagraphStyles" in res["message"]


def test_apply_style_rejects_unknown_clear_direct(mock_ctx):
    from types import SimpleNamespace
    from plugin.framework.tool import prepare_tool_call

    prep = prepare_tool_call(
        ApplyStyle(), SimpleNamespace(doc_type="writer", caller="test"), "apply_style",
        {"style": "Standard", "target": "selection", "clear_direct": "yes"},
    )
    assert prep.error is not None
    assert "clear_direct" in prep.error["message"]


@patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char")
def test_apply_style_character(mock_preserve, mock_ctx):
    cursor = MagicMock()
    tool = ApplyStyle()
    with patch("plugin.writer.search.find_literal_ranges", return_value=([MagicMock()], MatchMode(True, False))), \
         patch("plugin.writer.styles.cursor_spanning_range", return_value=cursor):
        res = tool.execute(mock_ctx, style="Source Text", family="CharacterStyles", target="search", old_content="code")

    assert res["status"] == "ok"
    assert res["family"] == "CharacterStyles"
    assert res["applied_count"] == 1 and res["matched"] is True
    mock_preserve.assert_not_called()
    cursor.setPropertyValue.assert_called_once_with("CharStyleName", "Source Text")


def test_apply_style_first_match_search_reports_count(mock_ctx):
    tool = ApplyStyle()
    rng = MagicMock()
    with patch("plugin.writer.search.find_literal_ranges", return_value=([rng], MatchMode(True, False))), \
         patch("plugin.writer.styles.cursor_spanning_range", return_value=MagicMock()), \
         patch("plugin.writer.styles.resolve_target_cursor") as mock_resolve, \
         patch.object(tool, "_apply_one", return_value=None):
        res = tool.execute(mock_ctx, style="Heading 1", target="search", old_content="needle")
    mock_resolve.assert_not_called()
    assert res["status"] == "ok"
    assert res["matched"] is True
    assert res["applied_count"] == 1
    assert res["message"].endswith("to 1 match(es).")

    with patch("plugin.writer.styles.resolve_target_cursor", return_value=MagicMock()), \
         patch.object(tool, "_apply_one", return_value=None):
        res_sel = tool.execute(mock_ctx, style="Heading 1", target="selection")
    assert res_sel["status"] == "ok"
    assert "applied_count" not in res_sel
    assert "matched" not in res_sel
    assert res_sel["message"].endswith("to selection.")


@patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.styles.resolve_target_cursor")
def test_apply_default_character_style(mock_resolve, mock_preserve, mock_ctx):
    """Applying 'No Character Style' sets CharStyleName to 'Standard' (root character style)."""
    cursor = MagicMock()
    mock_resolve.return_value = cursor

    tool = ApplyStyle()
    res = tool.execute(mock_ctx, style="No Character Style", family="CharacterStyles", target="selection")

    assert res["status"] == "ok"
    assert res["style_name"] == "No Character Style"
    assert res["family"] == "CharacterStyles"
    mock_preserve.assert_not_called()
    cursor.setPropertyValue.assert_called_once_with("CharStyleName", "Standard")


def test_update_style_with_parent():
    style = MagicMock()
    style.getParentStyle.return_value = "Standard"
    family = _style_family({"MyStyle": style, "Standard": MagicMock()})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    tool = StyleUpdate()
    res = tool.execute(mock_ctx, style="MyStyle", family="ParagraphStyles", parent_style="Standard", property_updates={"CharWeight": 150})

    assert res["status"] == "ok"
    style.setParentStyle.assert_called_once_with("Standard")
    style.setPropertyValue.assert_called_once_with("CharWeight", 150)
    assert "CharWeight" in res["before"]
    assert res["after"]["ParentStyle"] == "Standard"


def test_update_style_para_adjust_words():
    """ParaAdjust 0/1/2/3 is hostile (1=right); schema is left/center/right/justify."""
    props = {"ParaAdjust": 0, "CharWeight": 100}
    style = MagicMock()
    style.getPropertyValue.side_effect = lambda n: props.get(n)
    style.getParentStyle.return_value = "Standard"

    def _set(name, value):
        props[name] = value

    style.setPropertyValue.side_effect = _set
    family = _style_family({"MyStyle": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = StyleUpdate().execute(mock_ctx, style="MyStyle", family="ParagraphStyles", property_updates={"ParaAdjust": "center"})

    assert res["status"] == "ok"
    style.setPropertyValue.assert_called_once_with("ParaAdjust", 3)
    assert res["before"]["ParaAdjust"] == "left"
    assert res["after"]["ParaAdjust"] == "center"
    assert res["updated_properties"]["ParaAdjust"] == "center"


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
    assert _close_style_names("body text", names) == ["Body Text"]
    assert _close_style_names("body", names) == ["Body Text", "Body Text Indent 2"]
    assert _close_style_names("indent", names) == ["Body Text Indent 2"]
    assert _close_style_names("nope", names) == []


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


def test_update_style_warns_when_font_not_installed():
    style = MagicMock()
    family = _style_family({"MyStyle": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    with patch("plugin.writer.styles._installed_font_names", return_value={"liberation serif"}):
        res = StyleUpdate().execute(
            mock_ctx, style="MyStyle", family="ParagraphStyles", property_updates={"CharFontName": "DefinitelyMissingFont"})

    assert res["status"] == "ok"
    assert "DefinitelyMissingFont" in res["warning"]
    assert "substitute" in res["warning"]


def test_create_style_standard():
    family = _style_family({"Standard": MagicMock()})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)
    new_style = MagicMock()
    mock_ctx.doc._created["com.sun.star.style.ParagraphStyle"] = new_style

    tool = StyleCreate()
    res = tool.execute(mock_ctx, style="NewStyle", family="ParagraphStyles", parent_style="Standard", property_updates={"CharColor": "#FF0000"})

    assert res["status"] == "ok"
    assert res["service"] == "com.sun.star.style.ParagraphStyle"
    new_style.setParentStyle.assert_called_once_with("Standard")
    new_style.setPropertyValue.assert_any_call("CharColor", 0xFF0000)
    family.insertByName.assert_called_once_with("NewStyle", new_style)
    assert _STYLE_KEEPALIVE[-1] is new_style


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

    # Make setting conditions fail
    new_style.setPropertyValue.side_effect = RuntimeError("Boom")

    nv_instance = MagicMock()

    tool = StyleCreate()
    rules = [{"context": "Table", "target_style": "Heading 1"}]
    with patch.object(styles_mod.uno, "createUnoStruct", return_value=nv_instance):
        res = tool.execute(mock_ctx, style="CondStyle", family="ParagraphStyles", conditional_rules=rules)

    assert res["status"] == "error"
    assert "Boom" in res["message"]
    family.insertByName.assert_called_once_with("CondStyle", new_style)
    family.removeByName.assert_called_once_with("CondStyle")


def test_create_style_conditional():
    from plugin.writer import styles as styles_mod

    family = _style_family({"Standard": MagicMock(), "Heading 1": MagicMock()})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)
    new_style = MagicMock()
    mock_ctx.doc._created["com.sun.star.style.ConditionalParagraphStyle"] = new_style

    nv_instance = MagicMock()

    tool = StyleCreate()
    rules = [{"context": "Table", "target_style": "Heading 1"}]
    with patch.object(styles_mod.uno, "createUnoStruct", return_value=nv_instance):
        res = tool.execute(mock_ctx, style="CondStyle", family="ParagraphStyles", conditional_rules=rules)

    assert res["status"] == "ok"
    assert res["service"] == "com.sun.star.style.ConditionalParagraphStyle"

    args, kwargs = new_style.setPropertyValue.call_args_list[-1]
    assert args[0] == "ParaStyleConditions"
    assert isinstance(args[1], tuple)
    assert args[1][0] == nv_instance
    assert nv_instance.Name == "Table"
    assert nv_instance.Value == "Heading 1"


@patch("os.path.isfile", return_value=True)
@patch("plugin.writer.styles.uno")
def test_import_styles(mock_uno, mock_isfile, mock_ctx):
    mock_uno.systemPathToFileUrl.return_value = "file:///path/to/doc.ott"

    tool = StyleImport()
    # abspath adds a drive letter on Windows, where "/path/..." alone is not absolute.
    res = tool.execute(mock_ctx, path=os.path.abspath("/path/to/doc.ott"), overwrite=True)

    assert res["status"] == "ok"
    assert len(mock_ctx.doc._load_styles_calls) == 1
    url, opts = mock_ctx.doc._load_styles_calls[0]
    assert url == "file:///path/to/doc.ott"
    assert isinstance(opts, tuple)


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

    ok, err = StyleClone().validate(style="Src", new_style="Other", family="FrameStyles")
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

    res = StyleClone().execute(mock_ctx, style="Src", new_style="Dst", family="ParagraphStyles")

    assert res["status"] == "ok", res
    assert res["family"] == "ParagraphStyles"
    assert res["source_style"] == "Src"
    assert res["new_style"] == "Dst"
    assert res["properties_copied"] == 1
    assert res["shapes_copied"] == 0
    new_style.setParentStyle.assert_called_once_with("Heading")
    set_names = [call.args[0] for call in new_style.setPropertyValue.call_args_list]
    assert set_names.count("FollowStyle") == 1
    assert "CharWeight" in set_names
    # Read-only diff height is excluded, not copied and not reported as a failed set.
    assert "CharDiffHeight" not in set_names
    assert "CharDiffHeight" not in res["skipped_properties"]
    family.insertByName.assert_called_once_with("Dst", new_style)
    assert _STYLE_KEEPALIVE[-1] is new_style


def test_apply_style_selection_failure_at_tool_layer(mock_ctx):
    with patch("plugin.writer.styles.resolve_target_cursor",
               side_effect=ValueError("Could not resolve the current selection")):
        res = ApplyStyle().execute(mock_ctx, style="Heading 1", target="selection")
    assert res["status"] == "error"
    assert "selection" in res["message"].lower()


# --- UNO struct values in update_style's property_updates -------------------
# Regression: ParaLineSpacing={'Mode':0,'Height':100} reached PyUNO as a plain
# dict and failed with "'dict' object has no attribute 'getTypes'", taking the
# whole style update down with it.

class _FakeLineSpacing:
    """Stands in for com.sun.star.style.LineSpacing (fixed field set)."""

    def __init__(self):
        self.Mode = 0
        self.Height = 100


@contextmanager
def _fake_uno_struct_factory():
    """Install a struct factory on the mocked ``uno`` module, then un-install it.

    ``patch()`` would leave ``createUnoStruct`` *materialised* in the MagicMock's
    __dict__, and test_tracking's "Date struct missing" case depends on it being
    absent. Restore the attribute's presence, not just its value.
    """
    uno_mod = styles.uno
    had = "createUnoStruct" in uno_mod.__dict__
    previous = uno_mod.__dict__.get("createUnoStruct")
    uno_mod.createUnoStruct = lambda _name: _FakeLineSpacing()
    try:
        yield
    finally:
        if had:
            uno_mod.createUnoStruct = previous
        else:
            uno_mod.__dict__.pop("createUnoStruct", None)


def _normalize_with_fake_struct(updates):
    with _fake_uno_struct_factory():
        return styles._normalize_property_updates(updates)


def test_line_spacing_dict_becomes_a_uno_struct():
    out = _normalize_with_fake_struct({"ParaLineSpacing": {"Mode": 0, "Height": 150}})
    assert not isinstance(out["ParaLineSpacing"], dict)
    assert out["ParaLineSpacing"].Height == 150


def test_line_spacing_mode_accepts_the_word():
    out = _normalize_with_fake_struct({"ParaLineSpacing": {"Mode": "fix", "Height": 500}})
    assert out["ParaLineSpacing"].Mode == 3


@pytest.mark.parametrize(
    "field, val, expected_a, expected_b",
    [
        pytest.param("Mode", "duplo", "prop", "duplo", id="unknown_mode"),
        pytest.param("Altura", 150, "Altura", "Height", id="unknown_field"),
    ],
)
def test_unknown_line_spacing_mode_is_refused_with_the_options(field, val, expected_a, expected_b):
    with pytest.raises(ValueError) as excinfo:
        _normalize_with_fake_struct({"ParaLineSpacing": {field: val}})
    err = str(excinfo.value)
    assert expected_a in err and expected_b in err

def test_struct_property_given_a_scalar_passes_through():
    out = _normalize_with_fake_struct({"ParaLineSpacing": 150})
    # Not a dict -> left for UNO to reject; the normalizer must not crash.
    assert out["ParaLineSpacing"] == 150


def test_simple_properties_pass_through_untouched():
    out = _normalize_with_fake_struct({"CharWeight": 150, "CharColor": "#FF0000"})
    assert out == {"CharWeight": 150, "CharColor": "#FF0000"}


# --- struct values must come back as JSON, and sequences must be typed --------
# Regression: update_style applied ParaLineSpacing and then returned the UNO struct in
# before/after, which is not JSON-serializable -- the change landed but the tool
# reported failure. ParaTabStops failed outright: Writer refuses a plain tuple of
# structs; the property needs a typed []com.sun.star.style.TabStop.

class _FakeStruct:
    def __init__(self, **fields):
        for k, v in fields.items():
            setattr(self, k, v)


def test_line_spacing_reads_back_as_a_json_object_with_the_mode_word():
    import json

    from plugin.writer.styles import _schema_prop_value

    out = _schema_prop_value("ParaLineSpacing", _FakeStruct(Mode=0, Height=150))
    assert out == {"Mode": "prop", "Height": 150}
    json.dumps(out)


def test_tab_stops_read_back_as_a_list_of_objects():
    import json

    from plugin.writer.styles import _schema_prop_value

    out = _schema_prop_value("ParaTabStops", (_FakeStruct(Position=2000, Alignment="LEFT", DecimalChar=",", FillChar=" "),))
    assert out == [{"Position": 2000, "Alignment": "LEFT", "DecimalChar": ",", "FillChar": " "}]
    json.dumps(out)


def test_simple_values_read_back_unchanged():
    from plugin.writer.styles import _schema_prop_value

    assert _schema_prop_value("CharWeight", 150) == 150


def test_tab_stops_are_set_through_a_typed_sequence():
    style = MagicMock()
    value = (object(),)
    with patch.object(styles.uno, "invoke") as invoke, patch.object(styles.uno, "Any") as any_:
        styles._set_style_property(style, "ParaTabStops", value)
    any_.assert_called_once_with("[]com.sun.star.style.TabStop", value)
    assert invoke.call_args.args[1] == "setPropertyValue"
    style.setPropertyValue.assert_not_called()


def test_plain_properties_use_set_property_value():
    style = MagicMock()
    styles._set_style_property(style, "CharWeight", 150)
    style.setPropertyValue.assert_called_once_with("CharWeight", 150)


# ---- D2: apply_style all_matches / occurrence -------------------------------

def _style_ctx(send_cancellation=None):
    ctx = MagicMock()
    fam = MagicMock()
    fam.hasByName.return_value = True
    ctx.doc.getStyleFamilies.return_value.getByName.return_value = fam
    ctx.doc.getDrawPage.return_value.getCount.return_value = 0
    if send_cancellation is not None:
        ctx.send_cancellation = send_cancellation
    return ctx


def test_apply_style_all_matches_applies_to_each():
    from plugin.writer.styles import ApplyStyle

    ctx = _style_ctx()
    ctx.doc.getPropertyValue.return_value = False
    ranges = [MagicMock(), MagicMock(), MagicMock()]
    with patch("plugin.writer.search.find_literal_ranges", return_value=(ranges, MatchMode(True, False))), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char", return_value={}) as ap, \
         patch("plugin.writer.edit_review.review_recording_enabled", return_value=False):
        res = ApplyStyle().execute(ctx, style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "ok" and res["applied_count"] == 3
    assert res["normalized_old_content"] == "Title"
    assert ap.call_count == 3

def test_apply_style_all_matches_does_not_abort_on_stop_checker():
    from plugin.writer.styles import ApplyStyle

    ranges = [MagicMock(), MagicMock(), MagicMock()]
    stop_scope = SendCancellation()
    stop_scope.cancel()
    ctx = _style_ctx(send_cancellation=stop_scope)
    ctx.doc.getPropertyValue.return_value = False

    with patch("plugin.writer.search.find_literal_ranges", return_value=(ranges, MatchMode(True, False))), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char", return_value={}) as ap, \
         patch("plugin.writer.edit_review.review_recording_enabled", return_value=False):
        res = ApplyStyle().execute(ctx, style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "ok"
    assert res["applied_count"] == 3
    assert "Tool stopped early" not in res["message"]
    assert ap.call_count == 3  # All matches were applied (mutations are not aborted on stop)


def test_apply_style_occurrence_out_of_range():
    from plugin.writer.styles import ApplyStyle

    with patch("plugin.writer.search.find_literal_ranges", return_value=([MagicMock()], MatchMode(True, False))), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Title", occurrence=5)
    assert res["status"] == "error" and "out of range" in res["message"]
    assert res["normalized_old_content"] == "Title"


def test_apply_style_search_miss_reports_normalized_and_closest():
    from plugin.writer.styles import ApplyStyle

    with patch("plugin.writer.search.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.search.search_closest_mismatch", return_value={"message": "closest match starts 'Title…', differs at character 4: e vs x", "closest_match": "Title…", "diff_at": 4}), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_NOT_FOUND"
    assert res["normalized_old_content"] == "Title"
    assert "closest match starts 'Title…', differs at character 4: e vs x" in res["message"]
    assert res["closest_match"] == "Title…"
    assert res["diff_at"] == 4


def test_apply_style_search_oversized_refused():
    from plugin.writer.styles import ApplyStyle

    with patch("plugin.writer.search.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.search.old_content_covers_most", return_value=True), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_TOO_LARGE"
    assert res["normalized_old_content"] == "Title"
    assert "target='full_document'" in res["message"]


def test_apply_style_search_single_match_oversized_refused():
    from plugin.writer.styles import ApplyStyle

    with patch("plugin.writer.search.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.search.old_content_covers_most", return_value=True), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Title")
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_TOO_LARGE"
    assert res["target"] == "search"
    assert res["applied"] is False
    assert res["matched"] is False
    assert res["oversized"] is True
    assert "target='full_document'" in res["message"]


def test_apply_style_search_single_match_shape_only_miss():
    from plugin.writer.styles import ApplyStyle

    with patch("plugin.writer.search.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.search.drawing_shape_containing", return_value="Banner"), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Banner text")
    assert res["status"] == "error"
    assert res["code"] == "SHAPE_TEXT_NEEDS_DELEGATION"
    assert res["target"] == "search"
    assert res["applied"] is False
    assert res["matched"] is False
    assert "Banner" in res["message"]
    assert "shapes toolset" in res["message"]

# ---- 8) recoverable error messages ----------------------------------------------

def test_apply_style_unknown_style_lists_names_and_suggests():
    from plugin.writer.styles import ApplyStyle

    fam = MagicMock()
    fam.hasByName.return_value = False
    fam.getElementNames.return_value = ["Heading 1", "Heading 2", "Text body", "Quotations"]
    ctx = MagicMock()
    ctx.doc.getStyleFamilies.return_value.getByName.return_value = fam
    res = ApplyStyle().execute(ctx, style="heading 1", family="ParagraphStyles")
    assert res["status"] == "error"
    assert "Did you mean 'Heading 1'" in res["message"]
    assert "Text body" in res["message"]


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
    spacing_struct = _FakeLineSpacing()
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


def test_apply_style_character_ignores_schema_default_clear_direct():
    fam = _style_family({"Source Text": MagicMock()})
    cursor = MagicMock()
    ctx = _ctx_with_families(CharacterStyles=fam)
    ctx.doc.getUndoManager = MagicMock()

    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor):
        res = ApplyStyle().execute(ctx, style="Source Text", family="CharacterStyles", clear_direct="style_props")
        assert res["status"] == "ok"
        cursor.setPropertyValue.assert_called_with("CharStyleName", "Source Text")


def test_apply_style_existence_check_reraises_disposed():
    from plugin.framework.errors import DocumentDisposedError

    ctx = MagicMock()
    ctx.doc.getStyleFamilies.side_effect = DisposedException("gone")

    with pytest.raises(DocumentDisposedError):
        ApplyStyle().execute(ctx, style="Standard", family="ParagraphStyles")


def test_apply_style_all_matches_rolls_back():
    r1, r2 = MagicMock(), MagicMock()
    for r in (r1, r2):
        t = MagicMock()
        t.createTextCursorByRange.return_value = MagicMock()
        r.getText.return_value = t
        r.getStart.return_value = "s"
        r.getEnd.return_value = "e"

    tool = ApplyStyle()
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr
    mgr.getAllUndoActionTitles.side_effect = itertools.chain([[]], itertools.repeat(["Agent Edit"]))
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    call_count = 0
    def mock_apply_one(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("apply failure")
        return {"applied_direct": 1}

    tool._apply_one = mock_apply_one
    with patch("plugin.writer.search.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.styles.next_agent_edit_undo_title", return_value="Agent Edit"):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
        assert res["status"] == "error"
        assert "Nothing was changed" in res["message"]
        mgr.undo.assert_called_once()


def test_apply_style_all_matches_refuses_without_undo_manager():
    tool = ApplyStyle()
    doc = MagicMock()
    doc.getUndoManager.side_effect = RuntimeError("no undo manager")
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    r1, r2 = MagicMock(), MagicMock()
    mock_apply_one = MagicMock()
    tool._apply_one = mock_apply_one

    with patch("plugin.writer.search.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
        assert res["status"] == "error"
        assert "Nothing was changed" in res["message"]
        mock_apply_one.assert_not_called()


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


def test_apply_style_unknown_family_is_validation_error():
    ok, err = ApplyStyle().validate(style="Heading 1", family="PageStyles")
    assert ok is False
    assert err is not None and "Invalid value for family" in err


def test_apply_style_occurrence_string_is_validation_error():
    ok, err = ApplyStyle().validate(
        style="Heading 1", target="search", old_content="a", occurrence="1")
    assert ok is False
    assert err is not None and "Invalid type for occurrence" in err
    ok_bool, err_bool = ApplyStyle().validate(
        style="Heading 1", target="search", old_content="a", occurrence=True)
    assert ok_bool is False
    assert err_bool is not None and "Invalid type for occurrence" in err_bool


def test_apply_style_single_target_reraises_disposed():
    from plugin.framework.errors import DocumentDisposedError

    cursor = MagicMock()
    cursor.setPropertyValue.side_effect = DisposedException("gone")
    ctx = _style_ctx()
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor):
        with pytest.raises(DocumentDisposedError):
            ApplyStyle().execute(
                ctx, style="Source Text", family="CharacterStyles", target="selection")


def test_apply_style_all_matches_leave_failure_is_not_ok():
    r1, r2 = MagicMock(), MagicMock()
    for found in (r1, r2):
        text = MagicMock()
        text.createTextCursorByRange.return_value = MagicMock()
        found.getText.return_value = text
    tool = ApplyStyle()
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.leaveUndoContext.side_effect = [None, RuntimeError("leave failed")]
    doc.getUndoManager.return_value = mgr
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    tool._apply_one = MagicMock(return_value=None)
    with patch("plugin.writer.search.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.styles.next_agent_edit_undo_title", return_value="Agent Edit"):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "UNDO_CONTEXT_LEAK"
    assert res["applied_count"] == 2
    assert "could not be closed" in res["message"]
    assert "leave failed" in res["message"]


def test_apply_style_all_matches_leave_disposed_reraises():
    from plugin.framework.errors import DocumentDisposedError

    r1, r2 = MagicMock(), MagicMock()
    tool = ApplyStyle()
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.leaveUndoContext.side_effect = DisposedException("gone")
    doc.getUndoManager.return_value = mgr
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    tool._apply_one = MagicMock(return_value=None)
    with patch("plugin.writer.search.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.styles.next_agent_edit_undo_title", return_value="Agent Edit"):
        with pytest.raises(DocumentDisposedError):
            tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)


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


def test_apply_style_merge_reports_ors_capture_incomplete():
    from plugin.writer.styles import ApplyStyle

    rep1 = {"direct_formatting": "preserved", "preserved_char_overrides": {"CharWeight": 150}}
    rep2 = {"direct_formatting": "preserved", "capture_incomplete": True, "warning": "walk warning"}
    merged = ApplyStyle._merge_reports([rep1, rep2])
    assert merged.get("capture_incomplete") is True
    assert merged.get("warning") == "walk warning"
    assert merged.get("preserved_char_overrides") == {"CharWeight": 150}

    # Only first range sets it
    merged_first = ApplyStyle._merge_reports([rep2, rep1])
    assert merged_first.get("capture_incomplete") is True

    # Neither sets it
    merged_clean = ApplyStyle._merge_reports([rep1, {}])
    assert "capture_incomplete" not in merged_clean


def test_copy_direct_style_properties_reraises_disposed():
    from types import SimpleNamespace

    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.styles import copy_direct_style_properties

    props = [SimpleNamespace(Name="CharWeight", Attributes=0)]

    source = MagicMock()
    source.getPropertySetInfo.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        copy_direct_style_properties(source, MagicMock())

    source = MagicMock()
    source.getPropertySetInfo.return_value.getProperties.return_value = props
    source.getPropertyState.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        copy_direct_style_properties(source, MagicMock())

    source = MagicMock()
    source.getPropertySetInfo.return_value.getProperties.return_value = props
    source.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")
    source.getPropertyValue.return_value = 150
    dest = MagicMock()
    dest.setPropertyValue.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        copy_direct_style_properties(source, dest)

    # Ordinary failures stay best-effort.
    source = MagicMock()
    source.getPropertySetInfo.return_value.getProperties.return_value = props
    source.getPropertyState.side_effect = RuntimeError("no such property")
    copied, skipped = copy_direct_style_properties(source, MagicMock())
    assert copied == [] and skipped == ["CharWeight"]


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
    from plugin.writer.styles import _get_style_prop, _missing_style_error, _struct_to_json

    obj = MagicMock()
    obj.getPropertyValue.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        _get_style_prop(obj, "Hidden")

    obj.getPropertyValue.side_effect = RuntimeError("no such property")
    assert _get_style_prop(obj, "Hidden", True) is True

    fam = MagicMock()
    fam.getElementNames.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        _missing_style_error(StyleUpdate(), "X", "ParagraphStyles", fam)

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


@pytest.mark.parametrize(
    "occurrence, expected_finder",
    [
        pytest.param(None, "first", id="first_range"),
        pytest.param(0, "all", id="occurrence"),
    ],
)
def test_apply_style_case_sensitive_forwarded_to_search(occurrence, expected_finder):
    """ApplyStyle target='search' threads case_sensitive to find_literal_ranges and reports mode fields."""
    from plugin.writer.styles import ApplyStyle

    ctx = _ctx_with_families(ParagraphStyles=_style_family({"Heading 1": create_mock_style("Heading 1")}))
    ctx.doc.getUndoManager = MagicMock()
    r1 = MagicMock()
    r2 = MagicMock()
    calls = []

    def fake_find_literal(doc, s, *, case_sensitive=None, limit=200):
        calls.append(("all" if limit > 1 else "first", s, case_sensitive))
        return ([r1, r2] if limit > 1 else [r1]), MatchMode(bool(case_sensitive is not False), False)

    extra = {} if occurrence is None else {"occurrence": occurrence}
    with patch("plugin.writer.search.find_literal_ranges", side_effect=fake_find_literal), \
         patch("plugin.writer.styles.cursor_spanning_range", return_value=MagicMock()), \
         patch.object(ApplyStyle, "_apply_one", return_value=None):
        res_default = ApplyStyle().execute(ctx, style="Heading 1", target="search", old_content="apple", **extra)
        assert res_default["status"] == "ok"
        assert calls[-1] == (expected_finder, "apple", None)
        assert res_default["matched_case_sensitive"] is True
        assert res_default["matched_folded"] is False

        res_cs = ApplyStyle().execute(ctx, style="Heading 1", target="search", old_content="apple", case_sensitive=True, **extra)
        assert res_cs["status"] == "ok"
        assert calls[-1] == (expected_finder, "apple", True)
        assert res_cs["matched_case_sensitive"] is True
        assert res_cs["matched_folded"] is False


def test_apply_style_suggests_call_when_single_close_match():
    style = MagicMock()
    family = _style_family({"Heading 1": style, "Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = ApplyStyle().execute(mock_ctx, style="heading 1", target="search", old_content="Introduction")
    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert res.get("suggested_call") == {
        "tool": "apply_style",
        "arguments": {
            "style": "Heading 1",
            "family": "ParagraphStyles",
            "target": "search",
            "old_content": "Introduction",
            "all_matches": False,
            "clear_direct": "style_props",
        },
    }


def test_apply_style_omits_suggestion_when_old_content_exceeds_bound():
    style = MagicMock()
    family = _style_family({"Heading 1": style, "Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    long_needle = "A" * 150
    res = ApplyStyle().execute(mock_ctx, style="heading 1", target="search", old_content=long_needle)
    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert "suggested_call" not in res


def test_apply_style_no_suggestion_when_multiple_or_no_close_matches():
    style = MagicMock()
    family = _style_family({"Heading 1": style, "Heading 2": style, "Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    # Multiple matches ("heading" matches Heading 1 and Heading 2)
    res = ApplyStyle().execute(mock_ctx, style="heading", target="search", old_content="Introduction")
    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert "suggested_call" not in res


def test_missing_style_error_attaches_replay_only_for_single_close_name():
    from plugin.writer.styles import ApplyStyle, _missing_style_error

    tool = ApplyStyle()
    style_family = MagicMock()

    # Case 1: single close match with replay -> attaches suggested_call
    style_family.getElementNames.return_value = ["Heading 1", "Text body"]
    replay = {"style": "heading 1", "target": "search", "old_content": "x"}
    res = _missing_style_error(tool, "heading 1", "ParagraphStyles", style_family, replay=replay)
    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert res.get("suggested_call") == {
        "tool": "apply_style",
        "arguments": {"style": "Heading 1", "target": "search", "old_content": "x"},
    }

    # Case 2: replay is None -> no suggested_call
    res_no_replay = _missing_style_error(tool, "heading 1", "ParagraphStyles", style_family, replay=None)
    assert "suggested_call" not in res_no_replay

    # Case 3: multiple close matches -> no suggested_call
    style_family.getElementNames.return_value = ["Heading 1", "Heading 10"]
    res_multi = _missing_style_error(tool, "Heading", "ParagraphStyles", style_family, replay=replay)
    assert "suggested_call" not in res_multi


def test_apply_style_parameter_validations():
    ctx = _style_ctx()
    tool = ApplyStyle()

    # Empty style name
    res = tool.execute(ctx, style="   ")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"

    # Invalid clear_direct value
    from types import SimpleNamespace
    from plugin.framework.tool import prepare_tool_call

    prep = prepare_tool_call(
        tool, SimpleNamespace(doc_type="writer", caller="test"), "apply_style",
        {"style": "Heading 1", "clear_direct": "invalid"},
    )
    assert prep.error is not None
    assert prep.error["code"] == "VALIDATION_ERROR"

    # clear_direct on CharacterStyles
    res = tool.execute(ctx, style="Emphasis", family="CharacterStyles", clear_direct="all")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"

    # clear_direct='all' with target='full_document'
    res = tool.execute(ctx, style="Heading 1", target="full_document", clear_direct="all")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"

    # target='search' without old_content
    res = tool.execute(ctx, style="Heading 1", target="search", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"

    # occurrence out of range
    with patch("plugin.writer.search.find_literal_ranges", return_value=([MagicMock()], MatchMode(True, False))):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", occurrence=5)
        assert res["status"] == "error"
        assert res["code"] == "OCCURRENCE_OUT_OF_RANGE"


def test_apply_style_undo_unavailable_and_rollback_failed():
    from plugin.doc.compound_undo import RollbackFailedError, UndoOutcome, UndoUnavailable
    from plugin.framework.errors import format_error_payload

    r1, r2 = MagicMock(), MagicMock()
    for found in (r1, r2):
        text = MagicMock()
        text.createTextCursorByRange.return_value = MagicMock()
        found.getText.return_value = text
    tool = ApplyStyle()
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.return_value = False

    with patch("plugin.writer.search.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.styles.commit_or_rollback", side_effect=UndoUnavailable("no undo")):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
        assert res["status"] == "error"
        assert res["code"] == "UNDO_UNAVAILABLE"

    rb = RollbackFailedError("cannot rollback", RuntimeError("boom"))
    with patch("plugin.writer.search.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.styles.commit_or_rollback", return_value=UndoOutcome(
             error=format_error_payload(rb), rollback_failure=rb
         )):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
        assert res["status"] == "error"
        assert res["code"] == "ROLLBACK_FAILED"


def test_summarize_char_overrides_is_json_safe_and_first_portion_wins():
    from plugin.writer import styles as st

    posture = type("FontSlant", (), {"__module__": "uno", "value": "ITALIC"})()

    overrides = [
        (object(), {"CharFontName": "Times New Roman", "CharHeight": 12.0, "CharLocale": object(), "CharPosture": posture}),
        (object(), {"CharFontName": "Courier"}),
    ]
    summary = st._summarize_char_overrides(overrides)

    assert summary == {"CharFontName": "Times New Roman", "CharHeight": 12.0, "CharPosture": 2}
    assert "CharLocale" not in summary  # UNO struct -> not serialisable, left out


def test_summarize_char_overrides_reports_asian_complex():
    """style_props clears Asian/Complex font slots; the report must say so (honest, not silent)."""
    from plugin.writer import styles as st

    overrides = [(object(), {
        "CharFontName": "Times New Roman",
        "CharFontNameAsian": "SimSun",
        "CharFontNameComplex": "Tahoma",
        "CharHeight": 12.0,
        "CharHeightAsian": 10.5,
        "CharHeightComplex": 11.0,
    })]
    summary = st._summarize_char_overrides(overrides)

    assert summary["CharFontNameAsian"] == "SimSun"
    assert summary["CharFontNameComplex"] == "Tahoma"
    assert summary["CharHeightAsian"] == 10.5
    assert summary["CharHeightComplex"] == 11.0


def _make_style_doc(style_default=100):
    from unittest.mock import MagicMock

    doc = MagicMock()
    para_styles = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value = para_styles
    style = MagicMock()
    para_styles.getByName.return_value = style
    style.getPropertyValue.return_value = style_default
    return doc, para_styles, style


def _make_prop_info(*names):
    from unittest.mock import MagicMock

    props = []
    for name in names:
        prop = MagicMock()
        prop.Name = name
        prop.Attributes = 0
        props.append(prop)
    info = MagicMock()
    info.getProperties.return_value = props
    return info


def _make_para(portions, style_name="Standard"):
    from unittest.mock import MagicMock

    para = MagicMock()
    para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
    para.getPropertyValue.side_effect = lambda name: style_name if name == "ParaStyleName" else None
    para_enum = MagicMock()
    para_enum.hasMoreElements.side_effect = [True] * len(portions) + [False]
    para_enum.nextElement.side_effect = list(portions)
    para.createEnumeration.return_value = para_enum
    return para


def _make_style_cursor(paras):
    from unittest.mock import MagicMock

    cursor = MagicMock()
    doc_enum = MagicMock()
    doc_enum.hasMoreElements.side_effect = [True] * len(paras) + [False]
    doc_enum.nextElement.side_effect = list(paras)
    cursor.getText.return_value.createTextCursorByRange.return_value = cursor
    cursor.createEnumeration.return_value = doc_enum
    return cursor


def test_apply_paragraph_style_preserving_direct_char_caches_style_and_props():
    from unittest.mock import MagicMock
    from plugin.writer import styles as fmt

    doc, para_styles, style = _make_style_doc(style_default="DefaultVal")
    prop_set_info = _make_prop_info("CharWeight")

    portion1 = MagicMock()
    portion1.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else "CustomVal"
    portion1.getPropertySetInfo.return_value = prop_set_info

    portion2 = MagicMock()
    portion2.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else "CustomVal2"
    portion2.getPropertySetInfo.return_value = MagicMock()

    para1 = _make_para([portion1, portion2])

    portion3 = MagicMock()
    portion3.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else "CustomVal3"
    para2 = _make_para([portion3])

    style_cache = {}
    fmt.apply_paragraph_style_preserving_direct_char(doc, _make_style_cursor([para1]), "Heading 1", style_cache=style_cache)

    portion1.getPropertySetInfo.assert_called_once()
    portion2.getPropertySetInfo.assert_not_called()
    assert style.getPropertyValue.call_count == 1  # once for CharWeight
    assert para_styles.getByName.call_count == 1

    fmt.apply_paragraph_style_preserving_direct_char(doc, _make_style_cursor([para2]), "Heading 1", style_cache=style_cache)

    # para_styles.getByName should NOT be called again for "Standard"
    assert para_styles.getByName.call_count == 1
    portion3.getPropertySetInfo.assert_not_called()


def test_apply_paragraph_style_capture_failure_and_disposal():
    from unittest.mock import MagicMock
    import pytest
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer import styles as fmt

    doc, _para_styles, _style = _make_style_doc()
    info = _make_prop_info("CharWeight", "CharHeight")

    def get_prop_side_effect(name):
        if name == "TextPortionType":
            return "Text"
        if name == "CharWeight":
            return 150
        if name == "CharHeight":
            raise RuntimeError("Property unavailable")
        return None

    portion = MagicMock()
    portion.getPropertyValue.side_effect = get_prop_side_effect
    portion.getPropertySetInfo.return_value = info

    rep = fmt.apply_paragraph_style_preserving_direct_char(
        doc, _make_style_cursor([_make_para([portion])]), "Heading 1", clear_direct="none"
    )
    assert rep.get("capture_incomplete") is True
    assert "warning" in rep
    assert rep.get("preserved_char_overrides", {}).get("CharWeight") == 150

    # Disposal exception propagates as DocumentDisposedError
    portion_disp = MagicMock()
    portion_disp.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else (_ for _ in ()).throw(DisposedException("object disposed"))
    portion_disp.getPropertySetInfo.return_value = info

    with pytest.raises(DocumentDisposedError):
        fmt.apply_paragraph_style_preserving_direct_char(doc, _make_style_cursor([_make_para([portion_disp])]), "Heading 1")


def test_apply_paragraph_style_restore_failure_is_not_capture_incomplete():
    from unittest.mock import MagicMock
    from plugin.writer import styles as fmt

    doc, _para_styles, _style = _make_style_doc()
    info = _make_prop_info("CharWeight")

    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else (150 if name == "CharWeight" else None)
    portion.getPropertySetInfo.return_value = info

    restore_cursor = MagicMock()
    restore_cursor.setPropertyValue.side_effect = RuntimeError("read-only")
    portion.getText.return_value.createTextCursorByRange.return_value = restore_cursor

    rep = fmt.apply_paragraph_style_preserving_direct_char(
        doc, _make_style_cursor([_make_para([portion])]), "Heading 1", clear_direct="none"
    )
    assert rep.get("capture_incomplete") is not True
    assert "could not be re-applied" in rep["warning"]
    assert "could not be read" not in rep["warning"]
    assert rep["preserved_char_overrides"]["CharWeight"] == 150


def test_apply_paragraph_style_negative_caches_failed_property_set_info():
    from unittest.mock import MagicMock
    from plugin.writer import styles as fmt

    doc, _para_styles, _style = _make_style_doc()

    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else 150
    portion.getPropertySetInfo.return_value = None

    style_cache = {}
    rep1 = fmt.apply_paragraph_style_preserving_direct_char(
        doc, _make_style_cursor([_make_para([portion])]), "Heading 1", style_cache=style_cache
    )
    rep2 = fmt.apply_paragraph_style_preserving_direct_char(
        doc, _make_style_cursor([_make_para([portion])]), "Heading 1", style_cache=style_cache
    )

    assert portion.getPropertySetInfo.call_count == 1
    assert rep1.get("capture_incomplete") is True
    assert rep2.get("capture_incomplete") is True
    assert "preserved_char_overrides" not in rep1
    assert "preserved_char_overrides" not in rep2


def test_capture_direct_char_overrides_counts_one_failure_and_continues():
    from unittest.mock import MagicMock
    from plugin.writer import styles as fmt

    doc, _para_styles, _style = _make_style_doc()

    # Para 1: getPropertyValue("ParaStyleName") raises RuntimeError
    para1 = MagicMock()
    para1.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
    para1.getPropertyValue.side_effect = RuntimeError("failed to read style")

    # Para 2: normal paragraph with 1 portion having CharWeight=150 override
    info = _make_prop_info("CharWeight")
    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else (150 if name == "CharWeight" else None)
    portion.getPropertySetInfo.return_value = info

    para2 = _make_para([portion])

    overrides, failures, notes = fmt._capture_direct_char_overrides(doc, _make_style_cursor([para1, para2]), {})
    assert len(overrides) == 1
    assert failures == 1
    assert notes == []
    assert overrides[0][1] == {"CharWeight": 150}


def test_capture_direct_char_overrides_descends_into_table_cells():
    from unittest.mock import MagicMock
    from plugin.writer import styles as fmt

    doc, _para_styles, _style = _make_style_doc()
    info = _make_prop_info("CharWeight")
    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else (150 if name == "CharWeight" else None)
    portion.getPropertySetInfo.return_value = info
    cell_para = _make_para([portion])

    cell_ok = MagicMock()
    cell_enum = MagicMock()
    cell_enum.hasMoreElements.side_effect = [True, False]
    cell_enum.nextElement.side_effect = [cell_para]
    cell_ok.createEnumeration.return_value = cell_enum

    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getCellNames.return_value = ["A1", "B1"]
    table.getCellByName.side_effect = lambda name: (
        (_ for _ in ()).throw(RuntimeError("bad cell")) if name == "A1" else cell_ok
    )

    overrides, failures, notes = fmt._capture_direct_char_overrides(doc, _make_style_cursor([table]), {})
    assert len(overrides) == 1
    assert failures == 1
    assert notes == []
    assert overrides[0][1] == {"CharWeight": 150}


# ---- style_format_text -------------------------------------------------------

def _font_ctx(recording=False):
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.side_effect = lambda name: recording if name == "RecordChanges" else None
    return ctx


def _noncollapsed_cursor():
    cursor = MagicMock()
    cursor.isCollapsed.return_value = False
    info = cursor.getPropertySetInfo.return_value
    info.hasPropertyByName.return_value = True
    info.getPropertyByName.return_value.Attributes = 1
    return cursor


def test_style_format_text_sets_converted_values_in_one_call():
    cursor = _noncollapsed_cursor()
    cursor.getPropertyValue.side_effect = lambda n: {"CharWeight": 150, "CharColor": 0xFF0000, "ParaAdjust": 3}.get(n)
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"):
        res = StyleFormatText().execute(
            _font_ctx(),
            properties={"CharWeight": 150, "CharColor": "#FF0000", "ParaAdjust": "center"},
        )
    assert res["status"] == "ok"
    assert res["applied"] is True
    assert res["tracked"] is False
    assert res["properties"]["ParaAdjust"] == "center"
    assert res["after"] == {"CharWeight": 150, "CharColor": 0xFF0000, "ParaAdjust": "center"}
    cursor.setPropertyValues.assert_called_once_with(
        ("CharWeight", "CharColor", "ParaAdjust"),
        (150, 0xFF0000, 3),
    )


def test_style_format_text_para_back_color_sets_paragraph_fill_and_reads_from_para():
    import uno

    cursor = _noncollapsed_cursor()
    para = MagicMock()
    para.getPropertyValue.side_effect = lambda n: 0xFFE4C4 if n == "ParaBackColor" else None
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.styles._touched_paragraphs", side_effect=lambda _c: iter([para])), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"):
        res = StyleFormatText().execute(
            _font_ctx(),
            properties={"ParaBackColor": "#FFE4C4", "CharWeight": 150},
        )
    assert res["status"] == "ok"
    assert res["after"] == {"ParaBackColor": 0xFFE4C4, "CharWeight": cursor.getPropertyValue.return_value}
    cursor.setPropertyValues.assert_called_once_with(("CharWeight",), (150,))
    para.setPropertyValue.assert_any_call("FillColor", 0xFFE4C4)
    para.setPropertyValue.assert_any_call("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", "SOLID"))


def test_style_format_text_para_back_color_rolls_back_on_unreadable_table_cell():
    cursor = _noncollapsed_cursor()
    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getCellNames.return_value = ["A1"]
    table.getCellByName.side_effect = RuntimeError("unreadable cell")

    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = table
    span = MagicMock()
    span.createEnumeration.return_value = enum
    cursor.getText.return_value.createTextCursorByRange.return_value = span

    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"):
        res = StyleFormatText().execute(_font_ctx(), properties={"ParaBackColor": "#FFE4C4"})
    assert res["status"] == "error"
    assert "Nothing was changed" in res["message"]


def test_style_format_text_unknown_name_changes_nothing():
    cursor = _noncollapsed_cursor()
    info = cursor.getPropertySetInfo.return_value
    info.hasPropertyByName.side_effect = lambda n: n != "CharFontSize"
    p1, p2 = MagicMock(), MagicMock()
    p1.Name = "CharHeight"
    p2.Name = "CharFontName"
    info.getProperties.return_value = [p1, p2]
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor):
        res = StyleFormatText().execute(_font_ctx(), properties={"CharWeight": 150, "CharFontSize": 12})
    assert res["status"] == "error"
    assert res["code"] == "UNKNOWN_PROPERTY"
    assert "CharFontSize" in res["message"]
    assert "Did you mean" in res["message"]
    assert "CharFontName" in res["message"]
    cursor.setPropertyValues.assert_not_called()


def test_style_format_text_read_only_name_refused():
    cursor = _noncollapsed_cursor()
    info = cursor.getPropertySetInfo.return_value
    info.getPropertyByName.return_value.Attributes = 17
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor):
        res = StyleFormatText().execute(_font_ctx(), properties={"TextTable": None})
    assert res["status"] == "error"
    assert res["code"] == "READ_ONLY_PROPERTY"
    cursor.setPropertyValues.assert_not_called()


def test_style_format_text_requires_properties_or_reset_and_no_overlap():
    res_empty = StyleFormatText().execute(_font_ctx())
    assert res_empty["status"] == "error"
    assert res_empty["code"] == "INVALID_PARAM"

    res_overlap = StyleFormatText().execute(
        _font_ctx(), properties={"CharWeight": 150}, reset=["CharWeight"]
    )
    assert res_overlap["status"] == "error"
    assert res_overlap["code"] == "INVALID_PARAM"


def test_style_format_text_invalid_color_and_para_adjust_int_are_invalid_param():
    with patch("plugin.writer.styles.resolve_target_cursor") as resolve:
        res_color = StyleFormatText().execute(_font_ctx(), properties={"CharColor": "reddish"})
        res_adjust = StyleFormatText().execute(_font_ctx(), properties={"ParaAdjust": 3})
    assert res_color["status"] == "error" and res_color["code"] == "INVALID_PARAM"
    assert res_adjust["status"] == "error" and res_adjust["code"] == "INVALID_PARAM"
    resolve.assert_not_called()


@pytest.mark.parametrize(("word", "expected_word", "expected_int"), [("start", "left", 0), ("end", "right", 1)])
def test_style_format_text_maps_para_adjust_start_end_to_left_right_when_enum_missing(
    word, expected_word, expected_int
):
    import sys

    runtime_exc = sys.modules["com.sun.star.uno"].RuntimeException
    cursor = _noncollapsed_cursor()
    written = {}

    def _set_values(names, values):
        for n, v in zip(names, values):
            written[n] = v

    cursor.setPropertyValues.side_effect = _set_values
    cursor.getPropertyValue.side_effect = lambda n: written.get(n)
    with (
        patch.object(sys.modules["uno"], "Enum", side_effect=runtime_exc("unknown", None)),
        patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor),
        patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"),
    ):
        res = StyleFormatText().execute(_font_ctx(), properties={"ParaAdjust": word})
    assert res["status"] == "ok"
    assert res["after"] == {"ParaAdjust": expected_word}
    cursor.setPropertyValues.assert_called_once_with(("ParaAdjust",), (expected_int,))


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


def test_style_format_text_reset_uses_default_and_one_undo_bracket():
    from plugin.doc.compound_undo import UndoOutcome

    cursor = _noncollapsed_cursor()
    cursor.getPropertyValue.side_effect = lambda n: {"CharFontName": "DejaVu Sans", "ParaAdjust": 0}.get(n)

    def run_bracket(doc, title, mutate, **_kw):
        mutate()
        return UndoOutcome()

    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.styles.commit_or_rollback", side_effect=run_bracket) as bracket:
        res = StyleFormatText().execute(_font_ctx(), reset=["CharFontName", "ParaAdjust"])
    assert res["status"] == "ok"
    assert res["reset"] == ["CharFontName", "ParaAdjust"]
    assert res["tracked"] is False
    bracket.assert_called_once()
    cursor.setPropertiesToDefault.assert_called_once_with(("CharFontName", "ParaAdjust"))
    cursor.setPropertyValues.assert_not_called()


def test_style_format_text_collapsed_selection_refused():
    cursor = MagicMock()
    cursor.isCollapsed.return_value = True
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor):
        res = StyleFormatText().execute(_font_ctx(), properties={"CharFontName": "Arial"}, target="selection")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "select text first" in res["message"]
    cursor.setPropertyValues.assert_not_called()


def test_style_format_text_all_matches_applies_to_each():
    ranges = [MagicMock(), MagicMock(), MagicMock()]
    cursors = [_noncollapsed_cursor(), _noncollapsed_cursor(), _noncollapsed_cursor()]
    with patch("plugin.writer.search.find_literal_ranges", return_value=(ranges, MatchMode(True, False))), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.styles.cursor_spanning_range", side_effect=cursors), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.styles._installed_font_names", return_value={"arial"}):
        res = StyleFormatText().execute(
            _font_ctx(), properties={"CharFontName": "Arial"}, target="search", old_content="Title", all_matches=True
        )
    assert res["status"] == "ok"
    assert res["matched"] is True
    assert res["applied_count"] == 3
    assert res["normalized_old_content"] == "Title"
    for c in cursors:
        c.setPropertyValues.assert_called_once_with(("CharFontName",), ("Arial",))


def test_style_format_text_search_miss_reports_not_matched():
    with patch("plugin.writer.search.find_literal_ranges", return_value=([], MatchMode(True, False))), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.search.build_search_not_found_response", return_value={"status": "error", "message": "not found"}):
        res = StyleFormatText().execute(
            _font_ctx(), properties={"CharFontName": "Arial"}, target="search", old_content="Missing"
        )
    assert res["status"] == "error"
    assert res["matched"] is False
    assert res["applied"] is False


def test_style_format_text_unrecorded_para_props_are_flagged():
    cursor = _noncollapsed_cursor()
    ctx = _style_ctx()
    # False initially, then True after setPropertyValue("RecordChanges", True), then False on restore.
    rec_state = [False]
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"):
        res = StyleFormatText().execute(ctx, properties={"CharWeight": 150, "ParaAdjust": "center"})
    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert res["style_unreviewed"] is True
    assert res["pending_review"] is True
    assert res["review_mode"] == "record"
    assert "ParaAdjust" in res["warning"]
    rec_calls = [c.args for c in ctx.doc.setPropertyValue.call_args_list if c.args[0] == "RecordChanges"]
    assert rec_calls == [("RecordChanges", True), ("RecordChanges", False)]


def test_recordable_reset_values():
    from plugin.writer.styles import _recordable_reset_values

    cursor = MagicMock()
    defaults = {
        "CharFontName": "Liberation Serif",
        "CharStyleName": "Default Character Style",
        "CharTopBorderComplexColor": None,
        "ParaLeftMargin": 0,
    }
    cursor.getPropertyDefault.side_effect = defaults.get
    got = _recordable_reset_values(
        cursor,
        ["ParaLeftMargin", "CharStyleName", "CharTopBorderComplexColor", "CharFontName"],
    )
    assert got == {"CharStyleName": "Standard", "CharFontName": "Liberation Serif"}


def test_style_format_text_reset_under_review_mode_is_tracked():
    cursor = _noncollapsed_cursor()
    ctx = _style_ctx()
    rec_state = [False]
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"):
        res = StyleFormatText().execute(ctx, reset=["CharFontName"])
    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert res["pending_review"] is True
    assert "style_unreviewed" not in res
    rec_calls = [c.args for c in ctx.doc.setPropertyValue.call_args_list if c.args[0] == "RecordChanges"]
    assert rec_calls == [("RecordChanges", True), ("RecordChanges", False)]

    # Mixed set + recordable reset under record mode is tracked and has no style_unreviewed.
    rec_state2 = [False]
    ctx2 = _style_ctx()
    ctx2.doc.getPropertyValue.side_effect = lambda name: rec_state2[0] if name == "RecordChanges" else None
    ctx2.doc.setPropertyValue.side_effect = lambda name, val: rec_state2.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"):
        mixed = StyleFormatText().execute(ctx2, properties={"CharWeight": 150}, reset=["CharFontName"])
    assert mixed["status"] == "ok"
    assert mixed["tracked"] is True
    assert mixed["pending_review"] is True
    assert "style_unreviewed" not in mixed
    rec_calls2 = [c.args for c in ctx2.doc.setPropertyValue.call_args_list if c.args[0] == "RecordChanges"]
    assert rec_calls2 == [("RecordChanges", True), ("RecordChanges", False)]


def test_style_format_text_warns_when_font_not_installed():
    cursor = _noncollapsed_cursor()
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.styles._installed_font_names", return_value={"liberation sans"}):
        res = StyleFormatText().execute(_font_ctx(), properties={"CharFontName": "NoSuchFontXYZ"})
        res_asian = StyleFormatText().execute(_font_ctx(), properties={"CharFontNameAsian": "NoSuchAsianXYZ"})
    assert res["status"] == "ok"
    assert "NoSuchFontXYZ" in res["warning"]
    assert res_asian["status"] == "ok"
    assert "NoSuchAsianXYZ" in res_asian["warning"]


def test_style_format_text_tab_stops_use_typed_sequence():
    cursor = _noncollapsed_cursor()
    uno_mod = styles.uno
    had = "createUnoStruct" in uno_mod.__dict__
    previous = uno_mod.__dict__.get("createUnoStruct")
    uno_mod.createUnoStruct = lambda _name: _FakeStruct(Position=0, Alignment="LEFT", DecimalChar=".", FillChar=" ")
    try:
        with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
             patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"), \
             patch.object(styles.uno, "invoke") as invoke, \
             patch.object(styles.uno, "Any") as any_:
            res = StyleFormatText().execute(_font_ctx(), properties={"ParaTabStops": [{"Position": 2000}]})
        assert res["status"] == "ok"
        any_.assert_called_once()
        assert invoke.call_args.args[1] == "setPropertyValues"
        cursor.setPropertyValues.assert_not_called()
    finally:
        if had:
            uno_mod.createUnoStruct = previous
        else:
            uno_mod.__dict__.pop("createUnoStruct", None)


def test_style_format_text_rejected_value_names_the_properties():
    cursor = _noncollapsed_cursor()
    cursor.setPropertyValues.side_effect = Exception("bad value")
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"):
        res = StyleFormatText().execute(_font_ctx(), properties={"CharWeight": "bold"})
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "Nothing was changed" in res["message"]
    assert "CharWeight" in res["message"]


def test_style_format_text_reset_fallback_partial_clear():
    from plugin.doc.compound_undo import UndoOutcome

    cursor = _noncollapsed_cursor()
    cursor.setPropertiesToDefault.side_effect = Exception("no XMultiPropertyStates")
    cursor.setPropertyToDefault.side_effect = [None, Exception("cannot reset")]

    def run_bracket(doc, title, mutate, **_kw):
        mutate()
        return UndoOutcome()

    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.styles.commit_or_rollback", side_effect=run_bracket):
        res = StyleFormatText().execute(_font_ctx(), reset=["CharFontName", "ParaAdjust"])
    assert res["status"] == "ok"
    assert res["reset"] == ["CharFontName"]
    assert res["not_reset"] == ["ParaAdjust"]
    assert "ParaAdjust" in res["warning"]


def test_style_format_text_reset_skips_direct_value_leftovers():
    from plugin.doc.compound_undo import UndoOutcome

    cursor = _noncollapsed_cursor()
    direct_state = MagicMock()
    direct_state.value = "DIRECT_VALUE"
    cursor.getPropertyState.return_value = direct_state

    def run_bracket(doc, title, mutate, **_kw):
        mutate()
        return UndoOutcome()

    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.styles.commit_or_rollback", side_effect=run_bracket):
        res = StyleFormatText().execute(_font_ctx(), reset=["ParaStyleName"])
    assert res["status"] == "ok"
    assert res["applied"] is False
    assert res["reset"] == []
    assert res["not_reset"] == ["ParaStyleName"]
    assert "ParaStyleName" in res["warning"]


def test_style_format_text_warns_for_non_para_prefix_paragraph_props():
    cursor = _noncollapsed_cursor()
    ctx = _style_ctx()
    rec_state = [False]
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"):
        res = StyleFormatText().execute(ctx, properties={"BreakType": 4})
    assert res["status"] == "ok"
    assert res["tracked"] is False
    assert res["style_unreviewed"] is True
    assert "BreakType" in res["warning"]


def test_apply_style_character_records_in_review_mode_and_skips_collapsed():
    cursor = _noncollapsed_cursor()
    ctx = _style_ctx()
    rec_state = [False]
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"):
        res = ApplyStyle().execute(ctx, style="Source Text", family="CharacterStyles")
    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert "style_unreviewed" not in res
    assert res["pending_review"] is True
    rec_calls = [c.args for c in ctx.doc.setPropertyValue.call_args_list if c.args[0] == "RecordChanges"]
    assert rec_calls == [("RecordChanges", True), ("RecordChanges", False)]

    collapsed = MagicMock()
    collapsed.isCollapsed.return_value = True
    ctx_collapsed = _style_ctx()
    rec_collapsed = [False]
    ctx_collapsed.doc.getPropertyValue.side_effect = lambda name: rec_collapsed[0] if name == "RecordChanges" else None
    ctx_collapsed.doc.setPropertyValue.side_effect = lambda name, val: rec_collapsed.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=collapsed), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"):
        res_collapsed = ApplyStyle().execute(ctx_collapsed, style="Source Text", family="CharacterStyles")
    assert res_collapsed["status"] == "ok"
    assert "tracked" not in res_collapsed
    assert res_collapsed["style_unreviewed"] is True


def test_apply_style_undo_unavailable_names_the_style():
    from plugin.doc.compound_undo import UndoUnavailable

    ctx = _style_ctx()
    ctx.doc.getPropertyValue.return_value = False
    ranges = [MagicMock(), MagicMock()]
    with patch("plugin.writer.search.find_literal_ranges", return_value=(ranges, MatchMode(True, False))), \
         patch("plugin.writer.search.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.styles.commit_or_rollback", side_effect=UndoUnavailable("no undo")):
        res = ApplyStyle().execute(ctx, style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    assert res["message"].startswith("Cannot apply style 'Heading 1'")


def test_capture_direct_char_overrides_skips_run_only_names_without_failure():
    from types import SimpleNamespace
    from plugin.writer.styles import _capture_direct_char_overrides

    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: (
        "Text" if name == "TextPortionType" else 150.0 if name == "CharWeight" else "Emphasis"
    )
    info = SimpleNamespace(
        getProperties=lambda: [
            SimpleNamespace(Name="CharWeight", Attributes=0),
            SimpleNamespace(Name="CharStyleName", Attributes=0),
        ]
    )
    portion.getPropertySetInfo.return_value = info

    style = MagicMock()
    style.getPropertySetInfo.return_value = SimpleNamespace(
        hasPropertyByName=lambda name: name == "CharWeight"
    )
    style.getPropertyValue.side_effect = lambda name: 100.0 if name == "CharWeight" else RuntimeError("missing")

    para = MagicMock()
    para.supportsService.side_effect = lambda name: name == "com.sun.star.text.Paragraph"
    para.getPropertyValue.return_value = "Standard"

    def _enum(items):
        it = iter(items)
        sentinel = object()
        nxt = [next(it, sentinel)]
        return SimpleNamespace(
            hasMoreElements=lambda: nxt[0] is not sentinel,
            nextElement=lambda: (nxt[0], nxt.__setitem__(0, next(it, sentinel)))[0],
        )

    para.createEnumeration.side_effect = lambda: _enum([portion])

    doc = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value.getByName.return_value = style
    cursor = MagicMock()
    cursor.createEnumeration.side_effect = lambda: _enum([para])

    overrides, failures, _notes = _capture_direct_char_overrides(doc, cursor, {})
    assert failures == 0
    assert len(overrides) == 1
    assert overrides[0][1] == {"CharWeight": 150.0}

    # A style read that raises on a property the style *does* have still counts as a failure.
    style.getPropertyValue.side_effect = RuntimeError("unreadable")
    overrides2, failures2, _notes2 = _capture_direct_char_overrides(doc, cursor, {})
    assert failures2 == 1
    assert overrides2 == []


def test_apply_style_merge_reports_tracked_unreviewed_and_distinct_warnings():
    merged = ApplyStyle._merge_reports([
        {"tracked": False, "warning": "First warning."},
        {"tracked": True, "style_unreviewed": True, "warning": "Second warning."},
        {"tracked": False, "warning": "First warning."},
    ])
    assert merged["tracked"] is True
    assert merged["style_unreviewed"] is True
    assert merged["warning"] == "First warning. Second warning."


def test_apply_style_recording_passes_paragraph_author():
    ctx = _style_ctx()
    rec = [True]
    ctx.doc.getPropertyValue.side_effect = lambda name: rec[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = (
        lambda name, val: rec.__setitem__(0, val) if name == "RecordChanges" else None
    )
    cursor = MagicMock()

    def fake_apply(_doc, _cur, _style, _clear_direct, *, author=None):
        assert author == "Alice Smith"
        return {"direct_formatting": "preserved", "clear_direct": "none", "tracked": True}

    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.styles.paragraph_redline_author", return_value="Alice Smith"), \
         patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char", side_effect=fake_apply):
        res = ApplyStyle().execute(ctx, style="Heading 1", target="selection")

    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert rec[0] is True


def test_record_paragraph_formats_failure_and_disposal():
    from plugin.framework.errors import DocumentDisposedError

    def _empty_enum():
        e = MagicMock()
        e.hasMoreElements.return_value = False
        return e

    def _make_ctx_and_para(make_redline_exc):
        ctx = _style_ctx()
        rec = [True]
        ctx.doc.getPropertyValue.side_effect = lambda name: rec[0] if name == "RecordChanges" else None
        ctx.doc.setPropertyValue.side_effect = (
            lambda name, val: rec.__setitem__(0, val) if name == "RecordChanges" else None
        )
        para = MagicMock()
        para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
        para.getPropertyValue.side_effect = lambda name: "Standard" if name == "ParaStyleName" else None
        para.createEnumeration.side_effect = _empty_enum

        def _para_enum():
            e = MagicMock()
            e.hasMoreElements.side_effect = [True, False]
            e.nextElement.return_value = para
            return e

        cursor = MagicMock()
        cursor.getText.return_value.createTextCursorByRange.return_value = cursor
        cursor.createEnumeration.side_effect = _para_enum

        redline_cursor = MagicMock()
        redline_cursor.isCollapsed.return_value = False
        redline_cursor.makeRedline.side_effect = make_redline_exc
        return ctx, cursor, redline_cursor

    ctx_fail, cursor_fail, redline_fail = _make_ctx_and_para(RuntimeError("refused"))
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor_fail), \
         patch("plugin.writer.styles.paragraph_redline_author", return_value="Alice Smith"), \
         patch("plugin.writer.styles.cursor_spanning_range", return_value=redline_fail):
        res = ApplyStyle().execute(ctx_fail, style="Heading 1", target="selection", clear_direct="none")
    assert res["status"] == "ok"
    assert res["tracked"] is False
    assert res["style_unreviewed"] is True
    assert "without a tracked change" in res["warning"]

    ctx_disp, cursor_disp, redline_disp = _make_ctx_and_para(DisposedException("disposed"))
    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor_disp), \
         patch("plugin.writer.styles.paragraph_redline_author", return_value="Alice Smith"), \
         patch("plugin.writer.styles.cursor_spanning_range", return_value=redline_disp):
        with pytest.raises(DocumentDisposedError):
            ApplyStyle().execute(ctx_disp, style="Heading 1", target="selection", clear_direct="none")


def test_paragraph_revert_states_incomplete_walk_and_enum_error():
    from plugin.writer import styles as fmt

    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getCellNames.side_effect = RuntimeError("table cell read failed")
    doc_enum = MagicMock()
    doc_enum.hasMoreElements.side_effect = [True, False]
    doc_enum.nextElement.return_value = table
    cursor = MagicMock()
    cursor.getText.return_value.createTextCursorByRange.return_value = cursor
    cursor.createEnumeration.side_effect = [MagicMock(hasMoreElements=MagicMock(return_value=False)), doc_enum]

    doc, _para_styles, _style = _make_style_doc()
    rep = fmt.apply_paragraph_style_preserving_direct_char(
        doc, cursor, "Heading 1", clear_direct="none", author="Alice Smith"
    )
    assert rep["tracked"] is False
    assert rep["style_unreviewed"] is True
    assert "without a tracked change" in rep["warning"]

    bad_cursor = MagicMock()
    bad_cursor.createEnumeration.side_effect = RuntimeError("enum failed")
    with pytest.raises(RuntimeError, match="enum failed"):
        fmt._paragraph_revert_states(bad_cursor, "Heading 1")


def test_apply_style_review_mode_passes_author_on_non_recording_doc():
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.side_effect = lambda name: False if name == "RecordChanges" else None
    cursor = MagicMock()
    seen_authors: list[str | None] = []

    def fake_apply(_doc, _cur, _style, _clear_direct, *, author=None):
        seen_authors.append(author)
        return {"direct_formatting": "preserved", "clear_direct": "none", "tracked": True}

    with patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"), \
         patch("plugin.writer.styles.paragraph_redline_author", return_value="WriterAgent"), \
         patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char", side_effect=fake_apply):
        res = ApplyStyle().execute(ctx, style="Heading 1", target="selection")

    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert seen_authors == ["WriterAgent"]


def _fake_portion(kind: str, *, text: str = "", is_start: bool = True, ident: str = "1") -> MagicMock:
    p = MagicMock()
    if kind == "Text":
        p.getPropertyValue.side_effect = lambda n: "Text" if n == "TextPortionType" else None
        p.getString.return_value = text
    else:
        props = {
            "TextPortionType": "Redline",
            "RedlineType": kind,
            "IsStart": is_start,
            "RedlineIdentifier": ident,
        }
        p.getPropertyValue.side_effect = lambda n: props.get(n)
    return p


@pytest.mark.parametrize(
    ("portions", "expected"),
    [
        # Whole-paragraph Format before ParagraphFormat -> True
        (
            [
                _fake_portion("Format", is_start=True, ident="1"),
                _fake_portion("ParagraphFormat", is_start=True, ident="2"),
                _fake_portion("Text", text="hello"),
                _fake_portion("ParagraphFormat", is_start=False, ident="2"),
                _fake_portion("Format", is_start=False, ident="1"),
            ],
            True,
        ),
        # One Format redline per run, the first before ParagraphFormat, together covering
        # the paragraph (a paragraph style then a whole-paragraph CharPosture) -> True
        (
            [
                _fake_portion("Format", is_start=True, ident="1"),
                _fake_portion("ParagraphFormat", is_start=True, ident="2"),
                _fake_portion("Text", text="Alpha one "),
                _fake_portion("Format", is_start=False, ident="1"),
                _fake_portion("Format", is_start=True, ident="3"),
                _fake_portion("Text", text="bold"),
                _fake_portion("Format", is_start=False, ident="3"),
                _fake_portion("Format", is_start=True, ident="4"),
                _fake_portion("Text", text=" word here."),
                _fake_portion("Format", is_start=False, ident="4"),
                _fake_portion("ParagraphFormat", is_start=False, ident="2"),
            ],
            True,
        ),
        # ParagraphFormat first -> False
        (
            [
                _fake_portion("ParagraphFormat", is_start=True, ident="1"),
                _fake_portion("Format", is_start=True, ident="2"),
                _fake_portion("Text", text="hello"),
                _fake_portion("Format", is_start=False, ident="2"),
                _fake_portion("ParagraphFormat", is_start=False, ident="1"),
            ],
            False,
        ),
        # Partial Format (ends before text finishes) -> False
        (
            [
                _fake_portion("Format", is_start=True, ident="1"),
                _fake_portion("ParagraphFormat", is_start=True, ident="2"),
                _fake_portion("Text", text="hel"),
                _fake_portion("Format", is_start=False, ident="1"),
                _fake_portion("Text", text="lo"),
                _fake_portion("ParagraphFormat", is_start=False, ident="2"),
            ],
            False,
        ),
        # Second Format starts mid-paragraph and ends at end -> False
        (
            [
                _fake_portion("ParagraphFormat", is_start=True, ident="2"),
                _fake_portion("Text", text="hel"),
                _fake_portion("Format", is_start=True, ident="3"),
                _fake_portion("Text", text="lo"),
                _fake_portion("Format", is_start=False, ident="3"),
                _fake_portion("ParagraphFormat", is_start=False, ident="2"),
            ],
            False,
        ),
        # No ParagraphFormat -> False
        (
            [
                _fake_portion("Format", is_start=True, ident="1"),
                _fake_portion("Text", text="hello"),
                _fake_portion("Format", is_start=False, ident="1"),
            ],
            False,
        ),
    ],
)
def test_format_reject_drops_paragraph_restore(portions: list[MagicMock], expected: bool):
    from plugin.writer.styles import _format_reject_drops_paragraph_restore

    para = MagicMock()
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True] * len(portions) + [False]
    enum.nextElement.side_effect = portions
    para.createEnumeration.return_value = enum
    assert _format_reject_drops_paragraph_restore(para) is expected


def test_apply_to_cursors_rollback_failure_returns_owner_dict():
    from plugin.doc.compound_undo import RollbackFailedError, UndoOutcome
    from plugin.framework.errors import format_error_payload
    from plugin.writer.styles import apply_to_cursors

    ctx = _style_ctx()
    rb = RollbackFailedError("undo failed", ValueError("x"))
    rb_outcome = UndoOutcome(error=format_error_payload(rb), rollback_failure=rb)
    with patch("plugin.writer.styles.commit_or_rollback", return_value=rb_outcome):
        reports, err = apply_to_cursors(ctx, MagicMock(), [MagicMock()], lambda _c: None, "style 'Heading 1'")

    assert reports == []
    assert err is not None
    assert err["code"] == "ROLLBACK_FAILED"
    assert "Nothing was changed" not in err["message"]
    assert "undo failed" in err["message"]


def test_apply_to_cursors_deferred_outcome_does_not_claim_nothing_changed():
    from plugin.doc.compound_undo import UndoOutcome
    from plugin.writer.styles import apply_to_cursors

    ctx = _style_ctx()
    deferred_outcome = UndoOutcome(mutate_error=ValueError("x"), deferred=True)
    with patch("plugin.writer.styles.commit_or_rollback", return_value=deferred_outcome):
        reports, err = apply_to_cursors(ctx, MagicMock(), [MagicMock()], lambda _c: None, "style 'Heading 1'")

    assert reports == []
    assert err is not None
    assert err["code"] == "INVALID_PARAM"
    assert "Nothing was changed" not in err["message"]
    assert "x" in err["message"]


def test_coerce_uno_field_builds_enum_and_char_from_strings():
    class _FakeEnum:
        def __init__(self, type_name: str, value: str) -> None:
            if value not in {"LEFT", "CENTER", "RIGHT"}:
                raise ValueError(f"unknown enum member: {value}")
            self.typeName = type_name
            self.value = value

    class _FakeChar:
        def __init__(self, value: str) -> None:
            self.value = value

    class _Struct:
        Alignment = _FakeEnum("com.sun.star.style.TabAlign", "LEFT")
        FillChar = _FakeChar(" ")

    struct = _Struct()
    with patch.object(styles.uno, "Enum", _FakeEnum), patch.object(styles.uno, "Char", _FakeChar):
        aligned = styles._coerce_uno_field(struct, "Alignment", " right ")
        assert isinstance(aligned, _FakeEnum)
        assert aligned.typeName == "com.sun.star.style.TabAlign"
        assert aligned.value == "RIGHT"

        fill = styles._coerce_uno_field(struct, "FillChar", "..")
        assert isinstance(fill, _FakeChar)
        assert fill.value == "."

        assert styles._coerce_uno_field(struct, "Alignment", "SIDEWAYS") == "SIDEWAYS"


def test_paragraph_revert_states_skips_void_values_and_names_unrestorable():
    from types import SimpleNamespace
    from typing import Any

    info_names = (
        "ParaStyleName",
        "NumberingStyleName",
        "ListLabelString",
        "NumberingRules",
        "ParaLeftMargin",
        "ParaRegisterModeActive",
        "DropCapCharStyleName",
        "ParRsid",
        "TopBorderComplexColor",
        "CharFontName",
    )

    def _make_para(values: dict[str, Any], direct_names: set[str]):
        def _empty_enum():
            e = MagicMock()
            e.hasMoreElements.return_value = False
            return e

        def _get_val(name: str):
            if name not in info_names:
                raise KeyError(f"Unknown property: {name}")
            return values.get(name)

        def _get_states(names: tuple[str, ...]):
            return [
                SimpleNamespace(value="DIRECT_VALUE" if n in direct_names else "DEFAULT_VALUE")
                for n in names
            ]

        para = MagicMock()
        para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
        para.getPropertySetInfo.return_value.getProperties.return_value = [
            SimpleNamespace(Name=n, Attributes=0) for n in info_names
        ]
        para.getPropertyValue.side_effect = _get_val
        para.getPropertyStates.side_effect = _get_states
        para.createEnumeration.side_effect = _empty_enum
        return para

    para1 = _make_para(
        {
            "ParaStyleName": "Standard",
            "NumberingStyleName": "",
            "ListLabelString": "",
            "ParaLeftMargin": None,
            "ParaRegisterModeActive": True,
            "DropCapCharStyleName": "Emphasis",
            "ParRsid": 5,
            "TopBorderComplexColor": None,
        },
        {"ParaLeftMargin", "ParaRegisterModeActive", "DropCapCharStyleName", "ParRsid", "TopBorderComplexColor"},
    )
    cursor1 = MagicMock()
    enum1 = MagicMock()
    enum1.hasMoreElements.side_effect = [True, False]
    enum1.nextElement.return_value = para1
    cursor1.createEnumeration.return_value = enum1

    with patch("plugin.writer.styles.cursor_spanning_range", return_value=MagicMock()), \
         patch("plugin.writer.styles.create_property_value", side_effect=lambda n, v: SimpleNamespace(Name=n, Value=v)):
        states, incomplete = styles._paragraph_revert_states(cursor1, "Heading 1")

    assert incomplete is False
    assert len(states) == 1
    captured_names = [p.Name for p in states[0].properties]
    assert captured_names == ["ParaStyleName", "ParaRegisterModeActive"]
    assert states[0].unrestorable == ("DropCapCharStyleName",)

    para2 = _make_para(
        {
            "ParaStyleName": "Standard",
            "NumberingStyleName": "",
            "ListLabelString": "",
            "ParRsid": 5,
        },
        {"ParRsid"},
    )
    cursor2 = MagicMock()
    enum2 = MagicMock()
    enum2.hasMoreElements.side_effect = [True, False]
    enum2.nextElement.return_value = para2
    cursor2.createEnumeration.return_value = enum2

    with patch("plugin.writer.styles.cursor_spanning_range", return_value=MagicMock()):
        states2, incomplete2 = styles._paragraph_revert_states(cursor2, "Standard")

    assert incomplete2 is False
    assert states2 == []


def test_flag_stacked_format_redlines_skips_walk_without_paragraph_format():
    from plugin.writer import styles as fmt

    rl = MagicMock()
    rl.getPropertyValue.side_effect = lambda name: "Format" if name == "RedlineType" else None
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = rl
    redlines = MagicMock()
    redlines.getCount.return_value = 1
    redlines.createEnumeration.return_value = enum
    doc = MagicMock()
    doc.getRedlines.return_value = redlines

    cursor = MagicMock()
    res: dict[str, object] = {"status": "ok"}
    fmt._flag_stacked_format_redlines(res, doc, [cursor])

    cursor.getText.assert_not_called()
    assert res == {"status": "ok"}


def test_flag_stacked_format_redlines_holds_redlines_until_scan_ends():
    from plugin.writer import styles as fmt

    released: list[bool] = []
    seen_released_during_scan: list[bool] = []

    class _TrackedRL:
        def __del__(self):
            released.append(True)

        def getPropertyValue(self, name):
            return "Format" if name == "RedlineType" else None

    class _CheckingRL:
        def getPropertyValue(self, name):
            if name == "RedlineType":
                seen_released_during_scan.append(bool(released))
                return "Format"
            return None

    class _Enum:
        def __init__(self):
            self._step = 0

        def hasMoreElements(self):
            return self._step < 2

        def nextElement(self):
            self._step += 1
            return _TrackedRL() if self._step == 1 else _CheckingRL()

    class _Redlines:
        def getCount(self):
            return 2

        def createEnumeration(self):
            return _Enum()

    doc = MagicMock()
    doc.getRedlines.return_value = _Redlines()
    res: dict[str, object] = {"status": "ok"}
    fmt._flag_stacked_format_redlines(res, doc, [MagicMock()])

    assert seen_released_during_scan == [False]
    assert released == [True]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"properties": {"CharWeight": 150}},
        {"reset": ["CharWeight"]},
    ],
)
def test_style_format_text_caret_is_not_tracked(kwargs):
    cursor = _noncollapsed_cursor()
    cursor.isCollapsed.return_value = True
    cursor.getPropertyValue.return_value = 100
    rec_state = [False]
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = (
        lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    )
    with (
        patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor),
        patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"),
    ):
        res = StyleFormatText().execute(ctx, target="beginning", **kwargs)
    assert res["status"] == "ok"
    assert res["tracked"] is False
    assert "pending_review" not in res
    assert res["style_unreviewed"] is True
    if "reset" in kwargs:
        cursor.setPropertyValues.assert_not_called()


def test_style_format_text_mixed_caret_flags_untracked_char_property():
    cursor = _noncollapsed_cursor()
    cursor.isCollapsed.return_value = True
    cursor.getPropertyValue.return_value = 100
    para = MagicMock()
    para.getPropertyValue.return_value = 0
    para.getPropertyState.return_value = MagicMock(value="DEFAULT_VALUE")
    rec_state = [False]
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = (
        lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    )
    with (
        patch("plugin.writer.styles.resolve_target_cursor", return_value=cursor),
        patch("plugin.writer.styles._expand_to_full_paragraphs", return_value=cursor),
        patch(
            "plugin.writer.styles._paragraph_revert_states",
            return_value=([MagicMock(recorded=True, numbered=False)], False),
        ),
        patch("plugin.writer.styles._record_paragraph_formats", return_value=(1, False, [])),
        patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="record"),
    ):
        res = StyleFormatText().execute(
            ctx, target="beginning", properties={"CharWeight": 150, "ParaAdjust": "center"}
        )
    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert res["pending_review"] is True
    assert res["style_unreviewed"] is True
    assert "CharWeight" in res["warning"]


def test_target_cursors_splits_locked_ranges_and_refuses_when_all_locked(monkeypatch, mock_ctx):
    from plugin.writer.html_import import EditLock

    r1, r2, c1 = MagicMock(), MagicMock(), MagicMock()
    lock = EditLock("PROTECTED_SECTION", "Locked", "locked msg")
    monkeypatch.setattr(
        styles.search_mod,
        "find_literal_ranges",
        lambda *_a, **_kw: ([r1, r2], MatchMode(True, False)),
    )
    monkeypatch.setattr(styles, "cursor_spanning_range", lambda _r: c1)
    monkeypatch.setattr(styles, "edit_lock", lambda _doc, rng: lock if rng is r2 else None)

    cursors, err, mode, skipped, locks = styles.target_cursors(
        mock_ctx, {"target": "search", "old_content": "x", "all_matches": True}
    )
    assert cursors == [c1]
    assert err is None
    assert skipped == 0
    assert len(locks) == 1
    assert locks[0] == lock
    assert mode == MatchMode(True, False)

    monkeypatch.setattr(styles, "edit_lock", lambda _doc, _rng: lock)
    cursors_all, err_all, mode_all, skipped_all, locks_all = styles.target_cursors(
        mock_ctx, {"target": "search", "old_content": "x", "all_matches": True}
    )
    assert cursors_all == []
    assert locks_all == []
    assert skipped_all == 0
    assert mode_all == MatchMode(True, False)
    assert err_all == {
        "status": "error",
        "code": "PROTECTED_SECTION",
        "message": "locked msg",
        "applied": False,
        "matched": True,
        "matched_case_sensitive": True,
        "matched_folded": False,
    }


def test_apply_paragraph_style_writes_with_recording_off():
    from plugin.writer.styles import apply_paragraph_style_preserving_direct_char

    doc, _para_styles, _style = _make_style_doc()
    rec = [True]
    doc.getPropertyValue.side_effect = lambda name: rec[0] if name == "RecordChanges" else None
    doc.setPropertyValue.side_effect = (
        lambda name, val: rec.__setitem__(0, val) if name == "RecordChanges" else None
    )
    cursor = MagicMock()
    seen_recording: list[bool] = []
    cursor.setPropertyValue.side_effect = (
        lambda name, _val: seen_recording.append(rec[0]) if name == "ParaStyleName" else None
    )

    with (
        patch("plugin.writer.styles._expand_to_full_paragraphs", return_value=cursor),
        patch("plugin.writer.styles._capture_direct_char_overrides", return_value=([], 0, [])),
    ):
        apply_paragraph_style_preserving_direct_char(doc, cursor, "Heading 1")

    assert seen_recording == [False]
    assert rec[0] is True
