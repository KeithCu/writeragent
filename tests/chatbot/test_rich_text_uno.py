# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Live Writer checks for plugin.chatbot.rich_text.append_rich_text_with_span."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.testing_utils import TestingFactory


def _hidden_writer(ctx: Any) -> Any:
    import uno

    from plugin.framework.uno_context import get_desktop

    hidden = uno.createUnoStruct("com.sun.star.beans.PropertyValue", Name="Hidden", Value=True)
    return get_desktop(ctx).loadComponentFromURL("private:factory/swriter", "_blank", 0, (hidden,))


def _paragraph_runs(doc: Any) -> list[list[tuple[str, int]]]:
    """(text, CharColor) runs per paragraph."""
    out: list[list[tuple[str, int]]] = []
    paras = doc.getText().createEnumeration()
    while paras.hasMoreElements():
        para = paras.nextElement()
        if not hasattr(para, "createEnumeration"):
            continue
        runs: list[tuple[str, int]] = []
        portions = para.createEnumeration()
        while portions.hasMoreElements():
            portion = portions.nextElement()
            txt = portion.getString()
            if txt:
                runs.append((txt, int(portion.CharColor)))
        out.append(runs)
    return out


@native_test
def test_user_row_color_does_not_bleed_into_previous_answer(ctx):
    """Restored history drew the tail of 'done' in the You color (Scrolly QA).

    The body range was positioned with doc.CharacterCount, which skips
    paragraph breaks, so it started inside the previous answer.
    """
    from plugin.chatbot.rich_text import ChatTheme, append_rich_text_with_span

    doc = _hidden_writer(ctx)
    try:
        ok, _added = append_rich_text_with_span(doc, "first question", role="user")
        assert ok
        ok, _added = append_rich_text_with_span(doc, "done", role="assistant")
        assert ok
        ok, _added = append_rich_text_with_span(doc, "second question", role="user")
        assert ok
        theme = ChatTheme.resolve(doc)
        # Rows may share one paragraph (line breaks), so judge runs, not paragraphs.
        runs = [run for para in _paragraph_runs(doc) for run in para]
        text = "".join(t for t, _c in runs)
        assert "done" in text, "answer row missing: %r" % runs
        start = text.index("Assistant: ")
        end = text.index("You: ", start)
        pos = 0
        for txt, color in runs:
            run_start, pos = pos, pos + len(txt)
            if pos <= start or run_start >= end:
                continue
            if not txt.strip():
                continue
            assert color != theme.user_color, "You color bled into the answer: %r" % runs
        assert runs[-1][0].endswith("second question"), runs
        assert runs[-1][1] == theme.user_color, "user row lost its color: %r" % runs
    finally:
        TestingFactory.close_doc(doc)


@native_test
def test_html_body_range_covers_the_imported_list(ctx):
    """The body range now starts at a position taken before the HTML import.

    If that position moved to the end of the insert, list tightening would get
    an empty range and sidebar lists would keep the wide default indent.
    """
    from unittest.mock import patch

    import plugin.chatbot.rich_text as rich_text

    seen: list[str] = []
    real_tighten = rich_text._tighten_list_indent

    def record(body_range: Any) -> None:
        seen.append(body_range.getString())
        real_tighten(body_range)

    doc = _hidden_writer(ctx)
    try:
        ok, _added = rich_text.append_rich_text_with_span(doc, "first question", role="user")
        assert ok
        with patch.object(rich_text, "_tighten_list_indent", record):
            ok, _added = rich_text.append_rich_text_with_span(doc, "<ul><li>alpha</li><li>beta</li></ul>", role="assistant")
            assert ok
        assert seen, "list tightening did not run"
        assert "alpha" in seen[-1] and "beta" in seen[-1], "body range missed the list: %r" % seen
        assert "first question" not in seen[-1], "body range reached the previous row: %r" % seen
    finally:
        TestingFactory.close_doc(doc)


def _list_labels(doc: Any) -> list[tuple[str, str]]:
    """(text, ListLabelString) for each non-empty paragraph."""
    out: list[tuple[str, str]] = []
    paras = doc.getText().createEnumeration()
    while paras.hasMoreElements():
        para = paras.nextElement()
        text = para.getString().strip()
        if text:
            out.append((text, str(para.getPropertyValue("ListLabelString") or "")))
    return out


@native_test
def test_leading_list_numbers_every_item(ctx):
    """A reply that opens with <ol> drew its first item without a number (release QA area 5)."""
    from plugin.chatbot import rich_text

    doc = _hidden_writer(ctx)
    try:
        ok, _added = rich_text.append_rich_text_with_span(doc, "first question", role="user")
        assert ok
        ok, _added = rich_text.append_rich_text_with_span(doc, "<ol><li>alpha</li><li>beta</li></ol>", role="assistant")
        assert ok
        ok, _added = rich_text.append_rich_text_with_span(doc, '<ol start="11"><li>gamma</li><li>delta</li></ol>', role="assistant")
        assert ok
        ok, _added = rich_text.append_rich_text_with_span(doc, '<ol type="A"><li>letter</li></ol>', role="assistant")
        assert ok
        labels = _list_labels(doc)
        assert ("alpha", "1.") in labels and ("beta", "2.") in labels, labels
        assert ("gamma", "11.") in labels and ("delta", "12.") in labels, labels
        assert ("letter", "A.") in labels, labels
        assert "\u200b" not in doc.getText().getString()
    finally:
        TestingFactory.close_doc(doc)


@native_test
def test_list_and_quote_paragraph_properties(ctx):
    """Pin paragraph properties of imported lists, blockquotes, and preformatted blocks."""
    from plugin.chatbot import rich_text

    doc = _hidden_writer(ctx)
    try:
        ok, _added = rich_text.append_rich_text_with_span(doc, "first question", role="user")
        assert ok
        ok, _added = rich_text.append_rich_text_with_span(
            doc,
            "<ul><li>alpha</li></ul><blockquote><p>quoted</p></blockquote><pre>code</pre>",
            role="assistant",
        )
        assert ok
        props: list[dict[str, Any]] = []
        paras = doc.getText().createEnumeration()
        while paras.hasMoreElements():
            para = paras.nextElement()
            text = para.getString().strip()
            if text:
                props.append({
                    "text": text,
                    "NumberingIsNumber": para.getPropertyValue("NumberingIsNumber"),
                    "ListId": para.getPropertyValue("ListId"),
                    "ListLabelString": para.getPropertyValue("ListLabelString"),
                    "ParaStyleName": para.getPropertyValue("ParaStyleName"),
                    "ParaLeftMargin": para.getPropertyValue("ParaLeftMargin"),
                })
        by_text = {p["text"]: p for p in props}
        assert "alpha" in by_text, props
        assert by_text["alpha"]["NumberingIsNumber"] is True, by_text["alpha"]
        assert by_text["alpha"]["ListLabelString"] == "", by_text["alpha"]
        assert by_text["alpha"]["ParaLeftMargin"] == 0, by_text["alpha"]

        assert "quoted" in by_text, props
        assert by_text["quoted"]["NumberingIsNumber"] is False, by_text["quoted"]
        assert by_text["quoted"]["ParaStyleName"] == "Quotations", by_text["quoted"]
        assert by_text["quoted"]["ParaLeftMargin"] == 1000, by_text["quoted"]

        assert "code" in by_text, props
        assert by_text["code"]["NumberingIsNumber"] is False, by_text["code"]
        assert by_text["code"]["ParaStyleName"] == "Preformatted Text", by_text["code"]
        assert by_text["code"]["ParaLeftMargin"] == 0, by_text["code"]
    finally:
        TestingFactory.close_doc(doc)


@native_test
@with_native_doc("calc")
def test_autolinked_quoted_sheet_ref_navigates_uno(ctx, doc):
    """Auto-linked and explicit special-sheet refs survive Writer HTML import and navigate in Calc."""
    from plugin.calc.navigation import navigate_to_cell, normalize_cell_address
    from plugin.chatbot.rich_text import append_rich_text_with_span, link_plain_cell_refs, render_calc_cell_refs
    from plugin.chatbot.rich_text_paste import portion_cell_href
    from plugin.framework.uno_context import enum_has_more

    sheets = doc.getSheets()
    cases = (
        ("My Sheet", "<p>Total in 'My Sheet'.C3</p>", "'My Sheet'.C3", "My Sheet.C3"),
        ("Bob's list", "<p>Total in Bob's list.C3</p>", "Bob's list.C3", "'Bob''s list'.C3"),
        ("v1.2", "<p>Total in v1.2.C3</p>", "v1.2.C3", "'v1.2'.C3"),
        (
            "Sales&region",
            '<p>Total in <a href="cell://Sales&amp;region.C3">Sales&amp;region.C3</a></p>',
            "Sales&region.C3",
            "Sales&region.C3",
        ),
    )
    for sheet_name, _html, _label, _expected_addr in cases:
        if not sheets.hasByName(sheet_name):
            sheets.insertNewByName(sheet_name, sheets.getCount())
    names = tuple(sheets.getElementNames())
    ctrl = doc.getCurrentController()

    for sheet_name, raw_html, label, expected_addr in cases:
        content = render_calc_cell_refs(link_plain_cell_refs(raw_html, names), names)
        hidden = _hidden_writer(ctx)
        addr = None
        try:
            ok, _added = append_rich_text_with_span(hidden, content, role="assistant")
            assert ok, sheet_name
            paras = hidden.getText().createEnumeration()
            while enum_has_more(paras):
                para = paras.nextElement()
                if not hasattr(para, "createEnumeration"):
                    continue
                portions = para.createEnumeration()
                while enum_has_more(portions):
                    portion = portions.nextElement()
                    if portion.getString() == label:
                        href = portion_cell_href(portion)
                        assert href is not None, sheet_name
                        addr = normalize_cell_address(href)
                        break
                if addr is not None:
                    break
        finally:
            TestingFactory.close_doc(hidden)

        assert addr == expected_addr, (sheet_name, addr)
        assert navigate_to_cell(doc, addr) is True, (sheet_name, addr)
        assert ctrl.getActiveSheet().getName() == sheet_name, (sheet_name, ctrl.getActiveSheet().getName())
        cell_addr = ctrl.getSelection().getCellAddress()
        assert (cell_addr.Column, cell_addr.Row) == (2, 2), (sheet_name, cell_addr.Column, cell_addr.Row)
