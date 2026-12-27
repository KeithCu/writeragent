# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for plugin.writer.html_import_styles."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import uno
from com.sun.star.awt.FontWeight import BOLD

from plugin.doc.text_helpers import PARA_FILL_PROPERTIES, iter_elements, reset_properties_to_default
from plugin.framework.config import get_config, save
from plugin.framework.errors import ToolExecutionError
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, native_writer_tool_context, pinned_writer_tool_context, png_bytes, with_native_doc
from plugin.writer import html_export, html_import
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from plugin.writer.images.image_tools import graphic_from_bytes
from tests.writer.corpus_fixture import para as docx_para, run as docx_run, write_docx
from tests.writer.doc_builders import (
    accept_all_changes,
    body_paragraphs,
    list_redline_types,
    reject_all_changes,
    seed_styled_body,
)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_restyle_runs_keep_table_cells_and_run_formatting_uno(
    ctx: Any, doc: Any
) -> None:
    """Same-style runs restyle body paragraphs without touching table cells or direct char formatting."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    html = (
        '<p data-lo-style="Standard">One <b>bold</b> a</p>'
        '<p data-lo-style="Standard"><span style="color:#ff0000">Two</span></p>'
        "<table><tr><td><p>cell</p></td></tr></table>"
        '<p data-lo-style="Standard">Three <b>bold</b></p>'
        '<p data-lo-style="Standard">Four</p>'
        '<h1 data-lo-style="Heading1">Head</h1>'
        '<p data-lo-style="Standard">Five</p>'
    )
    res = tool.execute(tctx, target="full_document", content=html)
    assert res.get("status") == "ok", res

    text = doc.getText()
    paras = body_paragraphs(text)
    assert [p.getPropertyValue("ParaStyleName") for p in paras] == [
        "Standard",
        "Standard",
        "Standard",
        "Standard",
        "Heading 1",
        "Standard",
    ]

    tables = doc.getTextTables()
    assert tables.getCount() == 1
    cell_para = next(iter_elements(tables.getByIndex(0).getCellByName("A1").createEnumeration()))
    assert cell_para.getPropertyValue("ParaStyleName") == "Table Contents"

    bold_weights = [
        p_el.getPropertyValue("CharWeight")
        for para in (paras[0], paras[2])
        for p_el in iter_elements(para.createEnumeration())
        if p_el.getString() == "bold"
    ]
    assert bold_weights == [BOLD, BOLD]

    two_colors = [
        p_el.getPropertyValue("CharColor")
        for p_el in iter_elements(paras[1].createEnumeration())
        if p_el.getString() == "Two"
    ]
    assert two_colors == [0xFF0000]

    read_back = html_export.document_to_content(doc, ctx)
    assert '<p data-lo-style="Standard">One <span style="font-weight:bold">bold</span> a</p>' in read_back

    undo_mgr = doc.getUndoManager()
    assert len(undo_mgr.getAllUndoActionTitles()) == 1


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_list_block_without_unnumbered_counts_unnumbered_entry_uno(
    ctx: Any, doc: Any
) -> None:
    """Writing a list block without data-lo-list-unnumbered over an unnumbered entry numbers it again."""
    text = doc.getText()
    tool = ApplyDocumentContent()

    def seed(
        items: tuple[str, ...] = ("One", "unnumbered", "Two"),
        *,
        middle_level: int = 0,
        unnumbered: tuple[int, ...] = (1,),
    ) -> list[Any]:
        doc.setPropertyValue("RecordChanges", False)
        if doc.getRedlines().getCount():
            accept_all_changes(doc, ctx)
        text.setString("")
        clear_cur = text.createTextCursor()
        clear_cur.gotoStart(False)
        clear_cur.setPropertyValue("NumberingRules", None)
        seed_styled_body(doc, [("Standard", item) for item in items])
        whole = text.createTextCursor()
        whole.gotoStart(False)
        whole.gotoEnd(True)
        whole.setPropertyValue("NumberingStyleName", "Numbering 123")
        paras = body_paragraphs(text)
        if middle_level:
            paras[1].setPropertyValue("NumberingLevel", middle_level)
        for idx in unnumbered:
            paras[idx].setPropertyValue("NumberingIsNumber", False)
        return paras

    def snapshot() -> list[tuple[str, bool, str, int]]:
        return [
            (
                p.getString(),
                bool(p.getPropertyValue("NumberingIsNumber")),
                p.getPropertyValue("ListLabelString"),
                int(p.getPropertyValue("NumberingLevel")),
            )
            for p in body_paragraphs(text)
        ]

    # (a) <p data-lo-list=...> over an unnumbered middle entry renumbers it and following items.
    seed()
    res = tool.execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="unnumbered",
        content='<p data-lo-list="Numbering 123">now numbered</p>',
    )
    assert res.get("status") == "ok", res
    assert snapshot() == [
        ("One", True, "1.", 0),
        ("now numbered", True, "2.", 0),
        ("Two", True, "3.", 0),
    ]

    # (b) <ol><li><p data-lo-style="Standard" data-lo-list=...> also renumbers the entry.
    seed()
    res = tool.execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="unnumbered",
        content='<ol><li><p data-lo-style="Standard" data-lo-list="Numbering 123">now numbered</p></li></ol>',
    )
    assert res.get("status") == "ok", res
    assert snapshot() == [
        ("One", True, "1.", 0),
        ("now numbered", True, "2.", 0),
        ("Two", True, "3.", 0),
    ]

    # (c) Level-1 unnumbered entry keeps level 1 when renumbered without a level attribute.
    seed(middle_level=1)
    res = tool.execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="unnumbered",
        content='<p data-lo-list="Numbering 123">now numbered</p>',
    )
    assert res.get("status") == "ok", res
    assert snapshot() == [
        ("One", True, "1.", 0),
        ("now numbered", True, "1.", 1),
        ("Two", True, "2.", 0),
    ]

    # (d) Review mode "record" renumbers the freshly inserted paragraph and following item.
    seed()
    flag = "doc.agent_edit_review_mode"
    prev_mode = get_config(flag)
    save({flag: "record"})
    try:
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="unnumbered",
            content='<p data-lo-list="Numbering 123">now numbered</p>',
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({flag: prev_mode})
    assert res.get("status") == "ok", res
    rows = {row[0]: row for row in snapshot()}
    assert rows["now numbered"] == ("now numbered", True, "2.", 0)
    assert rows["Two"] == ("Two", True, "3.", 0)
    assert list_redline_types(doc) == ["Delete", "Delete", "Insert"]

    # (e) Keeping data-lo-list-unnumbered="true" keeps the entry unnumbered.
    seed()
    res = tool.execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="unnumbered",
        content='<p data-lo-list="Numbering 123" data-lo-list-unnumbered="true">still off</p>',
    )
    assert res.get("status") == "ok", res
    assert snapshot() == [
        ("One", True, "1.", 0),
        ("still off", False, "", 0),
        ("Two", True, "2.", 0),
    ]

    # (f) Demoting a numbered item with data-lo-list-unnumbered="true" turns off its number.
    seed()
    res = tool.execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="Two",
        content='<p data-lo-list="Numbering 123" data-lo-list-unnumbered="true">Two off</p>',
    )
    assert res.get("status") == "ok", res
    assert snapshot() == [
        ("One", True, "1.", 0),
        ("unnumbered", False, "", 0),
        ("Two off", False, "", 0),
    ]

    # (g) Misaligned live list feed (footnote with a list item): reading and editing leading
    # and continuation unnumbered entries from their own HTML keeps data-lo-list-unnumbered="true"
    # and does not renumber either entry or shift following items.
    # The pytest test_misaligned_list_fallback_keeps_unnumbered_markers_on_named_lists in
    # test_xhtml_style_postprocess.py is the real pin that the misaligned fallback ran.
    paras = seed(("Lead unnum", "One", "unnumbered", "Two"), unnumbered=(0, 2))
    fn = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(paras[1].getEnd(), fn, False)
    fn.getText().setString("Note list item")
    fn.getText().createTextCursor().setPropertyValue("NumberingStyleName", "Numbering 123")
    read_back = html_export.document_to_content(doc, ctx)
    for old_text, new_text in (("Lead unnum", "Lead fixed"), ("unnumbered", "unnumbered fixed")):
        match = re.search(rf"<p\b[^>]*>(?:(?!</p>).)*{re.escape(old_text)}.*?</p>", read_back)
        assert match is not None, read_back
        assert 'data-lo-list-unnumbered="true"' in match.group(0), match.group(0)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content=old_text,
            content=match.group(0).replace(old_text, new_text),
        )
        assert res.get("status") == "ok", res
    snap = snapshot()
    assert snap == [
        ("Lead fixed", False, "", 0),
        ("One1", True, "1.", 0),
        ("unnumbered fixed", False, "", 0),
        ("Two", True, "2.", 0),
    ], snap

    # (h) Restarted unnumbered entry keeps its restart flag and start value when renumbered.
    paras = seed(("A", "B", "C", "D"), unnumbered=())
    paras[2].setPropertyValue("ParaIsNumberingRestart", True)
    paras[2].setPropertyValue("NumberingStartValue", 5)
    paras[2].setPropertyValue("NumberingIsNumber", False)
    res = tool.execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="C",
        content='<p data-lo-list="Numbering 123">Cnew</p>',
    )
    assert res.get("status") == "ok", res
    assert snapshot() == [
        ("A", True, "1.", 0),
        ("B", True, "2.", 0),
        ("Cnew", True, "5.", 0),
        ("D", True, "6.", 0),
    ]
    assert bool(body_paragraphs(text)[2].getPropertyValue("ParaIsNumberingRestart")) is True

    # (i) Unnumbered entry in a second list of the same style stays in that list when renumbered.
    paras = seed(("A", "B", "C", "D"), unnumbered=())
    for para in paras[2:]:
        para.setPropertyValues(("ListId", "NumberingStyleName"), ("listSecond", "Numbering 123"))
    paras[3].setPropertyValue("NumberingIsNumber", False)
    res = tool.execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="D",
        content='<p data-lo-list="Numbering 123">Dnew</p>',
    )
    assert res.get("status") == "ok", res
    assert snapshot() == [
        ("A", True, "1.", 0),
        ("B", True, "2.", 0),
        ("C", True, "1.", 0),
        ("Dnew", True, "2.", 0),
    ]
    assert body_paragraphs(text)[3].getPropertyValue("ListId") == "listSecond"


@native_test
@with_native_doc("writer")
def test_explicit_formatting_survives_a_style_that_differs_uno(ctx: Any, doc: Any) -> None:
    """A run's own size, weight and color stay when they equal the document default but not the block's style.

    ``get_content`` writes them out for a Word title of 12 pt normal text, and Heading 1 is larger and bold.
    """
    default = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard")
    size = default.getPropertyValue("CharHeight")
    heading = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
    heading.setPropertyValue("CharColor", 0x2E74B5)
    look = f"font-size:{size}pt; font-weight:normal; color:#000000"
    text = doc.getText()
    for spans, plain in ((f'<span style="{look}">whole title</span>', None), (f'<span style="{look}">part</span> title', "title")):
        for target in ("search", "full_document"):
            text.setString("Old title")
            whole = text.createTextCursor()
            whole.gotoEnd(True)
            whole.setAllPropertiesToDefault()
            args = {"target": target, "content": f'<p data-lo-style="Heading1">{spans}</p>'}
            if target == "search":
                args["old_content"] = "Old title"
            res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), **args)
            assert res.get("status") == "ok", (target, res)
            para = body_paragraphs(text)[0]
            assert para.getPropertyValue("ParaStyleName") == "Heading 1"
            runs = {
                run.getString().strip(): (
                    run.getPropertyValue("CharHeight"), run.getPropertyValue("CharWeight"), run.getPropertyValue("CharColor")
                )
                for run in iter_elements(para.createEnumeration())
            }
            styled = "whole title" if plain is None else "part"
            assert runs[styled] == (size, 100.0, 0), (target, runs)
            if plain is not None:
                assert runs[plain] == (heading.getPropertyValue("CharHeight"), BOLD, 0x2E74B5), (target, runs)


@native_test
@with_native_doc("writer")
def test_new_block_does_not_take_the_direct_size_of_its_neighbor_uno(ctx: Any, doc: Any) -> None:
    """12 pt set on the text beside it is not the new heading's own size, though it equals the import's default."""
    size = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Text body").getPropertyValue("CharHeight")
    heading = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1").getPropertyValue("CharHeight")
    assert size != heading
    text = doc.getText()
    for args, at in (
        ({"target": "end"}, 1),
        ({"target": "beginning"}, 0),
        ({"target": "search", "old_content": "Neighbor", "position": "after"}, 1),
    ):
        text.setString("Neighbor")
        whole = text.createTextCursor()
        whole.gotoEnd(True)
        whole.setAllPropertiesToDefault()
        whole.setPropertyValue("CharHeight", size)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), content='<p data-lo-style="Heading1">New</p>', **args
        )
        assert res.get("status") == "ok", (args, res)
        para = body_paragraphs(text)[at]
        assert (para.getString(), para.getPropertyValue("ParaStyleName")) == ("New", "Heading 1"), args
        assert para.getPropertyValue("CharHeight") == heading, (args, para.getPropertyValue("CharHeight"))

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="Neighbor",
        content=f'<p data-lo-style="Heading1"><span style="font-size:{size}pt">Asked</span></p>',
    )
    assert res.get("status") == "ok", res
    run = next(iter_elements(body_paragraphs(text)[0].createEnumeration()))
    assert (run.getString(), run.getPropertyValue("CharHeight")) == ("Asked", size)


@native_test
@with_native_doc("writer", reuse=False)
def test_set_formatting_survives_where_the_default_style_has_its_own_uno(ctx: Any, doc: Any) -> None:
    """Undoing what the import copies from Standard leaves the formatting the content sets on its words."""
    styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    styles.getByName("Standard").setPropertyValue("CharHeight", 9.0)
    styles.getByName("Text body").setPropertyValue("CharHeight", 11.0)
    text = doc.getText()
    text.setString("Old text\rNext")
    content = '<p data-lo-style="Standard"><span style="font-size:14pt">Large</span> plain <span style="font-size:11pt">body size</span></p>'
    for args in ({"target": "search", "old_content": "Old text"}, {"target": "full_document"}):
        res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), content=content, **args)
        assert res.get("status") == "ok", (args, res)
        runs = [
            (run.getString().strip(), run.getPropertyValue("CharHeight"))
            for run in iter_elements(body_paragraphs(text)[0].createEnumeration())
        ]
        assert runs == [("Large", 14.0), ("plain", 9.0), ("body size", 11.0)], args


@native_test
@with_native_doc("writer", reuse=False)
def test_quotation_mark_that_starts_a_run_takes_its_formatting_uno(ctx: Any, doc: Any) -> None:
    """The opening quote of a bold term is bold and has the term's font and size. So does a space in front of it."""
    text = doc.getText()
    look = "font-family:'Liberation Mono'; font-size:9pt; font-weight:bold"
    for content, runs in (
        (f'<p>the <span style="{look}">\u201cCompany\u201d</span> or</p>', [("the ", 12.0), ("\u201cCompany\u201d", 9.0), (" or", 12.0)]),
        (f'<p style="{look}">\u201cCompany\u201d</p>', [("\u201cCompany\u201d", 9.0)]),
        (f'<p>a<span style="{look}"> \u2013 b</span></p>', [("a", 12.0), (" \u2013 b", 9.0)]),
        (f'<p>a<span style="{look}"> b</span></p>', [("a", 12.0), (" b", 9.0)]),
        (f'<p>pay <span style="{look}">\u20ac5</span></p>', [("pay ", 12.0), ("\u20ac5", 9.0)]),
    ):
        text.setString("Old")
        text.createTextCursorByRange(text).setAllPropertiesToDefault()
        res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="full_document", content=content)
        assert res["status"] == "ok", res
        found = list(iter_elements(body_paragraphs(text)[0].createEnumeration()))
        assert [(run.getString(), run.getPropertyValue("CharHeight")) for run in found] == runs, content
        assert [run.getPropertyValue("CharWeight") == BOLD for run in found] == [size == 9.0 for _run, size in runs], content


@native_test
@with_native_doc("writer", reuse=False)
def test_text_formatting_of_a_whole_paragraph_survives_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """Bold, size, font and color set on a paragraph come back, in the body and in a table cell, and a span keeps its own."""
    text = doc.getText()
    text.setString("Notice to all staff\rNext")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(text.getEnd(), table, False)
    cell = table.getCellByName("A1")
    cell.setString("Order number")
    formatting = {"CharWeight": 150.0, "CharHeight": 15.0, "CharColor": 0x336699, "CharFontName": "Liberation Mono"}
    for para in (body_paragraphs(text)[0], next(iter_elements(cell.createEnumeration()))):
        for name, value in formatting.items():
            para.setPropertyValue(name, value)
    staff = text.createTextCursorByRange(body_paragraphs(text)[0].getEnd())
    staff.goLeft(len("staff"), True)
    staff.setPropertyValue("CharWeight", 100.0)
    staff.setPropertyValue("CharHeight", 9.0)

    def look(para: Any) -> list[tuple[Any, ...]]:
        return [
            (run.getString(), *(run.getPropertyValue(name) for name in formatting))
            for run in iter_elements(para.createEnumeration())
        ]

    before = look(body_paragraphs(text)[0])
    assert len(before) == 2
    tctx = native_writer_tool_context(doc, ctx)
    read = GetDocumentContent().execute(tctx, scope="full")["content"]
    for args in (
        {"target": "full_document", "content": read},
        {"target": "search", "old_content": "Notice to all staff", "content": read[: read.index("</p>") + 4]},
        {"target": "search", "old_content": "Order number", "content": read[read.rindex("<p", 0, read.index("Order")) : read.index("Order")] + "Order number</p>"},
    ):
        res = ApplyDocumentContent().execute(tctx, **args)
        assert res["status"] == "ok" and "warnings" not in res, (args, res)
        assert look(body_paragraphs(text)[0]) == before, (args, read)
        cell = doc.getTextTables().getByIndex(0).getCellByName("A1")
        assert look(next(iter_elements(cell.createEnumeration()))) == [("Order number", *formatting.values())], (args, read)


_WORD_HEADING2_STYLES_XML = (
    '<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/><w:lang w:val="en-US"/></w:rPr></w:rPrDefault>'
    '<w:pPrDefault><w:pPr><w:spacing w:after="160" w:line="259" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
    '<w:rPr><w:b w:val="0"/><w:rFonts w:ascii="Liberation Sans" w:hAnsi="Liberation Sans"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
    '<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="60"/><w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:b/></w:rPr></w:style>'
)


def _set_standard_and_heading4_weights(doc: Any) -> Any:
    """Set explicit normal weight on Standard and bold on Heading 4; return ParagraphStyles."""
    styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    for style, weight in (("Standard", 100.0), ("Heading 4", BOLD)):
        styles.getByName(style).setPropertyValue("CharWeight", weight)
    return styles


def _body_run_weights(text: Any) -> list[tuple[str, str, list[tuple[str, float]]]]:
    """Paragraph text, style name, and per-run weights for every body paragraph in *text*."""
    return [
        (
            para.getString(),
            para.getPropertyValue("ParaStyleName"),
            [(run.getString(), run.getPropertyValue("CharWeight")) for run in iter_elements(para.createEnumeration())],
        )
        for para in body_paragraphs(text)
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_normal_words_in_a_bold_heading_stay_normal_uno(ctx: Any, doc: Any) -> None:
    """Normal-weight spans in a bold heading stay normal weight on search and full_document writes."""
    styles = _set_standard_and_heading4_weights(doc)
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("Before\rFees not refundable\rAfter")
    body_paragraphs(text)[1].setPropertyValue("ParaStyleName", "Heading 4")
    words = text.createTextCursorByRange(body_paragraphs(text)[1].getEnd())
    words.goLeft(len("not refundable"), True)
    words.setPropertyValue("CharWeight", 100.0)

    before = _body_run_weights(text)
    assert before[1][2] == [("Fees ", BOLD), ("not refundable", 100.0)]
    names_before = styles.getElementNames()
    read = GetDocumentContent().execute(tctx, scope="full")["content"]
    heading = read[read.index("<h4") : read.index("</h4>") + len("</h4>")]
    for args in (
        {"target": "search", "old_content": "Fees not refundable", "content": heading},
        {"target": "full_document", "content": read},
    ):
        res = ApplyDocumentContent().execute(tctx, **args)
        assert res["status"] == "ok" and "warnings" not in res, (args, res)
        assert _body_run_weights(text) == before, args
    assert styles.getElementNames() == names_before


@native_test
@with_native_doc("writer", reuse=False)
def test_underline_of_a_clause_title_stays_off_the_clause_below_uno(ctx: Any, doc: Any) -> None:
    """Underline and case map from a self-following clause title style do not stamp onto the clause below."""
    title_style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Quotations")
    title_style.setPropertyValue("CharUnderline", 1)
    title_style.setPropertyValue("CharCaseMap", 1)
    text = doc.getText()
    text.setString("Before\rBackground\rThe parties agree\rAfter")
    body_paragraphs(text)[1].setPropertyValue("ParaStyleName", "Quotations")
    tctx = native_writer_tool_context(doc, ctx)

    def look() -> list[tuple[Any, ...]]:
        return [
            (
                para.getPropertyValue("ParaStyleName"),
                run.getString(),
                run.getPropertyValue("CharUnderline"),
                run.getPropertyValue("CharCaseMap"),
            )
            for para in body_paragraphs(text)
            for run in iter_elements(para.createEnumeration())
        ]

    before = look()
    assert before[1:3] == [("Quotations", "Background", 1, 1), ("Standard", "The parties agree", 0, 0)]
    for content in (
        '<p data-lo-style="Quotations">Background</p><p data-lo-style="Standard">The parties agree</p>',
        "<p>Background</p><p>The parties agree</p>",
    ):
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Background\nThe parties agree", content=content
        )
        assert res["status"] == "ok", res
        assert look() == before, content


@native_test
def test_word_default_spacing_not_stamped_on_heading_uno(ctx: Any) -> None:
    """Word paragraph defaults on the root style do not stamp onto headings while run weights stay intact."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "spacing.docx"
        write_docx(
            path,
            docx_para(docx_run("Before"))
            + docx_para(docx_run("Scope of work"), "Heading2")
            + docx_para(docx_run("Body text"))
            + docx_para(docx_run("Second head"), "Heading2")
            + docx_para(docx_run("After")),
            styles=_WORD_HEADING2_STYLES_XML,
            numbering="",
        )
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
            tctx = native_writer_tool_context(doc, ctx)
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="Second head",
                content='<h2 data-lo-style="Heading2">Second <span style="font-weight:normal">head</span></h2>',
            )
            assert res["status"] == "ok", res
            heading = body_paragraphs(doc.getText())[3]
            assert heading.getPropertyValue("ParaStyleName") == "Heading 2"
            assert (
                heading.getPropertyValue("ParaTopMargin"),
                heading.getPropertyValue("ParaBottomMargin"),
            ) == (423, 106)
            assert heading.getPropertyState("ParaTopMargin").value != "DIRECT_VALUE"
            assert heading.getPropertyState("ParaBottomMargin").value != "DIRECT_VALUE"
            runs = [
                (run.getString(), run.getPropertyValue("CharWeight"))
                for run in iter_elements(heading.createEnumeration())
            ]
            assert runs == [("Second ", BOLD), ("head", 100.0)], runs


@native_test
@with_native_doc("writer", reuse=False)
def test_failed_import_restores_target_style_uno(ctx: Any, doc: Any) -> None:
    """A failed HTML import restores the parked empty target paragraph back to its host style."""
    styles = _set_standard_and_heading4_weights(doc)
    text = doc.getText()
    text.setString("Before\r\rAfter")
    body_paragraphs(text)[1].setPropertyValue("ParaStyleName", "Heading 4")
    names_before = styles.getElementNames()
    target_cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
    seen_style: list[str] = []

    def _boom(cursor: Any, *_args: Any, **_kwargs: Any) -> None:
        seen_style.append(cursor.getPropertyValue("ParaStyleName"))
        raise ToolExecutionError("import failed", code="HTML_IMPORT_FAILED")

    raised = False
    with patch.object(html_import, "insert_html_fragment_at_cursor", side_effect=_boom):
        try:
            html_import.insert_mixed_or_plain_html(
                doc, ctx, target_cur, '<h4 data-lo-style="Heading4">Fees</h4>'
            )
        except ToolExecutionError:
            raised = True

    assert raised
    assert seen_style == ["Paragraph style"]
    paras = body_paragraphs(text)
    assert paras[1].getPropertyValue("ParaStyleName") == "Heading 4"
    assert all(p.getPropertyValue("ParaStyleName") != "Paragraph style" for p in paras)
    assert styles.getElementNames() == names_before


@native_test
@with_native_doc("writer", reuse=False)
def test_direct_import_restores_leftover_paragraph_style_uno(ctx: Any, doc: Any) -> None:
    """A successful direct import restores the leftover paragraph out of the parked root style."""
    _set_standard_and_heading4_weights(doc)
    text = doc.getText()
    text.setString("Before\r\rAfter")
    body_paragraphs(text)[1].setPropertyValue("ParaStyleName", "Heading 4")
    target_cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())

    html_import.insert_mixed_or_plain_html(
        doc,
        ctx,
        target_cur,
        '<h4 data-lo-style="Heading4">Fees <span style="font-weight:normal">not refundable</span></h4>',
    )

    assert _body_run_weights(text) == [
        ("Before", "Standard", [("Before", 100.0)]),
        ("Fees not refundable", "Heading 4", [("Fees ", BOLD), ("not refundable", 100.0)]),
        ("", "Text body", [("", 100.0)]),
        ("After", "Standard", [("After", 100.0)]),
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_one_sided_char_border_on_empty_end_target_uno(ctx: Any, doc: Any) -> None:
    """An empty target with a one-sided direct character border imports without raising and keeps border and weights."""
    _set_standard_and_heading4_weights(doc)
    text = doc.getText()
    text.setString("Before\r")
    line = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    line.OuterLineWidth = 26
    line.LineWidth = 26
    line.Color = 0xFF0000
    body_paragraphs(text)[1].setPropertyValue("CharBottomBorder", line)

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="end",
        content='<h2>Head <span style="font-weight:normal">note</span></h2><p>Body</p>',
    )
    assert res["status"] == "ok", res
    got = [
        (
            para.getString(),
            para.getPropertyValue("ParaStyleName"),
            para.getPropertyState("CharBottomBorder").value,
            para.getPropertyValue("CharBottomBorder").OuterLineWidth,
            [(run.getString(), run.getPropertyValue("CharWeight")) for run in iter_elements(para.createEnumeration())],
        )
        for para in body_paragraphs(text)
    ]
    assert got == [
        ("Before", "Standard", "DEFAULT_VALUE", 0, [("Before", 100.0)]),
        ("Head note", "Heading 2", "DIRECT_VALUE", 26, [("Head ", BOLD), ("note", 100.0)]),
        ("Body", "Text body", "DIRECT_VALUE", 26, [("Body", 100.0)]),
    ], got


@native_test
def test_word_interop_grab_bags_survive_end_insert_uno(ctx: Any) -> None:
    """Word interop grab bags on an empty target paragraph survive the root-style park on end inserts."""
    rich_empty = (
        '<w:p><w:pPr><w:pStyle w:val="Normal"/>'
        '<w:shd w:val="clear" w:color="auto" w:fill="EEEEEE"/>'
        '<w:rPr><w:color w:val="1F4E79" w:themeColor="accent1" w:themeShade="80"/>'
        '<w:shd w:val="clear" w:color="auto" w:fill="DDDDDD"/></w:rPr>'
        "</w:pPr></w:p>"
    )
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "grab_bags.docx"
        write_docx(
            path,
            docx_para(docx_run("Before")) + rich_empty,
            styles=_WORD_HEADING2_STYLES_XML,
            numbering="",
        )
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx),
                target="end",
                content='<h2 data-lo-style="Heading2">Head <span style="font-weight:normal">note</span></h2><p>Body</p>',
            )
            assert res["status"] == "ok", res
            heading = body_paragraphs(doc.getText())[1]
            para_bag = sorted(pv.Name for pv in heading.getPropertyValue("ParaInteropGrabBag"))
            char_bag = {pv.Name for pv in heading.getPropertyValue("CharInteropGrabBag")}
            assert para_bag == ["CharThemeFill"], para_bag
            assert "CharThemeColor" in char_bag, char_bag
            runs = [
                (run.getString(), run.getPropertyValue("CharWeight"))
                for run in iter_elements(heading.createEnumeration())
            ]
            assert runs == [("Head ", BOLD), ("note", 100.0)], runs


@native_test
@with_native_doc("writer", reuse=False)
def test_unstyled_target_undo_redo_uno(ctx: Any, doc: Any) -> None:
    """Undo/Redo of a write through the parked root style is one step and restores style and run weights."""
    styles = _set_standard_and_heading4_weights(doc)
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("Before\rFees not refundable\rAfter")
    body_paragraphs(text)[1].setPropertyValue("ParaStyleName", "Heading 4")
    words = text.createTextCursorByRange(body_paragraphs(text)[1].getEnd())
    words.goLeft(len("not refundable"), True)
    words.setPropertyValue("CharWeight", 100.0)

    before = _body_run_weights(text)
    names_before = styles.getElementNames()
    undo_mgr = doc.getUndoManager()
    undo_before = len(undo_mgr.getAllUndoActionTitles())

    res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Fees not refundable",
        content='<h4 data-lo-style="Heading4">Fees <span style="font-weight:normal">non-refundable</span></h4>',
    )
    assert res["status"] == "ok", res
    assert len(undo_mgr.getAllUndoActionTitles()) == undo_before + 1
    expected_after = [
        ("Before", "Standard", [("Before", 100.0)]),
        ("Fees non-refundable", "Heading 4", [("Fees ", BOLD), ("non-refundable", 100.0)]),
        ("After", "Standard", [("After", 100.0)]),
    ]
    assert _body_run_weights(text) == expected_after

    undo_mgr.undo()
    assert _body_run_weights(text) == before
    assert all(p.getPropertyValue("ParaStyleName") != "Paragraph style" for p in body_paragraphs(text))
    assert styles.getElementNames() == names_before

    undo_mgr.redo()
    assert _body_run_weights(text) == expected_after
    assert all(p.getPropertyValue("ParaStyleName") != "Paragraph style" for p in body_paragraphs(text))
    assert styles.getElementNames() == names_before


@native_test
@with_native_doc("writer", reuse=False)
def test_paragraph_background_survives_end_insert_uno(ctx: Any, doc: Any) -> None:
    """Gradient, hatch, bitmap, and percentage-transparency fills on an empty target survive the root-style park."""
    _set_standard_and_heading4_weights(doc)
    text = doc.getText()
    gradient = uno.createUnoStruct("com.sun.star.awt.Gradient2")
    gradient.StartColor, gradient.EndColor = 0xFF0000, 0x0000FF
    hatch = uno.createUnoStruct("com.sun.star.drawing.Hatch")
    hatch.Color, hatch.Distance, hatch.Angle = 0x112233, 200, 450
    graphic = graphic_from_bytes(ctx, png_bytes(8, 8, (0x33, 0x66, 0x99)))
    cases: tuple[tuple[str, dict[str, Any], tuple[str, ...]], ...] = (
        ("GRADIENT", {"FillGradient": gradient}, ("FillGradient",)),
        ("HATCH", {"FillHatch": hatch}, ("FillHatch",)),
        (
            "BITMAP",
            {"FillBitmap": graphic, "FillBitmapStretch": True, "FillBitmapTile": False},
            ("FillBitmapStretch", "FillBitmapTile"),
        ),
        ("SOLID", {"FillColor": 0x00FF00, "FillTransparence": 40}, ("FillColor", "FillTransparence")),
    )
    for style, props, compare_names in cases:
        text.setString("Before\r")
        target = body_paragraphs(text)[1]
        reset_properties_to_default(target, PARA_FILL_PROPERTIES)
        for name, value in props.items():
            target.setPropertyValue(name, value)
        target.setPropertyValue("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", style))
        before = {name: target.getPropertyValue(name) for name in compare_names}
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="end", content="<p>One</p><p>Two</p>"
        )
        assert res["status"] == "ok", (style, res)
        for para in body_paragraphs(text)[1:]:
            assert para.getPropertyValue("FillStyle").value == style, (style, para.getString())
            assert {name: para.getPropertyValue(name) for name in compare_names} == before, (style, para.getString())
            if style == "BITMAP":
                assert para.getPropertyValue("FillBitmap") is not None, para.getString()


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_block_own_alignment_survives_formatted_target_without_shifting_later_slots_uno(
    ctx: Any, doc: Any
) -> None:
    """Block align=/text-align survives direct target formatting and restyling without shifting later paragraphs."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    controller = doc.getCurrentController()

    def _seed_indented() -> None:
        text.setString("Host")
        text.createTextCursorByRange(text).setAllPropertiesToDefault()
        body_paragraphs(text)[0].setPropertyValue("ParaLeftMargin", 3000)

    def _seed_standard() -> None:
        text.setString("Old")
        text.createTextCursorByRange(text).setAllPropertiesToDefault()

    def _seed_centered_standard() -> None:
        text.setString("Old")
        text.createTextCursorByRange(text).setAllPropertiesToDefault()
        body_paragraphs(text)[0].setPropertyValue("ParaAdjust", 3)

    def _seed_pre_right_and_standard() -> None:
        text.setString("a\rb\rc")
        text.createTextCursorByRange(text).setAllPropertiesToDefault()
        paras = body_paragraphs(text)
        paras[0].setPropertyValue("ParaStyleName", "Preformatted Text")
        paras[1].setPropertyValue("ParaStyleName", "Preformatted Text")
        paras[1].setPropertyValue("ParaAdjust", 1)

    def _seed_partial_two_paras() -> None:
        text.setString("First\rSecond tail")
        text.createTextCursorByRange(text).setAllPropertiesToDefault()
        paras = body_paragraphs(text)
        paras[0].setPropertyValue("ParaLeftMargin", 3000)
        sel = text.createTextCursorByRange(paras[0].getStart())
        sel.gotoRange(paras[1].getStart(), True)
        sel.goRight(len("Second"), True)
        controller.select(sel)

    cases: tuple[tuple[str, Any, dict[str, Any], dict[str, int | None]], ...] = (
        (
            "indented_end",
            _seed_indented,
            {"target": "end", "content": '<h1 align="center">Title</h1>'},
            {"Title": 3},
        ),
        (
            "whole_standard",
            _seed_standard,
            {"target": "search", "old_content": "Old", "content": '<p align="center">Centered</p>'},
            {"Centered": 3},
        ),
        (
            "left_over_centered_standard",
            _seed_centered_standard,
            {"target": "search", "old_content": "Old", "content": '<p align="left">Left</p>'},
            {"Left": 0},
        ),
        (
            "whole_plus_partial_selection",
            _seed_partial_two_paras,
            {"target": "selection", "content": '<p align="center">One</p><p>Two</p>'},
            {"One": 3},
        ),
        (
            "pre_multiline_no_shift",
            _seed_standard,
            {"target": "full_document", "content": '<pre>l1\nl2</pre><p align="center">c</p>'},
            {"l2": None, "c": 3},
        ),
        (
            "pre_multiline_search_no_shift",
            _seed_standard,
            {
                "target": "search",
                "old_content": "Old",
                "content": '<pre>l1\nl2</pre><p align="center">c</p>',
            },
            {"l2": None, "c": 3},
        ),
        (
            "pre_multiline_full_document_restores_host_align",
            _seed_pre_right_and_standard,
            {"target": "full_document", "content": '<pre>l1\nl2</pre><p align="center">c</p>'},
            {"l2": 1, "c": 3},
        ),
        (
            "pre_fenced_code_search_no_shift",
            _seed_standard,
            {
                "target": "search",
                "old_content": "Old",
                "content": '<pre><code>l1\nl2\n</code></pre><p align="center">c</p>',
            },
            {"l2": None, "c": 3},
        ),
        (
            "pre_spaces_only_no_shift",
            _seed_standard,
            {"target": "full_document", "content": '<pre>   </pre><p align="center">c</p>'},
            {"   ": None, "c": 3},
        ),
        (
            "pre_escaped_nl_search_no_shift",
            _seed_standard,
            {
                "target": "search",
                "old_content": "Old",
                "content": r'<pre>l1\nl2</pre><p align="center">c</p>',
            },
            {"l2": None, "c": 3},
        ),
        (
            "pre_escaped_nl_full_document_restores_host_align",
            _seed_pre_right_and_standard,
            {"target": "full_document", "content": r'<pre>l1\nl2</pre><p align="center">c</p>'},
            {"l2": 1, "c": 3},
        ),
        (
            "pre_prose_lt_search_no_shift",
            _seed_standard,
            {
                "target": "search",
                "old_content": "Old",
                "content": '<pre>for (int i=0; i<n; ++i)\n    sum += i;</pre><p align="center">c</p>',
            },
            {"    sum += i;": None, "c": 3},
        ),
        (
            "bare_text_no_shift",
            _seed_standard,
            {"target": "full_document", "content": 'Intro<h1 align="center">T</h1>'},
            {"Intro": None, "T": 3},
        ),
    )

    for label, seed, kwargs, expected in cases:
        seed()
        res = tool.execute(tctx, **kwargs)
        assert res["status"] == "ok", (label, res)
        by_text = {p.getString(): int(p.getPropertyValue("ParaAdjust")) for p in body_paragraphs(text)}
        for para_text, want in expected.items():
            got = by_text[para_text]
            if want is None:
                assert got != 3, (label, para_text, by_text)
            else:
                assert got == want, (label, para_text, by_text)

    # A multi-line <pre> (including unspaced < placeholders) must not shift data-lo-style onto its continuation line.
    for pre_html, line2 in (
        ('<pre>l1\nl2</pre><p data-lo-style="Heading1">c</p>', "l2"),
        ('<pre>Usage:\n<file></pre><p data-lo-style="Heading1">c</p>', "<file>"),
    ):
        _seed_standard()
        style_res = tool.execute(tctx, target="search", old_content="Old", content=pre_html)
        assert style_res["status"] == "ok", (pre_html, style_res)
        styles_by_text = {p.getString(): p.getPropertyValue("ParaStyleName") for p in body_paragraphs(text)}
        assert styles_by_text[line2] == "Preformatted Text", (pre_html, styles_by_text)
        assert styles_by_text["c"] == "Heading 1", (pre_html, styles_by_text)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_inline_top_and_bottom_margins_arrive_uno(ctx: Any, doc: Any) -> None:
    """Each side an inline style names arrives, 0 and 0.5 cm too; the other side is the paragraph style's."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    cases = (
        ("margin:0", 0, 0),
        ("margin-top:0", 0, None),
        ("margin-bottom:0", None, 0),
        ("margin-bottom:6pt", None, 212),
        ("margin-top:12pt", 423, None),
        ("margin-bottom:0.5cm", None, 500),
        ("margin-top:12pt; margin-bottom:6pt", 423, 212),
    )
    for tag in ("p", "h2", "li"):
        for css, top, bottom in cases:
            blocks = f'<{tag} style="{css}">First</{tag}><{tag} style="{css}">Later</{tag}>'
            content = f"<ul>{blocks}</ul>" if tag == "li" else blocks
            for target in ("full_document", "end"):
                doc.getText().setString("" if target == "full_document" else "Before")
                res = tool.execute(tctx, target=target, content=content)
                assert res.get("status") == "ok", (tag, css, target, res)
                paras = [p for p in body_paragraphs(doc.getText()) if p.getString() in ("First", "Later")]
                assert len(paras) == 2, (tag, css, target)
                for para in paras:
                    style = styles.getByName(para.getPropertyValue("ParaStyleName"))
                    for prop, asked in (("ParaTopMargin", top), ("ParaBottomMargin", bottom)):
                        expected = style.getPropertyValue(prop) if asked is None else asked
                        actual = para.getPropertyValue(prop)
                        assert abs(actual - expected) <= 5, (tag, css, target, para.getString(), prop, actual, expected)

    # In a replace that keeps the old paragraph's layout, the side left out stays the old one's.
    seed_styled_body(doc, [("Standard", "Old")])
    body_paragraphs(doc.getText())[0].setPropertyValue("ParaTopMargin", 700)
    res = tool.execute(tctx, target="search", old_content="Old", content='<p style="margin-bottom:0">New</p>')
    assert res.get("status") == "ok", res
    para = body_paragraphs(doc.getText())[0]
    assert abs(para.getPropertyValue("ParaTopMargin") - 700) <= 5
    assert para.getPropertyValue("ParaBottomMargin") == 0


_BEFORE_HEADING_CONTENTS = (
    ("<p><b>New</b> one</p>", ["New one"]),
    ("<p><b>New</b> one</p><p><b>New</b> two</p>", ["New one", "New two"]),
    ("<ul><li><b>New</b> one</li><li><b>New</b> two</li></ul>", ["New one", "New two"]),
)


def _numbering_state(para: Any) -> tuple[Any, ...]:
    return (
        para.getString(),
        para.getPropertyValue("NumberingStyleName"),
        para.getPropertyValue("NumberingLevel"),
        para.getPropertyValue("ListLabelString"),
        # CharComplexColor is a UNO object that compares by identity; CharColor carries the colour.
        tuple((v.Name, v.Value) for v in para.getPropertyValue("ListAutoFormat") or () if v.Name != "CharComplexColor"),
        # A size set on the whole paragraph is the size of its number.
        para.getPropertyValue("CharHeight"),
    )


def _paragraph_state(para: Any) -> tuple[Any, ...]:
    runs = [
        (r.getString(), r.getPropertyValue("CharWeight"), r.getPropertyValue("CharHeight"), r.getPropertyValue("CharColor"))
        for r in iter_elements(para.createEnumeration())
        if r.getString()
    ]
    return para.getPropertyValue("ParaStyleName"), para.getPropertyValue("ParaAdjust"), runs, _numbering_state(para)


@native_test
@with_native_doc("writer", reuse=False)
def test_bold_survives_blocks_put_before_a_heading_uno(ctx: Any, doc: Any) -> None:
    """Bold blocks put before a heading or a leading title stay bold, and that paragraph keeps its formatting."""
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    undo_mgr = doc.getUndoManager()
    cases = (
        ("Heading 1", 1, {"target": "search", "old_content": "Second heading words", "position": "before"}, False),
        # A numbering restart on a paragraph with text still takes the plain style during the import.
        ("Heading 1", 1, {"target": "search", "old_content": "Second heading words", "position": "before"}, True),
        ("Title", 0, {"target": "beginning"}, False),
    )
    for style, index, where, restart in cases:
        for content, added in _BEFORE_HEADING_CONTENTS:
            text.setString("")
            text.setString("Intro\rSecond heading words\rAfter")
            host = body_paragraphs(text)[index]
            host.setPropertyValue("ParaStyleName", style)
            # One size over the whole paragraph, and one word that overrides it.
            whole = text.createTextCursorByRange(host.getStart())
            whole.gotoEndOfParagraph(True)
            whole.setPropertyValue("CharHeight", 30.0)
            whole.collapseToStart()
            whole.goRight(3, True)
            whole.setPropertyValue("CharHeight", 20.0)
            host.setPropertyValue("ParaAdjust", 3)
            host.setPropertyValue("BreakType", uno.Enum("com.sun.star.style.BreakType", "PAGE_BEFORE"))
            if restart:
                host.setPropertyValue("NumberingStyleName", "Numbering 123")
                host.setPropertyValue("ParaIsNumberingRestart", True)
            before = [_paragraph_state(p) for p in body_paragraphs(text)]
            undo_before = len(undo_mgr.getAllUndoActionTitles())

            res = ApplyDocumentContent().execute(tctx, content=content, **where)
            assert res["status"] == "ok", res

            paras = body_paragraphs(text)
            new = paras[index : index + len(added)]
            assert [p.getString() for p in new] == added, (style, content)
            for para in new:
                assert para.getPropertyValue("ParaStyleName") == "Text body", (style, content)
                first = next(iter_elements(para.createEnumeration()))
                assert (first.getString(), first.getPropertyValue("CharWeight")) == ("New", BOLD), (style, content)
            after = _paragraph_state(paras[index + len(added)])
            if restart:
                # The restart moves to the first added block, so only the heading's label changes.
                assert after[:3] == before[index][:3], (style, content)
                assert after[3][:3] == before[index][3][:3], (style, content)
            else:
                assert after == before[index], (style, content)
            # The page break moves to the first added block, which now starts that page.
            assert new[0].getPropertyValue("BreakType").value == "PAGE_BEFORE", (style, content)

            assert len(undo_mgr.getAllUndoActionTitles()) == undo_before + 1
            undo_mgr.undo()
            assert [_paragraph_state(p) for p in body_paragraphs(text)] == before, (style, content)
            assert body_paragraphs(text)[index].getPropertyValue("BreakType").value == "PAGE_BEFORE"


def _docx_block(text: str, style: str, ppr: str = "") -> str:
    return f'<w:p><w:pPr><w:pStyle w:val="{style}"/>{ppr}</w:pPr>{docx_run(text)}</w:p>'


def _docx_numbered(num_id: int, level: int) -> str:
    return f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{num_id}"/></w:numPr>'


# The paragraph mark's formatting is the number's own formatting.
_RED_MARK = '<w:rPr><w:b/><w:color w:val="C00000"/><w:sz w:val="32"/></w:rPr>'


def _numbered_contract(path: Path, body: str = "") -> None:
    """A .docx whose Heading 1 and Heading 2 are numbered levels, with the paragraphs a style switch can damage."""
    run_font = '<w:rFonts w:ascii="Arial" w:hAnsi="Arial"/><w:sz w:val="20"/>'
    levels = "".join(
        f'<w:lvl w:ilvl="{i}"><w:start w:val="1"/><w:numFmt w:val="decimal"/>{style}<w:lvlText w:val="{label}"/></w:lvl>'
        for i, (style, label) in enumerate(
            (('<w:pStyle w:val="Heading1"/>', "%1."), ('<w:pStyle w:val="Heading2"/>', "%1.%2"), ("", "%1.%2.%3"))
        )
    )
    styles = (
        f'<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:rPr>{run_font}</w:rPr></w:style>'
        + "".join(
            f'<w:style w:type="paragraph" w:styleId="Heading{n}"><w:name w:val="heading {n}"/><w:basedOn w:val="Normal"/>'
            f'<w:pPr><w:numPr><w:ilvl w:val="{n - 1}"/><w:numId w:val="1"/></w:numPr><w:outlineLvl w:val="{n - 1}"/></w:pPr>'
            "<w:rPr><w:b/></w:rPr></w:style>"
            for n in (1, 2)
        )
        + '<w:style w:type="paragraph" w:styleId="Clause"><w:name w:val="Clause"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="2"/></w:numPr></w:pPr></w:style>'
    )

    write_docx(
        path,
        body
        or _docx_block("Parties", "Heading1")
        # Word writes numId 0 for a heading whose number is turned off.
        + _docx_block("Schedule heading", "Heading1", _docx_numbered(0, 0))
        + _docx_block("Sub part", "Heading2")
        + _docx_block("Demoted part", "Heading2", _docx_numbered(1, 2))
        + _docx_block("The Seller shall deliver.", "Clause", _RED_MARK)
        + _docx_block("Linked heading", "Heading1")
        + _docx_block("Tail", "Heading1"),
        styles=styles,
        numbering=(
            f'<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>{levels}</w:abstractNum>'
            '<w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
            '<w:lvlText w:val="(%1)"/></w:lvl></w:abstractNum>'
            '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
            '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
        ),
    )


@native_test
def test_insert_before_numbered_heading_keeps_numbering_uno(ctx: Any) -> None:
    """Content put before a numbered heading or clause leaves every label and number format alone, also after Undo."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "numbered.docx"
        _numbered_contract(path)
        cases = (
            # (target, whether its style is switched during the import, with Track Changes and Reject All)
            ("Schedule heading", True, False),
            ("Schedule heading", True, True),
            ("The Seller shall deliver.", True, False),
            ("The Seller shall deliver.", True, True),
            # Left as they are: switching their style would damage their number.
            ("Demoted part", False, False),
            ("Linked heading", False, False),
        )
        for target, switched, track in cases:
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
                text = doc.getText()
                if target == "Linked heading":
                    heading = next(p for p in body_paragraphs(text) if p.getString() == target)
                    whole = text.createTextCursorByRange(heading.getStart())
                    whole.gotoEndOfParagraph(True)
                    whole.setPropertyValue("CharHeight", 40.0)
                    whole.collapseToStart()
                    whole.goRight(6, True)
                    whole.setPropertyValue("HyperLinkURL", "http://example.org/")
                before = [_paragraph_state(p) for p in body_paragraphs(text)]
                if target == "The Seller shall deliver.":
                    label, number_format = before[[s[3][0] for s in before].index(target)][3][3:5]
                    assert label and number_format, "the fixture's clause must have a formatted number"
                index = [state[3][0] for state in before].index(target)
                doc.setPropertyValue("RecordChanges", track)

                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    content="<p><b>New</b> one</p>",
                    target="search",
                    old_content=target,
                    position="before",
                )
                assert res["status"] == "ok", res
                paras = body_paragraphs(text)
                assert paras[index].getString() == "New one", target
                after = [_paragraph_state(p) for p in paras]
                del after[index]
                if switched:
                    first = next(r for r in iter_elements(paras[index].createEnumeration()) if r.getString())
                    assert first.getPropertyValue("CharWeight") == BOLD, (target, track)
                    assert after == before, (target, track)
                else:
                    # The added block takes a number of its own here, so later labels move on.
                    def unlabelled(states: list[Any]) -> list[Any]:
                        return [(s[:3], s[3][:3], s[3][4:]) for s in states]

                    assert unlabelled(after) == unlabelled(before), (target, track)

                if track:
                    reject_all_changes(doc, ctx)
                else:
                    doc.getUndoManager().undo()
                assert [_paragraph_state(p) for p in body_paragraphs(text)] == before, (target, track)


@native_test
def test_headings_added_in_an_empty_line_are_numbered_uno(ctx: Any) -> None:
    """An empty line's turned-off number or formatted number does not pass to a heading added in it."""
    first, last = _docx_block("Parties", "Heading1"), _docx_block("Tail", "Heading1")
    off = _docx_block("", "Normal", _docx_numbered(0, 0))
    clause = _docx_block("", "Clause", _RED_MARK)
    cases = (
        # (body, target, label of each heading in document order)
        (first + off + last, "selection", [("Parties", "1."), ("NH", "2."), ("Tail", "3.")]),
        (first + last + off, "end", [("Parties", "1."), ("Tail", "2."), ("NH", "3.")]),
        (first + clause + last, "selection", None),
    )
    for body, target, labels in cases:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = Path(folder) / "empty_line.docx"
            _numbered_contract(path, body)
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
                if target == "selection":
                    empty = body_paragraphs(doc.getText())[1]
                    doc.getCurrentController().getViewCursor().gotoRange(empty.getStart(), False)
                res = ApplyDocumentContent().execute(
                    pinned_writer_tool_context(doc, ctx), content="<h1>NH</h1><p>np</p>", target=target
                )
                assert res["status"] == "ok", res
                paras = body_paragraphs(doc.getText())
                if labels is None:
                    added = next(p for p in paras if p.getString() == "NH")
                    assert not added.getPropertyValue("ListAutoFormat"), target
                else:
                    headings = [p for p in paras if p.getPropertyValue("ParaStyleName") == "Heading 1"]
                    assert [(p.getString(), p.getPropertyValue("ListLabelString")) for p in headings] == labels, target


@native_test
@with_native_doc("writer", reuse=False)
def test_loose_tail_or_br_before_heading_keeps_heading_uno(ctx: Any, doc: Any) -> None:
    """Content ending in loose text or <br> put before a Heading 1 does not swallow the heading."""
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    rules = doc.getChapterNumberingRules()
    level0 = list(rules.getByIndex(0))
    for prop in level0:
        if prop.Name == "NumberingType":
            prop.Value = 4  # ARABIC
    uno.invoke(rules, "replaceByIndex", (0, uno.Any("[]com.sun.star.beans.PropertyValue", tuple(level0))))
    cases = (
        ({"target": "beginning"}, "<p>a</p>", ["a"], False),
        ({"target": "beginning"}, "<p>a</p>tail", ["a", "tail"], False),
        ({"target": "beginning"}, "<p>a</p>tail", ["a", "tail"], True),
        ({"target": "beginning"}, "<p>a</p>tail</div>", ["a", "tail"], False),
        ({"target": "beginning"}, "<p>a</p>tail</div>", ["a", "tail"], True),
        ({"target": "beginning"}, "<div><p>a</p>tail</div>", ["a", "tail"], False),
        ({"target": "beginning"}, "<dl><dd>tail</dd>", ["tail"], False),
        ({"target": "beginning"}, "<p>a</p><br>", ["a", "\n"], False),
        ({"target": "beginning"}, "<p>a</p><br>", ["a", "\n"], True),
        ({"target": "beginning"}, "a<br>", ["a\n"], False),
        ({"target": "beginning"}, "<p>a</p><section>tail</section>", ["a", "tail"], False),
        ({"target": "beginning"}, "<table><tr><td>x</td></tr></table>tail", ["tail"], False),
        ({"target": "search", "old_content": "MyHeading", "position": "before"}, "<p>a</p>tail", ["a", "tail"], False),
    )
    for where, content, expected_paras, track in cases:
        text.setString("MyHeading")
        heading = body_paragraphs(text)[0]
        heading.setPropertyValue("ParaStyleName", "Heading 1")
        before = _paragraph_state(heading)
        doc.setPropertyValue("RecordChanges", track)

        res = ApplyDocumentContent().execute(tctx, content=content, **where)
        assert res["status"] == "ok", (where, content, track, res)
        paras = body_paragraphs(text)
        assert [p.getString() for p in paras[:-1]] == expected_paras, (where, content, track)
        assert _paragraph_state(paras[-1]) == before, (where, content, track)
        if content == "<div><p>a</p>tail</div>":
            assert paras[1].getPropertyValue("ParaBottomMargin") == paras[0].getPropertyValue(
                "ParaBottomMargin"
            )

        if track:
            reject_all_changes(doc, ctx)
        else:
            doc.getUndoManager().undo()
        assert [_paragraph_state(p) for p in body_paragraphs(text)] == [before], (where, content, track)

    # An empty paragraph has no text after the caret, so <br> content does not add an extra blank paragraph.
    # The trailing space matches master (from the newline before </body> in _wrap_html_fragment).
    text.setString("Alpha\r\rOmega")
    doc.getCurrentController().getViewCursor().gotoRange(body_paragraphs(text)[1].getStart(), False)
    doc.setPropertyValue("RecordChanges", False)
    res = ApplyDocumentContent().execute(tctx, target="selection", content="Name<br>Title")
    assert res["status"] == "ok", res
    got = [p.getString() for p in body_paragraphs(text)]
    assert got == ["Alpha", "Name\nTitle ", "Omega"], got
