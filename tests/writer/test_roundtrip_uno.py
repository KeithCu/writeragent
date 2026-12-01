# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write identity suite for Writer ``get_content`` -> ``apply_content``.

One ``@native_test`` per operation (``full``, ``paragraph``, ``list``, ``span``) runs every case
and reports all failures together. Known master gaps carry strict ``xfail`` marks: an expected
failure prints ``XFAIL``, while an unexpected pass fails so fixed marks are removed promptly.
"""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uno
from com.sun.star.awt import Size
from com.sun.star.awt.FontSlant import ITALIC
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, logo_32_path, with_native_doc
from tests.writer.corpus_fixture import LETTER, write_word_lists
from tests.writer.doc_builders import body_elements, body_paragraphs, insert_named_table, seed_styled_body
from tests.writer.roundtrip import RoundTripOp, RoundtripMismatchError, assert_roundtrip, roundtrip

# --- Known master behaviours (strict xfail reasons) ------------------------

EMPTY_LIST_ITEM = "an empty list item is written back with a space"
LIST_SELECTION = "a selection of several list items is written back with only the first item numbered"
SPLIT_TAIL = "a selection that ends inside a paragraph splits that paragraph"
HEADING_SPACING = "headings are written back with a different top and bottom margin"
IMAGE_SPACING = "a paragraph holding an image is written back with a 0.5 cm bottom margin"
FRAME_SPLIT = "a paragraph-anchored text frame is written back with an extra paragraph before its anchor"
AT_CHAR_SPLIT = "a selected paragraph holding a character-anchored image is written back with an extra empty paragraph"
STRIKE = "strikethrough is dropped on read"
SUPERSCRIPT = "superscript is dropped on read"
TAB = "a tab in unformatted text reads back as a no-break space"
PARA_WIDE_CHAR = "formatting over a whole paragraph reads back only in data-lo-para, which writes do not apply"
NON_ASCII_STYLE = "a style name with non-ASCII letters reads back without data-lo-style"
ADJACENT_IDS = "adjacent lists with separate list ids are written back as one list"
STYLE_NUMBERING = "an item of a numbered paragraph style reads back as a list item without its style"
NUMBERING_OFF = "a paragraph whose numbered style has numbering switched off is written back numbered"

_OP_XFAIL: dict[RoundTripOp, str] = {"span": SPLIT_TAIL}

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


@dataclass(frozen=True)
class Case:
    """One identity test case: either a live *build* function or a ``.docx`` *write* function."""

    name: str
    build: Callable[[Any], None] | None = None
    write: Callable[[Path], None] | None = None
    xfail: dict[RoundTripOp, str] = field(default_factory=dict)


# --- Small builders --------------------------------------------------------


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


def _paragraph_style(doc: Any, name: str, **props: Any) -> None:
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    if not fam.hasByName(name):
        style = doc.createInstance("com.sun.star.style.ParagraphStyle")
        fam.insertByName(name, style)
        style.setParentStyle("Standard")
    style = fam.getByName(name)
    for key, value in props.items():
        style.setPropertyValue(key, value)


def _image(doc: Any, para: Any, anchor: Any = AS_CHARACTER) -> None:
    obj = doc.createInstance("com.sun.star.text.TextGraphicObject")
    obj.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
    obj.setPropertyValue("AnchorType", anchor)
    obj.setSize(Size(1000, 1000))
    doc.getText().insertTextContent(para.getEnd(), obj, False)


def _frame(doc: Any, para: Any) -> None:
    obj = doc.createInstance("com.sun.star.text.TextFrame")
    obj.setPropertyValue("AnchorType", AT_PARAGRAPH)
    obj.setSize(Size(3000, 1000))
    doc.getText().insertTextContent(para.getEnd(), obj, False)
    obj.getText().setString("Frame body")


def _format(doc: Any, para: Any, start: int, length: int, prop: str, value: Any) -> None:
    cursor = doc.getText().createTextCursorByRange(para.getStart())
    cursor.goRight(start, False)
    cursor.goRight(length, True)
    cursor.setPropertyValue(prop, value)


# --- Case builders ---------------------------------------------------------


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
    _image(doc, paras[1])


def _build_frame_in_list_item(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "One", _LIST_PROPS), ("Standard", "Two with frame", _LIST_PROPS), ("Standard", "Three", _LIST_PROPS)])
    _frame(doc, paras[1])


def _build_link_in_list_item(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Link here", {"NumberingStyleName": "List 1"}), ("Standard", "After")])
    _format(doc, paras[0], 0, 4, "HyperLinkURL", "https://example.com/")


def _build_image_as_char(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Pic here "), ("Standard", "After")])
    _image(doc, paras[0])


def _build_image_at_char(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Pic anchored to char"), ("Standard", "After")])
    _image(doc, paras[0], AT_CHARACTER)


def _build_frame_at_paragraph(doc: Any) -> None:
    paras = _seed(doc, [("Standard", "Framed para"), ("Standard", "After")])
    _frame(doc, paras[0])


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


_LIST_XFAIL: dict[RoundTripOp, str] = {"list": LIST_SELECTION}

CASES: tuple[Case, ...] = (
    Case("body_text", build=_build_body_text),
    Case("whole_paragraph_format", build=_build_whole_paragraph_format, xfail={"full": PARA_WIDE_CHAR, "paragraph": PARA_WIDE_CHAR}),
    Case("char_formats", build=_build_char_formats),
    Case("strikethrough", build=_build_strikethrough, xfail={"full": STRIKE, "paragraph": STRIKE}),
    Case("superscript", build=_build_superscript, xfail={"full": SUPERSCRIPT, "paragraph": SUPERSCRIPT}),
    Case("tab", build=_build_tab, xfail={"full": TAB, "paragraph": TAB}),
    Case("headings", build=_build_headings, xfail={"full": HEADING_SPACING, "paragraph": HEADING_SPACING}),
    Case("style_dot", build=_style_case("Clause.1")),
    Case("style_spaces", build=_style_case("My Clause Style")),
    Case("style_apostrophe", build=_style_case("Client’s Style")),
    Case("style_non_ascii", build=_style_case("Ünïcode Ştyle"), xfail={"full": NON_ASCII_STYLE, "paragraph": NON_ASCII_STYLE}),
    Case("style_literal_escape", build=_style_case("A_20_B")),
    Case(
        "simple_list",
        build=lambda d: _seed(d, [("Standard", "Before"), ("Standard", "One", _LIST_PROPS), ("Standard", "Two", _LIST_PROPS), ("Standard", "After")]),
        xfail=_LIST_XFAIL,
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
        xfail=_LIST_XFAIL,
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
        xfail=_LIST_XFAIL,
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
        xfail={"full": ADJACENT_IDS, "list": LIST_SELECTION},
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
        xfail=_LIST_XFAIL,
    ),
    Case(
        "unnumbered_entry",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "unnumbered", {**_LIST_PROPS, "NumberingIsNumber": False}), ("Standard", "Two", _LIST_PROPS)]),
        xfail=_LIST_XFAIL,
    ),
    Case(
        "interrupted_list",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "Middle"), ("Standard", "Two", _LIST_PROPS)]),
        xfail=_LIST_XFAIL,
    ),
    Case(
        "start_value",
        build=lambda d: _seed(d, [("Standard", "Five", {**_LIST_PROPS, "ParaIsNumberingRestart": True, "NumberingStartValue": 5}), ("Standard", "Six", _LIST_PROPS)]),
        xfail=_LIST_XFAIL,
    ),
    Case(
        "empty_list_item",
        build=lambda d: _seed(d, [("Standard", "One", _LIST_PROPS), ("Standard", "", _LIST_PROPS), ("Standard", "Three", _LIST_PROPS)]),
        xfail={"full": EMPTY_LIST_ITEM, "list": LIST_SELECTION},
    ),
    Case("list_paragraph_style", build=_build_list_paragraph_style, xfail=_LIST_XFAIL),
    Case("numbered_style_pn", build=_build_numbered_style_pn),
    Case("numbered_style_numbering_off", build=_build_numbered_style_off, xfail={"full": NUMBERING_OFF, "paragraph": STYLE_NUMBERING, "list": STYLE_NUMBERING}),
    Case("image_in_list_item", build=_build_image_in_list_item, xfail=_LIST_XFAIL),
    Case("frame_in_list_item", build=_build_frame_in_list_item, xfail={"full": FRAME_SPLIT, "list": LIST_SELECTION}),
    Case("link_in_list_item", build=_build_link_in_list_item),
    Case("image_as_char", build=_build_image_as_char, xfail={"full": IMAGE_SPACING}),
    Case("image_at_char", build=_build_image_at_char, xfail={"full": IMAGE_SPACING, "paragraph": AT_CHAR_SPLIT}),
    Case("frame_at_paragraph", build=_build_frame_at_paragraph, xfail={"full": FRAME_SPLIT}),
    Case("table", build=_build_table),
    Case("word_lists_docx", write=write_word_lists, xfail=_LIST_XFAIL),
    Case("letter_docx", write=LETTER.write),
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
        assert case.build is not None
        case.build(doc)
        yield doc


def _run(ctx: Any, op: RoundTripOp, cases: Sequence[Case] = CASES) -> None:
    problems: list[str] = []
    for case in cases:
        expected = case.xfail.get(op) or _OP_XFAIL.get(op)
        try:
            with _case_doc(ctx, case) as doc:
                writes = assert_roundtrip(ctx, doc, op)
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
