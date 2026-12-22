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
"""Tests for plugin.writer.paragraph_style_apply."""

from unittest.mock import MagicMock, patch

import pytest

from plugin.tests.testing_utils import DisposedException
from plugin.writer import paragraph_style_apply

def test_summarize_char_overrides_is_json_safe_and_first_portion_wins():
    from plugin.writer import paragraph_style_apply as fmt

    posture = type("FontSlant", (), {"__module__": "uno", "value": "ITALIC"})()

    overrides = [
        (object(), {"CharFontName": "Times New Roman", "CharHeight": 12.0, "CharLocale": object(), "CharPosture": posture}),
        (object(), {"CharFontName": "Courier"}),
    ]
    summary = fmt._summarize_char_overrides(overrides)

    assert summary == {"CharFontName": "Times New Roman", "CharHeight": 12.0, "CharPosture": 2}
    assert "CharLocale" not in summary  # UNO struct -> not serialisable, left out


def test_summarize_char_overrides_reports_asian_complex():
    """style_props clears Asian/Complex font slots; the report must say so (honest, not silent)."""
    from plugin.writer import paragraph_style_apply as fmt

    overrides = [(object(), {
        "CharFontName": "Times New Roman",
        "CharFontNameAsian": "SimSun",
        "CharFontNameComplex": "Tahoma",
        "CharHeight": 12.0,
        "CharHeightAsian": 10.5,
        "CharHeightComplex": 11.0,
    })]
    summary = fmt._summarize_char_overrides(overrides)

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


def _batch_reads(portion):
    """Answer getPropertyValues from the portion's getPropertyValue side effect, as LibreOffice does."""
    read_one = portion.getPropertyValue.side_effect
    portion.getPropertyValues.side_effect = lambda names: tuple(read_one(name) for name in names)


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
    from plugin.writer import paragraph_style_apply as fmt

    doc, para_styles, style = _make_style_doc(style_default="DefaultVal")
    prop_set_info = _make_prop_info("CharWeight")

    portion1 = MagicMock()
    portion1.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else "CustomVal"
    _batch_reads(portion1)
    portion1.getPropertySetInfo.return_value = prop_set_info

    portion2 = MagicMock()
    portion2.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else "CustomVal2"
    _batch_reads(portion2)
    portion2.getPropertySetInfo.return_value = MagicMock()

    para1 = _make_para([portion1, portion2])

    portion3 = MagicMock()
    portion3.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else "CustomVal3"
    _batch_reads(portion3)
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
    from plugin.writer import paragraph_style_apply as fmt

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
    _batch_reads(portion)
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
    _batch_reads(portion_disp)
    portion_disp.getPropertySetInfo.return_value = info

    with pytest.raises(DocumentDisposedError):
        fmt.apply_paragraph_style_preserving_direct_char(doc, _make_style_cursor([_make_para([portion_disp])]), "Heading 1")


def test_apply_paragraph_style_restore_failure_is_not_capture_incomplete():
    from unittest.mock import MagicMock
    from plugin.writer import paragraph_style_apply as fmt

    doc, _para_styles, _style = _make_style_doc()
    info = _make_prop_info("CharWeight")

    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else (150 if name == "CharWeight" else None)
    _batch_reads(portion)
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
    from plugin.writer import paragraph_style_apply as fmt

    doc, _para_styles, _style = _make_style_doc()

    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else 150
    _batch_reads(portion)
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
    from plugin.writer import paragraph_style_apply as fmt

    doc, _para_styles, _style = _make_style_doc()

    # Para 1: getPropertyValue("ParaStyleName") raises RuntimeError
    para1 = MagicMock()
    para1.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
    para1.getPropertyValue.side_effect = RuntimeError("failed to read style")

    # Para 2: normal paragraph with 1 portion having CharWeight=150 override
    info = _make_prop_info("CharWeight")
    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else (150 if name == "CharWeight" else None)
    _batch_reads(portion)
    portion.getPropertySetInfo.return_value = info

    para2 = _make_para([portion])

    overrides, failures, notes = fmt._capture_direct_char_overrides(doc, _make_style_cursor([para1, para2]), {})
    assert len(overrides) == 1
    assert failures == 1
    assert notes == []
    assert overrides[0][1] == {"CharWeight": 150}


def test_capture_direct_char_overrides_descends_into_table_cells():
    from unittest.mock import MagicMock
    from plugin.writer import paragraph_style_apply as fmt

    doc, _para_styles, _style = _make_style_doc()
    info = _make_prop_info("CharWeight")
    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else (150 if name == "CharWeight" else None)
    _batch_reads(portion)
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


def test_capture_direct_char_overrides_skips_run_only_names_without_failure():
    from types import SimpleNamespace
    from plugin.writer.paragraph_style_apply import _capture_direct_char_overrides

    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: (
        "Text" if name == "TextPortionType" else 150.0 if name == "CharWeight" else "Emphasis"
    )
    _batch_reads(portion)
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


def test_capture_direct_char_overrides_compares_complex_colors_by_value():
    """Fresh XComplexColor proxies with matching values are not overrides; differing ones are kept."""
    def _complex_color(color_type=0, theme=-1, rgb=-1):
        cc = MagicMock()
        cc.getType.return_value = color_type
        cc.getThemeColorType.return_value = theme
        cc.resolveColor.return_value = rgb
        return cc

    complex_names = (
        "CharComplexColor",
        "CharBackgroundComplexColor",
        "CharUnderlineComplexColor",
        "CharOverlineComplexColor",
        "CharBottomBorderComplexColor",
    )
    themed_bg = _complex_color(4, 4, 0x4472C4)
    doc, _para_styles, style = _make_style_doc()
    style.getPropertySetInfo.return_value.hasPropertyByName.return_value = True
    style.getPropertyValue.side_effect = lambda name: (
        None if name == "CharBottomBorderComplexColor"
        else _complex_color() if name.endswith("ComplexColor")
        else (100.0 if name == "CharWeight" else -1)
    )
    info = _make_prop_info(*complex_names, "CharColor", "CharWeight")

    plain = MagicMock()
    plain.getPropertyValue.side_effect = lambda name: (
        "Text" if name == "TextPortionType"
        else None if name == "CharBottomBorderComplexColor"
        else _complex_color() if name.endswith("ComplexColor")
        else (100.0 if name == "CharWeight" else -1)
    )
    _batch_reads(plain)
    plain.getPropertySetInfo.return_value = info

    bold = MagicMock()
    bold.getPropertyValue.side_effect = lambda name: (
        "Text" if name == "TextPortionType"
        else None if name == "CharBottomBorderComplexColor"
        else themed_bg if name == "CharBackgroundComplexColor"
        else _complex_color() if name.endswith("ComplexColor")
        else (150.0 if name == "CharWeight" else -1)
    )
    _batch_reads(bold)
    bold.getPropertySetInfo.return_value = info

    overrides, failures, notes = paragraph_style_apply._capture_direct_char_overrides(
        doc, _make_style_cursor([_make_para([plain, bold])]), {}
    )
    assert failures == 0
    assert notes == []
    assert len(overrides) == 1
    assert set(overrides[0][1]) == {"CharWeight", "CharBackgroundComplexColor"}
    assert overrides[0][1]["CharWeight"] == 150.0
    assert overrides[0][1]["CharBackgroundComplexColor"] is themed_bg


def _make_bold_portion():
    portion = MagicMock()
    values = {"TextPortionType": "Text", "CharWeight": 150, "CharHeight": 100, "CharColor": 7}
    portion.getPropertyValue.side_effect = values.__getitem__
    portion.getPropertySetInfo.return_value = _make_prop_info("CharWeight", "CharHeight", "CharColor")
    _batch_reads(portion)
    return portion


def test_capture_direct_char_overrides_reads_each_portion_in_one_batch():
    doc, _para_styles, _style = _make_style_doc()
    portions = [_make_bold_portion(), _make_bold_portion()]

    overrides, failures, notes = paragraph_style_apply._capture_direct_char_overrides(
        doc, _make_style_cursor([_make_para(portions)]), {}
    )

    assert [props for _pc, props in overrides] == [{"CharWeight": 150, "CharColor": 7}] * 2
    assert (failures, notes) == (0, [])
    for portion in portions:
        # PyUNO converts only a tuple to a UNO sequence.
        portion.getPropertyValues.assert_called_once_with(("CharWeight", "CharHeight", "CharColor"))
        portion.getPropertyValue.assert_called_once_with("TextPortionType")


@pytest.mark.parametrize("batch", ["absent", "raises"])
def test_capture_direct_char_overrides_reads_singly_when_the_batch_fails(batch: str):
    doc, _para_styles, _style = _make_style_doc()
    portion = _make_bold_portion()
    if batch == "absent":
        del portion.getPropertyValues
    else:
        portion.getPropertyValues.side_effect = RuntimeError("batch failed")

    overrides, failures, notes = paragraph_style_apply._capture_direct_char_overrides(
        doc, _make_style_cursor([_make_para([portion])]), {}
    )

    assert [props for _pc, props in overrides] == [{"CharWeight": 150, "CharColor": 7}]
    # The failed batch itself is not a lost read.
    assert (failures, notes) == (0, [])


def test_paragraph_revert_states_incomplete_walk_and_enum_error():
    from plugin.writer import paragraph_style_apply as fmt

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
        fmt.paragraph_revert_states(bad_cursor, "Heading 1")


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
    from plugin.writer.paragraph_style_apply import _format_reject_drops_paragraph_restore

    para = MagicMock()
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True] * len(portions) + [False]
    enum.nextElement.side_effect = portions
    para.createEnumeration.return_value = enum
    assert _format_reject_drops_paragraph_restore(para) is expected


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

    with patch("plugin.writer.paragraph_style_apply.cursor_spanning_range", return_value=MagicMock()), \
         patch("plugin.writer.paragraph_style_apply.create_property_value", side_effect=lambda n, v: SimpleNamespace(Name=n, Value=v)):
        states, incomplete = paragraph_style_apply.paragraph_revert_states(cursor1, "Heading 1")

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

    with patch("plugin.writer.paragraph_style_apply.cursor_spanning_range", return_value=MagicMock()):
        states2, incomplete2 = paragraph_style_apply.paragraph_revert_states(cursor2, "Standard")

    assert incomplete2 is False
    assert states2 == []


def test_flag_stacked_format_redlines_skips_walk_without_paragraph_format():
    from plugin.writer import paragraph_style_apply as fmt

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
    fmt.flag_stacked_format_redlines(res, doc, [cursor])

    cursor.getText.assert_not_called()
    assert res == {"status": "ok"}


def test_flag_stacked_format_redlines_holds_redlines_until_scan_ends():
    from plugin.writer import paragraph_style_apply as fmt
    from tests.writer.doc_builders import streaming_redlines_probe

    redlines, released, seen_released_during_scan = streaming_redlines_probe()
    doc = MagicMock()
    doc.getRedlines.return_value = redlines
    res: dict[str, object] = {"status": "ok"}
    fmt.flag_stacked_format_redlines(res, doc, [MagicMock()])

    assert seen_released_during_scan == [False]
    assert released == [True]
