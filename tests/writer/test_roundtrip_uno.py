# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write identity suite for Writer ``get_content`` -> ``apply_content``.

One ``@native_test`` per operation (``full``, ``search``, ``edit3``, ``range``, ``plain``,
``paragraph``, ``list``, ``span``) runs every fixture case and reports all failures together.
Known master gaps carry strict ``xfail`` entries in ``XFAILS`` keyed by ``(fixture, op)`` to
the finding id: an expected failure prints ``XFAIL``, while an unexpected pass fails so fixed
rows are removed promptly.
"""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.awt.FontSlant import ITALIC
from com.sun.star.style.BreakType import COLUMN_BEFORE, PAGE_AFTER, PAGE_BEFORE
from com.sun.star.style.TabAlign import LEFT as TAB_LEFT, RIGHT as TAB_RIGHT
from com.sun.star.text.ControlCharacter import LINE_BREAK, PARAGRAPH_BREAK
from com.sun.star.text.PageNumberType import NEXT as PAGE_NEXT
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PAGE, AT_PARAGRAPH
from com.sun.star.util import DateTime

from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, logo_32_path, with_native_doc
from tests.writer.corpus_fixture import (
    LETTER,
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
from tests.writer.doc_builders import body_elements, body_paragraphs, insert_named_table, seed_styled_body
from tests.writer.roundtrip import RoundTripOp, RoundtripMismatchError, assert_roundtrip, roundtrip, snapshot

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
    plain_sentence: tuple[str, str, str, str] | None = None
    has_list: bool = False
    skip_ops: frozenset[RoundTripOp] = frozenset()


_NO_EDIT3: frozenset[RoundTripOp] = frozenset({"edit3"})
_TABLE_ONLY: frozenset[RoundTripOp] = frozenset({"search", "edit3", "range", "plain", "paragraph", "span"})
_NO_SPAN: frozenset[RoundTripOp] = frozenset({"span"})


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


def _style_case(style_name: str) -> Callable[[Any], None]:
    def build(doc: Any) -> None:
        _paragraph_style(doc, style_name)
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


def _build_para_style_names(doc: Any) -> None:
    for name in ("Heading1", "P1", "Art.25.Text"):
        _paragraph_style(doc, name, ParaLeftMargin=600)
    _seed(
        doc,
        [
            ("Standard", "Intro paragraph"),
            ("Heading1", "Literal Heading1 paragraph"),
            ("P1", "Named P1 style paragraph"),
            ("Art.25.Text", "Hex dotted style paragraph"),
            ("Standard", "Closing paragraph"),
        ],
    )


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
    c1 = doc.createInstance("com.sun.star.text.textfield.Annotation")
    c1.setPropertyValue("Author", "Alice")
    c1.setPropertyValue("Content", "Point note")
    doc.getText().insertTextContent(_at(paras[0], 5), c1, False)

    c2 = doc.createInstance("com.sun.star.text.textfield.Annotation")
    c2.setPropertyValue("Author", "Bob")
    c2.setPropertyValue("Content", "Range note")
    doc.getText().insertTextContent(_at(paras[1], 15, len("target phrase")), c2, True)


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
            ("Standard", ""),
        ],
    )
    doc.getText().insertControlCharacter(paras[2].getEnd(), LINE_BREAK, False)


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
    Case("whole_paragraph_format", build=_build_whole_paragraph_format, skip_ops=_NO_EDIT3),
    Case("char_formats", build=_build_char_formats, skip_ops=_NO_EDIT3 | _NO_SPAN),
    Case("strikethrough", build=_build_strikethrough, skip_ops=_NO_EDIT3 | _NO_SPAN),
    Case("superscript", build=_build_superscript, skip_ops=_NO_EDIT3 | _NO_SPAN),
    Case("tab", build=_build_tab, skip_ops=_NO_EDIT3),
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
        has_list=True,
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
        has_list=True,
        skip_ops=_NO_EDIT3,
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
        has_list=True,
        skip_ops=_NO_EDIT3,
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
        has_list=True,
        skip_ops=_NO_EDIT3,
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
        has_list=True,
        skip_ops=_NO_EDIT3,
    ),
    Case(
        "unnumbered_entry",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "unnumbered", {**_LIST_PROPS, "NumberingIsNumber": False}), ("Standard", "Two", _LIST_PROPS)]),
        host="unnumbered",
        has_list=True,
    ),
    Case(
        "interrupted_list",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "Middle"), ("Standard", "Two", _LIST_PROPS)]),
        host="Middle",
        has_list=True,
    ),
    Case(
        "start_value",
        build=lambda d: _seed(d, [("Standard", "Five", {**_LIST_PROPS, "ParaIsNumberingRestart": True, "NumberingStartValue": 5}), ("Standard", "Six", _LIST_PROPS)]),
        host="Five",
        has_list=True,
        skip_ops=_NO_EDIT3,
    ),
    Case(
        "empty_list_item",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "", _LIST_PROPS), ("Standard", "Three", _LIST_PROPS)]),
        host="Three",
        has_list=True,
        skip_ops=_NO_EDIT3,
    ),
    Case("list_paragraph_style", build=_build_list_paragraph_style, host="LP two", has_list=True),
    Case("numbered_style_pn", build=_build_numbered_style_pn, host="Clause B", has_list=True),
    Case("numbered_style_numbering_off", build=_build_numbered_style_off, host="No number", has_list=True),
    Case("image_in_list_item", build=_build_image_in_list_item, host="Two with pic", has_list=True),
    Case("frame_in_list_item", build=_build_frame_in_list_item, host="Two with frame", has_list=True),
    Case("link_in_list_item", build=_build_link_in_list_item, host="Link here", has_list=True, skip_ops=_NO_EDIT3),
    Case("image_as_char", build=_build_image_as_char, skip_ops=_NO_EDIT3),
    Case("image_at_char", build=_build_image_at_char, skip_ops=_NO_EDIT3),
    Case("frame_at_paragraph", build=_build_frame_at_paragraph, skip_ops=_NO_EDIT3),
    Case("table", build=_build_table, skip_ops=_TABLE_ONLY),
    Case("word_lists_docx", write=write_word_lists, host="Second", has_list=True),
    Case("letter_docx", write=LETTER.write, host="agreement"),
    # Word-origin .docx fixtures
    Case(
        "word_contract_docx",
        write=write_word_contract,
        host="ACME Corp",
        edit_word=("ACME", "Beta"),
        plain_sentence=(
            '"Supplier" means Beta Corp - the seller\'s parent.',
            '"Supplier" means Delta Corp - the seller\'s parent.',
            "Beta",
            "Delta",
        ),
        skip_ops=_NO_SPAN,
    ),
    Case("word_legal_headings_docx", write=write_word_legal_headings, host="Direct outline", skip_ops=_NO_SPAN),
    Case("word_shared_abstract_docx", write=write_word_shared_abstract, host="Beta two", has_list=True, skip_ops=_NO_SPAN),
    Case("word_sections_docx", write=write_word_sections, host="Clause three", skip_ops=_NO_SPAN),
    Case("word_shapes_docx", write=write_word_shapes, host="Text box HOST", skip_ops=_NO_SPAN),
    Case("word_run_features_docx", write=write_word_run_features, host="force majeure", skip_ops=_NO_SPAN),
    Case("word_bidi_docx", write=write_word_bidi, host="هذا نص", edit_word=("عادي", "جديد"), skip_ops=_NO_SPAN),
    Case("word_cjk_ruby_docx", write=write_word_cjk_ruby, host="ルビ", edit_word=("ルビ", "振り"), skip_ops=_NO_SPAN),
    Case("word_content_controls_docx", write=write_word_content_controls, host="SDT client", skip_ops=_NO_SPAN),
    # Lists (UNO)
    Case("hier3_named_list", build=_build_hier3_named_list, host="Delta subsub", has_list=True, skip_ops=_NO_SPAN),
    Case("auto_list_alpha", build=_build_auto_list_alpha, host="Charlie item", has_list=True, skip_ops=_NO_SPAN),
    Case("apply_content_ol", build_ctx=_build_apply_content_ol, host="Step two", has_list=True, skip_ops=_NO_SPAN),
    Case("list_in_cell_frame_footnote", build=_build_list_in_cell_frame_footnote, host="Alpha two", has_list=True, skip_ops=_NO_SPAN),
    Case("doc_ending_in_list", build=_build_doc_ending_in_list, host="Last item", has_list=True, skip_ops=_NO_EDIT3 | _NO_SPAN),
    # Paragraph properties
    Case("para_direct_props", build=_build_para_direct_props, host="Bravo carries", skip_ops=_NO_SPAN),
    Case("para_style_names", build=_build_para_style_names, host="Hex dotted", skip_ops=_NO_SPAN),
    Case("para_bordered_pair", build=_build_para_bordered_pair, host="Boxed one", skip_ops=_NO_SPAN),
    Case("para_whole_highlight", build=_build_para_whole_highlight, host="Highlighted line", skip_ops=_NO_SPAN),
    # Notes and fields
    Case("footnote_mid_and_end", build=_build_footnote_mid_and_end, host="HOST note", edit_word=("HOST", "HOSTx"), skip_ops=_NO_SPAN),
    Case("ten_footnotes", build=_build_ten_footnotes, host="clause here", edit_word=("Tenth", "Tenthx"), skip_ops=_NO_SPAN),
    Case(
        "comments_point_and_range",
        build=_build_comments_point_and_range,
        host="HOST commented",
        edit_word=("HOST", "HOSTx"),
        plain_sentence=(
            "HOSTx commented target phrase and tail.",
            "HOSTxx commented target phrase and tail.",
            "HOSTx",
            "HOSTxx",
        ),
        skip_ops=_NO_SPAN,
    ),
    Case("range_bookmark_xref", build=_build_range_bookmark_xref, host="HOST reference", edit_word=("HOST", "HOSTx"), skip_ops=_NO_SPAN),
    Case("fields_date_page_user", build=_build_fields_date_page_user, host="HOST fields", edit_word=("HOST", "HOSTx"), skip_ops=_NO_SPAN),
    # Tables
    Case("table_rich_heading", build=_build_table_rich_heading, skip_ops=_TABLE_ONLY),
    Case("table_number_formula", build=_build_table_number_formula, skip_ops=_TABLE_ONLY),
    Case("table_merged_header", build=_build_table_merged_header, skip_ops=_TABLE_ONLY),
    Case("table_nested_and_multipar", build=_build_table_nested_and_multipar, skip_ops=_TABLE_ONLY),
    # Frames and objects
    Case("image_picture1_offset0", build=_build_image_picture1_offset0, host="HOST pic", skip_ops=_NO_SPAN),
    Case("image_at_page", build=_build_image_at_page, host="HOST pagepic", skip_ops=_NO_SPAN),
    Case("frame_as_and_at_char", build=_build_frame_as_and_at_char, host="paragraph here", skip_ops=_NO_SPAN),
    Case("custom_shape_text", build=_build_custom_shape_text, host="HOST shape", skip_ops=_NO_SPAN),
    Case("math_formulas", build=_build_math_formulas, host="HOST math", skip_ops=_NO_EDIT3 | _NO_SPAN),
    # Page structure
    Case("page_breaks_seven", build=_build_page_breaks_seven, host="Gamma three", skip_ops=_NO_SPAN),
    Case("sections_plain_hidden_lead", build=_build_sections_plain_hidden_lead, host="Plain two", skip_ops=_NO_SPAN),
    Case("header_tabs_fields", build=_build_header_tabs_fields, host="HOST body", skip_ops=_NO_SPAN),
    # Text & ruby
    Case("text_spaces_and_tabs", build=_build_text_spaces_and_tabs, host="value one", skip_ops=_NO_SPAN),
    Case("text_escapes_and_breaks", build=_build_text_escapes_and_breaks, host=r"C:\new\table.txt", skip_ops=_NO_SPAN),
    Case("text_unicode_astral", build=_build_text_unicode_astral, host="cafe\u0301", skip_ops=_NO_SPAN),
    Case("ruby_japanese", build=_build_ruby_japanese, host="失礼です", edit_word=("失礼", "丁寧"), skip_ops=_NO_SPAN),
    # Headings
    Case("empty_heading", build=_build_empty_heading, host="Chapter Two", skip_ops=_NO_EDIT3 | _NO_SPAN),
    Case("list_numbered_headings", build=_build_list_numbered_headings, host="Section A", has_list=True, skip_ops=_NO_SPAN),
    Case("toc_in_middle", build=_build_toc_in_middle, host="After TOC", skip_ops=_NO_SPAN),
)

# --- Strict xfail table keyed (fixture, op) -> finding id ------------------

_OP_XFAIL: dict[RoundTripOp, str] = {
    "span": "WHITESPACE-02/SPLIT_TAIL: selection ending inside a paragraph splits that paragraph",
}

_LIST_SELECTION = "LISTS-12: a selection of several list items is written back with only the first item numbered"
_HEADING_SPACING = "PARAGRAPH-02: headings are written back with altered top/bottom margin and line spacing"
_STRIKE = "CHARACTER-03: strikethrough is dropped on read"
_SUPER = "CHARACTER-03: superscript is dropped on read"
_NON_ASCII_STYLE = "PARAGRAPH-07: a style name with non-ASCII letters drops data-lo-style"
_NUMBERING_OFF = "LISTS-11: a paragraph whose numbered style has numbering switched off is written back numbered"
_IMAGE_SPACING = "FRAMES-14: a paragraph holding an image gains a 0.5 cm bottom margin"
_FRAME_SPLIT = "FRAMES-05: a paragraph-anchored text frame adds an extra paragraph or duplicates on block write"
_PICTURE1 = "FRAMES-03: picture named 'Picture 1' is refused on block/full write"
_ASTRAL = "WHITESPACE-12: astral character U+2000B is deleted by HTML import"
_RUBY_OKURIGANA = "SCRIPTS-02: Japanese ruby placement deletes repeated okurigana"
_RUBY_ATTRS = "SCRIPTS-03: Word ruby alignment and char style are dropped on write-back"
_ESCAPES = "WHITESPACE-03/13: expand_escapes rewrites literal \\n/\\t and \\(x\\) in prose"
_TABS = "WHITESPACE-04: tabs with stops or without stops degrade to nbsp/space on read"
_RUN_FEATURES = "CHARACTER-01..08: character styles, caps, hidden text, highlight and underline kinds are lost"
_HIGHLIGHT = "PARAGRAPH-06: whole-paragraph highlight converts to paragraph shading or drops"
_OUTLINE_LEVEL = "HEADINGS-04: direct OutlineLevel on a non-heading paragraph is dropped"
_COMMENTS = "NOTES-02/R7: comments become [ANNOTATION] text or are deleted on block write"
_FOOTNOTES = "NOTES-01/R7: footnotes/endnotes become body text or are refused/dropped on block write"
_FIELDS = "NOTES-06/07: fields outside the supported subset become static text or fail search match"
_XREF = "NOTES-04/06: range bookmarks collapse to points and cross-references degrade"
_SDT = "NOTES-08/R7: Word content controls cannot be rewritten with block HTML or lose fields"
_WORD_SHAPES = "FRAMES-01/03/06: Word floating picture, text box and group shapes fail or duplicate"
_PARA_STYLE_NAMES = "PARAGRAPH-03/08/09: Heading1/P1/Art.25.Text style names collide or decode wrongly"
_BORDERED = "PARAGRAPH-05: consecutive bordered paragraphs lose their style via _borderStart/_borderEnd"
_LIST_HEADINGS = "HEADINGS-17: list-numbered headings lose numbering or mint extra bookmarks"

XFAILS: dict[tuple[str, RoundTripOp], str] = {
    # --- W1 full ---
    ("whole_paragraph_format", "full"): "PARAGRAPH-06: whole-paragraph char formatting in data-lo-para is not applied",
    ("strikethrough", "full"): _STRIKE,
    ("superscript", "full"): _SUPER,
    ("tab", "full"): _TABS,
    ("headings", "full"): _HEADING_SPACING,
    ("style_non_ascii", "full"): _NON_ASCII_STYLE,
    ("adjacent_list_ids", "full"): "LISTS-08: adjacent lists with separate list ids merge into one list",
    ("empty_list_item", "full"): "LISTS-10: an empty list item is written back with a space",
    ("numbered_style_numbering_off", "full"): _NUMBERING_OFF,
    ("frame_in_list_item", "full"): _FRAME_SPLIT,
    ("image_as_char", "full"): _IMAGE_SPACING,
    ("image_at_char", "full"): _IMAGE_SPACING,
    ("frame_at_paragraph", "full"): _FRAME_SPLIT,
    ("table", "full"): "TABLES-01/09/11: table name, width and borders change on full write",
    ("word_contract_docx", "full"): "NOTES-02/04/06: contract bookmarks, REF field, comment and tab degrade on full write",
    ("word_legal_headings_docx", "full"): "HEADINGS-03/04: legal headings margins and direct OutlineLevel degrade",
    ("word_sections_docx", "full"): "PAGE-01: page breaks and section switches are dropped on full write",
    ("word_shapes_docx", "full"): _WORD_SHAPES,
    ("word_run_features_docx", "full"): _RUN_FEATURES,
    ("word_bidi_docx", "full"): "SCRIPTS-05/06/07: RTL writing mode and complex-script runs are lost on full write",
    ("word_cjk_ruby_docx", "full"): _RUBY_ATTRS,
    ("word_content_controls_docx", "full"): _SDT,
    ("auto_list_alpha", "full"): "LISTS-03: automatic (a) list format and restart are dropped on full write",
    ("apply_content_ol", "full"): "LISTS-02/03: automatic <ol> margins and identity change on full write",
    ("list_in_cell_frame_footnote", "full"): "LISTS-06/07/09: lists in cell, frame and footnote misalign and drop notes",
    ("para_direct_props", "full"): "PARAGRAPH-02/SCRIPTS-08: direct paragraph properties (keep, tabs, outline, grid) are dropped",
    ("para_style_names", "full"): _PARA_STYLE_NAMES,
    ("para_bordered_pair", "full"): _BORDERED,
    ("para_whole_highlight", "full"): _HIGHLIGHT,
    ("footnote_mid_and_end", "full"): _FOOTNOTES,
    ("ten_footnotes", "full"): _FOOTNOTES,
    ("comments_point_and_range", "full"): _COMMENTS,
    ("range_bookmark_xref", "full"): _XREF,
    ("fields_date_page_user", "full"): _FIELDS,
    ("table_rich_heading", "full"): "TABLES-01/09/10: rich table name, repeat-headline, borders and cell formatting are lost",
    ("table_number_formula", "full"): "TABLES-02/09/11: table number/formula cells become text and width/name change",
    ("table_merged_header", "full"): "TABLES-05/09/11: merged header table name, width and borders change",
    ("table_nested_and_multipar", "full"): "TABLES-04/09/11: nested table and fixed-width table name/width change",
    ("image_picture1_offset0", "full"): _PICTURE1,
    ("image_at_page", "full"): "FRAMES-13: page-anchored picture moves into a new paragraph on full write",
    ("frame_as_and_at_char", "full"): "FRAMES-05/09: as-character/to-character frames and blank-line frame degrade",
    ("custom_shape_text", "full"): "FRAMES-01: drawing CustomShape is dropped on full write",
    ("math_formulas", "full"): "FRAMES-10/11/12: inline Math formulas gain surrounding spaces or become text",
    ("page_breaks_seven", "full"): "PAGE-01: page breaks, column breaks and page-style switches are dropped",
    ("sections_plain_hidden_lead", "full"): "PAGE-04: hidden section refuses full_document write",
    ("text_spaces_and_tabs", "full"): "WHITESPACE-04/05: eight leading spaces become a tab and tabs with stops degrade",
    ("text_escapes_and_breaks", "full"): _ESCAPES,
    ("text_unicode_astral", "full"): _ASTRAL,
    ("empty_heading", "full"): "HEADINGS-01: empty heading is deleted on full write",
    ("list_numbered_headings", "full"): _LIST_HEADINGS,
    ("toc_in_middle", "full"): "HEADINGS-06: document with TOC refuses full_document write with DOCUMENT_INDEX",
    # --- W2 search ---
    ("strikethrough", "search"): _STRIKE,
    ("superscript", "search"): _SUPER,
    ("style_non_ascii", "search"): _NON_ASCII_STYLE,
    ("adjacent_list_ids", "search"): "LISTS-08: list restart flag changes on single-block write",
    ("unnumbered_entry", "search"): "LISTS-11: unnumbered list entry duplicates previous item on block search write",
    ("numbered_style_numbering_off", "search"): _NUMBERING_OFF,
    ("image_in_list_item", "search"): "FRAMES-05: image in list item adds an extra blank paragraph on block write",
    ("frame_in_list_item", "search"): _FRAME_SPLIT,
    ("word_legal_headings_docx", "search"): _OUTLINE_LEVEL,
    ("word_shapes_docx", "search"): _WORD_SHAPES,
    ("word_run_features_docx", "search"): _RUN_FEATURES,
    ("word_cjk_ruby_docx", "search"): _RUBY_ATTRS,
    ("word_content_controls_docx", "search"): _SDT,
    ("para_direct_props", "search"): "PARAGRAPH-02: direct OutlineLevel and orphans/widows change on block write",
    ("para_style_names", "search"): _PARA_STYLE_NAMES,
    ("para_bordered_pair", "search"): _BORDERED,
    ("para_whole_highlight", "search"): _HIGHLIGHT,
    ("footnote_mid_and_end", "search"): _FOOTNOTES,
    ("ten_footnotes", "search"): _FOOTNOTES,
    ("comments_point_and_range", "search"): _COMMENTS,
    ("range_bookmark_xref", "search"): _XREF,
    ("fields_date_page_user", "search"): _FIELDS,
    ("image_picture1_offset0", "search"): _PICTURE1,
    ("frame_as_and_at_char", "search"): "FRAMES-05: as-character/to-character frames duplicate or fail search match",
    ("math_formulas", "search"): "FRAMES-10/11: paragraph with inline Math fails search match or alters spacing",
    ("text_spaces_and_tabs", "search"): _TABS,
    ("text_escapes_and_breaks", "search"): _ESCAPES,
    ("text_unicode_astral", "search"): _ASTRAL,
    ("empty_heading", "search"): _HEADING_SPACING,
    ("list_numbered_headings", "search"): _LIST_HEADINGS,
    # --- W3 edit3 ---
    ("style_non_ascii", "edit3"): _NON_ASCII_STYLE,
    ("numbered_style_numbering_off", "edit3"): _NUMBERING_OFF,
    ("frame_in_list_item", "edit3"): _FRAME_SPLIT,
    ("word_lists_docx", "edit3"): "LISTS-01: multi-block write across nested Word list drops level or inserts paragraph",
    ("word_contract_docx", "edit3"): "NOTES-04/06/R5: multi-block write across contract heading/REF field alters bookmark or field",
    ("word_legal_headings_docx", "edit3"): _OUTLINE_LEVEL,
    ("word_sections_docx", "edit3"): "PAGE-02: multi-block write drops pageBreakBefore on paragraphs 2+",
    ("word_shapes_docx", "edit3"): _WORD_SHAPES,
    ("word_run_features_docx", "edit3"): _RUN_FEATURES,
    ("word_bidi_docx", "edit3"): "SCRIPTS-05/06: multi-block write drops RTL writing mode and complex-script runs",
    ("word_cjk_ruby_docx", "edit3"): _RUBY_ATTRS,
    ("word_content_controls_docx", "edit3"): _SDT,
    ("hier3_named_list", "edit3"): "LISTS-01: multi-block write of level-2 siblings drops NumberingLevel to 0",
    ("auto_list_alpha", "edit3"): "LISTS-03: multi-block write of automatic (a) list drops format and restart",
    ("apply_content_ol", "edit3"): "LISTS-02: multi-block write of automatic <ol> splits list numbering",
    ("para_direct_props", "edit3"): "PARAGRAPH-02/SCRIPTS-08: multi-block write drops direct properties on paragraph 2",
    ("para_style_names", "edit3"): _PARA_STYLE_NAMES,
    ("para_bordered_pair", "edit3"): _BORDERED,
    ("para_whole_highlight", "edit3"): _HIGHLIGHT,
    ("footnote_mid_and_end", "edit3"): _FOOTNOTES,
    ("ten_footnotes", "edit3"): _FOOTNOTES,
    ("comments_point_and_range", "edit3"): _COMMENTS,
    ("range_bookmark_xref", "edit3"): "NOTES-08: anchor range enclosing field refuses with OBJECT_IN_ANCHOR_RANGE",
    ("fields_date_page_user", "edit3"): "NOTES-08: anchor range enclosing fields refuses with OBJECT_IN_ANCHOR_RANGE",
    ("image_picture1_offset0", "edit3"): _PICTURE1,
    ("frame_as_and_at_char", "edit3"): "FRAMES-05: multi-block write over frames duplicates or drops frames",
    ("custom_shape_text", "edit3"): "FRAMES-01: multi-block write drops CustomShape anchored to paragraph 2",
    ("page_breaks_seven", "edit3"): "PAGE-02: multi-block write drops PageDescName and PageNumberOffset on paragraph 2",
    ("text_spaces_and_tabs", "edit3"): _TABS,
    ("text_escapes_and_breaks", "edit3"): _ESCAPES,
    ("text_unicode_astral", "edit3"): _ASTRAL,
    ("ruby_japanese", "edit3"): _RUBY_OKURIGANA,
    ("list_numbered_headings", "edit3"): _LIST_HEADINGS,
    # --- W4 range ---
    ("strikethrough", "range"): _STRIKE,
    ("superscript", "range"): _SUPER,
    ("style_non_ascii", "range"): _NON_ASCII_STYLE,
    ("numbered_style_numbering_off", "range"): _NUMBERING_OFF,
    ("image_in_list_item", "range"): "FRAMES-05: range write of image in list item inserts an extra paragraph",
    ("word_legal_headings_docx", "range"): _OUTLINE_LEVEL,
    ("word_shapes_docx", "range"): _WORD_SHAPES,
    ("word_run_features_docx", "range"): _RUN_FEATURES,
    ("word_cjk_ruby_docx", "range"): _RUBY_ATTRS,
    ("word_content_controls_docx", "range"): _SDT,
    ("para_style_names", "range"): _PARA_STYLE_NAMES,
    ("para_whole_highlight", "range"): _HIGHLIGHT,
    ("footnote_mid_and_end", "range"): _FOOTNOTES,
    ("ten_footnotes", "range"): _FOOTNOTES,
    ("comments_point_and_range", "range"): _COMMENTS,
    ("range_bookmark_xref", "range"): _XREF,
    ("fields_date_page_user", "range"): _FIELDS,
    ("image_picture1_offset0", "range"): _PICTURE1,
    ("frame_as_and_at_char", "range"): "FRAMES-05: range write over frames fails search match or drops frames",
    ("math_formulas", "range"): "FRAMES-10/11: range write over Math formula fails search match",
    ("text_spaces_and_tabs", "range"): _TABS,
    ("text_escapes_and_breaks", "range"): _ESCAPES,
    ("text_unicode_astral", "range"): _ASTRAL,
    ("ruby_japanese", "range"): _RUBY_OKURIGANA,
    ("empty_heading", "range"): _HEADING_SPACING,
    # --- W5 plain ---
    ("word_contract_docx", "plain"): "ADDRESSING-04: lenient ASCII sentence match rewrites curly quotes and en-dash",
    ("text_spaces_and_tabs", "plain"): "ADDRESSING-04: lenient ASCII sentence match rewrites tab to space",
    ("comments_point_and_range", "plain"): "ADDRESSING-01/NOTES-03: length-changing plain edit across comment shifts characters",
    # --- W6 selection (paragraph) ---
    ("whole_paragraph_format", "paragraph"): "PARAGRAPH-06: whole-paragraph char formatting in data-lo-para is not applied",
    ("strikethrough", "paragraph"): _STRIKE,
    ("superscript", "paragraph"): _SUPER,
    ("tab", "paragraph"): _TABS,
    ("headings", "paragraph"): _HEADING_SPACING,
    ("style_non_ascii", "paragraph"): _NON_ASCII_STYLE,
    ("numbered_style_numbering_off", "paragraph"): _NUMBERING_OFF,
    ("image_at_char", "paragraph"): "FRAMES-02: selected paragraph with AT_CHARACTER image adds an extra empty paragraph",
    ("word_legal_headings_docx", "paragraph"): _OUTLINE_LEVEL,
    ("word_shapes_docx", "paragraph"): _WORD_SHAPES,
    ("word_run_features_docx", "paragraph"): _RUN_FEATURES,
    ("word_cjk_ruby_docx", "paragraph"): _RUBY_ATTRS,
    ("word_content_controls_docx", "paragraph"): _SDT,
    ("para_style_names", "paragraph"): _PARA_STYLE_NAMES,
    ("para_whole_highlight", "paragraph"): _HIGHLIGHT,
    ("footnote_mid_and_end", "paragraph"): _FOOTNOTES,
    ("ten_footnotes", "paragraph"): _FOOTNOTES,
    ("comments_point_and_range", "paragraph"): _COMMENTS,
    ("range_bookmark_xref", "paragraph"): _XREF,
    ("fields_date_page_user", "paragraph"): _FIELDS,
    ("image_picture1_offset0", "paragraph"): _PICTURE1,
    ("frame_as_and_at_char", "paragraph"): "FRAMES-05: selection write over frames drops inline/char frames",
    ("text_spaces_and_tabs", "paragraph"): _TABS,
    ("text_escapes_and_breaks", "paragraph"): _ESCAPES,
    ("text_unicode_astral", "paragraph"): _ASTRAL,
    ("ruby_japanese", "paragraph"): _RUBY_OKURIGANA,
    ("empty_heading", "paragraph"): _HEADING_SPACING,
    # --- W6 selection (list) ---
    ("simple_list", "list"): _LIST_SELECTION,
    ("nested_list", "list"): _LIST_SELECTION,
    ("restart_same_list", "list"): _LIST_SELECTION,
    ("adjacent_list_ids", "list"): _LIST_SELECTION,
    ("new_list_next_to_existing", "list"): _LIST_SELECTION,
    ("unnumbered_entry", "list"): _LIST_SELECTION,
    ("interrupted_list", "list"): _LIST_SELECTION,
    ("start_value", "list"): _LIST_SELECTION,
    ("empty_list_item", "list"): _LIST_SELECTION,
    ("list_paragraph_style", "list"): _LIST_SELECTION,
    ("numbered_style_numbering_off", "list"): "LISTS-11: numbered style item with numbering off becomes numbered on list selection write",
    ("image_in_list_item", "list"): _LIST_SELECTION,
    ("frame_in_list_item", "list"): _LIST_SELECTION,
    ("word_lists_docx", "list"): _LIST_SELECTION,
    ("word_shared_abstract_docx", "list"): _LIST_SELECTION,
    ("hier3_named_list", "list"): _LIST_SELECTION,
    ("auto_list_alpha", "list"): _LIST_SELECTION,
    ("apply_content_ol", "list"): _LIST_SELECTION,
    ("list_in_cell_frame_footnote", "list"): _LIST_SELECTION,
    ("doc_ending_in_list", "list"): _LIST_SELECTION,
    ("list_numbered_headings", "list"): _LIST_HEADINGS,
}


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


def _run(ctx: Any, op: RoundTripOp, cases: Sequence[Case] = CASES) -> None:
    problems: list[str] = []
    for case in cases:
        if (op == "list" and not case.has_list) or op in case.skip_ops:
            continue
        expected = XFAILS.get((case.name, op)) or _OP_XFAIL.get(op)
        try:
            with _case_doc(ctx, case) as doc:
                writes = assert_roundtrip(
                    ctx,
                    doc,
                    op,
                    host=case.host,
                    edit_word=case.edit_word,
                    plain_sentence=case.plain_sentence,
                )
        except RoundtripMismatchError as exc:
            if expected:
                summary = " | ".join(str(exc).splitlines()[:2])
                print(f"[{op}] {case.name}: XFAIL ({expected}) — {summary}")
            else:
                problems.append(f"{case.name}: {exc}")
                print(f"[{op}] {case.name}: FAIL")
            continue
        except Exception as exc:
            problems.append(f"{case.name}: {type(exc).__name__}: {exc}")
            print(f"[{op}] {case.name}: ERROR ({type(exc).__name__})")
            continue
        if writes == 0:
            if (case.name, op) in XFAILS:
                problems.append(f"{case.name}: XFAIL mark on n/a op (remove the mark: {expected})")
                print(f"[{op}] {case.name}: XFAIL-ON-NA")
            else:
                print(f"[{op}] {case.name}: n/a")
        elif expected:
            problems.append(f"{case.name}: XPASS (remove the mark: {expected})")
            print(f"[{op}] {case.name}: XPASS")
        else:
            print(f"[{op}] {case.name}: PASS")
    assert not problems, f"{op} roundtrip failures:\n" + "\n\n".join(problems)


@native_test(timeout=300)
def test_roundtrip_full_uno(ctx: Any) -> None:
    _run(ctx, "full")


@native_test(timeout=300)
def test_roundtrip_search_uno(ctx: Any) -> None:
    _run(ctx, "search")


@native_test(timeout=300)
def test_roundtrip_edit3_uno(ctx: Any) -> None:
    _run(ctx, "edit3")


@native_test(timeout=300)
def test_roundtrip_range_uno(ctx: Any) -> None:
    _run(ctx, "range")


@native_test(timeout=300)
def test_roundtrip_plain_uno(ctx: Any) -> None:
    _run(ctx, "plain")


@native_test(timeout=300)
def test_roundtrip_paragraph_uno(ctx: Any) -> None:
    _run(ctx, "paragraph")


@native_test(timeout=300)
def test_roundtrip_list_uno(ctx: Any) -> None:
    _run(ctx, "list")


@native_test(timeout=300)
def test_roundtrip_span_uno(ctx: Any) -> None:
    _run(ctx, "span")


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
def test_roundtrip_include_direct_detects_restatement_uno(ctx: Any, doc: Any) -> None:
    """Optional ``include_direct=True`` catches a property restated from inherited to direct."""
    paras = _seed(doc, [("Standard", "Restatement check")])
    inherited_snap = snapshot(doc, include_direct=False)
    direct_snap = snapshot(doc, include_direct=True)
    # Restate the paragraph's own inherited alignment as direct formatting.
    paras[0].setPropertyValue("ParaAdjust", paras[0].getPropertyValue("ParaAdjust"))
    assert snapshot(doc, include_direct=False) == inherited_snap
    assert snapshot(doc, include_direct=True) != direct_snap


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
