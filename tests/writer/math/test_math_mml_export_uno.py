# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests: StarMath → MathML → LaTeX export and document_to_content splice."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from plugin.writer.math.math_mml_convert import (
    MATH_CLSID,
    convert_latex_to_starmath,
    insert_writer_math_formula,
)
from plugin.writer.math.math_mml_export import (
    convert_starmath_to_latex,
    iter_writer_math_objects,
    portion_math_embed,
    read_starmath,
)


@native_test
@with_native_doc("writer")
def test_portion_math_embed_finds_as_character_formula_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import iter_elements

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "Hello ", False)
    insert_writer_math_formula(doc, cur, "a + b", display_block=False)
    text.insertString(cur, " World", False)

    para_enum = text.createEnumeration()
    math_portions = []
    other_portions = 0
    for para in iter_elements(para_enum):
        portion_enum = para.createEnumeration()
        for portion in iter_elements(portion_enum):
            emb = portion_math_embed(portion)
            if emb is not None:
                math_portions.append(emb)
            else:
                other_portions += 1

    assert len(math_portions) == 1
    assert other_portions >= 2
    embed = math_portions[0]
    assert getattr(embed, "CLSID", "").lower() == MATH_CLSID.lower()
    formula = read_starmath(embed)
    assert "a" in formula and "b" in formula


@native_test
@with_native_doc("writer")
def test_starmath_to_latex_reimports(ctx: Any, doc: Any) -> None:
    res = convert_starmath_to_latex(ctx, "{a} over {b}")
    assert res.ok, res.error_message
    assert res.latex == r"\frac{a}{b}", res.latex
    back = convert_latex_to_starmath(ctx, res.latex)
    assert back.ok, back.error_message
    assert back.starmath


@native_test
@with_native_doc("writer")
def test_iter_inline_and_display_math(ctx: Any, doc: Any) -> None:
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "Hello ", False)
    insert_writer_math_formula(doc, cur, "a + b", display_block=False)
    text.insertString(cur, " World", False)
    insert_writer_math_formula(doc, cur, "x", display_block=True)

    hits = list(iter_writer_math_objects(doc))
    assert len(hits) >= 2
    inline = hits[0]
    assert inline.display_block is False
    assert "a" in inline.starmath and "b" in inline.starmath
    display = hits[-1]
    assert display.display_block is True
    assert all(h.embed_name for h in hits)


@native_test
@with_native_doc("writer")
def test_document_to_content_includes_tex(ctx: Any, doc: Any) -> None:
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "Hi ", False)
    conv = convert_latex_to_starmath(ctx, r"\frac{1}{2}")
    assert conv.ok and conv.starmath, conv.error_message
    insert_writer_math_formula(doc, cur, conv.starmath, display_block=False)
    text.insertString(cur, " there", False)
    text.insertControlCharacter(cur, 0, False)
    insert_writer_math_formula(doc, cur, "x", display_block=True)

    html = document_to_content(doc, ctx, scope="full")
    assert html
    assert "<math" not in html.lower()
    assert r"$\frac{1}{2}$" in html, html
    assert html.count("$") == 6
    assert "$$x$$" in html


@native_test
@with_native_doc("writer")
def test_body_table_and_header_math_order_uno(ctx: Any, doc: Any) -> None:
    """Document order: body formula, table cell formula, body formula. Header math must not shift body TeX."""
    from plugin.writer.html_export import document_to_content

    # Header formula
    styles = doc.getStyleFamilies().getByName("PageStyles")
    style_name = "Standard" if styles.hasByName("Standard") else styles.getElementNames()[0]
    style = styles.getByName(style_name)
    style.setPropertyValue("HeaderIsOn", True)
    header_text = style.getPropertyValue("HeaderText")
    h_cur = header_text.createTextCursor()
    header_text.insertString(h_cur, "Header: ", False)
    insert_writer_math_formula(doc, h_cur, "z", display_block=False)

    # Body formula 1
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "First: ", False)
    insert_writer_math_formula(doc, cur, "a + 1", display_block=False)
    text.insertControlCharacter(cur, 0, False)

    # Table with cell A1 formula 2
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cur, table, False)
    cell = table.getCellByName("A1")
    c_cur = cell.createTextCursor()
    cell.insertString(c_cur, "Cell: ", False)
    insert_writer_math_formula(doc, c_cur, "b + 2", display_block=False)

    # Body formula 3 after table
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Third: ", False)
    insert_writer_math_formula(doc, cur, "c + 3", display_block=False)

    # iter_writer_math_objects walks body and table cells, omitting header
    hits = list(iter_writer_math_objects(doc))
    assert len(hits) == 3, f"Expected 3 body math objects, got {len(hits)}"
    assert "a + 1" in hits[0].starmath or "a+1" in hits[0].starmath
    assert "b + 2" in hits[1].starmath or "b+2" in hits[1].starmath
    assert "c + 3" in hits[2].starmath or "c+3" in hits[2].starmath

    # Full document HTML export
    html = document_to_content(doc, ctx, scope="full")
    assert html
    assert "<math" not in html.lower()
    idx1 = html.find("a + 1") if "a + 1" in html else html.find("a+1")
    idx2 = html.find("b + 2") if "b + 2" in html else html.find("b+2")
    idx3 = html.find("c + 3") if "c + 3" in html else html.find("c+3")
    assert idx1 != -1 and idx2 != -1 and idx3 != -1, html
    assert idx1 < idx2 < idx3, html


@native_test
@with_native_doc("writer")
def test_struck_math_formula_skipped_and_live_tex_injected_uno(ctx, doc):
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    cur = text.createTextCursor()
    insert_writer_math_formula(doc, cur, "a + 1", display_block=False)
    del_cur = text.createTextCursor()
    del_cur.gotoStart(False)
    del_cur.gotoEnd(True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    insert_writer_math_formula(doc, cur, "x + 2", display_block=False)

    hits = list(iter_writer_math_objects(doc))
    assert len(hits) == 1
    assert "x + 2" in hits[0].starmath or "x+2" in hits[0].starmath

    html = document_to_content(doc, ctx, scope="full")
    assert "x + 2" in html or "x+2" in html, html
    assert "a + 1" not in html and "a+1" not in html, html


@native_test
@with_native_doc("writer")
def test_iter_math_objects_merged_host_is_inline_uno(ctx: Any, doc: Any) -> None:
    """Merged host and merged continuation formulas both report display_block=False."""
    from plugin.doc.text_helpers import iter_elements

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    insert_writer_math_formula(doc, cur, "x", display_block=True)
    text.insertString(cur, "old tail", False)

    paras = list(iter_elements(text.createEnumeration()))
    formula_para, tail_para = paras[-2], paras[-1]
    del_cur = text.createTextCursorByRange(formula_para.getEnd())
    del_cur.gotoRange(tail_para.getStart(), True)
    del_cur.goRight(len("old "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert [h.display_block for h in iter_writer_math_objects(doc)] == [False]

    # Case 2: host "Lead text", display formula, "after"; strike break before formula.
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Lead text", False)
    insert_writer_math_formula(doc, cur, "x", display_block=True)
    text.insertString(cur, "after", False)

    paras = list(iter_elements(text.createEnumeration()))
    lead_para, formula_para = paras[0], paras[1]
    del_cur = text.createTextCursorByRange(lead_para.getEnd())
    del_cur.gotoRange(formula_para.getStart(), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    hits = iter_writer_math_objects(doc)
    assert len(hits) == 1
    assert hits[0].display_block is False
