# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write identity suite for Writer ``get_content`` -> ``apply_content``.

One ``@native_test`` per operation (``full``, ``search``, ``edit3``, ``range``, ``plain``,
``paragraph``, ``list``, ``span``, ``header``, ``footer``) and per Track-Changes-on
``record_*`` variant runs every fixture case (plus the redlined DOCX corpus for
``paragraph`` and ``span``) and reports all failures together. The ``record_*`` variants
check text, paragraph style, list label and comments after Accept All and Reject All on
ODT-reloaded copies, after Reject All in the same session after an ODT save, and after
Reject All on a never-saved fresh copy.
Those matrix tests run only when ``WRITERAGENT_ROUNDTRIP_FULL=1`` (``nightly-uno.yml``,
``make test-roundtrip``, or the PR CI ``roundtrip_full`` input). Default CI keeps the
setup-error test and the narrow extra guards below.
Known master gaps carry ``Xfail`` marks in ``XFAILS`` keyed by ``(fixture, op)``
(and in ``REJECT_XFAILS``, ``SESSION_REJECT_XFAILS`` and ``UNSAVED_REJECT_XFAILS`` for
``record_*`` ``Reject All`` failures). Each mark names
the failure and carries a ``match`` substring its message must contain: a matching
failure prints ``XFAIL``, a failure that lacks the substring reports ``WRONG-XFAIL``,
and an unexpected pass fails so fixed rows are removed promptly.
The Accept side of a whole-paragraph op allows one leftover empty body paragraph per
write-back, directly after the written block (``plain``, ``span``, ``header`` and
``footer`` allow none), so every remaining ``record_*`` row names one open failure.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import os
import tempfile
import unittest
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.awt.FontSlant import ITALIC
from com.sun.star.style.BreakType import COLUMN_BEFORE, PAGE_AFTER, PAGE_BEFORE
from com.sun.star.style.TabAlign import LEFT as TAB_LEFT, RIGHT as TAB_RIGHT
from com.sun.star.text.ControlCharacter import LINE_BREAK, PARAGRAPH_BREAK
from com.sun.star.text.PageNumberType import NEXT as PAGE_NEXT
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PAGE, AT_PARAGRAPH
from com.sun.star.uno import RuntimeException
from com.sun.star.util import DateTime

from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, logo_32_path, with_native_doc
from tests.writer.corpus_fixture import (
    CONTRACT,
    LETTER,
    NOTES,
    ROW_CHANGES,
    write_word_bidi,
    write_word_cjk_ruby,
    write_word_content_controls,
    write_word_contract,
    write_word_legal_headings,
    write_word_lists,
    write_word_run_features,
    write_word_sections,
    write_word_shapes,
    write_word_shared_abstract,
)
from tests.writer.doc_builders import (
    add_comment,
    body_elements,
    body_paragraphs,
    insert_named_table,
    reject_all_changes,
    seed_styled_body,
)
from tests.writer.roundtrip import (
    RecordedOutcomeError,
    RecordOp,
    RoundTripOp,
    RoundtripMismatchError,
    _apply_text_edits,
    _check_diff,
    _check_recorded_outcomes,
    _slots_in_accept_baseline,
    _without_leftover_empty_paragraphs,
    assert_roundtrip,
    block_span_for,
    content_str,
    differences,
    outcome_state,
    roundtrip,
    snapshot,
    visible,
)

# Keep newly inserted PageStyle instances referenced so URP release does not race SwXStyle::~SwXStyle.
_KEEP_STYLES: list[Any] = []

_NUM = "Numbering 123"
_LIST_PROPS = {"NumberingStyleName": _NUM}
_PARA_PROPS = (
    "NumberingStyleName",
    "NumberingLevel",
    "ListId",
    "ParaIsNumberingRestart",
    "NumberingStartValue",
    "NumberingIsNumber",
    "ParaAdjust",
)
_MATH_CLSID = "078B7ABA-54FC-457F-8551-6147e776a997"
_ARABIC = 4
_LOWER_LETTER = 1
_ROMAN_LOWER = 3


@dataclass(frozen=True)
class Case:
    """One identity test case: a UNO *build* / *build_ctx* function or a ``.docx`` *write* function."""

    name: str
    build: Callable[[Any], None] | None = None
    build_ctx: Callable[[Any, Any], None] | None = None
    write: Callable[[Path], None] | None = None
    host: str | None = None
    edit_word: tuple[str, str] | None = None
    plain_paragraph: tuple[str, str, str, str] | None = None


# --- Small UNO builders ----------------------------------------------------


def _seed(doc: Any, rows: Sequence[tuple[str, str] | tuple[str, str, dict[str, Any]]]) -> list[Any]:
    seed_styled_body(doc, [(row[0], row[1]) for row in rows])
    paras = body_paragraphs(doc.getText())
    for para, row in zip(paras, rows):
        props = row[2] if len(row) > 2 else {}
        for key in _PARA_PROPS:
            # Set only explicitly provided properties; defaulting NumberingStyleName="" overrides style-level numbering.
            if key in props:
                para.setPropertyValue(key, props[key])
    return paras


def _paragraph_style(doc: Any, name: str, **props: Any) -> Any:
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    if not fam.hasByName(name):
        style = doc.createInstance("com.sun.star.style.ParagraphStyle")
        fam.insertByName(name, style)
        style.setParentStyle("Standard")
    style = fam.getByName(name)
    for key, value in props.items():
        style.setPropertyValue(key, value)
    return style


def _page_style(doc: Any, name: str, **props: Any) -> Any:
    fam = doc.getStyleFamilies().getByName("PageStyles")
    if fam.hasByName(name):
        style = fam.getByName(name)
    else:
        style = doc.createInstance("com.sun.star.style.PageStyle")
        fam.insertByName(name, style)
    _KEEP_STYLES.append(style)
    for key, value in props.items():
        style.setPropertyValue(key, value)
    return style


def _image(doc: Any, where: Any, anchor: Any = AS_CHARACTER, name: str | None = None, **props: Any) -> Any:
    obj = doc.createInstance("com.sun.star.text.TextGraphicObject")
    obj.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    obj.setPropertyValue("AnchorType", anchor)
    obj.setSize(Size(1000, 1000))
    if "AnchorPageNo" in props:
        uno.invoke(obj, "setPropertyValue", ("AnchorPageNo", uno.Any("short", props.pop("AnchorPageNo"))))
    where.getText().insertTextContent(where, obj, False)
    if name:
        obj.setName(name)
    for key, value in props.items():
        obj.setPropertyValue(key, value)
    return obj


def _frame(doc: Any, where: Any, anchor: Any = AT_PARAGRAPH, text: str = "Frame body", name: str | None = None) -> Any:
    obj = doc.createInstance("com.sun.star.text.TextFrame")
    obj.setPropertyValue("AnchorType", anchor)
    obj.setSize(Size(3000, 1000))
    where.getText().insertTextContent(where, obj, False)
    if name:
        obj.setName(name)
    if text:
        obj.getText().setString(text)
    return obj


def _at(para: Any, offset: int | None, length: int = 0) -> Any:
    cur = para.getText().createTextCursorByRange(para.getStart())
    if offset is None:
        cur.gotoEndOfParagraph(False)
    else:
        cur.goRight(offset, False)
    if length:
        cur.goRight(length, True)
    return cur


def _format(doc: Any, para: Any, start: int, length: int, prop: str, value: Any) -> None:
    cursor = doc.getText().createTextCursorByRange(para.getStart())
    cursor.goRight(start, False)
    cursor.goRight(length, True)
    cursor.setPropertyValue(prop, value)


def _set_level(rules: Any, level: int, **overrides: Any) -> None:
    props = list(rules.getByIndex(level))
    seen: set[str] = set()
    for p in props:
        if p.Name in overrides:
            p.Value = overrides[p.Name]
            seen.add(p.Name)
    for key, value in overrides.items():
        if key not in seen:
            props.append(create_property_value(key, value))
    uno.invoke(rules, "replaceByIndex", (level, uno.Any("[]com.sun.star.beans.PropertyValue", tuple(props))))


def _set_columns(obj: Any, count: int, gap: int = 500) -> None:
    cols = obj.getPropertyValue("TextColumns")
    cols.setColumnCount(count)
    seq = list(cols.getColumns())
    for i in range(count - 1):
        seq[i].RightMargin = gap // 2
        seq[i + 1].LeftMargin = gap // 2
    cols.setColumns(tuple(seq))
    obj.setPropertyValue("TextColumns", cols)


def _add_section(doc: Any, name: str, first: Any, last: Any | None = None, **props: Any) -> Any:
    cursor = doc.getText().createTextCursorByRange(first.getStart())
    cursor.gotoRange((last or first).getEnd(), True)
    section = doc.createInstance("com.sun.star.text.TextSection")
    section.setName(name)
    doc.getText().insertTextContent(cursor, section, True)
    for key, value in props.items():
        section.setPropertyValue(key, value)
    return section


def _add_field(doc: Any, where: Any, service: str, master: tuple[str, str, dict[str, Any]] | None = None, **props: Any) -> Any:
    fld = doc.createInstance("com.sun.star.text.textfield." + service)
    if master is not None:
        mservice, mname, mprops = master
        masters = doc.getTextFieldMasters()
        full_name = f"com.sun.star.text.fieldmaster.{mservice}.{mname}"
        if masters.hasByName(full_name):
            m = masters.getByName(full_name)
        else:
            m = doc.createInstance("com.sun.star.text.fieldmaster." + mservice)
            m.setPropertyValue("Name", mname)
        for key, value in mprops.items():
            m.setPropertyValue(key, value)
        fld.attachTextFieldMaster(m)
    short_props = frozenset({"ReferenceFieldSource", "ReferenceFieldPart", "NumberingType", "Offset"})
    for key, value in props.items():
        if key in short_props and isinstance(value, int):
            uno.invoke(fld, "setPropertyValue", (key, uno.Any("short", value)))
        else:
            fld.setPropertyValue(key, value)
    where.getText().insertTextContent(where, fld, False)
    return fld


def _tab_stop(position: int, align: Any = TAB_LEFT, fill: str = " ") -> Any:
    ts = uno.createUnoStruct("com.sun.star.style.TabStop")
    ts.Position = position
    ts.Alignment = align
    ts.FillChar = fill
    ts.DecimalChar = "."
    return ts


def _border_line(width: int = 50, color: int = 0x112233) -> Any:
    line = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    line.OuterLineWidth = width
    line.LineWidth = width
    line.Color = color
    return line


# --- Existing case builders ------------------------------------------------


def _build_body_text(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Body bold here"),
            ("Text body", "Justified", {"ParaAdjust": 2}),
            ("Standard", "Closing"),
        ],
    )
    _format(doc, paras[0], 0, 4, "CharWeight", 150.0)


def _build_whole_paragraph_format(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "All bold and red"), ("Standard", "After")])
    _format(doc, paras[0], 0, len("All bold and red"), "CharWeight", 150.0)
    _format(doc, paras[0], 0, len("All bold and red"), "CharColor", 0xFF0000)


def _build_char_formats(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Italic under red link plain")])
    for start, length, prop, val in (
        (0, 6, "CharPosture", ITALIC),
        (7, 5, "CharUnderline", 1),
        (13, 3, "CharColor", 0xFF0000),
        (17, 4, "HyperLinkURL", "https://example.com/"),
    ):
        _format(doc, paras[0], start, length, prop, val)


def _build_strikethrough(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Struck words here")])
    _format(doc, paras[0], 0, 6, "CharStrikeout", 1)


def _build_superscript(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "E=mc2 here")])
    _format(doc, paras[0], 4, 1, "CharEscapement", 101)
    _format(doc, paras[0], 4, 1, "CharEscapementHeight", 58)


def _build_tab(doc: Any) -> None:
    _seed(doc, [("Standard", "Name\tValue"), ("Standard", "After")])


def _build_headings(doc: Any) -> None:
    _seed(doc, [("Heading 1", "Chapter"), ("Standard", "Body"), ("Heading 2", "Section"), ("Standard", "More")])


def _style_case(style_name: str, **props: Any) -> Callable[[Any], None]:
    def build(doc: Any) -> None:
        _paragraph_style(doc, style_name, **props)
        _seed(doc, [("Standard", "Before"), (style_name, "Styled"), ("Standard", "After")])

    return build


def _build_numbered_style_pn(doc: Any) -> None:
    _paragraph_style(doc, "Numbered Clause", NumberingStyleName=_NUM)
    _seed(
        doc,
        [
            ("Numbered Clause", "Clause A"),
            ("Numbered Clause", "Clause B justified", {"ParaAdjust": 2}),
            ("Numbered Clause", "Clause C"),
        ],
    )


def _build_numbered_style_off(doc: Any) -> None:
    _paragraph_style(doc, "Numbered Clause", NumberingStyleName=_NUM)
    _seed(
        doc,
        [
            ("Numbered Clause", "Clause A"),
            ("Numbered Clause", "No number", {"NumberingStyleName": ""}),
            ("Numbered Clause", "Clause B"),
        ],
    )


def _build_list_paragraph_style(doc: Any) -> None:
    _paragraph_style(doc, "List Paragraph", ParaLeftMargin=1270)
    _seed(
        doc,
        [
            ("Standard", "Intro"),
            ("List Paragraph", "LP one", _LIST_PROPS),
            ("List Paragraph", "LP two", _LIST_PROPS),
            ("Standard", "Outro"),
        ],
    )


def _build_image_in_list_item(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "One", _LIST_PROPS), ("Standard", "Two with pic ", _LIST_PROPS), ("Standard", "Three", _LIST_PROPS)])
    _image(doc, paras[1].getEnd())


def _build_frame_in_list_item(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "One", _LIST_PROPS), ("Standard", "Two with frame", _LIST_PROPS), ("Standard", "Three", _LIST_PROPS)])
    _frame(doc, paras[1].getEnd())


def _build_link_in_list_item(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Link here", {"NumberingStyleName": "List 1"}), ("Standard", "After")])
    _format(doc, paras[0], 0, 4, "HyperLinkURL", "https://example.com/")


def _build_image_as_char(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Pic here "), ("Standard", "After")])
    _image(doc, paras[0].getEnd())


def _build_image_at_char(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Pic anchored to char"), ("Standard", "After")])
    _image(doc, paras[0].getEnd(), AT_CHARACTER)


def _build_frame_at_paragraph(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Framed para"), ("Standard", "After")])
    _frame(doc, paras[0].getEnd())


def _build_table(doc: Any) -> None:
    _seed(doc, [("Standard", "Before"), ("Standard", "After")])
    insert_named_table(
        doc,
        "RTTable",
        2,
        2,
        {"A1": "a", "B1": "b", "A2": "c", "B2": "d"},
        at=body_elements(doc.getText())[0].getEnd(),
    )


# --- Widened fixture builders (section 6 matrix) ---------------------------


def _build_hier3_named_list(doc: Any) -> None:
    fam = doc.getStyleFamilies().getByName("NumberingStyles")
    st = doc.createInstance("com.sun.star.style.NumberingStyle")
    fam.insertByName("Clauses", st)
    st = fam.getByName("Clauses")
    rules = st.getPropertyValue("NumberingRules")
    for lvl in range(3):
        fmt = "".join(f"%{k + 1}%." for k in range(lvl + 1))
        _set_level(rules, lvl, NumberingType=_ARABIC, Prefix="", Suffix=".", ParentNumbering=lvl + 1, ListFormat=fmt)
    st.setPropertyValue("NumberingRules", rules)
    _seed(
        doc,
        [
            ("Standard", "Intro paragraph"),
            ("Standard", "Alpha clause", {"NumberingStyleName": "Clauses", "NumberingLevel": 0}),
            ("Standard", "Bravo sub", {"NumberingStyleName": "Clauses", "NumberingLevel": 1}),
            ("Standard", "Charlie subsub", {"NumberingStyleName": "Clauses", "NumberingLevel": 2}),
            ("Standard", "Delta subsub", {"NumberingStyleName": "Clauses", "NumberingLevel": 2}),
            ("Standard", "Echo subsub", {"NumberingStyleName": "Clauses", "NumberingLevel": 2}),
            ("Standard", "Foxtrot sub", {"NumberingStyleName": "Clauses", "NumberingLevel": 1}),
            ("Standard", "Outro paragraph"),
        ],
    )


def _build_auto_list_alpha(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro paragraph"),
            ("Standard", "Alpha item"),
            ("Standard", "Bravo item"),
            ("Standard", "Interrupting paragraph"),
            ("Standard", "Charlie item"),
            ("Standard", "Delta item"),
            ("Standard", "Outro paragraph"),
        ],
    )
    rules = doc.createInstance("com.sun.star.text.NumberingRules")
    _set_level(rules, 0, NumberingType=_LOWER_LETTER, Prefix="(", Suffix=")", ListFormat="(%1%)")
    paras[1].setPropertyValue("NumberingRules", rules)
    name, list_id = paras[1].getPropertyValues(("NumberingStyleName", "ListId"))
    for p in (paras[2], paras[4], paras[5]):
        p.setPropertyValues(("ListId", "NumberingStyleName"), (list_id, name))
    paras[4].setPropertyValue("ParaIsNumberingRestart", True)
    paras[4].setPropertyValue("NumberingStartValue", 7)


def _build_apply_content_ol(ctx: Any, doc: Any) -> None:
    res = TestingFactory.execute_tool(
        doc,
        ctx,
        "apply_content",
        {
            "target": "full_document",
            "content": "<p>Intro line</p><ol><li>Step one</li><li>Step two</li><li>Step three</li></ol><p>Outro line</p>",
        },
        doc_type="writer",
    )
    assert res.get("status") == "ok", res


def _build_list_in_cell_frame_footnote(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro with note"),
            ("Standard", "Alpha one", _LIST_PROPS),
            ("Standard", "Alpha two", _LIST_PROPS),
            ("Standard", "Alpha three", _LIST_PROPS),
            ("Standard", "Restarted item", {**_LIST_PROPS, "ParaIsNumberingRestart": True, "NumberingStartValue": 5}),
            ("Standard", "Outro paragraph"),
        ],
    )
    # Footnote holding a list item triggers sidecar misalignment (LISTS-06).
    fn = doc.createInstance("com.sun.star.text.Footnote")
    doc.getText().insertTextContent(paras[0].getEnd(), fn, False)
    fn.getText().setString("Note list item")
    fn.getText().createTextCursor().setPropertyValue("NumberingStyleName", _NUM)
    # Frame holding a list item (LISTS-07).
    fr = _frame(doc, paras[5].getEnd(), AT_PARAGRAPH, text="Frame list item", name="ListFrame")
    fr.getText().createTextCursor().setPropertyValue("NumberingStyleName", _NUM)
    # Table cell holding a list item (LISTS-09).
    tbl = insert_named_table(doc, "ListCellTbl", 1, 2, {"A1": "Cell item", "B1": "Plain cell"}, at=paras[5].getStart())
    tbl.getCellByName("A1").createTextCursor().setPropertyValue("NumberingStyleName", _NUM)


def _build_doc_ending_in_list(doc: Any) -> None:
    _seed(
        doc,
        [
            ("Standard", "Opening line"),
            ("Standard", "First item", _LIST_PROPS),
            ("Standard", "Second item", _LIST_PROPS),
            ("Standard", "Last item", _LIST_PROPS),
        ],
    )


def _build_para_direct_props(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Text body", "Alpha plain paragraph."),
            ("Text body", "Bravo carries direct properties."),
            ("Text body", "Charlie plain paragraph."),
        ],
    )
    p = paras[1]
    p.setPropertyValue("ParaKeepTogether", True)
    p.setPropertyValue("ParaSplit", False)
    p.setPropertyValue("ParaOrphans", 4)
    p.setPropertyValue("ParaWidows", 4)
    p.setPropertyValue("ParaBackColor", 0xFFFFCC)
    p.setPropertyValue("OutlineLevel", 2)
    p.setPropertyValue("SnapToGrid", False)
    ls = uno.createUnoStruct("com.sun.star.style.LineSpacing")
    ls.Mode = 1
    ls.Height = 600
    p.setPropertyValue("ParaLineSpacing", ls)
    uno.invoke(p, "setPropertyValue", ("ParaTabStops", uno.Any("[]com.sun.star.style.TabStop", (_tab_stop(5000, TAB_RIGHT, "."),))))


def _build_para_bordered_pair(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Before box"),
            ("Standard", "Boxed one paragraph"),
            ("Standard", "Boxed two paragraph"),
            ("Standard", "After box"),
        ],
    )
    border = _border_line()
    for p in (paras[1], paras[2]):
        for side in ("LeftBorder", "RightBorder", "TopBorder", "BottomBorder"):
            p.setPropertyValue(side, border)


def _build_para_whole_highlight(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Before line"), ("Standard", "Highlighted line here"), ("Standard", "After line")])
    _format(doc, paras[1], 0, len("Highlighted line here"), "CharHighlight", 0xFFFF00)


def _build_footnote_mid_and_end(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", "HOST note text and end."),
            ("Standard", "Tail paragraph."),
        ],
    )
    fn1 = doc.createInstance("com.sun.star.text.Footnote")
    doc.getText().insertTextContent(_at(paras[1], 9), fn1, False)
    fn1.getText().setString("Mid footnote body.")
    fn2 = doc.createInstance("com.sun.star.text.Footnote")
    doc.getText().insertTextContent(_at(paras[1], None), fn2, False)
    fn2.getText().setString("End footnote body.")
    en = doc.createInstance("com.sun.star.text.Endnote")
    doc.getText().insertTextContent(_at(paras[2], 4), en, False)
    en.getText().setString("Endnote body.")


def _build_ten_footnotes(doc: Any) -> None:
    rows = [("Standard", f"Clause {i} text.") for i in range(1, 10)] + [
        ("Standard", "Tenth note clause here."),
        ("Standard", "Closing paragraph."),
    ]
    paras = _seed(doc, rows)
    for i in range(10):
        fn = doc.createInstance("com.sun.star.text.Footnote")
        doc.getText().insertTextContent(_at(paras[i], 6), fn, False)
        fn.getText().setString(f"Footnote {i + 1}.")


def _build_comments_point_and_range(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Point comment paragraph here."),
            ("Standard", "HOST commented target phrase and tail."),
            ("Standard", "Closing paragraph."),
        ],
    )
    add_comment(doc, _at(paras[0], 5), "Alice", "Point note")
    add_comment(doc, _at(paras[1], 15, len("target phrase")), "Bob", "Range note")


def _build_range_bookmark_xref(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Heading 1", "Target Clause"),
            ("Standard", "HOST reference sees clause here."),
            ("Standard", "Closing paragraph."),
        ],
    )
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("_RefTarget")
    doc.getText().insertTextContent(_at(paras[0], 0, len("Target Clause")), bm, True)
    _add_field(doc, _at(paras[1], 27), "GetReference", SourceName="_RefTarget", ReferenceFieldSource=2, ReferenceFieldPart=2)
    doc.getTextFields().refresh()


def _build_fields_date_page_user(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", "HOST fields date  page  client  end."),
            ("Standard", "Closing paragraph."),
        ],
    )
    dt = DateTime()
    dt.Year, dt.Month, dt.Day, dt.Hours, dt.Minutes = 2020, 2, 3, 4, 5
    _add_field(doc, _at(paras[1], 17), "DateTime", IsFixed=True, IsDate=True, DateTimeValue=dt)
    _add_field(doc, _at(paras[1], 24), "PageNumber", NumberingType=_ROMAN_LOWER, SubType=PAGE_NEXT, Offset=2)
    _add_field(doc, _at(paras[1], 33), "User", master=("User", "ClientName", {"Content": "Acme Ltd"}))
    doc.getTextFields().refresh()


def _build_fields_fixed_date_page(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", "HOST fields date  page  end."),
            ("Standard", "Closing paragraph."),
        ],
    )
    dt = DateTime()
    dt.Year, dt.Month, dt.Day, dt.Hours, dt.Minutes = 2020, 2, 3, 4, 5
    _add_field(doc, _at(paras[1], 17), "DateTime", IsFixed=True, IsDate=True, DateTimeValue=dt)
    _add_field(doc, _at(paras[1], 24), "PageNumber", NumberingType=_ROMAN_LOWER, SubType=PAGE_NEXT, Offset=2)
    doc.getTextFields().refresh()


def _build_table_rich_heading(doc: Any) -> None:
    _seed(doc, [("Standard", "Before table"), ("Standard", "After table"), ("Standard", "Tail paragraph")])
    tbl = insert_named_table(
        doc,
        "RichTable",
        3,
        2,
        {"A1": "Item", "B1": "Amount", "A2": "Design", "B2": "100", "A3": "Build", "B3": "200"},
        at=body_elements(doc.getText())[0].getEnd(),
    )
    tbl.setPropertyValue("RepeatHeadline", True)
    tbl.setPropertyValue("HeaderRowCount", 1)
    for cname in ("A1", "B1"):
        tbl.getCellByName(cname).createTextCursor().setPropertyValue("ParaStyleName", "Table Heading")
    tbl.getCellByName("A2").setPropertyValue("BackColor", 0xFFFF99)
    tbl.getCellByName("B2").createTextCursor().setPropertyValue("ParaAdjust", 1)


def _build_table_number_formula(doc: Any) -> None:
    _seed(doc, [("Standard", "Before calc"), ("Standard", "After calc"), ("Standard", "Tail paragraph")])
    tbl = insert_named_table(doc, "CalcTable", 3, 2, {"A1": "One", "A2": "Two", "A3": "Total"}, at=body_elements(doc.getText())[0].getEnd())
    tbl.getCellByName("B1").setValue(10.0)
    tbl.getCellByName("B2").setValue(25.0)
    tbl.getCellByName("B3").setFormula("sum <B1:B2>")


def _build_table_merged_header(doc: Any) -> None:
    _seed(doc, [("Standard", "Before merge"), ("Standard", "After merge"), ("Standard", "Tail paragraph")])
    tbl = insert_named_table(
        doc,
        "MergedTable",
        3,
        3,
        {"A1": "Banner", "C1": "Notes", "A2": "r2c1", "B2": "r2c2", "C2": "r2c3", "A3": "r3c1", "B3": "r3c2", "C3": "r3c3"},
        at=body_elements(doc.getText())[0].getEnd(),
    )
    cur = tbl.createCursorByCellName("A1")
    cur.goRight(1, True)
    cur.mergeRange()


def _build_table_nested_and_multipar(doc: Any) -> None:
    _seed(doc, [("Standard", "Before nested"), ("Standard", "After nested"), ("Standard", "Tail paragraph")])
    tbl = insert_named_table(doc, "FixedOuter", 2, 2, {"A1": "Outer", "B1": "Right"}, at=body_elements(doc.getText())[0].getEnd())
    tbl.setPropertyValue("HoriOrient", 1)
    tbl.setPropertyValue("Width", 10000)
    # Multi-paragraph cell B2
    b2 = tbl.getCellByName("B2")
    b2.setString("")
    cur = b2.createTextCursor()
    b2.insertString(cur, "Cell line one", False)
    b2.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    b2.insertString(cur, "Cell line two", False)
    # Nested table first in cell A2
    a2 = tbl.getCellByName("A2")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    a2.insertTextContent(a2.getStart(), inner, False)
    inner.setName("InnerTbl")
    inner.getCellByName("A1").setString("Inside nested")


def _build_image_picture1_offset0(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Intro paragraph."), ("Standard", "HOST pic paragraph here."), ("Standard", "Tail paragraph.")])
    _image(doc, _at(paras[1], 0), AT_CHARACTER, name="Picture 1")


def _build_image_at_page(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Intro paragraph."), ("Standard", "HOST pagepic paragraph here."), ("Standard", "Tail paragraph.")])
    _image(doc, _at(paras[1], 0), AT_PAGE, name="PagePic", AnchorPageNo=1)


def _build_frame_as_and_at_char(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", "HOST frames paragraph here."),
            ("Standard", "Blank frame host."),
            ("Standard", "Tail paragraph."),
        ],
    )
    _frame(doc, _at(paras[1], 4), AS_CHARACTER, text="Inline frame", name="InlineBox")
    _frame(doc, _at(paras[1], 12), AT_CHARACTER, text="Char frame", name="CharBox")
    fr = _frame(doc, paras[2].getEnd(), AT_PARAGRAPH, text="", name="BlankBox")
    ft = fr.getText()
    cur = ft.createTextCursor()
    ft.insertString(cur, "Top line", False)
    ft.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    ft.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    ft.insertString(cur, "Bottom line", False)


def _build_frame_at_char_in_match(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", "Framed clause here."),
            ("Standard", "Tail paragraph."),
        ],
    )
    _frame(doc, _at(paras[1], 3), AT_CHARACTER, text="Char frame", name="CharBox")


def _build_custom_shape_text(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Intro paragraph."), ("Standard", "HOST shape paragraph here."), ("Standard", "Tail paragraph.")])
    shp = doc.createInstance("com.sun.star.drawing.CustomShape")
    shp.setSize(Size(3000, 1200))
    shp.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(_at(paras[1], 0), shp, False)
    shp.setPosition(Point(1000, 500))
    shp.setName("Callout1")
    shp.setString("Callout words")


def _build_math_formulas(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", "HOST math ( ) and word  tail."),
            ("Standard", ""),
            ("Standard", "Tail paragraph."),
        ],
    )
    for where, formula in (
        (_at(paras[1], 11), "a^2 + b^2 = c^2"),
        (_at(paras[1], 23), "x + y"),
        (_at(paras[2], 0), "E = m c^2"),
    ):
        obj = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
        obj.setPropertyValue("CLSID", _MATH_CLSID)
        obj.setPropertyValue("AnchorType", AS_CHARACTER)
        where.getText().insertTextContent(where, obj, False)
        obj.getEmbeddedObject().setPropertyValue("Formula", formula)


def _build_page_breaks_seven(doc: Any) -> None:
    wide = _page_style(doc, "Wide", IsLandscape=True, Width=29700, Height=21000)
    _set_columns(wide, 2)
    paras = _seed(
        doc,
        [
            ("Standard", "Alpha one"),
            ("Standard", "Beta two"),
            ("Standard", "Gamma three"),
            ("Standard", "Delta four"),
            ("Standard", "Epsilon five"),
            ("Standard", "Zeta six"),
            ("Standard", "Eta seven"),
        ],
    )
    paras[1].setPropertyValue("BreakType", PAGE_BEFORE)
    paras[2].setPropertyValue("PageDescName", "Wide")
    paras[2].setPropertyValue("PageNumberOffset", 5)
    paras[3].setPropertyValue("BreakType", COLUMN_BEFORE)
    paras[4].setPropertyValue("PageDescName", "Standard")
    paras[5].setPropertyValue("BreakType", PAGE_AFTER)


def _build_sections_plain_hidden_lead(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Lead one"),
            ("Standard", "Plain one"),
            ("Standard", "Plain two"),
            ("Standard", "Plain three"),
            ("Standard", "Hidden one"),
            ("Standard", "Tail para"),
        ],
    )
    _add_section(doc, "SecLead", paras[0])
    sec = _add_section(doc, "SecCols", paras[1], paras[3])
    _set_columns(sec, 2)
    _add_section(doc, "SecHide", paras[4], IsVisible=False)


def _build_header_tabs_fields(doc: Any) -> None:
    _seed(doc, [("Standard", "Intro paragraph."), ("Standard", "HOST body paragraph here."), ("Standard", "Tail paragraph.")])
    std = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    std.setPropertyValue("HeaderIsOn", True)
    hdr = std.getPropertyValue("HeaderText")
    hdr.setString("")
    cur = hdr.createTextCursor()
    uno.invoke(cur, "setPropertyValue", ("ParaTabStops", uno.Any("[]com.sun.star.style.TabStop", (_tab_stop(8000, TAB_RIGHT),))))
    hdr.insertString(cur, "Acme Contract\tPage ", False)
    _add_field(doc, cur, "PageNumber", NumberingType=_ARABIC)
    hdr.insertString(cur, " of ", False)
    _add_field(doc, cur, "PageCount", NumberingType=_ARABIC)
    doc.getTextFields().refresh()


def _build_text_spaces_and_tabs(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", " leading space"),
            ("Standard", "trailing space "),
            ("Standard", "        eight spaces"),
            ("Standard", "Name:\tvalue one"),
            ("Standard", "ColA\tColB\tColC\tColD"),
            ("Standard", "Closing paragraph."),
        ],
    )
    uno.invoke(paras[3], "setPropertyValue", ("ParaTabStops", uno.Any("[]com.sun.star.style.TabStop", (_tab_stop(4000),))))
    uno.invoke(
        paras[4],
        "setPropertyValue",
        ("ParaTabStops", uno.Any("[]com.sun.star.style.TabStop", (_tab_stop(3000), _tab_stop(6000), _tab_stop(9000)))),
    )


def _build_text_escapes_and_breaks(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", r"Path C:\new\table.txt and \(x\) and co" + "\xad" + "operate."),
            ("Standard", "Line break trail"),
            ("Standard", ""),
            ("Standard", "one "),
            ("Standard", ""),
            ("Standard", ""),
        ],
    )
    text = doc.getText()
    # Break-only paragraph and space after a break: write-back must keep both (#4308).
    text.insertControlCharacter(paras[2].getEnd(), LINE_BREAK, False)
    text.insertControlCharacter(paras[3].getEnd(), LINE_BREAK, False)
    text.insertControlCharacter(paras[4].getEnd(), LINE_BREAK, False)
    text.insertString(paras[4].getEnd(), " two", False)


def _build_text_unicode_astral(doc: Any) -> None:
    _seed(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", "A\U0001f600B cafe\u0301 \U0002000b Section\xa04 10\u202f000."),
            ("Standard", "Tail paragraph."),
        ],
    )


def _build_ruby_japanese(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Standard", "行いを正す。"),
            ("Standard", "その言い方は失礼です。"),
            ("Standard", "学校に行く。"),
        ],
    )
    _format(doc, paras[1], 2, 1, "RubyText", "い")
    _format(doc, paras[2], 3, 1, "RubyText", "い")


def _build_empty_heading(doc: Any) -> None:
    rules = doc.getChapterNumberingRules()
    _set_level(rules, 0, NumberingType=_ARABIC, Suffix=".", ListFormat="%1%.")
    _seed(
        doc,
        [
            ("Heading 1", "Chapter One"),
            ("Heading 1", ""),
            ("Heading 1", "Chapter Two"),
            ("Standard", "Tail paragraph."),
        ],
    )


def _build_list_numbered_headings(doc: Any) -> None:
    _seed(
        doc,
        [
            ("Heading 1", "Chapter One", {"NumberingStyleName": _NUM, "NumberingLevel": 0}),
            ("Standard", "Body one."),
            ("Heading 2", "Section A", {"NumberingStyleName": _NUM, "NumberingLevel": 1}),
            ("Standard", "Body two."),
        ],
    )


def _build_toc_in_middle(doc: Any) -> None:
    paras = _seed(
        doc,
        [
            ("Heading 1", "Overview"),
            ("Standard", "Before TOC paragraph."),
            ("Standard", "Between TOC and target."),
            ("Standard", "After TOC paragraph."),
            ("Standard", "Tail paragraph."),
        ],
    )
    toc = doc.createInstance("com.sun.star.text.ContentIndex")
    toc.setPropertyValue("Title", "Contents")
    toc.setPropertyValue("CreateFromOutline", True)
    doc.getText().insertTextContent(paras[1].getEnd(), toc, False)
    toc.update()


# --- Fixture matrix --------------------------------------------------------

CASES: tuple[Case, ...] = (
    # Existing identity suite cases
    Case("body_text", build=_build_body_text),
    Case("whole_paragraph_format", build=_build_whole_paragraph_format),
    Case("char_formats", build=_build_char_formats),
    Case("strikethrough", build=_build_strikethrough),
    Case("superscript", build=_build_superscript),
    Case("tab", build=_build_tab),
    Case("headings", build=_build_headings),
    Case("style_dot", build=_style_case("Clause.1"), host="Styled"),
    Case("style_spaces", build=_style_case("My Clause Style"), host="Styled"),
    Case("style_apostrophe", build=_style_case("Client’s Style"), host="Styled"),
    Case("style_non_ascii", build=_style_case("Ünïcode Ştyle"), host="Styled"),
    Case("style_literal_escape", build=_style_case("A_20_B"), host="Styled"),
    Case(
        "simple_list",
        build=lambda d: _seed(d, [("Standard", "Before"), ("Standard", "One", _LIST_PROPS), ("Standard", "Two", _LIST_PROPS), ("Standard", "After")]),
        host="Two",
    ),
    Case(
        "nested_list",
        build=lambda d: _seed(
            d,
            [
                ("Standard", "A", _LIST_PROPS),
                ("Standard", "A.a", {**_LIST_PROPS, "NumberingLevel": 1}),
                ("Standard", "A.a.i", {**_LIST_PROPS, "NumberingLevel": 2}),
                ("Standard", "B", _LIST_PROPS),
            ],
        ),
        host="A.a.i",
    ),
    Case(
        "restart_same_list",
        build=lambda d: _seed(
            d,
            [
                ("Standard", "L1 one", _LIST_PROPS),
                ("Standard", "L1 two", _LIST_PROPS),
                ("Standard", "L2 one", {**_LIST_PROPS, "ParaIsNumberingRestart": True}),
                ("Standard", "L2 two", _LIST_PROPS),
            ],
        ),
        host="L2 one",
    ),
    Case(
        "adjacent_list_ids",
        build=lambda d: _seed(
            d,
            [
                ("Standard", "L1 one", _LIST_PROPS),
                ("Standard", "L1 two", _LIST_PROPS),
                ("Standard", "L2 one", {**_LIST_PROPS, "ListId": "rt_list_b"}),
                ("Standard", "L2 two", {**_LIST_PROPS, "ListId": "rt_list_b"}),
            ],
        ),
        host="L2 one",
    ),
    Case(
        "new_list_next_to_existing",
        build=lambda d: _seed(
            d,
            [
                ("Standard", "N one", _LIST_PROPS),
                ("Standard", "N two", _LIST_PROPS),
                ("Standard", "B one", {"NumberingStyleName": "List 1"}),
                ("Standard", "B two", {"NumberingStyleName": "List 1"}),
            ],
        ),
        host="B one",
    ),
    Case(
        "unnumbered_entry",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "unnumbered", {**_LIST_PROPS, "NumberingIsNumber": False}), ("Standard", "Two", _LIST_PROPS)]),
        host="unnumbered",
    ),
    Case(
        "interrupted_list",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "Middle"), ("Standard", "Two", _LIST_PROPS)]),
        host="Middle",
    ),
    Case(
        "start_value",
        build=lambda d: _seed(d, [("Standard", "Five", {**_LIST_PROPS, "ParaIsNumberingRestart": True, "NumberingStartValue": 5}), ("Standard", "Six", _LIST_PROPS)]),
        host="Five",
    ),
    Case(
        "empty_list_item",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "", _LIST_PROPS), ("Standard", "Three", _LIST_PROPS)]),
        host="Three",
    ),
    Case("list_paragraph_style", build=_build_list_paragraph_style, host="LP two"),
    Case("numbered_style_pn", build=_build_numbered_style_pn, host="Clause B"),
    Case("numbered_style_numbering_off", build=_build_numbered_style_off, host="No number"),
    Case("image_in_list_item", build=_build_image_in_list_item, host="Two with pic"),
    Case("frame_in_list_item", build=_build_frame_in_list_item, host="Two with frame"),
    Case("link_in_list_item", build=_build_link_in_list_item, host="Link here"),
    Case("image_as_char", build=_build_image_as_char),
    Case("image_at_char", build=_build_image_at_char),
    Case("frame_at_paragraph", build=_build_frame_at_paragraph),
    Case("table", build=_build_table),
    Case("word_lists_docx", write=write_word_lists, host="Second"),
    Case("letter_docx", write=LETTER.write, host="agreement"),
    # Word-origin .docx fixtures
    Case(
        "word_contract_docx",
        write=write_word_contract,
        host="ACME Corp",
        edit_word=("ACME", "Beta"),
        plain_paragraph=(
            '"Supplier" means Beta Corp - the seller\'s parent.',
            '"Supplier" means Delta Corp - the seller\'s parent.',
            "Beta",
            "Delta",
        ),
    ),
    Case("word_legal_headings_docx", write=write_word_legal_headings, host="Direct outline"),
    Case("word_shared_abstract_docx", write=write_word_shared_abstract, host="Beta two"),
    Case("word_sections_docx", write=write_word_sections, host="Clause three"),
    Case("word_shapes_docx", write=write_word_shapes, host="Text box HOST"),
    Case("word_run_features_docx", write=write_word_run_features, host="force majeure"),
    Case("word_bidi_docx", write=write_word_bidi, host="غامق معقد", edit_word=("معقد", "جديد")),
    Case("word_cjk_ruby_docx", write=write_word_cjk_ruby, host="ルビ", edit_word=("ルビ", "振り")),
    Case("word_content_controls_docx", write=write_word_content_controls, host="SDT client"),
    # Lists (UNO)
    Case("hier3_named_list", build=_build_hier3_named_list, host="Delta subsub"),
    Case("auto_list_alpha", build=_build_auto_list_alpha, host="Charlie item"),
    Case("apply_content_ol", build_ctx=_build_apply_content_ol, host="Step two"),
    Case("list_in_cell_frame_footnote", build=_build_list_in_cell_frame_footnote, host="Alpha two"),
    Case("doc_ending_in_list", build=_build_doc_ending_in_list, host="Last item"),
    # Paragraph properties and style-name shapes
    Case("para_direct_props", build=_build_para_direct_props, host="Bravo carries"),
    Case("style_heading1_literal", build=_style_case("Heading1", ParaLeftMargin=600), host="Styled"),
    Case("style_p1_named", build=_style_case("P1", ParaLeftMargin=600), host="Styled"),
    Case("style_hex_dotted", build=_style_case("Art.25.Text", ParaLeftMargin=600), host="Styled"),
    Case("para_bordered_pair", build=_build_para_bordered_pair, host="Boxed one"),
    Case("para_whole_highlight", build=_build_para_whole_highlight, host="Highlighted line"),
    # Notes and fields
    Case("footnote_mid_and_end", build=_build_footnote_mid_and_end, host="HOST note", edit_word=("HOST", "HOSTx")),
    Case("ten_footnotes", build=_build_ten_footnotes, host="clause here", edit_word=("Tenth", "Tenthx")),
    Case(
        "comments_point_and_range",
        build=_build_comments_point_and_range,
        host="HOST commented",
        edit_word=("HOST", "HOSTx"),
        plain_paragraph=(
            "HOSTx commented target phrase and tail.",
            "HOSTxx commented target phrase and tail.",
            "HOSTx",
            "HOSTxx",
        ),
    ),
    Case("range_bookmark_xref", build=_build_range_bookmark_xref, host="HOST reference", edit_word=("HOST", "HOSTx")),
    Case("fields_date_page_user", build=_build_fields_date_page_user, host="HOST fields", edit_word=("HOST", "HOSTx")),
    Case("fields_fixed_date_page", build=_build_fields_fixed_date_page, host="HOST fields", edit_word=("HOST", "HOSTx")),
    # Tables
    Case("table_rich_heading", build=_build_table_rich_heading, host="After table"),
    Case("table_number_formula", build=_build_table_number_formula, host="After calc"),
    Case("table_merged_header", build=_build_table_merged_header, host="After merge"),
    Case("table_nested_and_multipar", build=_build_table_nested_and_multipar, host="After nested"),
    # Frames and objects
    Case("image_picture1_offset0", build=_build_image_picture1_offset0, host="HOST pic"),
    Case("image_at_page", build=_build_image_at_page, host="HOST pagepic"),
    Case("frame_as_and_at_char", build=_build_frame_as_and_at_char, host="paragraph here"),
    Case("custom_shape_text", build=_build_custom_shape_text, host="HOST shape"),
    Case("math_formulas", build=_build_math_formulas, host="HOST math"),
    # Page structure
    Case("page_breaks_seven", build=_build_page_breaks_seven, host="Gamma three"),
    Case("sections_plain_hidden_lead", build=_build_sections_plain_hidden_lead, host="Plain two"),
    Case("header_tabs_fields", build=_build_header_tabs_fields, host="HOST body"),
    # Text & ruby
    Case("text_spaces_and_tabs", build=_build_text_spaces_and_tabs, host="value one"),
    Case("text_escapes_and_breaks", build=_build_text_escapes_and_breaks, host=r"C:\new\table.txt"),
    Case("text_unicode_astral", build=_build_text_unicode_astral, host="cafe\u0301"),
    Case("ruby_japanese", build=_build_ruby_japanese, host="失礼です", edit_word=("失礼", "丁寧")),
    # Headings
    Case("empty_heading", build=_build_empty_heading, host="Chapter Two"),
    Case("list_numbered_headings", build=_build_list_numbered_headings, host="Section A"),
    Case("toc_in_middle", build=_build_toc_in_middle, host="After TOC"),
)

# Real redlined DOCX corpus documents, exercised under paragraph and span round trips.
REDLINED_CORPUS_CASES: tuple[Case, ...] = (
    Case("corpus_contract_docx", write=CONTRACT.write),
    Case("corpus_row_changes_docx", write=ROW_CHANGES.write),
    Case("corpus_notes_docx", write=NOTES.write),
)

# The untracked plain check expects the edited word inside one text run, so a word
# around an at-character frame runs only recorded, where Accept All must keep the frame.
RECORD_PLAIN_CASES: tuple[Case, ...] = (
    Case(
        "frame_at_char_in_match",
        build=_build_frame_at_char_in_match,
        host="Framed clause",
        edit_word=("Framed clause", "Framed sentence"),
    ),
)

# --- Strict xfail table keyed (fixture, op) -> Xfail(reason, match) --------
# Old master xfails without a dedicated finding id keep their plain-words reason with no id.
# *match* is a substring of the failure message; a failure without it is WRONG-XFAIL.

class Xfail(NamedTuple):
    """A known failure: *reason* names it and *match* is text its failure message must contain."""

    reason: str
    match: str


_ADJACENT_IDS = Xfail(
    "adjacent lists with separate list ids are written back as one list",
    "ParaIsNumberingRestart: False -> True",
)
_SUPER = Xfail("CHARACTER-03: superscript is dropped on read/write", "body[0].runs: length 3 -> 1")
_RUBY_OKURIGANA = Xfail(
    "SCRIPTS-02: range/selection ruby placement deletes repeated okurigana",
    "その言方は",
)
_CJK_EMPHASIS_LANG = Xfail(
    "SCRIPTS-04: CJK emphasis mark and Asian run language are dropped on read/write",
    "runs[0][1][31]: 1 -> 0",
)
_OLD_NOT_FOUND = Xfail(
    "ADDRESSING-12: a range read of a paragraph with footnotes appends the note bodies as paragraphs, so the read sent back as old_content is not found",
    "_NOT_FOUND'",
)
_COMMENTS_FULL = Xfail(
    "NOTES-02: comments become [ANNOTATION: ...] body text on block/full write",
    "[ANNOTATION:",
)
_RECORD_COMMENT_POINT = Xfail(
    "a recorded write keeps a comment whose anchor text it struck, but Accept All leaves it as a point comment where the struck text was",
    "comments[",
)
_RECORD_FRAME_RENAMED = Xfail(
    "FRAMES-08: recorded block write recreates frames under new names",
    "frames[0][0]: '",
)
_RECORD_REGION_EXTRA_PARA = Xfail(
    "STYLES-09: recorded header/footer write leaves an extra empty paragraph after Accept All",
    "', ''])",
)
_RECORD_LIST_JOIN = Xfail(
    "recorded selection write renumbers adjacent lists after Accept All",
    "ListLabelString",
)
_BIDI_SLOTS = Xfail(
    "SCRIPTS-06: Complex/Asian run font, size and weight slots are lost",
    "body[2].runs: length 2 -> 1",
)
_LISTS_01 = Xfail(
    "LISTS-01: multi-block write across nested Word list drops level or splits paragraph",
    "'Secondx', ''",
)
_TRAILING_SPACE_DOUBLED = Xfail(
    "a list item ending in a space before an image is written back from its read block with the space doubled",
    "-> 'Two with pic  '",
)
_SHAPE_ZORDER = Xfail(
    "recreating a floating frame moves it in the stacking order",
    ".ZOrder: ",
)

# Guarded cases that report n/a (CODE) rather than XFAIL under R7/R4:
# search: word_shapes_docx, comments_point_and_range, word_content_controls_docx,
#   footnote_mid_and_end, ten_footnotes, range_bookmark_xref, fields_date_page_user.
# range: word_shapes_docx, comments_point_and_range, word_content_controls_docx,
#   range_bookmark_xref, fields_date_page_user, frame_as_and_at_char.
# edit3: word_contract_docx, footnote_mid_and_end, ten_footnotes.
# full: frame_in_list_item, frame_as_and_at_char, custom_shape_text, table,
#   table_rich_heading, table_number_formula, table_merged_header, table_nested_and_multipar,
#   word_contract_docx, word_sections_docx, word_shapes_docx, word_bidi_docx,
#   word_content_controls_docx, list_in_cell_frame_footnote, footnote_mid_and_end, ten_footnotes,
#   comments_point_and_range, range_bookmark_xref, fields_date_page_user.
# span: table, table_rich_heading, table_number_formula, table_merged_header,
#   table_nested_and_multipar, word_contract_docx, word_sections_docx, word_shapes_docx,
#   word_bidi_docx, word_content_controls_docx, list_in_cell_frame_footnote, footnote_mid_and_end,
#   ten_footnotes, comments_point_and_range, range_bookmark_xref, fields_date_page_user,
#   frame_as_and_at_char, sections_plain_hidden_lead, toc_in_middle.
# record_full: list_in_cell_frame_footnote, footnote_mid_and_end, ten_footnotes, word_content_controls_docx;
# record_search, record_edit3: footnote_mid_and_end, ten_footnotes;
# record_range: frame_as_and_at_char;
# record_span: the record_full four, corpus_notes_docx (recorded writes of read HTML refuse, because the read's note link markup cannot be written back), and frame_as_and_at_char (uncarried inline/character-anchored frames refuse).
XFAILS: dict[tuple[str, RoundTripOp | RecordOp], Xfail] = {
    # --- W1 full ---
    ("superscript", "full"): _SUPER,
    ("adjacent_list_ids", "full"): _ADJACENT_IDS,
    ("word_run_features_docx", "full"): Xfail("CHARACTER-01: Word character styles are dropped on full write", "body[0].runs: length 5 ->"),  # first of several; also CHARACTER-02, CHARACTER-03, CHARACTER-04, CHARACTER-05
    ("word_cjk_ruby_docx", "full"): _CJK_EMPHASIS_LANG,
    ("image_at_page", "full"): Xfail("FRAMES-13: page-anchored picture adds a paragraph at the top on full write", "[' ', 'Intro paragraph.'"),
    ("empty_heading", "full"): Xfail("HEADINGS-01: empty heading is deleted on full write", "-> ['Chapter One', 'Chapter Two'"),
    # --- W2 search ---
    ("image_in_list_item", "search"): _TRAILING_SPACE_DOUBLED,
    ("superscript", "search"): _SUPER,
    ("adjacent_list_ids", "search"): _ADJACENT_IDS,
    ("word_run_features_docx", "search"): Xfail("CHARACTER-02: run language is dropped on block write", "body[3].runs: length 5 -> 3"),
    ("word_bidi_docx", "search"): _BIDI_SLOTS,
    ("frame_as_and_at_char", "search"): _SHAPE_ZORDER,
    # --- W3 edit3 ---
    ("word_lists_docx", "edit3"): _LISTS_01,
    ("word_run_features_docx", "edit3"): Xfail("CHARACTER-05: multi-block write converts highlight and drops run properties", "body[2].runs[1][1][10]: -1 ->"),
    ("word_bidi_docx", "edit3"): _BIDI_SLOTS,
    ("word_cjk_ruby_docx", "edit3"): _CJK_EMPHASIS_LANG,
    ("custom_shape_text", "edit3"): Xfail("FRAMES-01: multi-block write drops CustomShape anchored to paragraph 2", "shapes: length 1 -> 0"),
    # --- W4 range ---
    ("image_in_list_item", "range"): _TRAILING_SPACE_DOUBLED,
    ("superscript", "range"): _SUPER,
    ("word_run_features_docx", "range"): Xfail("CHARACTER-02: range write drops run language", "body[3].runs: length 5 -> 3"),
    ("word_bidi_docx", "range"): _BIDI_SLOTS,
    ("footnote_mid_and_end", "range"): _OLD_NOT_FOUND,
    ("ten_footnotes", "range"): _OLD_NOT_FOUND,
    ("ruby_japanese", "range"): _RUBY_OKURIGANA,
    # --- W6 selection (paragraph) ---
    ("superscript", "paragraph"): _SUPER,
    ("word_run_features_docx", "paragraph"): Xfail("CHARACTER-01: selection write drops Word character styles and run properties", "body[0].runs: length 5 ->"),  # first of several; also CHARACTER-02, CHARACTER-03, CHARACTER-04, CHARACTER-05
    ("word_bidi_docx", "paragraph"): _BIDI_SLOTS,  # also SCRIPTS-05 on LO 26.2
    ("word_cjk_ruby_docx", "paragraph"): _CJK_EMPHASIS_LANG,
    ("sections_plain_hidden_lead", "paragraph"): Xfail("selection read of a hidden section returns empty content", "content is empty"),
    ("ruby_japanese", "paragraph"): _RUBY_OKURIGANA,
    # --- W6 selection (span) ---
    ("adjacent_list_ids", "span"): _ADJACENT_IDS,
    ("new_list_next_to_existing", "span"): Xfail("selection read of a partial list item turns the leading space into nbsp", "'N\\xa0one'"),
    ("image_at_char", "span"): Xfail("FRAMES-02: selection export moves AT_CHARACTER image at paragraph end to the next paragraph", "body[1].runs: length 1 -> 2"),
    ("word_run_features_docx", "span"): Xfail("CHARACTER-01: selection write drops Word character styles and run properties", "body[0].runs: length 5 ->"),
    ("word_cjk_ruby_docx", "span"): _CJK_EMPHASIS_LANG,
    ("custom_shape_text", "span"): Xfail("FRAMES-01: selection write drops CustomShape anchored to paragraph 2", "shapes: length 1 -> 0"),
    ("ruby_japanese", "span"): _RUBY_OKURIGANA,
    ("empty_heading", "span"): Xfail("HEADINGS-01: empty heading is deleted on selection write", "-> ['Chapter One', 'Chapter Two'"),
}

XFAILS.update({
    # --- Record mode: full ---
    ("empty_heading", "record_full"): Xfail("HEADINGS-01: empty heading is deleted on full write", "body[1].text: '' -> 'Chapter Two'"),
    ("comments_point_and_range", "record_full"): _COMMENTS_FULL,
    ("frame_as_and_at_char", "record_full"): _RECORD_FRAME_RENAMED,
    ("frame_at_paragraph", "record_full"): _RECORD_FRAME_RENAMED,
    ("frame_in_list_item", "record_full"): _RECORD_FRAME_RENAMED,
    ("image_at_page", "record_full"): Xfail("FRAMES-13: page-anchored picture adds a paragraph at the top on recorded full write", "[' ', 'Intro paragraph.'"),
    ("table_nested_and_multipar", "record_full"): Xfail("recorded full write misplaces nested table after Accept All", "'ListLabelString': ''}, ('table', [('A1', [{'text': 'Inside nested'"),
    ("word_contract_docx", "record_full"): _COMMENTS_FULL,
    ("word_sections_docx", "record_full"): Xfail(
        "recorded full write changes footer page count after Accept All",
        "page_regions.Standard/FooterText[0].text: 'Page 3 of 7' -> 'Page 3 of 9'",
    ),
    # --- Record mode: paragraph ---
    ("comments_point_and_range", "record_paragraph"): _RECORD_COMMENT_POINT,
    ("word_contract_docx", "record_paragraph"): _RECORD_COMMENT_POINT,
    ("corpus_notes_docx", "record_paragraph"): _RECORD_COMMENT_POINT,
    ("sections_plain_hidden_lead", "record_paragraph"): Xfail("selection read of a hidden section returns empty content", "content is empty"),
    ("frame_as_and_at_char", "record_paragraph"): _RECORD_FRAME_RENAMED,
    ("frame_at_paragraph", "record_paragraph"): _RECORD_FRAME_RENAMED,
    ("frame_in_list_item", "record_paragraph"): _RECORD_FRAME_RENAMED,
    ("ruby_japanese", "record_paragraph"): _RUBY_OKURIGANA,
    ("adjacent_list_ids", "record_paragraph"): _RECORD_LIST_JOIN,
    ("new_list_next_to_existing", "record_paragraph"): _RECORD_LIST_JOIN,
    ("word_shared_abstract_docx", "record_paragraph"): _RECORD_LIST_JOIN,
    ("corpus_contract_docx", "record_paragraph"): Xfail(
        "recorded paragraph write restyles an empty paragraph as Heading 1 after Accept All",
        "Heading 1",
    ),
    # --- Record mode: search ---
    ("frame_in_list_item", "record_search"): _RECORD_FRAME_RENAMED,
    ("image_in_list_item", "record_search"): _TRAILING_SPACE_DOUBLED,
    ("comments_point_and_range", "record_search"): _COMMENTS_FULL,
    ("frame_as_and_at_char", "record_search"): Xfail(
        "FRAMES-08: recorded block write recreates frames under new names",
        "frames[1][0]: '",
    ),
    # --- Record mode: edit3 ---
    ("word_lists_docx", "record_edit3"): _LISTS_01,
    ("frame_as_and_at_char", "record_edit3"): _RECORD_FRAME_RENAMED,
    ("comments_point_and_range", "record_edit3"): _COMMENTS_FULL,
    ("frame_in_list_item", "record_edit3"): _RECORD_FRAME_RENAMED,
    ("auto_list_alpha", "record_edit3"): Xfail(
        "recorded edit3 write numbers the non-list paragraph before the edited item after Accept All",
        "ListLabelString",
    ),
    # --- Record mode: range ---
    ("comments_point_and_range", "record_range"): _RECORD_COMMENT_POINT,
    ("image_in_list_item", "record_range"): _TRAILING_SPACE_DOUBLED,
    ("frame_in_list_item", "record_range"): _RECORD_FRAME_RENAMED,
    ("footnote_mid_and_end", "record_range"): _OLD_NOT_FOUND,
    ("ten_footnotes", "record_range"): _OLD_NOT_FOUND,
    ("ruby_japanese", "record_range"): _RUBY_OKURIGANA,
    # --- Record mode: list ---
    ("frame_in_list_item", "record_list"): _RECORD_FRAME_RENAMED,
    ("adjacent_list_ids", "record_list"): _RECORD_LIST_JOIN,
    # --- Record mode: span ---
    ("comments_point_and_range", "record_span"): _RECORD_COMMENT_POINT,
    ("word_contract_docx", "record_span"): _RECORD_COMMENT_POINT,
    ("new_list_next_to_existing", "record_span"): Xfail("selection read of a partial list item turns the leading space into nbsp", "'N\\xa0one'"),
    ("frame_in_list_item", "record_span"): _RECORD_FRAME_RENAMED,
    ("word_sections_docx", "record_span"): Xfail(
        "recorded span write changes footer page count after Accept All",
        "page_regions.Standard/FooterText[0].text: 'Page 3 of 7' -> 'Page 3 of 9'",
    ),
    ("table_nested_and_multipar", "record_span"): Xfail("recorded span write misplaces nested table after Accept All", "['Right', ('table'"),
    ("ruby_japanese", "record_span"): _RUBY_OKURIGANA,
    ("empty_heading", "record_span"): Xfail("HEADINGS-01: empty heading is deleted on recorded span write", "-> ['Chapter One', 'Chapter Two'"),
    # --- Record mode: header & footer ---
    ("word_sections_docx", "record_header"): _RECORD_REGION_EXTRA_PARA,
    ("header_tabs_fields", "record_header"): _RECORD_REGION_EXTRA_PARA,
    ("letter_docx", "record_footer"): _RECORD_REGION_EXTRA_PARA,
    ("word_sections_docx", "record_footer"): _RECORD_REGION_EXTRA_PARA,
})

_REJECT_XREF = (
    "the clipped `_Ref` bookmark sits inside the insertion and Reject All deletes it "
    "(isDeleteMark); accepted cost of #4401"
)
_REJECT_XREF_TRUNC = (
    "the ODT store's redline Hide/Show (SwXMLWriter::Write_ -> SwRangeRedline::MoveToSection / MoveFromSection) "
    "truncates cross-references to the first character on Reject All, in session and after reload; with no store "
    "or a DOCX store Reject All restores them"
)
_REJECT_ODT_STRUCK_PARA = Xfail(
    "ODT reload adds an empty paragraph inside the struck text (content controls, fieldmark, "
    "footnote and REF field in the deletion); live Reject All after the ODT save adds none",
    "', '', '",
)
# Names the ODT reload only. The shared struck-paragraph reason also claims a
# live Reject All after the ODT save result, which this row does not have.
_REJECT_ODT_CC_EDIT3 = Xfail(
    "ODT reload adds an empty paragraph inside the struck content-control text",
    "typed value end.', '', 'Block content control",
)
_REJECT_TABLE_SPLIT = (
    "the post-import cleanup edit inside a cell of the new table (_clear_empty_paragraph_marks) "
    "splits the Insert redline per section (SwRedlineTable::InsertWithValidRanges), so the "
    "paragraph before the table has no tracked break and Reject All empties it instead of removing it"
)
_REJECT_WORD_SHAPES = Xfail(
    "after ODT reload Reject All detaches the pasted Word text boxes from their shapes, "
    "leaving plain frames; live Reject All after the ODT save keeps the text-box links",
    "frames: length 0 -> ",
)
_REJECT_PARA_SHIFT = (
    "recorded per-paragraph selection writes: after an ODT store (SwXMLWriter::Write_ hides and re-shows each "
    "deletion), Reject All gives each paragraph the next paragraph's style and list state, live and after reload; "
    "with no store or a DOCX store it restores them, and a plain UNO paragraph deletion shows the same LibreOffice bug"
)
# Same reason. The match is the field that actually moves: style when neighbouring
# paragraphs differ in ParaStyleName, list label when they differ only in numbering.
_REJECT_PARA_STYLE = Xfail(_REJECT_PARA_SHIFT, "ParaStyleName")
_REJECT_PARA_LABEL = Xfail(_REJECT_PARA_SHIFT, "ListLabelString")
_REJECT_START_VALUE = Xfail(
    "Reject All drops the start value of a restarted list item (5. becomes 1.)",
    "ListLabelString",
)
_REJECT_ODT_LIST = Xfail(
    "CONT-02: after ODT save and reload, Reject All gives the struck paragraph the next paragraph's list numbering",
    "ListLabelString",
)
_REJECT_NEXT_PARA_NUMBERED = Xfail(
    "after an ODT save, Reject All of a recorded write that ends on the last list item numbers the paragraph after the list",
    "ListLabelString",
)
_REJECT_LIST_JOIN = Xfail(
    "after an ODT save, Reject All of a recorded list write renumbers adjacent lists",
    "ListLabelString",
)

# Known Reject All failures on record_* ops, checked on an ODT-reloaded copy. The same
# mark covers live Reject All after the harness's ODT save (`SESSION_REJECT_XFAILS`)
# except the marks in `_ODT_ONLY_REJECTS` that appear only on the reloaded copy.
# *match* is a substring of the failure message; a failure without it is WRONG-XFAIL.
# XFAILS marks Accept All and pre-verification failures.
REJECT_XFAILS: dict[tuple[str, RecordOp], Xfail] = {
    # --- Record mode: full ---
    ("word_contract_docx", "record_full"): Xfail(_REJECT_XREF, "Clause Error: Reference source not found of this"),
    ("word_shapes_docx", "record_full"): _REJECT_WORD_SHAPES,
    ("range_bookmark_xref", "record_full"): Xfail(_REJECT_XREF, "sees clause Error: Reference source not foundhere."),
    ("table_nested_and_multipar", "record_full"): Xfail(_REJECT_TABLE_SPLIT, "-> ['', 'Before nested'"),
    ("start_value", "record_full"): _REJECT_START_VALUE,
    ("word_shared_abstract_docx", "record_full"): _REJECT_ODT_LIST,
    # --- Record mode: search ---
    ("word_content_controls_docx", "record_search"): _REJECT_ODT_STRUCK_PARA,
    ("adjacent_list_ids", "record_search"): _REJECT_ODT_LIST,
    ("interrupted_list", "record_search"): _REJECT_ODT_LIST,
    ("numbered_style_numbering_off", "record_search"): _REJECT_ODT_LIST,
    ("word_shared_abstract_docx", "record_search"): _REJECT_ODT_LIST,
    ("start_value", "record_search"): _REJECT_START_VALUE,
    # --- Record mode: range ---
    ("word_content_controls_docx", "record_range"): _REJECT_ODT_STRUCK_PARA,
    ("adjacent_list_ids", "record_range"): _REJECT_ODT_LIST,
    ("interrupted_list", "record_range"): _REJECT_ODT_LIST,
    ("numbered_style_numbering_off", "record_range"): _REJECT_ODT_LIST,
    ("word_shared_abstract_docx", "record_range"): _REJECT_ODT_LIST,
    ("start_value", "record_range"): _REJECT_START_VALUE,
    # --- Record mode: paragraph ---
    ("word_contract_docx", "record_paragraph"): Xfail(_REJECT_XREF, "Clause Error: Reference source not found of this"),
    ("word_shapes_docx", "record_paragraph"): _REJECT_WORD_SHAPES,
    ("word_content_controls_docx", "record_paragraph"): _REJECT_ODT_STRUCK_PARA,
    ("range_bookmark_xref", "record_paragraph"): Xfail(_REJECT_XREF, "sees clause Error: Reference source not foundhere."),
    ("corpus_notes_docx", "record_paragraph"): Xfail(_REJECT_XREF, "Clause Error: Reference source not found applies"),
    **{
        (name, "record_paragraph"): _REJECT_PARA_STYLE
        for name in (
            "body_text",
            "headings",
            "style_dot",
            "style_spaces",
            "style_apostrophe",
            "style_non_ascii",
            "style_literal_escape",
            "list_paragraph_style",
            "word_legal_headings_docx",
            "word_bidi_docx",
            "style_heading1_literal",
            "style_p1_named",
            "style_hex_dotted",
            "list_numbered_headings",
            "toc_in_middle",
        )
    },
    **{
        (name, "record_paragraph"): _REJECT_PARA_LABEL
        for name in (
            "simple_list",
            "nested_list",
            "restart_same_list",
            "adjacent_list_ids",
            "new_list_next_to_existing",
            "unnumbered_entry",
            "interrupted_list",
            "numbered_style_numbering_off",
            "word_lists_docx",
            "word_shared_abstract_docx",
            "hier3_named_list",
            "auto_list_alpha",
            "apply_content_ol",
            "doc_ending_in_list",
        )
    },
    ("start_value", "record_paragraph"): _REJECT_START_VALUE,
    # --- Record mode: edit3 ---
    ("word_contract_docx", "record_edit3"): Xfail(_REJECT_XREF, "Clause Error: Reference source not found of this"),
    ("word_shapes_docx", "record_edit3"): _REJECT_WORD_SHAPES,
    ("word_content_controls_docx", "record_edit3"): _REJECT_ODT_CC_EDIT3,
    ("range_bookmark_xref", "record_edit3"): Xfail(_REJECT_XREF, "sees clause Error: Reference source not foundhere."),
    ("simple_list", "record_edit3"): _REJECT_NEXT_PARA_NUMBERED,
    ("list_paragraph_style", "record_edit3"): _REJECT_NEXT_PARA_NUMBERED,
    ("word_lists_docx", "record_edit3"): _REJECT_ODT_LIST,
    ("word_shared_abstract_docx", "record_edit3"): _REJECT_ODT_LIST,
    ("auto_list_alpha", "record_edit3"): _REJECT_ODT_LIST,
    # --- Record mode: list ---
    ("adjacent_list_ids", "record_list"): _REJECT_LIST_JOIN,
    ("new_list_next_to_existing", "record_list"): _REJECT_LIST_JOIN,
    ("word_shared_abstract_docx", "record_list"): _REJECT_NEXT_PARA_NUMBERED,
    ("auto_list_alpha", "record_list"): _REJECT_NEXT_PARA_NUMBERED,
    ("list_numbered_headings", "record_list"): Xfail(
        "after an ODT save, Reject All of a recorded list write restyles the heading before the list as Standard",
        "-> 'Standard'",
    ),
    # --- Record mode: span ---
    ("word_contract_docx", "record_span"): Xfail(_REJECT_XREF_TRUNC, "Clause D of this"),
    ("word_sections_docx", "record_span"): Xfail(
        "after an ODT save, Reject All's paragraph joins (sw_JoinText) move PageDescName 'Converted1' onto "
        "'Portrait last para', so header/footer page fields shift; page styles are correct right after the write",
        "page_regions.Converted1/HeaderText[0].text: 'Contract header\\tPage 4' -> 'Contract header\\tPage 5'",
    ),
    ("word_shapes_docx", "record_span"): _REJECT_WORD_SHAPES,
    ("word_bidi_docx", "record_span"): Xfail(
        "LibreOffice splits the Insert redline per paragraph (split site in SwReader::Read not yet traced), "
        "so the new table's cell inserts never flag the row (lcl_setRowNotTracked); "
        "Reject All empties the cells, keeps the table and leaves the host paragraph split around it",
        "-> ['E', ('table'",
    ),
    ("range_bookmark_xref", "record_span"): Xfail(_REJECT_XREF_TRUNC, "sees clause There.'"),
    ("table_nested_and_multipar", "record_span"): Xfail(
        "the post-import cleanup edit inside a cell of the new table (_clear_empty_paragraph_marks) "
        "splits the Insert redline per section (SwRedlineTable::InsertWithValidRanges), so the "
        "paragraph before the table has no tracked break and Reject All splits it after its first character",
        "-> ['B', 'efore nested'",
    ),
    ("simple_list", "record_span"): _REJECT_NEXT_PARA_NUMBERED,
    ("list_paragraph_style", "record_span"): _REJECT_NEXT_PARA_NUMBERED,
    ("word_lists_docx", "record_span"): _REJECT_NEXT_PARA_NUMBERED,
    ("hier3_named_list", "record_span"): _REJECT_NEXT_PARA_NUMBERED,
    ("auto_list_alpha", "record_span"): _REJECT_NEXT_PARA_NUMBERED,
    ("word_shared_abstract_docx", "record_span"): _REJECT_NEXT_PARA_NUMBERED,
    ("adjacent_list_ids", "record_span"): _REJECT_ODT_LIST,
    ("new_list_next_to_existing", "record_span"): _REJECT_ODT_LIST,
    ("interrupted_list", "record_span"): _REJECT_ODT_LIST,
    ("apply_content_ol", "record_span"): _REJECT_ODT_LIST,
    ("list_numbered_headings", "record_span"): _REJECT_ODT_LIST,
    # --- Record mode: header ---
    ("letter_docx", "record_header"): Xfail(
        "Reject All cannot remove the new header table because a cell holds the picture "
        "(lcl_DeleteTrackedTableRow needs SwTableLine::IsEmpty); the blank paragraph before the original table stays with it",
        "HeaderText: length 2 -> 4",
    ),
}

# Reject marks that appear only on the ODT-reloaded copy; live Reject All after the ODT save passes on those rows.
_ODT_ONLY_REJECTS = (_REJECT_ODT_LIST, _REJECT_WORD_SHAPES, _REJECT_ODT_STRUCK_PARA, _REJECT_ODT_CC_EDIT3)
# Live Reject All marks after the harness's ODT save. The content-control paragraph row fails live
# after the ODT save on the per-paragraph style shift and also loses its `_Ref` cross-reference on
# any Reject All (instead of the ODT-only extra struck paragraph); it matches `_REJECT_PARA_STYLE`
# (`"ParaStyleName"`) because the ODT-store style shift is present in the diff alongside the
# cross-reference loss.
SESSION_REJECT_XFAILS: dict[tuple[str, RecordOp], Xfail] = {
    key: mark for key, mark in REJECT_XFAILS.items() if mark not in _ODT_ONLY_REJECTS
}
SESSION_REJECT_XFAILS[("word_content_controls_docx", "record_paragraph")] = _REJECT_PARA_STYLE
# The baseline is a reloaded ODT, and LibreOffice does not save the chapter numbering of the
# "Clause" style to ODT (bSuppressListStyle, xmloff/source/style/styleexp.cxx), so the baseline has
# no clause numbers. The diff therefore lists the numbers the live document keeps. The lost number
# (body[11], "2.3") is empty on both sides and does not appear in it.
SESSION_REJECT_XFAILS[("corpus_contract_docx", "record_paragraph")] = Xfail(
    "after an ODT save, live Reject All of a recorded rewrite of clause 2.3 on the redlined contract drops its number",
    "ListLabelString",
)

# These rows compare live Reject All on a never-saved fresh copy with live Reject All on a
# never-saved copy with no write. Every other row passes with no save.
UNSAVED_REJECT_XFAILS: dict[tuple[str, RecordOp], Xfail] = {
    key: REJECT_XFAILS[key]
    for key in (
        ("start_value", "record_full"),
        ("word_contract_docx", "record_full"),
        ("range_bookmark_xref", "record_full"),
        ("table_nested_and_multipar", "record_full"),
        ("word_contract_docx", "record_edit3"),
        ("range_bookmark_xref", "record_edit3"),
        ("word_contract_docx", "record_paragraph"),
        ("range_bookmark_xref", "record_paragraph"),
        ("corpus_notes_docx", "record_paragraph"),
        ("word_bidi_docx", "record_span"),
        ("table_nested_and_multipar", "record_span"),
        ("letter_docx", "record_header"),
    )
}
UNSAVED_REJECT_XFAILS[("word_content_controls_docx", "record_paragraph")] = Xfail(
    _REJECT_XREF, "See note1 and clause Error: Reference source not found"
)


@contextlib.contextmanager
def _case_doc(ctx: Any, case: Case) -> Iterator[Any]:
    # Fresh document per case: pooled wipes retain custom styles and leaked numbering.
    if case.write is not None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = Path(folder) / f"{case.name}.docx"
            case.write(path)
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
                yield doc
        return
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        if case.build_ctx is not None:
            case.build_ctx(ctx, doc)
        else:
            assert case.build is not None
            case.build(doc)
        yield doc


_RECORD_OP_MAP: dict[RoundTripOp, RecordOp] = {
    "full": "record_full",
    "search": "record_search",
    "edit3": "record_edit3",
    "range": "record_range",
    "plain": "record_plain",
    "paragraph": "record_paragraph",
    "list": "record_list",
    "span": "record_span",
    "header": "record_header",
    "footer": "record_footer",
}


def _classify(problems: list[str], where: str, failure: str | None, mark: Xfail | None) -> str:
    """Return the status word for one outcome and append any problem to *problems*."""
    if failure is None:
        if mark is None:
            return "PASS"
        problems.append(f"{where}: XPASS (remove the mark: {mark.reason})")
        return "XPASS"
    if mark is None:
        problems.append(f"{where}: {failure}")
        return "FAIL"
    if mark.match not in failure:
        problems.append(f"{where}: WRONG-XFAIL (mark {mark.reason!r} expects {mark.match!r}):\n{failure}")
        return "WRONG-XFAIL"
    return f"XFAIL ({mark.reason}) — " + " | ".join(failure.splitlines()[:2])


def _run(ctx: Any, op: RoundTripOp, cases: Sequence[Case] = CASES, *, record: bool = False) -> None:
    op_key: RoundTripOp | RecordOp = _RECORD_OP_MAP[op] if record else op
    problems: list[str] = []
    for case in cases:
        marks: dict[str, Xfail | None] = {"accept": XFAILS.get((case.name, op_key))}
        if record:
            record_key = (case.name, _RECORD_OP_MAP[op])
            marks["reject"] = REJECT_XFAILS.get(record_key)
            marks["session"] = SESSION_REJECT_XFAILS.get(record_key)
            marks["unsaved"] = UNSAVED_REJECT_XFAILS.get(record_key)
        guards: list[str] = []
        try:
            with _case_doc(ctx, case) as doc:
                writes = assert_roundtrip(
                    ctx,
                    doc,
                    op,
                    host=case.host,
                    edit_word=case.edit_word,
                    plain_paragraph=case.plain_paragraph,
                    guard_out=guards,
                    record=record,
                    fresh_copy=functools.partial(_case_doc, ctx, case) if record else None,
                )
        except RecordedOutcomeError as exc:
            for outcome, mark in marks.items():
                status = _classify(problems, f"{case.name} ({outcome})", exc.failed.get(outcome), mark)
                print(f"[{op_key}] {case.name} {outcome}: {status}")
            continue
        except RoundtripMismatchError as exc:
            print(f"[{op_key}] {case.name}: {_classify(problems, case.name, str(exc), marks['accept'])}")
            continue
        except Exception as exc:
            problems.append(f"{case.name}: {type(exc).__name__}: {exc}")
            print(f"[{op_key}] {case.name}: ERROR ({type(exc).__name__})")
            continue
        if writes == 0:
            tag = f"n/a ({guards[0]})" if guards else "n/a"
            if any(marks.values()):
                reasons = ", ".join(mark.reason for mark in marks.values() if mark)
                problems.append(f"{case.name}: XFAIL mark on {tag} op (remove the mark: {reasons})")
                print(f"[{op_key}] {case.name}: XFAIL-ON-NA")
            else:
                print(f"[{op_key}] {case.name}: {tag}")
        elif any(marks.values()):
            for outcome, mark in marks.items():
                if mark:
                    label = f" ({outcome})" if record else ""
                    problems.append(f"{case.name}{label}: XPASS (remove the mark: {mark.reason})")
            print(f"[{op_key}] {case.name}: XPASS")
        else:
            print(f"[{op_key}] {case.name}: PASS")
    assert not problems, f"{op_key} roundtrip failures:\n" + "\n\n".join(problems)


def _skip_unless_roundtrip_full() -> None:
    if os.environ.get("WRITERAGENT_ROUNDTRIP_FULL") != "1":
        raise unittest.SkipTest("set WRITERAGENT_ROUNDTRIP_FULL=1")


@native_test(timeout=300)
def test_roundtrip_full_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "full")


@native_test(timeout=300)
def test_roundtrip_search_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "search")


@native_test(timeout=300)
def test_roundtrip_edit3_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "edit3")


@native_test(timeout=300)
def test_roundtrip_range_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "range")


@native_test(timeout=300)
def test_roundtrip_plain_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "plain")


@native_test(timeout=300)
def test_roundtrip_paragraph_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "paragraph", CASES + REDLINED_CORPUS_CASES)


@native_test(timeout=300)
def test_roundtrip_list_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "list")


@native_test(timeout=300)
def test_roundtrip_span_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "span", CASES + REDLINED_CORPUS_CASES)


@native_test(timeout=300)
def test_roundtrip_header_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "header")


@native_test(timeout=300)
def test_roundtrip_footer_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "footer")


@native_test(timeout=600)
def test_roundtrip_record_full_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "full", record=True)


@native_test(timeout=600)
def test_roundtrip_record_search_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "search", record=True)


@native_test(timeout=600)
def test_roundtrip_record_edit3_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "edit3", record=True)


@native_test(timeout=600)
def test_roundtrip_record_range_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "range", record=True)


@native_test(timeout=600)
def test_roundtrip_record_plain_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "plain", CASES + RECORD_PLAIN_CASES, record=True)


# Each body paragraph is written, then Accept and Reject are checked after an ODT reload, and Reject All is checked on two never-saved fresh copies.
# 2400s covers that work for the full matrix, including the redlined corpus documents.
@native_test(timeout=2400)
def test_roundtrip_record_paragraph_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "paragraph", CASES + REDLINED_CORPUS_CASES, record=True)


@native_test(timeout=600)
def test_roundtrip_record_list_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "list", record=True)


# Symmetric ODT baseline reloads and two never-saved fresh copies run for every case, and 1200s keeps slower runners inside the limit.
@native_test(timeout=1200)
def test_roundtrip_record_span_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "span", CASES + REDLINED_CORPUS_CASES, record=True)


@native_test(timeout=600)
def test_roundtrip_record_header_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "header", record=True)


@native_test(timeout=600)
def test_roundtrip_record_footer_uno(ctx: Any) -> None:
    _skip_unless_roundtrip_full()
    _run(ctx, "footer", record=True)


@native_test(nightly=True)
def test_roundtrip_unsaved_reject_runs_on_a_fresh_copy_uno(ctx: Any) -> None:
    """Reject All on a never-saved fresh copy is checked apart from the ODT-save outcomes.

    The ``start_value`` full write mirrors the ``_REJECT_START_VALUE`` / ``record_full`` row:
    the visible list label still differs, and this fails if that unsaved outcome is dropped.
    The ``body_text`` paragraph write fails ``reject`` and ``session`` only after an ODT
    save, so a stored copy would put ``unsaved`` in the failure and a never-stored copy does not.
    """
    start = next(case for case in CASES if case.name == "start_value")
    with _case_doc(ctx, start) as doc:
        try:
            assert_roundtrip(
                ctx,
                doc,
                "full",
                record=True,
                fresh_copy=functools.partial(_case_doc, ctx, start),
            )
        except RecordedOutcomeError as exc:
            assert "unsaved" in exc.failed, exc.failed
            assert "ListLabelString" in exc.failed["unsaved"], exc.failed["unsaved"]
        else:
            raise AssertionError("unsaved Reject All left the restarted list label unchanged")

    body = next(case for case in CASES if case.name == "body_text")
    with _case_doc(ctx, body) as doc:
        try:
            assert_roundtrip(
                ctx,
                doc,
                "paragraph",
                record=True,
                fresh_copy=functools.partial(_case_doc, ctx, body),
            )
        except RecordedOutcomeError as exc:
            assert "unsaved" not in exc.failed, exc.failed.get("unsaved")


@native_test(nightly=True)
def test_roundtrip_unsaved_reject_records_wrapped_uno_exception_uno(ctx: Any) -> None:
    """A PyUNO exception inside the never-saved fresh copy is stored as the unsaved outcome.

    The stand-in raises inside ``_case_doc``, so ``TestingFactory.native_doc`` re-raises it
    as ``RuntimeError`` with the UNO exception in ``__cause__``. That ``RuntimeError`` would
    otherwise leave ``assert_roundtrip``. ``reject`` and ``session`` may also be present:
    this ``body_text`` paragraph write fails those only after an ODT save.
    """
    body = next(case for case in CASES if case.name == "body_text")

    class _RaisingCopy:
        def setPropertyValue(self, _name: str, _value: Any) -> None:
            raise RuntimeException("fresh copy raised", None)

    @contextlib.contextmanager
    def fresh_copy() -> Iterator[_RaisingCopy]:
        with _case_doc(ctx, body):
            yield _RaisingCopy()

    with _case_doc(ctx, body) as doc:
        try:
            assert_roundtrip(ctx, doc, "paragraph", record=True, fresh_copy=fresh_copy)
        except RecordedOutcomeError as exc:
            assert "fresh copy raised" in exc.failed["unsaved"], exc.failed
        else:
            raise AssertionError("wrapped fresh-copy exception was not recorded as unsaved")


@native_test
@with_native_doc("writer")
@roundtrip
def test_roundtrip_after_search_edit_uno(ctx: Any, doc: Any) -> None:
    """Both entry points: a search edit leaves a document that still round-trips."""
    _build_body_text(doc)
    assert_roundtrip(ctx, doc)
    res = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "search", "old_content": "Closing", "content": "Final"}, doc_type="writer"
    )
    assert res.get("status") == "ok", res


@native_test
@with_native_doc("writer")
def test_roundtrip_table_cell_text_uno(ctx: Any, doc: Any) -> None:
    """Narrow body-only guard: full write-back preserves table cell text even while table formatting is xfailed."""
    _build_table(doc)
    assert_roundtrip(ctx, doc, "full", wide=False)


@native_test
@with_native_doc("writer")
def test_roundtrip_include_direct_detects_restatement_uno(ctx: Any, doc: Any) -> None:
    """Optional ``include_direct=True`` catches paragraph and character properties restated as direct."""
    paras = _seed(doc, [("Standard", "Restatement check")])
    inherited_snap = snapshot(doc, include_direct=False)
    direct_snap = snapshot(doc, include_direct=True)
    # Restate the paragraph's own inherited alignment as direct formatting.
    paras[0].setPropertyValue("ParaAdjust", paras[0].getPropertyValue("ParaAdjust"))
    assert snapshot(doc, include_direct=False) == inherited_snap
    assert snapshot(doc, include_direct=True) != direct_snap
    # Restate a character property's inherited value as direct formatting.
    after_para_direct = snapshot(doc, include_direct=True)
    _format(doc, paras[0], 0, 5, "CharWeight", 100.0)
    assert snapshot(doc, include_direct=False) == inherited_snap
    assert snapshot(doc, include_direct=True) != after_para_direct


def _wrap_content_control(doc: Any, para: Any, start: int, length: int) -> None:
    cur = _at(para, start, length)
    para.getText().insertTextContent(cur, doc.createInstance("com.sun.star.text.ContentControl"), True)


def _text_runs(para: dict[str, Any]) -> list[str]:
    return [run[2] for run in para["runs"] if run[0] == "text"]


@native_test
@with_native_doc("writer")
def test_roundtrip_snapshot_records_content_control_runs_uno(ctx: Any, doc: Any) -> None:
    """A formatting change inside a content control reaches the wide and visible snapshots."""
    del ctx
    paras = _seed(doc, [("Standard", "Lead INNER tail"), ("Standard", "Block inner words")])
    _wrap_content_control(doc, paras[0], 5, 5)
    _wrap_content_control(doc, body_paragraphs(doc.getText())[1], 0, len("Block inner words"))

    snap = snapshot(doc)
    inline, block = snap["body"]
    assert any(run[0] == "ContentControl" for run in inline["runs"]), inline["runs"]
    assert _text_runs(inline) == ["Lead ", "INNER", " tail"], inline["runs"]
    assert any(run[0] == "ContentControl" for run in block["runs"]), block["runs"]
    assert _text_runs(block) == ["Block inner words"], block["runs"]
    shown = visible(snap)
    assert "INNER" in "".join(_text_runs(shown["body"][0])), shown["body"][0]["runs"]
    assert "".join(_text_runs(shown["body"][1])) == "Block inner words", shown["body"][1]["runs"]

    before, before_shown = snapshot(doc), visible(snapshot(doc))
    _format(doc, body_paragraphs(doc.getText())[0], 5, 5, "CharWeight", 150.0)
    assert snapshot(doc) != before
    assert visible(snapshot(doc)) != before_shown
    before, before_shown = snapshot(doc), visible(snapshot(doc))
    block_para = body_paragraphs(doc.getText())[1]
    _format(doc, block_para, 0, len(block_para.getString()), "CharWeight", 150.0)
    assert snapshot(doc) != before
    assert visible(snapshot(doc)) != before_shown

    # Stretching the control over the bold tail must change the snapshot; the page looks the same.
    paras = _seed(doc, [("Standard", "Lead INNER tail")])
    _format(doc, paras[0], 0, 15, "CharWeight", 100.0)
    _format(doc, paras[0], 10, 5, "CharWeight", 150.0)
    _wrap_content_control(doc, paras[0], 5, 5)
    inner_wide, inner_basic, inner_shown = snapshot(doc), snapshot(doc, wide=False), visible(snapshot(doc))
    paras = _seed(doc, [("Standard", "Lead INNER tail")])
    _format(doc, paras[0], 0, 15, "CharWeight", 100.0)
    _format(doc, paras[0], 10, 5, "CharWeight", 150.0)
    _wrap_content_control(doc, paras[0], 5, 10)
    moved_wide, moved_basic, moved_shown = snapshot(doc), snapshot(doc, wide=False), visible(snapshot(doc))
    assert moved_wide != inner_wide, (inner_wide["body"][0]["runs"], moved_wide["body"][0]["runs"])
    assert moved_basic != inner_basic, (inner_basic["body"][0]["runs"], moved_basic["body"][0]["runs"])
    assert moved_shown == inner_shown, (inner_shown["body"][0]["runs"], moved_shown["body"][0]["runs"])


@native_test
@with_native_doc("writer")
def test_roundtrip_visible_ignores_what_a_reader_cannot_see_uno(ctx: Any, doc: Any) -> None:
    """``visible`` drops changes the page does not show and keeps the ones it does."""
    paras = _seed(doc, [("Standard", "plain words"), ("Standard", "\u6f22\u5b57"), ("Standard", "tail")])

    def seen(change: Callable[[], None]) -> bool:
        wide, shown = snapshot(doc), visible(snapshot(doc))
        change()
        assert snapshot(doc) != wide, "the change must reach the wide snapshot"
        return visible(snapshot(doc)) != shown

    # Bold for Chinese text on English words, bold on the space between two words, and a style of the same look.
    assert not seen(lambda: _format(doc, paras[0], 0, 5, "CharWeightAsian", 150.0))
    assert not seen(lambda: _format(doc, paras[0], 5, 1, "CharWeight", 150.0))
    assert not seen(lambda: paras[2].setPropertyValue("ParaKeepTogether", True))
    assert not seen(lambda: doc.getText().insertString(paras[2].getEnd(), "\xa0 ", False))
    assert seen(lambda: _format(doc, paras[1], 0, 2, "CharWeightAsian", 150.0))
    assert seen(lambda: _format(doc, paras[0], 0, 5, "CharWeight", 150.0))
    assert seen(lambda: paras[2].setPropertyValue("ParaBottomMargin", 247))
    # An underline as black as its text is the underline without a color; a red one is not.
    _format(doc, paras[0], 0, 5, "CharUnderline", 1)
    _format(doc, paras[0], 0, 5, "CharUnderlineColor", 0)
    assert not seen(lambda: _format(doc, paras[0], 0, 5, "CharUnderlineHasColor", True))
    assert seen(lambda: _format(doc, paras[0], 0, 5, "CharUnderlineColor", 0xFF0000))
    # At the end of a paragraph, a line break shows an empty line and an underlined tab a line to sign on.
    assert seen(lambda: doc.getText().insertControlCharacter(paras[2].getEnd(), LINE_BREAK, False))
    paras[2].setString("tail\t")
    assert seen(lambda: _format(doc, body_paragraphs(doc.getText())[2], 4, 1, "CharUnderline", 1))


@native_test
def test_roundtrip_mismatch_lists_visible_changes_uno(ctx: Any) -> None:
    """A failed comparison of two documents says which of its changes a reader would see."""
    for name, shown in (("CharWeightAsian", False), ("CharWeight", True)):
        with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
            paras = _seed(doc, [("Standard", "plain words")])
            before = snapshot(doc)
            _format(doc, paras[0], 0, 11, name, 150.0)
            try:
                _check_diff("search", "a paragraph", before, snapshot(doc))
            except RoundtripMismatchError as exc:
                assert exc.visible is not None and bool(exc.visible) == shown, (name, exc.visible)
            else:
                raise AssertionError(f"{name} did not reach the snapshot")


def _raise_on_write(path: Path) -> None:
    raise RuntimeError(f"cannot write {path.name}")


@native_test
def test_roundtrip_reports_setup_errors_per_case_uno(ctx: Any) -> None:
    """A case that fails while building its document is reported, and later cases still run."""
    cases = (Case("setup_boom_a", write=_raise_on_write), Case("setup_boom_b", write=_raise_on_write))
    try:
        _run(ctx, "full", cases)
    except AssertionError as exc:
        message = str(exc)
    else:
        raise AssertionError("_run did not report the setup errors")
    assert "setup_boom_a: RuntimeError" in message, message
    assert "setup_boom_b: RuntimeError" in message, message


def _state(*texts: str) -> dict[str, Any]:
    body = [{"text": text, "ParaStyleName": "Standard", "ListLabelString": ""} for text in texts]
    return {"body": body, "page_regions": {}, "notes": [], "frames": []}


@native_test
def test_roundtrip_recorded_outcomes_and_edits_uno(ctx: Any) -> None:
    """_check_recorded_outcomes collects both outcomes and _apply_text_edits fails on baseline mismatch."""
    del ctx
    expected = _state("A")
    try:
        _check_recorded_outcomes(
            "full",
            [("accept", expected, _state("B")), ("reject", expected, _state("C"))],
        )
    except RecordedOutcomeError as exc:
        assert set(exc.failed) == {"accept", "reject"}
        assert "after Accept All" in exc.failed["accept"]
        assert "after Reject All" in exc.failed["reject"]
    else:
        raise AssertionError("expected RecordedOutcomeError when both outcomes differ")

    try:
        _check_recorded_outcomes(
            "span",
            [("accept", expected, _state("A")), ("reject", expected, _state("C"))],
        )
    except RecordedOutcomeError as exc:
        assert list(exc.failed) == ["reject"]
        assert "after Reject All" in exc.failed["reject"]
    else:
        raise AssertionError("expected RecordedOutcomeError when reject differs")

    _check_recorded_outcomes(
        "full",
        [("accept", expected, _state("A")), ("reject", expected, _state("A"))],
    )

    mismatched_state = _state("Before", "alpha neighbor", "HOST alpha")
    try:
        _apply_text_edits(mismatched_state, [(1, "HOST alpha", "alpha", "beta")])
    except RuntimeError as exc:
        assert "body[1]" in str(exc)
    else:
        raise AssertionError("expected RuntimeError on baseline mismatch")

    clean_state = _state("Before", "HOST alpha", "After")
    updated = _apply_text_edits(clean_state, [(1, "HOST alpha", "alpha", "beta")])
    assert [entry["text"] for entry in updated["body"]] == ["Before", "HOST beta", "After"]
    assert [entry["text"] for entry in clean_state["body"]] == ["Before", "HOST alpha", "After"]

    sequential = _apply_text_edits(
        clean_state,
        [(1, "HOST alpha", "alpha", "beta"), (1, "HOST beta", "HOST beta", "DONE beta")],
    )
    assert [entry["text"] for entry in sequential["body"]] == ["Before", "DONE beta", "After"]


@native_test
def test_roundtrip_accept_allows_leftover_empty_paragraph_only_after_the_write_uno(ctx: Any) -> None:
    """Accept All drops one extra empty body paragraph directly after each written block."""
    del ctx

    def _p(text: str, label: str = "", style: str = "Standard") -> dict[str, str]:
        return {"text": text, "ParaStyleName": style, "ListLabelString": label}

    drop = _without_leftover_empty_paragraphs
    assert drop([_p("A"), _p("B")], [_p("A"), _p("B"), _p("")], [None]) == [_p("A"), _p("B")]
    assert drop([_p("A"), _p("B")], [_p("A"), _p(""), _p("B")], [1]) == [_p("A"), _p("B")]
    assert drop([_p("A"), _p("B")], [_p("A"), _p(""), _p("B")], [None]) == [_p("A"), _p(""), _p("B")]
    assert drop([_p("A"), _p("B")], [_p("A"), _p(""), _p(""), _p("B")], [1]) == [_p("A"), _p(""), _p(""), _p("B")]
    assert drop([_p("A"), _p("B")], [_p("A"), _p("B"), _p("")], []) == [_p("A"), _p("B"), _p("")]
    assert drop([_p("A"), _p("B")], [_p("A"), _p(""), _p("C")], [1]) == [_p("A"), _p(""), _p("C")]
    assert drop([_p("A"), _p(""), _p("B")], [_p("A"), _p("B"), _p("")], [None]) == [_p("A"), _p("B"), _p("")]
    assert drop([_p("A")], [_p("A"), _p(" ")], [None]) == [_p("A"), _p(" ")]
    assert drop([_p("A"), _p(""), _p("B")], [_p("A"), _p(""), _p(""), _p("B")], [1]) == [_p("A"), _p(""), _p("B")]
    assert drop([_p("A"), _p("B")], [_p("A"), _p(""), _p("B"), _p("")], [1, None]) == [_p("A"), _p("B")]
    # The leftover is removed; the later item keeps the label the write left on it.
    assert drop(
        [_p("A", "1."), _p("B", "2.")],
        [_p("A", "1."), _p("", "2."), _p("B", "3.")],
        [1],
    ) == [_p("A", "1."), _p("B", "3.")]
    expected_table = ("table", [("A1", [_p("cell", style="Table Heading")])])
    actual_table = ("table", [("A1", [_p("cell", style="Table Contents")])])
    assert drop([expected_table], [actual_table, _p("")], [None]) == [actual_table]
    # The leftover comes before an empty paragraph of another style.
    assert drop(
        [_p("X"), _p("", style="Heading 1"), _p("Y")],
        [_p("X"), _p(""), _p("", style="Heading 1"), _p("Y")],
        [1],
    ) == [_p("X"), _p("", style="Heading 1"), _p("Y")]
    assert drop(
        [_p("A"), _p(""), _p("B")],
        [_p("A"), _p("", style="Heading 1"), _p("B")],
        [1],
    ) == [_p("A"), _p("", style="Heading 1"), _p("B")]

    # Slots are Accept-baseline indices. A wholly struck paragraph earlier in the live
    # body must not leave the slot one past the written paragraph.
    slots = _slots_in_accept_baseline
    assert slots([_p("A"), _p("B"), _p("C")], ["A", "B", "C"], [0], set()) == [1]
    assert slots([_p("A"), _p("B")], ["A", "B"], [1], set()) == [None]
    assert slots([_p("A"), _p("A"), _p("B")], ["A", "A", "B"], [1], set()) == [2]
    # Live body [A, struck, B, C]; Accept baseline drops the struck paragraph.
    assert slots([_p("A"), _p("B"), _p("C")], ["A", "X", "B", "C"], [2], {1}) == [2]
    assert slots([_p("A"), _p("A"), _p("C")], ["A", "X", "A", "C"], [0], {1}) == [1]
    assert slots([_p("A"), _p("A"), _p("C")], ["A", "X", "A", "C"], [2], {1}) == [2]
    # The written paragraph's own deleted words are gone from the baseline.
    assert slots(
        [_p("A"), _p("warehouse."), _p("End.")],
        ["A", "X", "Delivery occurs at the old warehouse.", "End."],
        [2],
        {1},
    ) == [2]
    assert slots([_p("A"), _p("B")], ["A", "B"], [0, 1], set()) == [1, None]
    # Repeated text: the first live "B" is the first baseline "B", so the leftover sits after it.
    assert slots([_p("A"), _p("B"), _p("B"), _p("C")], ["deleted", "A", "B", "B", "C"], [2], {0}) == [2]
    assert drop(
        [_p("A"), _p("B"), _p("B"), _p("C")],
        [_p("A"), _p("B"), _p(""), _p("B"), _p("C")],
        [2],
    ) == [_p("A"), _p("B"), _p("B"), _p("C")]
    assert drop(
        [_p("A"), _p("B"), _p("B"), _p("C")],
        [_p("A"), _p("B"), _p("B"), _p(""), _p("C")],
        [2],
    ) == [_p("A"), _p("B"), _p("B"), _p(""), _p("C")]
    # A struck paragraph Accept All keeps as "" still occupies a baseline index.
    assert slots([_p(""), _p("B"), _p("B"), _p("C")], ["X", "B", "B", "C"], [2], {0}) == [3]


@native_test
def test_roundtrip_xfail_mark_must_match_failure_uno(ctx: Any) -> None:
    """A mark whose match is absent from the failure is WRONG-XFAIL; pass, fail and xpass stay distinct."""
    del ctx
    mark = Xfail("the named gap", "ParaBottomMargin")
    problems: list[str] = []
    assert _classify(problems, "image (accept)", "body[0].ParaBottomMargin: 0 -> 499", mark).startswith("XFAIL")
    assert problems == []

    problems = []
    assert _classify(problems, "image (accept)", "notes: length 1 -> 0", mark) == "WRONG-XFAIL"
    assert len(problems) == 1
    assert "ParaBottomMargin" in problems[0]
    assert "the named gap" in problems[0]

    problems = []
    assert _classify(problems, "image", "notes: length 1 -> 0", None) == "FAIL"
    assert problems == ["image: notes: length 1 -> 0"]

    problems = []
    assert _classify(problems, "image (accept)", None, mark) == "XPASS"
    assert problems == ["image (accept): XPASS (remove the mark: the named gap)"]

    problems = []
    assert _classify(problems, "image", None, None) == "PASS"
    assert problems == []


@native_test
def test_roundtrip_outcome_state_reads_style_and_label_uno(ctx: Any) -> None:
    """Recorded Reject comparison reads paragraph style and list label from the document."""
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        _seed(doc, [("Heading 1", "Title"), ("Standard", "One", _LIST_PROPS), ("Standard", "Two", _LIST_PROPS)])
        state = outcome_state(snapshot(doc))
        body = state["body"]
        assert body[0]["ParaStyleName"] == "Heading 1"
        assert body[1:] == [
            {"text": "One", "ParaStyleName": "Standard", "ListLabelString": "1."},
            {"text": "Two", "ParaStyleName": "Standard", "ListLabelString": "2."},
        ]
        actual = copy.deepcopy(state)
        actual["body"][2]["ListLabelString"] = "1."
        try:
            _check_recorded_outcomes("full", [("reject", state, actual)])
        except RecordedOutcomeError as exc:
            assert "ListLabelString" in exc.failed["reject"]
        else:
            raise AssertionError("expected RecordedOutcomeError when a list label differs")


@native_test
def test_roundtrip_full_keeps_paragraph_anchored_frame_uno(ctx: Any) -> None:
    """A full write keeps a paragraph-anchored frame, its text and inner style, and adds no paragraph (FRAMES-07).

    The anchor's bottom margin (A8, ``_PARA_BOTTOM_MARGIN``) is the only remaining difference.
    """
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        _build_frame_at_paragraph(doc)
        before = snapshot(doc, include_direct=False, wide=True)
        read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
        assert read.get("status") == "ok", read
        wrote = TestingFactory.execute_tool(
            doc, ctx, "apply_content", {"target": "full_document", "content": read["content"]}, doc_type="writer"
        )
        assert wrote.get("status") == "ok", wrote
        after = snapshot(doc, include_direct=False, wide=True)
        diffs = [d for d in differences(before, after) if not d.startswith("body[0].ParaBottomMargin:")]
        assert diffs == [], diffs


@native_test(nightly=True)
def test_roundtrip_record_whole_highlight_reject_uno(ctx: Any) -> None:
    """Recorded search/range writes on a whole-paragraph highlighted line do not double text on Reject All."""
    for op in ("search", "range"):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            _build_para_whole_highlight(doc)
            texts = [p.getString() for p in body_paragraphs(doc.getText())]
            assert assert_roundtrip(ctx, doc, op, host="Highlighted line", record=True) == 1
            assert doc.getRedlines().getCount() == 0
            assert [p.getString() for p in body_paragraphs(doc.getText())] == texts


@native_test
def test_roundtrip_record_at_paragraph_frame_reject_uno(ctx: Any) -> None:
    """Recorded search write over a list item with an AT_PARAGRAPH frame drops the pasted copy on Reject All."""
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        _build_frame_in_list_item(doc)
        doc.setPropertyValue("RecordChanges", True)
        read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
        assert read.get("status") == "ok", read
        span = block_span_for(content_str(read.get("content")), "Two with frame")
        assert span is not None
        para = body_elements(doc.getText())[1]
        wrote = TestingFactory.execute_tool(
            doc, ctx, "apply_content",
            {"target": "search", "old_content": para.getString(), "content": span[2]},
            doc_type="writer",
        )
        assert wrote.get("status") == "ok", wrote
        reject_all_changes(doc, ctx)
        assert sorted(doc.getTextFrames().getElementNames()) == ["Frame1"]
        assert [p.getString() for p in body_elements(doc.getText())] == ["One", "Two with frame", "Three"]
