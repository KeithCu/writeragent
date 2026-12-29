# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO integration tests for view-selection preservation in apply_document_content."""

import base64
import itertools

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.awt.FontWeight import BOLD, NORMAL
from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PAGE, AT_PARAGRAPH

from plugin.doc.text_helpers import normalize_linebreaks
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    TestingFactory,
    logo_32_path,
    native_writer_tool_context,
    open_print_preview,
    pinned_writer_tool_context,
    png_bytes,
    with_native_doc,
)
from plugin.writer import review_authors, write_report
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from plugin.writer.style_apply import ApplyStyle
from tests.draw.draw_tool_helpers import settle_urp, settled_text
from tests.writer.doc_builders import (
    accept_all_changes,
    body_paragraphs,
    body_texts,
    find_first,
    insert_named_table,
    insert_toc,
    list_redline_types,
    list_redlines,
    recording_as,
    reject_all_changes,
    reset_body,
    review_mode,
    seed_styled_body,
    seed_three_paras,
    strike_substring,
    tagged_runs,
)
from tests.writer.roundtrip import roundtrip


_TINY_PNG = png_bytes(1, 1)
_TINY_PNG_B64 = base64.b64encode(_TINY_PNG).decode("ascii")


def _clear_body(doc):
    doc.setPropertyValue("RecordChanges", False)
    doc.getText().setString("")


def _reset_three_paras(doc):
    _clear_body(doc)
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    text.insertString(cur, "Intro paragraph here.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Alpha one. Beta two.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Outro paragraph.", False)
    assert _body_structure(doc) == [
        "P:Intro paragraph here.",
        "P:Alpha one. Beta two.",
        "P:Outro paragraph.",
    ]


def _select_match(doc, needle: str):
    desc = doc.createSearchDescriptor()
    desc.SearchString = needle
    found = doc.findFirst(desc)
    assert found is not None, f"could not find {needle!r}"
    controller = doc.getCurrentController()
    controller.select(found)
    assert controller.getViewCursor().getString() == needle
    return controller


@native_test
@with_native_doc("writer")
@roundtrip
def test_insert_after_selected_text_keeps_view_selection_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)

    # Block HTML after selection at paragraph end.
    _reset_three_paras(doc)
    controller = _select_match(doc, "Beta two.")
    res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Beta two.",
        position="after",
        content="<p>New para.</p>",
    )
    assert res.get("status") == "ok", res
    assert controller.getViewCursor().getString() == "Beta two."
    assert "Beta two.\nNew para." in normalize_linebreaks(doc.getText().getString())

    # Inline content after mid-paragraph selection.
    _reset_three_paras(doc)
    controller = _select_match(doc, "Alpha one.")
    res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Alpha one.",
        position="after",
        content=" INS",
    )
    assert res.get("status") == "ok", res
    assert controller.getViewCursor().getString() == "Alpha one."

    # Plain multi-line content after selection at paragraph end.
    _reset_three_paras(doc)
    controller = _select_match(doc, "Beta two.")
    res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Beta two.",
        position="after",
        content="New A\n\nNew B",
    )
    assert res.get("status") == "ok", res
    assert controller.getViewCursor().getString() == "Beta two."


@native_test
@with_native_doc("writer")
def test_insert_after_selection_tracked_keeps_view_selection_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    _reset_three_paras(doc)
    doc.setPropertyValue("RecordChanges", True)
    try:
        controller = _select_match(doc, "Beta two.")
        res = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Beta two.",
            position="after",
            content="<p>New para.</p>",
        )
        assert res.get("status") == "ok", res
        assert controller.getViewCursor().getString() == "Beta two."
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_insert_at_end_keeps_view_selection_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    _reset_three_paras(doc)
    controller = _select_match(doc, "Outro paragraph.")
    res = ApplyDocumentContent().execute(
        tctx,
        target="end",
        content="<p>Tail.</p>",
    )
    assert res.get("status") == "ok", res
    assert controller.getViewCursor().getString() == "Outro paragraph."


@native_test
@with_native_doc("writer")
@roundtrip
def test_insert_after_caret_still_moves_caret_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    _reset_three_paras(doc)
    controller = _select_match(doc, "Beta two.")
    view_cursor = controller.getViewCursor()
    view_cursor.collapseToEnd()
    assert view_cursor.isCollapsed()

    res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Beta two.",
        position="after",
        content=" INS",
    )
    assert res.get("status") == "ok", res
    view_cursor = controller.getViewCursor()
    assert view_cursor.isCollapsed()
    para_cur = doc.getText().createTextCursorByRange(view_cursor.getStart())
    para_cur.gotoStartOfParagraph(True)
    assert para_cur.getString() == "Alpha one. Beta two. INS"


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_target_uses_send_time_selection_when_caret_moves_uno(ctx, doc):
    from plugin.writer.get_document_content import GetDocumentContent

    # Pinned context: caret moves to document start, get_content and edit still see Beta two.
    _reset_three_paras(doc)
    controller = _select_match(doc, "Beta two.")
    tctx = pinned_writer_tool_context(doc, ctx)
    vc = controller.getViewCursor()
    vc.gotoStart(False)

    res_get = GetDocumentContent().execute(tctx, scope="selection")
    assert res_get.get("status") == "ok", res_get
    assert "Beta two." in res_get.get("content", ""), res_get

    res = ApplyDocumentContent().execute(tctx, target="selection", content="REPLACED")
    assert res.get("status") == "ok", res
    assert "snapped_to_paragraph" not in res, res
    body = normalize_linebreaks(doc.getText().getString())
    assert "Alpha one. REPLACED" in body
    assert "Beta two." not in body
    assert controller.getViewCursor().isCollapsed()
    assert doc.getText().compareRegionStarts(controller.getViewCursor().getStart(), doc.getText().getStart()) == 0

    # Unpinned context (MCP): replacement lands at the live caret (document start).
    _reset_three_paras(doc)
    controller = _select_match(doc, "Beta two.")
    unpinned_ctx = native_writer_tool_context(doc, ctx)
    vc = controller.getViewCursor()
    vc.gotoStart(False)

    res = ApplyDocumentContent().execute(unpinned_ctx, target="selection", content="MCP_")
    assert res.get("status") == "ok", res
    assert "snapped_to_paragraph" not in res, res
    body = normalize_linebreaks(doc.getText().getString())
    assert body.startswith("MCP_Intro paragraph here.")
    assert "Beta two." in body


@native_test
@with_native_doc("writer")
@roundtrip
def test_position_before_after_apply_block_styles_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    content = '<p data-lo-style="Heading2">H</p><p data-lo-para="text-align:center">P</p>'

    for pos in ("before", "after"):
        seed_three_paras(doc)
        res = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Replace me",
            position=pos,
            content=content,
        )
        assert res.get("status") == "ok", res
        assert "warnings" not in res, res
        assert res.get("inserted") is True and res.get("position") == pos, res
        assert "replaced_count" not in res, res
        expected = ["Keep before", "H", "P", "Replace me", "Keep after"]
        if pos == "after":
            expected = ["Keep before", "Replace me", "H", "P", "Keep after"]
        assert body_texts(doc.getText()) == expected, (pos, body_texts(doc.getText()))

        paras = {p.getString(): p for p in body_paragraphs(doc.getText())}
        assert paras["H"].getPropertyValue("ParaStyleName") == "Heading 2"
        assert paras["P"].getPropertyValue("ParaAdjust") == 3
        assert paras["P"].getPropertyState("ParaAdjust").value == "DIRECT_VALUE"
        for untouched in ("Keep before", "Replace me", "Keep after"):
            assert paras[untouched].getPropertyValue("ParaStyleName") == "Standard"
            assert paras[untouched].getPropertyState("ParaAdjust").value == "DEFAULT_VALUE"


@native_test
@with_native_doc("writer")
@roundtrip
def test_position_before_after_inline_lands_at_match_edge_uno(ctx, doc):
    """Inline content goes at the exact start ('before') or end ('after') of the match, which stays."""
    tctx = native_writer_tool_context(doc, ctx)
    for pos, expected in (
        ("before", "Alpha one. XBeta two."),
        ("after", "Alpha one. BetaX two."),
    ):
        _reset_three_paras(doc)
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Beta", position=pos, content="<b>X</b>"
        )
        assert res.get("status") == "ok", res
        assert res.get("inserted") is True and res.get("position") == pos, res
        assert "replaced_count" not in res, res
        assert "snapped_to_paragraph" not in res, res
        assert body_texts(doc.getText()) == [
            "Intro paragraph here.",
            expected,
            "Outro paragraph.",
        ], (pos, body_texts(doc.getText()))


@native_test
@with_native_doc("writer")
@roundtrip
def test_all_matches_partial_style_skip_warning_uno(ctx, doc):
    """One whole-paragraph and one partial match: the warning counts the skip and suggests apply_style."""
    from tests.framework.suggested_call_access import assert_valid_suggested_call

    tctx = native_writer_tool_context(doc, ctx)
    _clear_body(doc)
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    text.insertString(cur, "old", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "old tail", False)

    res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="old",
        all_matches=True,
        content='<p data-lo-style="Heading2">new</p>',
    )
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 2, res
    assert "warning" not in res, res
    diag = res["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH", diag
    assert diag["matches_skipped"] == 1 and diag["matches_total"] == 2, diag
    skip = (
        "data-lo-style='Heading2' was not applied to 1 of 2 matches because they do not cover whole paragraphs"
    )
    assert skip in diag["message"] and skip in res["message"], res
    assert "in the host paragraph" in diag["message"], diag
    assert "apply_style restyles the whole paragraph containing the match." in diag["message"], diag
    assert diag["suggested_call"] == {
        "tool": "apply_style",
        "arguments": {
            "target": "search",
            "old_content": "new",
            "style": "Heading 2",
            "case_sensitive": True,
            "all_matches": True,
        },
    }, diag
    assert_valid_suggested_call(diag["suggested_call"])
    assert [(p.getPropertyValue("ParaStyleName"), p.getString()) for p in body_paragraphs(text)] == [
        ("Heading 2", "new"),
        ("Standard", "new tail"),
    ]


@native_test
@with_native_doc("writer")
@roundtrip
def test_position_after_styles_while_recording_stay_insert_only_uno(ctx, doc):
    from plugin.framework.uno_context import enum_has_more

    tctx = native_writer_tool_context(doc, ctx)
    for pos in ("before", "after"):
        seed_three_paras(doc)
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="Replace me",
                position=pos,
                content='<p data-lo-style="Heading2">H</p>',
            )
            assert res.get("status") == "ok", res
            paras = {p.getString(): p for p in body_paragraphs(doc.getText())}
            assert paras["H"].getPropertyValue("ParaStyleName") == "Heading 2"

            rl_types = []
            enum = doc.getRedlines().createEnumeration()
            while enum_has_more(enum):
                rl = enum.nextElement()
                rl_types.append(str(rl.getPropertyValue("RedlineType")))
            assert set(rl_types) == {"Insert"}, (pos, rl_types)

            reject_all_changes(doc, ctx)
            assert body_texts(doc.getText()) == [
                "Keep before",
                "Replace me",
                "Keep after",
            ]
        finally:
            doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_failed_table_insert_rolls_back_uno(ctx, doc):
    from plugin.framework.config import get_config, save

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    targets = [
        {"target": "full_document"},
        {"target": "end"},
        {"target": "beginning"},
        {"target": "search", "old_content": "Alpha one. Beta two."},
        {"target": "search", "old_content": "Alpha one. Beta two.", "position": "after"},
        {"target": "search", "old_content": "Alpha one. Beta two.", "position": "before"},
        {"target": "search", "old_content": "Beta", "position": "after"},
        {"target": "search", "old_content": "Beta", "position": "before"},
        {"target": "selection"},
    ]
    try:
        for mode in ("off", "record"):
            save({flag: mode})
            for kwargs in targets:
                _reset_three_paras(doc)
                if kwargs["target"] == "selection":
                    _select_match(doc, "Alpha one. Beta two.")
                before_text = doc.getText().getString()
                res = ApplyDocumentContent().execute(
                    tctx, content=["<p>x</p><table></table>"], **kwargs
                )
                assert res.get("status") == "error", (mode, kwargs, res)
                assert res.get("code") == "TABLE_INSERT_FAILED", (mode, kwargs, res)
                assert "Table insert produced no table in document." in res.get("message", ""), res
                assert doc.getText().getString() == before_text, (mode, kwargs)
                assert doc.getRedlines().getCount() == 0, (mode, kwargs)
                assert doc.getTextTables().getCount() == 0, (mode, kwargs)
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_full_document_table_tail_under_review_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.framework.uno_context import enum_has_more

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    content = ["<h1>H</h1><p>folder</p><table><tr><td>A</td><td>B</td></tr></table>"]
    save({flag: "record"})
    try:
        cur = doc.getText().createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setString("")

        res = ApplyDocumentContent().execute(tctx, target="full_document", content=content)
        assert res.get("status") == "ok", res
        assert doc.getTextTables().getCount() == 1
        rl_types = []
        enum = doc.getRedlines().createEnumeration()
        while enum_has_more(enum):
            rl_types.append(str(enum.nextElement().getPropertyValue("RedlineType")))
        assert "Insert" in rl_types, rl_types

        # The new content goes where the old started, at the edge of the agent's own pending
        # insertion, so the old content is struck rather than removed; Reject All returns the empty document.
        res2 = ApplyDocumentContent().execute(tctx, target="full_document", content=content)
        assert res2.get("status") == "ok", res2
        assert doc.getTextTables().getCount() == 2
        reject_all_changes(doc, ctx)
        assert doc.getTextTables().getCount() == 0
        assert doc.getText().getString() == ""
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


def _body_structure(doc):
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.uno_context import supports_service

    out = []
    for el in iter_elements(doc.getText().createEnumeration()):
        if supports_service(el, "com.sun.star.text.TextTable"):
            out.append("T:" + el.getCellByName("A1").getString())
        else:
            out.append("P:" + el.getString())
    return out


def _setup_leading_tables(doc, count=1, page_desc="First Page", middle=False):
    _clear_body(doc)
    text = doc.getText()
    for idx in range(count):
        if middle and idx == 1:
            cur = text.createTextCursor()
            cur.gotoEnd(False)
            text.insertString(cur, "mid", False)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getEnd(), tbl, False)
        if idx == 0 and page_desc:
            tbl.setPropertyValue("PageDescName", page_desc)
        tbl.getCellByName("A1").setString(f"old{idx}")
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "tail", False)
    expected = [f"T:old{idx}" for idx in range(count)]
    if middle and count > 1:
        expected.insert(1, "P:mid")
    expected.append("P:tail")
    assert _body_structure(doc) == expected


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_document_leading_tables_off_keeps_page_desc_and_undoes_uno(ctx, doc):
    from plugin.framework.config import get_config, save

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    save({flag: "off"})
    try:
        # One table last: @roundtrip writes the final document back, which would put a paragraph between two.
        for count in (2, 1):
            _setup_leading_tables(doc, count=count, page_desc="First Page")
            before = _body_structure(doc)
            res = ApplyDocumentContent().execute(tctx, target="full_document", content="<p>NEW</p>")
            assert res.get("status") == "ok", res
            assert _body_structure(doc) == ["P:NEW"]
            first_para = doc.getText().createEnumeration().nextElement()
            assert first_para.getPropertyValue("PageDescName") == "First Page"
            doc.getUndoManager().undo()
            assert _body_structure(doc) == before
    finally:
        save({flag: prev})


@native_test(nightly=True)
@with_native_doc("writer")
@roundtrip
def test_full_document_leading_tables_record_accept_reject_and_rewrite_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.framework.uno_context import enum_has_more, execute_dispatch

    tctx = native_writer_tool_context(doc, ctx)
    controller = doc.getCurrentController()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    save({flag: "record"})
    try:
        for count, middle in ((1, False), (2, False), (2, True)):
            _setup_leading_tables(doc, count=count, page_desc=None, middle=middle)
            res = ApplyDocumentContent().execute(tctx, target="full_document", content="<p>NEW</p>")
            assert res.get("status") == "ok", res
            enum = doc.getRedlines().createEnumeration()
            comments = []
            while enum_has_more(enum):
                comments.append(str(enum.nextElement().getPropertyValue("RedlineComment")))
            assert comments and all(c.startswith("wa-review:") for c in comments), comments
            execute_dispatch(ctx, controller, ".uno:AcceptAllTrackedChanges")
            assert _body_structure(doc) == ["P:NEW", "P:"]

            _setup_leading_tables(doc, count=count, page_desc=None, middle=middle)
            before = _body_structure(doc)
            res = ApplyDocumentContent().execute(tctx, target="full_document", content="<p>NEW</p>")
            assert res.get("status") == "ok", res
            execute_dispatch(ctx, controller, ".uno:RejectAllTrackedChanges")
            assert _body_structure(doc) == before

        for manual_rec in (False, True):
            for draft_html in (
                "<table><tr><td>D1</td></tr></table><p>t1</p>",
                "<table><tr><td>D1</td></tr></table><table><tr><td>D1b</td></tr></table><p>t1</p>",
            ):
                save({flag: "off" if manual_rec else "record"})
                _reset_three_paras(doc)
                if manual_rec:
                    doc.setPropertyValue("RecordChanges", True)
                r1 = ApplyDocumentContent().execute(tctx, target="full_document", content=draft_html)
                assert r1.get("status") == "ok", r1
                r2 = ApplyDocumentContent().execute(tctx, target="full_document", content="<p>D2</p>")
                assert r2.get("status") == "ok", r2
                execute_dispatch(ctx, controller, ".uno:AcceptAllTrackedChanges")
                assert _body_structure(doc) == ["P:D2", "P:"]

                _reset_three_paras(doc)
                if manual_rec:
                    doc.setPropertyValue("RecordChanges", True)
                before_orig = _body_structure(doc)
                r1 = ApplyDocumentContent().execute(tctx, target="full_document", content=draft_html)
                assert r1.get("status") == "ok", r1
                r2 = ApplyDocumentContent().execute(tctx, target="full_document", content="<p>D2</p>")
                assert r2.get("status") == "ok", r2
                execute_dispatch(ctx, controller, ".uno:RejectAllTrackedChanges")
                assert _body_structure(doc) == before_orig
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_document_leading_table_rolls_back_on_import_failure_uno(ctx, doc):
    from unittest.mock import patch
    from plugin.framework.config import get_config, save

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        for mode in ("off", "record"):
            save({flag: mode})
            _setup_leading_tables(doc, count=1, page_desc=None)
            before = _body_structure(doc)
            with patch(
                "plugin.writer.html_import.import_and_drop_leftover",
                side_effect=RuntimeError("boom"),
            ):
                try:
                    ApplyDocumentContent().execute(tctx, target="full_document", content="<p>NEW</p>")
                    raise AssertionError("expected RuntimeError")
                except RuntimeError:
                    pass
            assert _body_structure(doc) == before, mode
            assert doc.getRedlines().getCount() == 0, mode
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer")
def test_full_document_leading_table_with_image_placeholder_uno(ctx, doc):
    import os
    import tempfile
    from plugin.framework.config import get_config, save
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer.html_export import document_to_content

    png = _TINY_PNG
    tctx = native_writer_tool_context(doc, ctx)
    controller = doc.getCurrentController()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        for mode, anchor_type in (("off", AS_CHARACTER), ("record", AS_CHARACTER), ("record", AT_PARAGRAPH)):
            save({flag: mode})
            _clear_body(doc)
            text = doc.getText()
            tbl = doc.createInstance("com.sun.star.text.TextTable")
            tbl.initialize(1, 1)
            text.insertTextContent(text.getStart(), tbl, False)
            cell = tbl.getCellByName("A1")
            cell.setString("logo")
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                f.write(png)
                img_path = f.name
            try:
                g = doc.createInstance("com.sun.star.text.TextGraphicObject")
                g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
                g.setPropertyValue("AnchorType", anchor_type)
                g.setPropertyValue("Width", 500)
                g.setPropertyValue("Height", 500)
                cell.insertTextContent(cell.getStart(), g, False)
            finally:
                os.unlink(img_path)
            cur = text.createTextCursor()
            cur.gotoEnd(False)
            text.insertString(cur, "tail", False)

            html = document_to_content(doc, ctx, scope="full")
            assert 'src=""' in html, html
            updated = html.replace("tail", "updated")
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=updated)
            assert res.get("status") == "ok", (mode, anchor_type, res)
            if mode == "record":
                execute_dispatch(ctx, controller, ".uno:AcceptAllTrackedChanges")
            assert doc.getGraphicObjects().getCount() == 1, (mode, anchor_type)
            assert "updated" in doc.getText().getString(), (mode, anchor_type)

        # Case A: record mode, search-replace inside a 1-para cell with AT_PARAGRAPH image
        # and its wrapper in the replacement leaves 1 image before and after Accept.
        import re

        save({flag: "record"})
        _clear_body(doc)
        text = doc.getText()
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)
        cell = tbl.getCellByName("A1")
        cell.setString("logo")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(png)
            img_path = f.name
        try:
            g = doc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            g.setPropertyValue("AnchorType", AT_PARAGRAPH)
            g.setPropertyValue("Width", 500)
            g.setPropertyValue("Height", 500)
            cell.insertTextContent(cell.getStart(), g, False)
        finally:
            os.unlink(img_path)
        html_a = document_to_content(doc, ctx, scope="full")
        wrapper_match = re.search(
            r'<(div|span)\b[^>]*\bid="[^"]+"[^>]*>\s*(?:<p\b[^>]*>\s*)?<img\b[^>]*\bsrc=""[^>]*>\s*(?:</p>\s*)?</\1>',
            html_a,
        )
        assert wrapper_match is not None, html_a
        replacement = f"{wrapper_match.group(0)}newlogo"
        assert 'src=""' in replacement
        res_sr = ApplyDocumentContent().execute(
            tctx, target="search", old_content="logo", content=replacement
        )
        assert res_sr.get("status") == "ok", res_sr
        assert doc.getGraphicObjects().getCount() == 1
        execute_dispatch(ctx, controller, ".uno:AcceptAllTrackedChanges")
        assert doc.getGraphicObjects().getCount() == 1

        # Case B: record mode, full_document on [T(textless logo cell | company text), tail]
        _clear_body(doc)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 2)
        text.insertTextContent(text.getStart(), tbl, False)
        logo_cell = tbl.getCellByName("A1")
        tbl.getCellByName("B1").setString("company text")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(png)
            img_path = f.name
        try:
            g = doc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            g.setPropertyValue("AnchorType", AT_PARAGRAPH)
            g.setPropertyValue("Width", 500)
            g.setPropertyValue("Height", 500)
            logo_cell.insertTextContent(logo_cell.getStart(), g, False)
        finally:
            os.unlink(img_path)
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        text.insertString(cur, "tail", False)
        html_b = document_to_content(doc, ctx, scope="full")
        assert 'src=""' in html_b, html_b
        res_b = ApplyDocumentContent().execute(
            tctx, target="full_document", content=html_b.replace("tail", "updated")
        )
        assert res_b.get("status") == "ok", res_b
        execute_dispatch(ctx, controller, ".uno:AcceptAllTrackedChanges")
        assert doc.getGraphicObjects().getCount() == 1
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_selection_spans_table_hidden_section_table_verify_and_titled_pic_uno(ctx, doc):
    import os
    import tempfile
    from unittest.mock import patch
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer import html_import
    from plugin.writer.html_export import document_to_content

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    controller = doc.getCurrentController()

    # 1. Selection starting in a leading table and ending in body is refused (off & record).
    for record in (False, True):
        _clear_body(doc)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)
        tbl.getCellByName("A1").setString("old0")
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        text.insertString(cur, "tail", False)
        execute_dispatch(ctx, controller, ".uno:SelectAll")
        doc.setPropertyValue("RecordChanges", record)
        try:
            res = ApplyDocumentContent().execute(tctx, target="selection", content="<p>NEW</p>")
            assert res.get("status") == "error", res
            assert res.get("code") == "SELECTION_SPANS_TABLE", res
            assert tbl.getCellByName("A1").getString() == "old0"
            assert "tail" in text.getString()
        finally:
            doc.setPropertyValue("RecordChanges", False)

    from plugin.writer.specialized.sections import SectionCreate, SectionSetVisibility

    # 2. Hidden leading section is refused by full_document (plain and with table).
    for with_table in (False, True):
        _clear_body(doc)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        text.insertString(cur, "secret", False)
        cur.gotoEnd(False)
        text.insertControlCharacter(cur, 0, False)
        cur.gotoEnd(False)
        text.insertString(cur, "tail", False)
        sc_res = SectionCreate().execute(tctx, name=f"HiddenTop_{with_table}", locator="paragraph:0")
        assert sc_res["status"] == "ok", sc_res
        if with_table:
            sec = doc.getTextSections().getByName(f"HiddenTop_{with_table}")
            tbl = doc.createInstance("com.sun.star.text.TextTable")
            tbl.initialize(1, 1)
            tbl_cur = text.createTextCursorByRange(sec.getAnchor().getStart())
            tbl_cur.goRight(1, False)
            text.insertTextContent(tbl_cur, tbl, False)
            tbl.getCellByName("A1").setString("secret_tbl")
        sv_res = SectionSetVisibility().execute(tctx, name=f"HiddenTop_{with_table}", visible=False)
        assert sv_res["status"] == "ok", sv_res
        res = ApplyDocumentContent().execute(tctx, target="full_document", content="<p>NEW</p>")
        assert res.get("status") == "error", (res, with_table)
        assert res.get("code") == "HIDDEN_SECTION", res
        assert "secret" in doc.getTextSections().getByName(f"HiddenTop_{with_table}").getAnchor().getString()
        assert "tail" in text.getString()

    # 2b. Visible leading section is allowed, hidden middle section is refused (HIDDEN_SECTION), leading table is allowed.
    _clear_body(doc)
    cur = text.createTextCursor()
    cur.gotoStart(False)
    text.insertString(cur, "vis", False)
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    cur.gotoEnd(False)
    text.insertString(cur, "tail", False)
    assert SectionCreate().execute(tctx, name="VisTop", locator="paragraph:0")["status"] == "ok"
    assert ApplyDocumentContent().execute(tctx, target="full_document", content="<p>OK1</p>").get("status") == "ok"

    _clear_body(doc)
    cur = text.createTextCursor()
    cur.gotoStart(False)
    text.insertString(cur, "head", False)
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    cur.gotoEnd(False)
    text.insertString(cur, "mid", False)
    assert SectionCreate().execute(tctx, name="HidMid", locator="paragraph:1")["status"] == "ok"
    assert SectionSetVisibility().execute(tctx, name="HidMid", visible=False)["status"] == "ok"
    mid_res = ApplyDocumentContent().execute(tctx, target="full_document", content="<p>OK2</p>")
    assert mid_res.get("status") == "error", mid_res
    assert mid_res.get("code") == "HIDDEN_SECTION", mid_res
    assert "mid" in doc.getTextSections().getByName("HidMid").getAnchor().getString()

    _clear_body(doc)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(text.getStart(), tbl, False)
    tbl.getCellByName("A1").setString("t0")
    assert ApplyDocumentContent().execute(tctx, target="full_document", content="<p>OK3</p>").get("status") == "ok"

    # 3. full_document with a stubbed import that loses the table fails with a header table or struck table.
    _clear_body(doc)
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    htbl = doc.createInstance("com.sun.star.text.TextTable")
    htbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), htbl, False)
    text.setString("body")
    with patch.object(html_import, "insert_html_fragment_at_cursor"):
        res = ApplyDocumentContent().execute(
            tctx, target="full_document", content="<table><tr><td>x</td></tr></table>"
        )
    assert res.get("status") == "error", res
    assert res.get("code") == "TABLE_INSERT_FAILED", res

    style.setPropertyValue("HeaderIsOn", False)
    _clear_body(doc)
    doc.setPropertyValue("RecordChanges", True)
    try:
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)
        with patch.object(html_import, "insert_html_fragment_at_cursor"):
            res = ApplyDocumentContent().execute(
                tctx, target="full_document", content="<table><tr><td>x</td></tr></table>"
            )
        assert res.get("status") == "error", res
        assert res.get("code") == "TABLE_INSERT_FAILED", res
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 4. Selection spanning a table replaced by a table succeeds.
    _clear_body(doc)
    text.setString("before")
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(cur, tbl, False)
    cur.gotoEnd(False)
    text.insertString(cur, "after", False)
    sel_all = text.createTextCursor()
    sel_all.gotoStart(False)
    sel_all.gotoEnd(True)
    controller.select(sel_all)
    res_ok = ApplyDocumentContent().execute(
        tctx, target="selection", content="<table><tr><td>replaced</td></tr></table>"
    )
    assert res_ok.get("status") == "ok", res_ok

    # 5. Titled picture round-trips through full_document without duplicating title text.
    _clear_body(doc)
    png = _TINY_PNG
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(png)
    try:
        text.setString("abc")
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", AS_CHARACTER)
        g.setPropertyValue("Width", 400)
        g.setPropertyValue("Height", 400)
        text.insertTextContent(text.getEnd(), g, False)
        g.setPropertyValue("Title", "ti")
        html = document_to_content(doc, ctx, scope="full", include_images=False)
        res_pic = ApplyDocumentContent().execute(tctx, target="full_document", content=html)
        assert res_pic.get("status") == "ok", res_pic
        assert doc.getGraphicObjects().getCount() == 1
        assert text.getString().strip() == "abc"

        # 6. Recorded full_document with AT_CHARACTER at the end of a 2-paragraph body
        # deletes the original on Accept (IsDestroyFrameAnchoredAtChar) and keeps 1 copy.
        _clear_body(doc)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        text.insertString(cur, "first", False)
        cur.gotoEnd(False)
        text.insertControlCharacter(cur, 0, False)
        cur.gotoEnd(False)
        text.insertString(cur, "second", False)
        g2 = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g2.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g2.setPropertyValue("AnchorType", AT_CHARACTER)
        g2.setPropertyValue("Width", 400)
        g2.setPropertyValue("Height", 400)
        text.insertTextContent(text.getEnd(), g2, False)
        g2.setName("BodyEndChar")

        doc.setPropertyValue("RecordChanges", True)
        try:
            html_end = document_to_content(doc, ctx, scope="full", include_images=False)
            res_end = ApplyDocumentContent().execute(
                tctx, target="full_document", content=html_end.replace("second", "SECOND")
            )
            assert res_end.get("status") == "ok", res_end
            execute_dispatch(ctx, controller, ".uno:AcceptAllTrackedChanges")
            assert doc.getGraphicObjects().getCount() == 1
        finally:
            doc.setPropertyValue("RecordChanges", False)
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_document_bracketed_prose_not_parsed_as_list_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)

    res1 = ApplyDocumentContent().execute(tctx, target="full_document", content="[see <b>x</b>]")
    assert res1.get("status") == "ok", res1
    assert doc.getText().getString().strip() == "[see x]"

    res2 = ApplyDocumentContent().execute(tctx, target="full_document", content="[TODO] <p>later</p>")
    assert res2.get("status") == "ok", res2
    body = doc.getText().getString()
    assert "[TODO]" in body
    assert "later" in body


@native_test
@with_native_doc("writer")
@roundtrip
def test_escaped_markup_stays_text_across_targets_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    _clear_body(doc)
    res = tool.execute(tctx, target="full_document", content="<p>A &lt;b&gt;lit&lt;/b&gt;</p>")
    assert res.get("status") == "ok", res
    assert "<b>lit</b>" in doc.getText().getString()

    res = tool.execute(tctx, target="end", content="&lt;i&gt;end&lt;/i&gt;")
    assert res.get("status") == "ok", res
    assert "<i>end</i>" in doc.getText().getString()

    res = tool.execute(tctx, target="beginning", content="&lt;u&gt;beg&lt;/u&gt;")
    assert res.get("status") == "ok", res
    assert "<u>beg</u>" in doc.getText().getString()

    res = tool.execute(tctx, target="search", old_content="lit", position="replace", content="&lt;em&gt;rep&lt;/em&gt;")
    assert res.get("status") == "ok", res
    assert "<em>rep</em>" in doc.getText().getString()

    res = tool.execute(tctx, target="search", old_content="<em>rep</em>", position="after", content=" &lt;code&gt;aft&lt;/code&gt;")
    assert res.get("status") == "ok", res
    assert "<code>aft</code>" in doc.getText().getString()

    _select_match(doc, "<u>beg</u>")
    res = tool.execute(tctx, target="selection", content="&lt;b&gt;sel&lt;/b&gt;")
    assert res.get("status") == "ok", res
    assert "<b>sel</b>" in doc.getText().getString()


@native_test
@with_native_doc("writer")
def test_full_document_leading_sections_uno(ctx, doc):
    from plugin.framework.uno_context import execute_dispatch

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _make_leading_section(name: str, body: str, *, protected: bool = False):
        _clear_body(doc)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName(name)
        sec.setPropertyValue("IsProtected", protected)
        text.insertTextContent(text.getStart(), sec, False)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        text.insertString(cur, body, False)
        return sec

    # 1. Protected leading section (and protected outer with unprotected inner) refuses.
    outer_sec = _make_leading_section("ProtOuter", "Keep protected", protected=False)
    inner_cur = text.createTextCursor()
    inner_cur.gotoStart(False)
    inner_cur.goRight(4, True)
    inner_sec = doc.createInstance("com.sun.star.text.TextSection")
    inner_sec.setName("UnprotInner")
    inner_sec.setPropertyValue("IsProtected", False)
    text.insertTextContent(inner_cur, inner_sec, True)
    assert inner_sec.getParentSection() is not None
    outer_sec.setPropertyValue("IsProtected", True)
    res_prot = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res_prot.get("status") == "error", res_prot
    assert res_prot.get("code") == "PROTECTED_SECTION", res_prot
    assert "Keep" in text.getString() and "protected" in text.getString()

    # 2. Nested visible leading sections are replaced outside; PageDescName/PageNumberOffset preserved; undo restores.
    outer_sec.setPropertyValue("IsProtected", False)
    first_cur = text.createTextCursor()
    first_cur.gotoStart(False)
    first_cur.setPropertyValue("PageDescName", "First Page")
    first_cur.setPropertyValue("PageNumberOffset", 7)
    res_vis = tool.execute(tctx, target="full_document", content="<p>Outside</p>")
    assert res_vis.get("status") == "ok", res_vis
    assert text.getString().strip() == "Outside"
    assert doc.getTextSections().getCount() == 0
    check_cur = text.createTextCursor()
    check_cur.gotoStart(False)
    assert check_cur.getPropertyValue("PageDescName") == "First Page"
    assert check_cur.getPropertyValue("PageNumberOffset") == 7
    doc.getUndoManager().undo()
    assert "Keep" in text.getString() and "protected" in text.getString()
    assert doc.getTextSections().getCount() == 2

    # 3. Leading TOC refuses full_document with DOCUMENT_INDEX and leaves the document unchanged.
    _clear_body(doc)
    toc = doc.createInstance("com.sun.star.text.ContentIndex")
    text.insertTextContent(text.getStart(), toc, False)
    body_before = text.getString()
    res_toc = tool.execute(tctx, target="full_document", content="<p>No TOC</p>")
    assert res_toc.get("status") == "error", res_toc
    assert res_toc.get("code") == "DOCUMENT_INDEX", res_toc
    assert doc.getDocumentIndexes().getCount() == 1
    assert text.getString() == body_before

    # 4. Recorded leading section: Reject restores original text; new paragraph sits outside section.
    _make_leading_section("RecLead1", "Original")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res_rec = tool.execute(tctx, target="full_document", content="<p>NewRec</p>")
        assert res_rec.get("status") == "ok", res_rec
        c1 = text.createTextCursor()
        c1.gotoStart(False)
        assert c1.getPropertyValue("TextSection") is None
        assert doc.getTextSections().getCount() == 1
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:RejectAllTrackedChanges")
        assert "Original" in text.getString()
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 5. Recorded leading section (rebuilt fresh): Accept keeps new text outside section.
    _make_leading_section("RecLead2", "Original2")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res_rec2 = tool.execute(tctx, target="full_document", content="<p>Accepted</p>")
        assert res_rec2.get("status") == "ok", res_rec2
        c2 = text.createTextCursor()
        c2.gotoStart(False)
        assert c2.getPropertyValue("TextSection") is None
        assert doc.getTextSections().getCount() == 1
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        assert "Accepted" in text.getString()
        assert "Original2" not in text.getString()
        assert doc.getTextSections().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_selection_object_and_cell_block_refuse_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    _clear_body(doc)
    text = doc.getText()
    controller = doc.getCurrentController()

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("SelFrame")
    frame.setPropertyValue("Width", 1000)
    frame.setPropertyValue("Height", 1000)
    text.insertTextContent(text.getStart(), frame, False)
    controller.select(frame)
    res_frame = tool.execute(tctx, target="selection", content="x")
    assert res_frame.get("status") == "error", res_frame
    assert res_frame.get("code") == "SELECTION_NOT_TEXT", res_frame

    _clear_body(doc)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    text.insertTextContent(text.getStart(), tbl, False)
    controller.select(tbl.getCellRangeByName("A1:B1"))
    res_cells = tool.execute(tctx, target="selection", content="x")
    assert res_cells.get("status") == "error", res_cells
    assert res_cells.get("code") == "SELECTION_NOT_TEXT", res_cells

    _clear_body(doc)

    line = doc.createInstance("com.sun.star.drawing.LineShape")
    line.setPropertyValue("AnchorType", AT_PARAGRAPH)
    line.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 1000, 0))
    text.insertTextContent(text.getStart(), line, False)
    controller.select(line)
    res_line = tool.execute(tctx, target="selection", content="x")
    assert res_line.get("status") == "error", res_line
    assert res_line.get("code") == "SELECTION_NOT_TEXT", res_line

    _clear_body(doc)
    ole = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
    ole.setPropertyValue("CLSID", "078B7ABA-54FC-457F-8551-6147e776a997")
    text.insertTextContent(text.getStart(), ole, False)
    controller.select(ole)
    res_ole = tool.execute(tctx, target="selection", content="x")
    assert res_ole.get("status") == "error", res_ole
    assert res_ole.get("code") == "SELECTION_NOT_TEXT", res_ole


@native_test
def test_selection_in_print_preview_refuses_uno(ctx):
    from plugin.framework.errors import best_effort

    doc = open_print_preview(ctx)
    try:
        doc.getText().setString("Hello preview")
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="selection",
            content="INS",
        )
        assert res.get("status") == "error", res
        assert res.get("code") == "SELECTION_NOT_TEXT", res
        assert doc.getText().getString() == "Hello preview"
    finally:
        best_effort(lambda: TestingFactory.close_doc(doc), "close preview writer doc")


@native_test
@with_native_doc("writer")
@roundtrip
def test_before_after_markup_decodes_html5_entities_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    for pos, content in (
        ("before", "<b>&check; &lt;b&gt; &sect 2o R&#36;5</b> "),
        ("after", "<p>&check; &lt;b&gt; &sect 2o R&#36;5</p>"),
    ):
        _clear_body(doc)
        doc.getText().setString("anchor")
        res = tool.execute(tctx, target="search", old_content="anchor", position=pos, content=content)
        assert res.get("status") == "ok", res
        body = doc.getText().getString()
        assert "✓" in body, body
        assert "<b>" in body, body
        assert "R$5" in body, body
        assert "&check;" not in body, body


@native_test
@with_native_doc("writer")
def test_linked_picture_round_trip_uno(ctx, doc):
    import os
    import re
    import tempfile
    from plugin.writer.html_export import document_to_content

    tctx = native_writer_tool_context(doc, ctx)
    png = _TINY_PNG
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(png)
    try:
        text = doc.getText()

        def _setup_pic(anchor_type, url: str, name: str, *, link_name: str = "", link_target: str = "") -> None:
            _clear_body(doc)
            while doc.getGraphicObjects().getCount():
                doc.getGraphicObjects().getByIndex(0).dispose()
            cur = text.createTextCursor()
            cur.gotoStart(False)
            cur.gotoEnd(True)
            cur.setPropertyToDefault("HyperLinkURL")
            cur.setPropertyToDefault("HyperLinkName")
            cur.setPropertyToDefault("HyperLinkTarget")
            text.setString("before")
            gfx = doc.createInstance("com.sun.star.text.TextGraphicObject")
            gfx.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            gfx.setPropertyValue("AnchorType", anchor_type)
            gfx.setPropertyValue("Width", 400)
            gfx.setPropertyValue("Height", 400)
            gfx.setPropertyValue("HyperLinkURL", url)
            if link_name:
                gfx.setPropertyValue("HyperLinkName", link_name)
            if link_target:
                gfx.setPropertyValue("HyperLinkTarget", link_target)
            text.insertTextContent(text.getStart(), gfx, False)
            gfx.setName(name)

        # AT_PARAGRAPH: keep, change href, and remove <a> via full_document (clearing name and target).
        _setup_pic(
            AT_PARAGRAPH,
            "https://example.org/orig",
            "LinkedPara",
            link_name="origName",
            link_target="_blank",
        )
        html = document_to_content(doc, ctx, scope="full", include_images=False)
        res = ApplyDocumentContent().execute(tctx, target="full_document", content=html)
        assert res.get("status") == "ok", res
        assert doc.getGraphicObjects().getCount() == 1
        assert doc.getGraphicObjects().getByIndex(0).getPropertyValue("HyperLinkURL") == "https://example.org/orig"

        html_changed = html.replace("https://example.org/orig", "https://example.org/changed")
        res_chg = ApplyDocumentContent().execute(tctx, target="full_document", content=html_changed)
        assert res_chg.get("status") == "ok", res_chg
        assert doc.getGraphicObjects().getByIndex(0).getPropertyValue("HyperLinkURL") == "https://example.org/changed"

        html_unlinked = re.sub(r"<a\b[^>]*>(.*?)</a>", r"\1", html_changed, flags=re.DOTALL)
        res_rm = ApplyDocumentContent().execute(tctx, target="full_document", content=html_unlinked)
        assert res_rm.get("status") == "ok", res_rm
        pic = doc.getGraphicObjects().getByIndex(0)
        assert pic.getPropertyValue("HyperLinkURL") == ""
        assert pic.getPropertyValue("HyperLinkName") == ""
        assert pic.getPropertyValue("HyperLinkTarget") == ""

        # AT_CHARACTER via full_document.
        _setup_pic(AT_CHARACTER, "https://example.org/atchar", "LinkedAtChar")
        html_at = document_to_content(doc, ctx, scope="full", include_images=False)
        res_at = ApplyDocumentContent().execute(tctx, target="full_document", content=html_at)
        assert res_at.get("status") == "ok", res_at
        assert doc.getGraphicObjects().getByIndex(0).getPropertyValue("HyperLinkURL") == "https://example.org/atchar"

        # AS_CHARACTER via selection.
        _setup_pic(AS_CHARACTER, "https://example.org/aschar", "LinkedAsChar")
        html_as = document_to_content(doc, ctx, scope="full", include_images=False)
        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        doc.getCurrentController().select(sel)
        res_as = ApplyDocumentContent().execute(tctx, target="selection", content=html_as)
        assert res_as.get("status") == "ok", res_as
        assert doc.getGraphicObjects().getByIndex(0).getPropertyValue("HyperLinkURL") == "https://example.org/aschar"

        # Wrapping an unlinked picture's wrapper in <a href target="_blank"> for each anchor type.
        for anchor_type, name, tag in (
            (AT_PARAGRAPH, "WrapPara", "div"),
            (AT_CHARACTER, "WrapAtChar", "div"),
            (AS_CHARACTER, "WrapAsChar", "span"),
        ):
            _setup_pic(anchor_type, "", name)
            html_plain = document_to_content(doc, ctx, scope="full", include_images=False)
            wrapped = re.sub(
                rf'(<{tag}\b[^>]*\bid="{name}"[^>]*>.*?</{tag}>)',
                r'<a href="https://example.org/wrapped" target="_blank">\1</a>',
                html_plain,
                count=1,
                flags=re.DOTALL,
            )
            assert "https://example.org/wrapped" in wrapped, html_plain
            res_w = ApplyDocumentContent().execute(tctx, target="full_document", content=wrapped)
            assert res_w.get("status") == "ok", res_w
            pic = doc.getGraphicObjects().getByIndex(0)
            assert pic.getPropertyValue("HyperLinkURL") == "https://example.org/wrapped"
            assert pic.getPropertyValue("HyperLinkTarget") == "_blank"
            body = text.getString()
            assert body == "before", (anchor_type, repr(body))
            reexp = document_to_content(doc, ctx, scope="full", include_images=False)
            assert reexp.count("<a ") == 1, reexp

        # Unlinked AS_CHARACTER picture inside a text link stays unlinked while text keeps its link.
        _setup_pic(AS_CHARACTER, "", "InsideTextLink")
        html_in = document_to_content(doc, ctx, scope="full", include_images=False)
        text_linked = re.sub(
            r'(<div\b[^>]*data-lo-style="Standard"[^>]*>)(.*?)(</div>)',
            r'\1<a href="https://example.org/text">\2</a>\3',
            html_in,
            count=1,
            flags=re.DOTALL,
        )
        assert "https://example.org/text" in text_linked, html_in
        res_tl = ApplyDocumentContent().execute(tctx, target="full_document", content=text_linked)
        assert res_tl.get("status") == "ok", res_tl
        assert doc.getGraphicObjects().getByIndex(0).getPropertyValue("HyperLinkURL") == ""
        desc = doc.createSearchDescriptor()
        desc.SearchString = "before"
        found_txt = doc.findFirst(desc)
        url_got = found_txt.getPropertyValue("HyperLinkURL")
        assert url_got == "https://example.org/text", (url_got, text_linked)

        # Recorded AS_CHARACTER wrap: only Insert/Delete redlines; Accept leaves one linked picture.
        _setup_pic(AS_CHARACTER, "", "RecWrapAsChar")
        html_rec = document_to_content(doc, ctx, scope="full", include_images=False)
        wrapped_rec = re.sub(
            r'(<span\b[^>]*\bid="RecWrapAsChar"[^>]*>.*?</span>)',
            r'<a href="https://example.org/rec" target="_blank">\1</a>',
            html_rec,
            count=1,
            flags=re.DOTALL,
        )
        doc.setPropertyValue("RecordChanges", True)
        try:
            res_rw = ApplyDocumentContent().execute(tctx, target="full_document", content=wrapped_rec)
            assert res_rw.get("status") == "ok", res_rw
            from plugin.framework.uno_context import enum_has_more, execute_dispatch

            rl_types: set[str] = set()
            rls = doc.getRedlines().createEnumeration()
            while enum_has_more(rls):
                rl_types.add(str(rls.nextElement().getPropertyValue("RedlineType")))
            assert rl_types == {"Insert", "Delete"}, rl_types
            gfx_objs = doc.getGraphicObjects()
            assert any(
                gfx_objs.getByIndex(i).getPropertyValue("HyperLinkURL") == "https://example.org/rec"
                and gfx_objs.getByIndex(i).getPropertyValue("HyperLinkTarget") == "_blank"
                for i in range(gfx_objs.getCount())
            )
            execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
            assert doc.getGraphicObjects().getCount() == 1
            pic = doc.getGraphicObjects().getByIndex(0)
            assert pic.getPropertyValue("HyperLinkURL") == "https://example.org/rec"
            assert pic.getPropertyValue("HyperLinkTarget") == "_blank"
        finally:
            doc.setPropertyValue("RecordChanges", False)
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_refuses_protected_middle_section_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for idx, word in enumerate(("Head", "Middle", "Tail")):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, word, False)
    els = list(iter_elements(text.createEnumeration()))
    sec_cur = text.createTextCursorByRange(els[1].getStart())
    sec_cur.gotoRange(els[1].getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("ProtMid")
    sec.setPropertyValue("IsProtected", True)
    text.insertTextContent(sec_cur, sec, True)
    els = list(iter_elements(text.createEnumeration()))
    assert els[-1].getPropertyValue("TextSection") is None
    before_body = text.getString()

    for rec in (False, True):
        doc.setPropertyValue("RecordChanges", rec)
        res = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
        assert res.get("status") == "error", res
        assert res.get("code") == "PROTECTED_SECTION", res
        assert "ProtMid" in res.get("message", "")
        assert text.getString() == before_body
    doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_refuses_protected_table_only_leading_section_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    text.setString("")
    text.insertString(text.getEnd(), "cover", False)
    text.insertControlCharacter(text.getEnd(), 0, False)
    text.insertString(text.getEnd(), "body", False)
    els = list(iter_elements(text.createEnumeration()))
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("ProtTblSec")
    scur = text.createTextCursorByRange(els[0].getStart())
    scur.gotoRange(els[0].getEnd(), True)
    text.insertTextContent(scur, sec, True)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(text.getStart(), tbl, False)
    tbl.getCellByName("A1").setString("Cell")
    sec.setPropertyValue("IsProtected", True)
    list(iter_elements(text.createEnumeration()))[1].dispose()

    els = list(iter_elements(text.createEnumeration()))
    assert els[0].supportsService("com.sun.star.text.TextTable")
    assert els[0].getPropertyValue("TextSection") is not None
    assert els[1].getPropertyValue("TextSection") is None

    for rec in (False, True):
        doc.setPropertyValue("RecordChanges", rec)
        res = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
        assert res.get("status") == "error", res
        assert res.get("code") == "PROTECTED_SECTION", res
        assert "ProtTblSec" in res.get("message", "")
        assert tbl.getCellByName("A1").getString() == "Cell"
    doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_refuses_protected_section_in_table_cell_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    text.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(text.getStart(), tbl, False)
    cell = tbl.getCellByName("A1")
    cell.setString("InCell")
    ccur = cell.createTextCursor()
    ccur.gotoStart(False)
    ccur.gotoEnd(True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("ProtCellSec")
    sec.setPropertyValue("IsProtected", True)
    cell.insertTextContent(ccur, sec, True)

    for rec in (False, True):
        doc.setPropertyValue("RecordChanges", rec)
        res = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
        assert res.get("status") == "error", res
        assert res.get("code") == "PROTECTED_SECTION", res
        assert "ProtCellSec" in res.get("message", "")
        assert cell.getString() == "InCell"
    doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_allows_protected_header_section_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    htext = style.getPropertyValue("HeaderText")
    htext.setString("HeaderText")
    hcur = htext.createTextCursor()
    hcur.gotoStart(False)
    hcur.gotoEnd(True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("ProtHeaderSec")
    sec.setPropertyValue("IsProtected", True)
    htext.insertTextContent(hcur, sec, True)

    doc.getText().setString("BodyOld")
    res = tool.execute(tctx, target="full_document", content="<p>BodyNew</p>")
    assert res.get("status") == "ok", res
    assert doc.getText().getString().strip() == "BodyNew"
    assert doc.getTextSections().hasByName("ProtHeaderSec")


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_allows_hidden_footer_section_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("FooterIsOn", True)
    ftext = style.getPropertyValue("FooterText")
    ftext.setString("FooterText")
    fcur = ftext.createTextCursor()
    fcur.gotoStart(False)
    fcur.gotoEnd(True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("HidFooterSec")
    sec.setPropertyValue("IsVisible", False)
    ftext.insertTextContent(fcur, sec, True)

    doc.getText().setString("BodyOld")
    res = tool.execute(tctx, target="full_document", content="<p>BodyNew</p>")
    assert res.get("status") == "ok", res
    assert doc.getText().getString().strip() == "BodyNew"
    assert doc.getTextSections().hasByName("HidFooterSec")


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_allows_sections_in_header_footer_containers_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FooterIsOn", True)
    htext = style.getPropertyValue("HeaderText")
    ftext = style.getPropertyValue("FooterText")

    def _add_section(target_text, name: str, content: str, *, protected: bool = True, visible: bool = True) -> None:
        target_text.setString(content)
        cur = target_text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName(name)
        sec.setPropertyValue("IsProtected", protected)
        sec.setPropertyValue("IsVisible", visible)
        target_text.insertTextContent(cur, sec, True)

    # Header table cell with protected section.
    htbl1 = doc.createInstance("com.sun.star.text.TextTable")
    htbl1.initialize(1, 1)
    htext.insertTextContent(htext.getEnd(), htbl1, False)
    hcell1 = htbl1.getCellByName("A1")
    _add_section(hcell1, "HCellProtSec", "HeaderCellProt")

    # Second header table cell with hidden section.
    htbl2 = doc.createInstance("com.sun.star.text.TextTable")
    htbl2.initialize(1, 1)
    htext.insertTextContent(htext.getEnd(), htbl2, False)
    _add_section(htbl2.getCellByName("A1"), "HCellHidSec", "HeaderCellHid", protected=False, visible=False)

    # Header text frame with protected section.
    hframe = doc.createInstance("com.sun.star.text.TextFrame")
    htext.insertTextContent(htext.getEnd(), hframe, False)
    _add_section(hframe.getText(), "HFrameProtSec", "HeaderFrameProt")

    # Footer table cell hosting a nested 1x1 table whose cell holds a protected section.
    ftbl = doc.createInstance("com.sun.star.text.TextTable")
    ftbl.initialize(1, 1)
    ftext.insertTextContent(ftext.getEnd(), ftbl, False)
    fcell = ftbl.getCellByName("A1")
    fnest = doc.createInstance("com.sun.star.text.TextTable")
    fnest.initialize(1, 1)
    fcell.insertTextContent(fcell.getEnd(), fnest, False)
    fncell = fnest.getCellByName("A1")
    _add_section(fncell, "FNestProtSec", "FooterNestProt")

    try:
        for rec in (False, True):
            doc.getText().setString("BodyOld")
            doc.setPropertyValue("RecordChanges", rec)
            res = tool.execute(tctx, target="full_document", content="<p>BodyNew</p>")
            assert res.get("status") == "ok", res
            assert body_texts(doc.getText())[0] == "BodyNew"
            sections = doc.getTextSections()
            for name in ("HCellProtSec", "HCellHidSec", "HFrameProtSec", "FNestProtSec"):
                assert sections.hasByName(name), name
            assert hcell1.getString() == "HeaderCellProt"
            assert fncell.getString() == "FooterNestProt"
            assert hframe.getText().getString() == "HeaderFrameProt"
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_refuses_protected_section_in_body_frame_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _setup_frame(*, at_page: bool):
        _clear_body(doc)
        text.setString("BodyOld")
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        if at_page:
            frame.setPropertyValue("AnchorType", AT_PAGE)
            frame.setPropertyValue("AnchorPageNo", 1)
        text.insertTextContent(text.getEnd(), frame, False)
        ftext = frame.getText()
        ftext.setString("FrameProt")
        fcur = ftext.createTextCursor()
        fcur.gotoStart(False)
        fcur.gotoEnd(True)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName("BodyFrameProtSec")
        sec.setPropertyValue("IsProtected", True)
        ftext.insertTextContent(fcur, sec, True)
        return frame

    for at_page in (False, True):
        frame = _setup_frame(at_page=at_page)
        assert (frame.getPropertyValue("ParentText") is None) == at_page
        assert doc.getTextFrames().getCount() == 1
        res = tool.execute(tctx, target="full_document", content="<p>BodyNew</p>")
        assert res.get("status") == "error", res
        assert res.get("code") == "PROTECTED_SECTION", res
        assert "BodyFrameProtSec" in res.get("message", "")
        assert frame.getText().getString() == "FrameProt"


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_recorded_leading_section_page_style_uno(ctx, doc):
    from plugin.framework.uno_context import execute_dispatch

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _setup_cover() -> None:
        _clear_body(doc)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName("Cover")
        text.insertTextContent(text.getStart(), sec, False)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        text.insertString(cur, "CoverText", False)
        cur.gotoStart(False)
        cur.setPropertyValue("PageDescName", "First Page")
        cur.setPropertyValue("PageNumberOffset", 7)

    # Accept keeps page style and offset and removes the section.
    _setup_cover()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = tool.execute(tctx, target="full_document", content="<p>N1</p>")
        assert res.get("status") == "ok", res
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        assert body_texts(doc.getText())[0] == "N1"
        c = text.createTextCursor()
        c.gotoStart(False)
        assert c.getPropertyValue("PageDescName") == "First Page"
        assert c.getPropertyValue("PageNumberOffset") == 7
        assert doc.getTextSections().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Reject restores old paragraphs with one leading empty paragraph.
    _setup_cover()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res2 = tool.execute(tctx, target="full_document", content="<p>N1</p>")
        assert res2.get("status") == "ok", res2
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:RejectAllTrackedChanges")
        assert body_texts(doc.getText()) == ["", "CoverText", ""]
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_refuses_document_index_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    for leading in (True, False):
        for record in (False, True):
            _clear_body(doc)
            if not leading:
                cur = text.createTextCursor()
                text.insertString(cur, "Intro paragraph", False)
                text.insertControlCharacter(cur, 0, False)
            toc = doc.createInstance("com.sun.star.text.ContentIndex")
            pos = text.getStart() if leading else text.getEnd()
            text.insertTextContent(pos, toc, False)
            body_before = text.getString()

            doc.setPropertyValue("RecordChanges", record)
            try:
                res = tool.execute(tctx, target="full_document", content="<p>N1</p><p>N2</p>")
                assert res.get("status") == "error", res
                assert res.get("code") == "DOCUMENT_INDEX", res
                assert doc.getDocumentIndexes().getCount() == 1
                assert list_redlines(doc) == []
                assert text.getString() == body_before
            finally:
                doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_recorded_trailing_section_is_struck_uno(ctx, doc):
    from plugin.framework.uno_context import execute_dispatch

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _setup_trailing() -> None:
        _clear_body(doc)
        cur = text.createTextCursor()
        text.insertString(cur, "head", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "body", False)
        text.insertControlCharacter(cur, 0, False)
        tail_start = cur.getStart()
        text.insertString(cur, "tail", False)
        scur = text.createTextCursorByRange(tail_start)
        scur.gotoRange(cur.getEnd(), True)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName("TailSec")
        text.insertTextContent(scur, sec, True)

    _setup_trailing()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = tool.execute(tctx, target="full_document", content="<p>N1</p>")
        assert res.get("status") == "ok", res
        doc.getUndoManager().undo()
        assert body_texts(doc.getText()) == ["head", "body", "tail"]
        assert doc.getTextSections().getCount() == 1

        res2 = tool.execute(tctx, target="full_document", content="<p>N1</p>")
        assert res2.get("status") == "ok", res2
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:RejectAllTrackedChanges")
        assert body_texts(doc.getText()) == ["head", "body", "tail", ""]
        assert doc.getTextSections().getCount() == 1
    finally:
        doc.setPropertyValue("RecordChanges", False)

    _setup_trailing()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res3 = tool.execute(tctx, target="full_document", content="<p>N1</p>")
        assert res3.get("status") == "ok", res3
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        assert body_texts(doc.getText()) == ["N1", ""]
        assert doc.getTextSections().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Track Changes off also removes the trailing section.
    _setup_trailing()
    res4 = tool.execute(tctx, target="full_document", content="<p>Off</p>")
    assert res4.get("status") == "ok", res4
    assert doc.getTextSections().getCount() == 0
    assert body_texts(doc.getText()) == ["Off"]


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_recorded_table_only_leading_section_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.uno_context import execute_dispatch

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _setup_tbl_sec() -> None:
        _clear_body(doc)
        text.insertString(text.getEnd(), "cover", False)
        text.insertControlCharacter(text.getEnd(), 0, False)
        text.insertString(text.getEnd(), "body", False)
        els = list(iter_elements(text.createEnumeration()))
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName("LeadTblSec")
        scur = text.createTextCursorByRange(els[0].getStart())
        scur.gotoRange(els[0].getEnd(), True)
        text.insertTextContent(scur, sec, True)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)
        tbl.getCellByName("A1").setString("Cell")
        list(iter_elements(text.createEnumeration()))[1].dispose()

        els = list(iter_elements(text.createEnumeration()))
        assert els[0].supportsService("com.sun.star.text.TextTable")
        assert els[0].getPropertyValue("TextSection") is not None
        assert els[1].getPropertyValue("TextSection") is None

    # Recorded Accept leaves no table and no section.
    _setup_tbl_sec()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = tool.execute(tctx, target="full_document", content="<p>New</p>")
        assert res.get("status") == "ok", res
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        assert doc.getTextTables().getCount() == 0
        assert doc.getTextSections().getCount() == 0
        assert "New" in text.getString()
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Recorded Reject restores the table with its cell text and the section.
    _setup_tbl_sec()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res2 = tool.execute(tctx, target="full_document", content="<p>New</p>")
        assert res2.get("status") == "ok", res2
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:RejectAllTrackedChanges")
        assert doc.getTextTables().getCount() == 1
        assert doc.getTextSections().getCount() == 1
        assert doc.getTextTables().getByIndex(0).getCellByName("A1").getString() == "Cell"
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Track Changes off: result is only the new text, and Undo restores table and section.
    _setup_tbl_sec()
    res3 = tool.execute(tctx, target="full_document", content="<p>Off</p>")
    assert res3.get("status") == "ok", res3
    assert doc.getTextTables().getCount() == 0
    assert doc.getTextSections().getCount() == 0
    assert body_texts(doc.getText()) == ["Off"]
    doc.getUndoManager().undo()
    assert doc.getTextTables().getCount() == 1
    assert doc.getTextSections().getCount() == 1
    assert doc.getTextTables().getByIndex(0).getCellByName("A1").getString() == "Cell"


@native_test
@with_native_doc("writer")
@roundtrip
def test_outline_picture_link_round_trips_full_document_uno(ctx, doc):
    import os
    import tempfile
    from plugin.writer.html_export import document_to_content

    png = _TINY_PNG
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(png)
    try:
        text = doc.getText()
        text.setString("SecHead\n")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", AS_CHARACTER)
        g.setPropertyValue("Width", 400)
        g.setPropertyValue("Height", 400)
        text.insertTextContent(text.getEnd(), g, False)
        g.setName("OutlinePic")
        g.setPropertyValue("HyperLinkURL", "#1.SecHead|outline")

        html = document_to_content(doc, ctx, scope="full", include_images=False)
        assert "#1.SecHead|outline" in html
        res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="full_document", content=html)
        assert res.get("status") == "ok", res
        assert doc.getGraphicObjects().getByIndex(0).getPropertyValue("HyperLinkURL") == "#1.SecHead|outline"
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer")
def test_linked_picture_inside_text_link_keeps_trailing_link_uno(ctx, doc):
    import os
    import tempfile

    png = _TINY_PNG
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(png)
    try:
        for anchor_type in (AS_CHARACTER, AT_CHARACTER):
            _clear_body(doc)
            text = doc.getText()
            g = doc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            g.setPropertyValue("AnchorType", anchor_type)
            g.setPropertyValue("Width", 400)
            g.setPropertyValue("Height", 400)
            text.insertTextContent(text.getStart(), g, False)
            g.setName("NestedPic")
            g.setPropertyValue("HyperLinkURL", "https://pic/l")

            html = (
                '<p data-lo-style="Standard"><a href="https://text/l">before '
                '<a href="https://pic/l"><span id="NestedPic"><img src=""/></span></a> after</a></p>'
            )
            res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="full_document", content=html)
            assert res.get("status") == "ok", res
            desc = doc.createSearchDescriptor()
            desc.SearchString = "after"
            found = doc.findFirst(desc)
            assert found is not None
            assert found.getPropertyValue("HyperLinkURL") == "https://text/l", anchor_type
            assert doc.getGraphicObjects().getByIndex(0).getPropertyValue("HyperLinkURL") == "https://pic/l"
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer")
@roundtrip
def test_recorded_full_document_at_paragraph_surviving_picture_link_uno(ctx, doc):
    import os
    import tempfile
    from plugin.writer.html_export import document_to_content

    png = _TINY_PNG
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(png)
    try:
        text = doc.getText()
        text.setString("only para")
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", AT_PARAGRAPH)
        g.setPropertyValue("Width", 400)
        g.setPropertyValue("Height", 400)
        text.insertTextContent(text.getEnd(), g, False)
        g.setName("SurvPic")
        g.setPropertyValue("HyperLinkURL", "https://pic/old")

        html = document_to_content(doc, ctx, scope="full", include_images=False).replace(
            "https://pic/old", "https://pic/new"
        )
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="full_document", content=html)
            assert res.get("status") == "ok", res
            assert doc.getGraphicObjects().getByName("SurvPic").getPropertyValue("HyperLinkURL") == "https://pic/new"
            doc.getUndoManager().undo()
            assert doc.getGraphicObjects().getByName("SurvPic").getPropertyValue("HyperLinkURL") == "https://pic/old"
        finally:
            doc.setPropertyValue("RecordChanges", False)
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer")
def test_full_document_write_of_dataless_ole_refused_uno(ctx, doc):
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    ole = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
    ole.setPropertyValue("CLSID", "12DCAE26-281F-416F-a234-c3086127382e")
    text.insertTextContent(text.getEnd(), ole, False)

    html = document_to_content(doc, ctx, scope="full", include_images=False)
    res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="full_document", content=html)
    assert res.get("status") == "error", res
    assert res.get("code") == "OBJECT_IN_REPLACE_RANGE", res
    assert "embedded object" in res.get("message", ""), res
    assert doc.getEmbeddedObjects().getCount() == 1


@native_test
@with_native_doc("writer")
def test_record_mode_pending_review_matches_redlines_uno(ctx, doc):
    from plugin.framework.config import get_config, save

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "record"})

        # (a) Replacement equal to match leaves zero redlines and no pending_review flag.
        _clear_body(doc)
        text.setString("hello MATCH world")
        res_noop = tool.execute(tctx, target="search", old_content="MATCH", content="MATCH")
        assert res_noop["status"] == "ok", res_noop
        assert "pending_review" not in res_noop
        assert "tracked" not in res_noop and "review_mode" not in res_noop, res_noop
        assert doc.getRedlines().getCount() == 0
        assert text.getString() == "hello MATCH world"

        # (b) Real replacement leaves a redline and pending_review=True.
        res_edit = tool.execute(tctx, target="search", old_content="MATCH", content="OTHER")
        assert res_edit["status"] == "ok", res_edit
        assert res_edit["pending_review"] is True
        assert res_edit["tracked"] is True and res_edit["review_mode"] == "record", res_edit
        assert doc.getRedlines().getCount() > 0

        # (c) Delete stacked on a user-recorded insertion stays untagged but still reports pending_review.
        _clear_body(doc)
        text.setString("hello world")
        doc.setPropertyValue("RecordChanges", True)
        try:
            cur = text.createTextCursor()
            cur.gotoStart(False)
            cur.goRight(5, False)
            text.insertString(cur, " USERINS", False)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        res_stack = tool.execute(tctx, target="search", old_content=" USERINS", content="")
        assert res_stack["status"] == "ok", res_stack
        assert res_stack["pending_review"] is True
        deletes = [r for r in list_redlines(doc) if r["type"] == "Delete"]
        assert deletes
        assert all(not rl["RedlineComment"].startswith("wa-review:") for rl in deletes)
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_markup_in_control_and_input_field_refused_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    # ContentControl: <b>NEW</b> via search and selection raises MARKUP_IN_CONTROL; plain text works.
    _clear_body(doc)
    text.setString("xx CTRL yy")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(3, False)
    cur.goRight(4, True)
    text.insertTextContent(cur, doc.createInstance("com.sun.star.text.ContentControl"), True)

    res_search = tool.execute_safe(tctx, target="search", old_content="CTRL", content="<b>NEW</b>")
    assert res_search["status"] == "error" and res_search["code"] == "MARKUP_IN_CONTROL", res_search
    assert text.getString() == "xx CTRL yy"

    sel_cur = text.createTextCursor()
    sel_cur.gotoStart(False)
    sel_cur.goRight(4, False)  # past "xx " + control start mark
    sel_cur.goRight(4, True)
    doc.getCurrentController().select(sel_cur)
    res_sel = tool.execute_safe(tctx, target="selection", content="<b>NEW</b>")
    assert res_sel["status"] == "error" and res_sel["code"] == "MARKUP_IN_CONTROL", res_sel
    assert text.getString() == "xx CTRL yy"

    res_plain = tool.execute_safe(tctx, target="search", old_content="CTRL", content="PLAIN")
    assert res_plain["status"] == "ok", res_plain
    assert text.getString() == "xx PLAIN yy"

    # Input field: <b>NEW</b> via search and selection raises MARKUP_IN_CONTROL; text unchanged.
    _clear_body(doc)
    cur = text.createTextCursor()
    text.insertString(cur, "xx ", False)
    fld = doc.createInstance("com.sun.star.text.TextField.Input")
    fld.setPropertyValue("Content", "CTRL")
    text.insertTextContent(cur, fld, False)
    text.insertString(cur, " yy", False)

    res_inp_search = tool.execute_safe(tctx, target="search", old_content="CTRL", content="<b>NEW</b>")
    assert res_inp_search["status"] == "error" and res_inp_search["code"] == "MARKUP_IN_CONTROL", res_inp_search
    assert text.getString() == "xx CTRL yy"

    sd = doc.createSearchDescriptor()
    sd.SearchString = "TR"
    inner_hit = doc.findFirst(sd)
    assert inner_hit is not None
    doc.getCurrentController().select(inner_hit)
    res_inp_sel = tool.execute_safe(tctx, target="selection", content="<b>NEW</b>")
    assert res_inp_sel["status"] == "error" and res_inp_sel["code"] == "MARKUP_IN_CONTROL", res_inp_sel
    assert text.getString() == "xx CTRL yy"


@native_test
def test_full_document_refuses_shown_conditional_section_uno(ctx):
    from plugin.tests.testing_utils import TestingFactory

    tool = ApplyDocumentContent()

    for leading in (True, False):
        for record in (False, True):
            with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as case_doc:
                tctx = native_writer_tool_context(case_doc, ctx)
                text = case_doc.getText()
                if leading:
                    text.setString("CondBody\rAfter")
                    cur = text.createTextCursor()
                    cur.gotoStart(False)
                    cur.goRight(len("CondBody"), True)
                else:
                    text.setString("Before\rCondBody\rAfter")
                    cur = text.createTextCursor()
                    cur.gotoStart(False)
                    cur.goRight(len("Before\r"), False)
                    cur.goRight(len("CondBody"), True)
                sec = case_doc.createInstance("com.sun.star.text.TextSection")
                sec.setName("ShownCondSec")
                sec.setPropertyValue("IsVisible", False)
                sec.setPropertyValue("Condition", "1 == 2")
                text.insertTextContent(cur, sec, True)

                before_text = text.getString()
                case_doc.setPropertyValue("RecordChanges", record)
                try:
                    res = tool.execute_safe(tctx, target="full_document", content="<p>Replaced</p>")
                finally:
                    case_doc.setPropertyValue("RecordChanges", False)
                assert res["status"] == "error" and res["code"] == "HIDDEN_SECTION", (leading, record, res)
                assert text.getString() == before_text
                kept = case_doc.getTextSections().getByName("ShownCondSec")
                assert kept.getPropertyValue("IsVisible") is False
                assert kept.getPropertyValue("Condition") == "1 == 2"


@native_test
def test_apply_content_refuses_crossing_deletion_and_handles_all_matches_uno(ctx):
    from plugin.doc.text_helpers import visible_range_text
    from plugin.tests.testing_utils import TestingFactory

    tool = ApplyDocumentContent()

    def _setup_crossing(case_doc, content_str: str):
        case_doc.getText().setString(content_str)
        strike_substring(case_doc, case_doc.getText(), "here ", ctx=ctx, author="Alice")
        case_doc.getRedlines().getByIndex(0).setPropertyValue("RedlineComment", "keep-me")

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as case_doc:
        _setup_crossing(case_doc, "Word here there")
        orig_author = list_redlines(case_doc)[0]["RedlineAuthor"]
        tctx = native_writer_tool_context(case_doc, ctx)
        res = tool.execute_safe(tctx, target="search", old_content="Word there", content="Word here")
        assert res["status"] == "error" and res["code"] == "MATCH_CROSSES_DELETION", res
        assert visible_range_text(case_doc, case_doc.getText()) == "Word there"
        reds = list_redlines(case_doc)
        assert len(reds) == 1
        assert reds[0]["RedlineAuthor"] == orig_author
        assert reds[0]["RedlineComment"] == "keep-me"

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as case_doc:
        _setup_crossing(case_doc, "Word here there")
        orig_author = list_redlines(case_doc)[0]["RedlineAuthor"]
        tctx = native_writer_tool_context(case_doc, ctx)
        case_doc.setPropertyValue("RecordChanges", True)
        try:
            res = tool.execute_safe(tctx, target="search", old_content="Word there", content="Word here")
        finally:
            case_doc.setPropertyValue("RecordChanges", False)
        assert res["status"] == "ok", res
        assert visible_range_text(case_doc, case_doc.getText()) == "Word here"
        assert any(
            r["type"] == "Delete" and r["RedlineComment"] == "keep-me" and r["RedlineAuthor"] == orig_author
            for r in list_redlines(case_doc)
        ), list_redlines(case_doc)
        reject_all_changes(case_doc, ctx)
        assert case_doc.getText().getString() == "Word here there"

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as case_doc:
        # Place 20 clean matches before one crossing match so occurrence=20 sits outside replaceable.
        t = case_doc.getText()
        t.setString(("Word there " * 20) + "Word here there")
        c = t.createTextCursor()
        c.gotoStart(False)
        c.goRight(len("Word there " * 20) + len("Word "), False)
        c.goRight(len("here "), True)
        case_doc.setPropertyValue("RecordChanges", True)
        try:
            c.setString("")
        finally:
            case_doc.setPropertyValue("RecordChanges", False)
        tctx = native_writer_tool_context(case_doc, ctx)
        dry_past = tool.execute_safe(
            tctx, target="search", old_content="Word there", content="Clean", dry_run=True, occurrence=20
        )
        assert dry_past["status"] == "ok", dry_past
        assert dry_past["selected_match"].get("edit_refused") == "MATCH_CROSSES_DELETION", dry_past["selected_match"]

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as case_doc:
        _setup_crossing(case_doc, "Word here there and Word there")
        tctx = native_writer_tool_context(case_doc, ctx)

        dry = tool.execute_safe(
            tctx, target="search", old_content="Word there", content="Clean", dry_run=True, occurrence=0
        )
        assert dry["status"] == "ok", dry
        assert dry["replaceable"][0]["text"] == "Word there", dry["replaceable"][0]
        assert dry["replaceable"][0].get("edit_refused") == "MATCH_CROSSES_DELETION", dry["replaceable"]
        assert "edit_refused" not in dry["replaceable"][1], dry["replaceable"]
        assert dry["selected_match"]["text"] == "Word there", dry["selected_match"]
        assert dry["selected_match"].get("edit_refused") == "MATCH_CROSSES_DELETION", dry["selected_match"]

        case_doc.setPropertyValue("RecordChanges", True)
        try:
            dry_rec = tool.execute_safe(
                tctx, target="search", old_content="Word there", content="Clean", dry_run=True, occurrence=0
            )
        finally:
            case_doc.setPropertyValue("RecordChanges", False)
        assert dry_rec["status"] == "ok", dry_rec
        assert "edit_refused" not in dry_rec["replaceable"][0], dry_rec["replaceable"]

        res_all = tool.execute_safe(tctx, target="search", old_content="Word there", content="Clean", all_matches=True)
        assert res_all["status"] == "ok", res_all
        assert res_all["replaced_count"] == 1, res_all
        assert "1 more match(es) run across a pending tracked deletion" in res_all["message"], res_all
        assert visible_range_text(case_doc, case_doc.getText()) == "Word there and Clean"

        res_after = tool.execute_safe(
            tctx, target="search", old_content="Word there", content="!", position="after"
        )
        assert res_after["status"] == "ok", res_after
        assert visible_range_text(case_doc, case_doc.getText()) == "Word there! and Clean"

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as case_doc:
        _setup_crossing(case_doc, "Word here there and Word there")
        tctx = native_writer_tool_context(case_doc, ctx)
        res_occ = tool.execute_safe(
            tctx, target="search", old_content="Word there", content="Second", occurrence=1
        )
        assert res_occ["status"] == "ok", res_occ
        assert visible_range_text(case_doc, case_doc.getText()) == "Word there and Second"


@native_test
def test_apply_content_anchor_across_deletion_unless_recorded_uno(ctx):
    from plugin.doc.text_helpers import visible_range_text
    from plugin.framework.config import get_config, save
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tool = ApplyDocumentContent()

    # Anchors across a struck paragraph: refused with Track Changes off, recorded with Track Changes on.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as case_doc:
        case_doc.getText().setString("Alpha one\rstruck para\rDelta end")
        strike_substring(case_doc, case_doc.getText(), "struck para\n", ctx=ctx, author="Alice")
        raw_before = normalize_linebreaks(case_doc.getText().getString())
        tctx = native_writer_tool_context(case_doc, ctx)

        refused = tool.execute_safe(
            tctx, target="search", start_anchor="Alpha", end_anchor="Delta", content="Rewritten clause"
        )
        assert refused["status"] == "error" and refused["code"] == "MATCH_CROSSES_DELETION", refused
        assert normalize_linebreaks(case_doc.getText().getString()) == raw_before
        assert any(r["type"] == "Delete" and r["RedlineAuthor"] == "Alice" for r in list_redlines(case_doc))

        case_doc.setPropertyValue("RecordChanges", True)
        try:
            ok = tool.execute_safe(
                tctx, target="search", start_anchor="Alpha", end_anchor="Delta", content="Rewritten clause"
            )
        finally:
            case_doc.setPropertyValue("RecordChanges", False)
        assert ok["status"] == "ok", ok
        vis = visible_range_text(case_doc, case_doc.getText())
        assert vis == "\n\nRewritten clause end", repr(vis)
        assert any(r["type"] == "Delete" and r["RedlineAuthor"] == "Alice" for r in list_redlines(case_doc))
        reject_all_changes(case_doc, ctx)
        assert normalize_linebreaks(case_doc.getText().getString()) == raw_before

    # Agent's own pending change in Record mode: follow-up edit across it is recorded and rejects cleanly.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as case_doc:
        case_doc.getText().setString("Notice within 30 days of receipt.")
        tctx = native_writer_tool_context(case_doc, ctx)
        prev = get_config("doc.agent_edit_review_mode")
        save({"doc.agent_edit_review_mode": "record"})
        try:
            r1 = tool.execute_safe(tctx, target="search", old_content="30", content="60")
            assert r1["status"] == "ok", r1
            r2 = tool.execute_safe(
                tctx, target="search", old_content="within 60 days", content="within sixty days"
            )
            assert r2["status"] == "ok", r2
        finally:
            save({"doc.agent_edit_review_mode": prev})
        assert visible_range_text(case_doc, case_doc.getText()) == "Notice within sixty days of receipt."
        reject_all_changes(case_doc, ctx)
        assert case_doc.getText().getString() == "Notice within 30 days of receipt."


def _write_tiny_png():
    import os
    import tempfile

    png = _TINY_PNG
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(path, "wb") as f:
        f.write(png)
    return path


def _visible_paras(doc):
    from plugin.framework.uno_context import enum_has_more

    paras = []
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        p = enum.nextElement()
        if p.supportsService("com.sun.star.text.Paragraph"):
            parts = []
            pe = p.createEnumeration()
            while enum_has_more(pe):
                part = pe.nextElement()
                if part.getPropertyValue("TextPortionType") == "Frame":
                    parts.append("<Frame>")
                else:
                    s = part.getString()
                    if s:
                        parts.append(s)
            paras.append("".join(parts))
    return paras


@native_test(nightly=True)
def test_selection_as_character_object_inserts_after_it_uno(ctx):
    import os
    from plugin.framework.uno_context import execute_dispatch
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.html_insert import insert_content_at_position

    img_path = _write_tiny_png()
    try:
        for recording in (False, True):
            for kind in ("graphic", "frame", "shape", "ole"):
                for content, expected_paras in (
                    ("Cap", ["Intro<Frame>Cap"]),
                    ("<p>Cap</p>", ["Intro<Frame>", "Cap"]),
                ):
                    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
                        doc.setPropertyValue("RecordChanges", False)
                        text = doc.getText()
                        text.setString("Intro")
                        expected_name = None
                        if kind == "graphic":
                            obj = doc.createInstance("com.sun.star.text.TextGraphicObject")
                            obj.setName("AsCharGfx")
                            obj.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
                            obj.setPropertyValue("AnchorType", AS_CHARACTER)
                            obj.setPropertyValue("Width", 400)
                            obj.setPropertyValue("Height", 400)
                            expected_name = "AsCharGfx"
                            collection = doc.getGraphicObjects()
                        elif kind == "frame":
                            obj = doc.createInstance("com.sun.star.text.TextFrame")
                            obj.setName("AsCharFrame")
                            obj.setPropertyValue("AnchorType", AS_CHARACTER)
                            obj.setPropertyValue("Width", 800)
                            obj.setPropertyValue("Height", 400)
                            expected_name = "AsCharFrame"
                            collection = doc.getTextFrames()
                        elif kind == "shape":
                            obj = doc.createInstance("com.sun.star.drawing.RectangleShape")
                            obj.setPropertyValue("AnchorType", AS_CHARACTER)
                            obj.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 800, 400))
                            collection = doc.getDrawPage()
                        else:
                            obj = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
                            obj.setPropertyValue("CLSID", "078B7ABA-54FC-457F-8551-6147e776a997")
                            obj.setPropertyValue("AnchorType", AS_CHARACTER)
                            collection = doc.getEmbeddedObjects()

                        text.insertTextContent(text.getEnd(), obj, False)
                        assert collection.getCount() == 1
                        controller = doc.getCurrentController()
                        controller.select(obj)
                        doc.setPropertyValue("RecordChanges", recording)

                        tctx = native_writer_tool_context(doc, ctx)
                        res = ApplyDocumentContent().execute(tctx, target="selection", content=content)
                        assert res.get("status") == "ok", (recording, kind, content, res)
                        assert "not changed" in res.get("message", ""), res
                        assert _visible_paras(doc) == expected_paras, (recording, kind, content)
                        assert collection.getCount() == 1
                        sel = controller.getSelection()
                        assert sel is not None and not sel.supportsService("com.sun.star.text.TextRanges")
                        if expected_name is not None:
                            assert sel.getName() == expected_name

                        if recording:
                            execute_dispatch(ctx, controller, ".uno:RejectAllTrackedChanges")
                        else:
                            doc.getUndoManager().undo()
                        assert _visible_paras(doc) == ["Intro<Frame>"], (recording, kind, content)
                        assert collection.getCount() == 1

        # Mid-paragraph as-character object with block content snaps after the paragraph.
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            text = doc.getText()
            text.setString("Intro")
            g = doc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            g.setPropertyValue("AnchorType", AS_CHARACTER)
            g.setPropertyValue("Width", 400)
            g.setPropertyValue("Height", 400)
            text.insertTextContent(text.getEnd(), g, False)
            text.insertString(text.getEnd(), "Outro", False)
            assert _visible_paras(doc) == ["Intro<Frame>Outro"]
            doc.getCurrentController().select(g)
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx), target="selection", content="<p>Cap</p>"
            )
            assert res.get("status") == "ok", res
            assert res.get("snapped_to_paragraph") is True, res
            assert "after the paragraph that holds it" in res.get("message", ""), res
            assert _visible_paras(doc) == ["Intro<Frame>Outro", "Cap"]

        # Direct insert_content_at_position caller with an as-character graphic selected.
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            text = doc.getText()
            text.setString("Body")
            g = doc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            g.setPropertyValue("AnchorType", AS_CHARACTER)
            g.setPropertyValue("Width", 400)
            g.setPropertyValue("Height", 400)
            text.insertTextContent(text.getEnd(), g, False)
            doc.getCurrentController().select(g)
            insert_content_at_position(doc, ctx, "RESULT", "selection")
            assert _visible_paras(doc) == ["Body<Frame>RESULT"]
            assert doc.getGraphicObjects().getCount() == 1
    finally:
        os.unlink(img_path)


@native_test
def test_selection_floating_or_several_objects_refuse_uno(ctx):
    import os
    from plugin.tests.testing_utils import TestingFactory

    img_path = _write_tiny_png()
    try:
        # Floating (at-character) picture alone in an empty paragraph while recording.
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            text = doc.getText()
            text.setString("")
            g = doc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            g.setPropertyValue("AnchorType", AT_CHARACTER)
            g.setPropertyValue("Width", 400)
            g.setPropertyValue("Height", 400)
            text.insertTextContent(text.getStart(), g, False)
            doc.setPropertyValue("RecordChanges", True)
            doc.getCurrentController().select(g)
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx), target="selection", content="x"
            )
            assert res.get("status") == "error", res
            assert res.get("code") == "SELECTION_NOT_TEXT", res
            assert _visible_paras(doc) == ["<Frame>"]
            assert doc.getGraphicObjects().getCount() == 1

        # Two selected as-character shapes.
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            text = doc.getText()
            text.setString("Keep")
            s1 = doc.createInstance("com.sun.star.drawing.RectangleShape")
            s1.setPropertyValue("AnchorType", AS_CHARACTER)
            s1.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 500, 500))
            s2 = doc.createInstance("com.sun.star.drawing.RectangleShape")
            s2.setPropertyValue("AnchorType", AS_CHARACTER)
            s2.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 500, 500))
            text.insertTextContent(text.getStart(), s1, False)
            text.insertTextContent(text.getStart(), s2, False)
            shapes = ctx.ServiceManager.createInstanceWithContext(
                "com.sun.star.drawing.ShapeCollection", ctx
            )
            shapes.add(s1)
            shapes.add(s2)
            ctrl = doc.getCurrentController()
            ctrl.select(shapes)
            assert ctrl.getSelection().getCount() == 2
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx), target="selection", content="x"
            )
            assert res.get("status") == "error", res
            assert res.get("code") == "SELECTION_NOT_TEXT", res
            assert _visible_paras(doc) == ["<Frame><Frame>Keep"]
            assert doc.getDrawPage().getCount() == 2
    finally:
        os.unlink(img_path)


@native_test
def test_image_insert_then_selection_insert_lands_after_image_uno(ctx):
    import os
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.images.images import ImageInsert

    img_path = _write_tiny_png()
    try:
        for recording in (False, True):
            for content, expected_paras in (
                ("Caption", ["Start<Frame>Caption"]),
                ("<p>Caption</p>", ["Start<Frame>", "Caption"]),
            ):
                with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
                    doc.setPropertyValue("RecordChanges", recording)
                    text = doc.getText()
                    text.setString("Start")
                    vc = doc.getCurrentController().getViewCursor()
                    vc.gotoEnd(False)
                    tctx = native_writer_tool_context(doc, ctx)
                    img_res = ImageInsert().execute(
                        tctx, path=img_path, target="body", style="Standard", auto_height=True
                    )
                    assert img_res.get("status") == "ok", img_res
                    res = ApplyDocumentContent().execute(tctx, target="selection", content=content)
                    assert res.get("status") == "ok", (recording, content, res)
                    assert _visible_paras(doc) == expected_paras, (recording, content)
                    assert doc.getGraphicObjects().getCount() == 1
    finally:
        os.unlink(img_path)


@native_test
def test_full_document_protected_section_advice_works_uno(ctx):
    from plugin.doc.text_helpers import iter_elements
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.specialized.sections import SectionSetProtection

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        text = doc.getText()
        cur = text.createTextCursor()
        for idx, word in enumerate(("Head", "Middle locked", "Tail")):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, word, False)
        els = list(iter_elements(text.createEnumeration()))
        sec_cur = text.createTextCursorByRange(els[1].getStart())
        sec_cur.gotoRange(els[1].getEnd(), True)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName("Boiler")
        sec.setPropertyValue("IsProtected", True)
        text.insertTextContent(sec_cur, sec, True)

        tctx = native_writer_tool_context(doc, ctx)
        tool = ApplyDocumentContent()

        res_refused = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
        assert res_refused.get("status") == "error", res_refused
        assert res_refused.get("code") == "PROTECTED_SECTION", res_refused
        assert "Boiler" in res_refused.get("message", "")
        assert "nothing was changed" in res_refused.get("message", ""), res_refused
        assert _visible_paras(doc) == ["Head", "Middle locked", "Tail"], _visible_paras(doc)

        # Advice 1: target='search' on outside text succeeds and keeps section protected.
        res_search = tool.execute(tctx, target="search", old_content="Tail", content="TAIL2")
        assert res_search.get("status") == "ok", res_search
        assert _visible_paras(doc) == ["Head", "Middle locked", "TAIL2"], _visible_paras(doc)
        assert doc.getTextSections().getByName("Boiler").getPropertyValue("IsProtected") is True

        # Advice 2: unprotect with section_set_protection, then full_document succeeds.
        res_unprot = SectionSetProtection().execute(tctx, name="Boiler", protected=False)
        assert res_unprot.get("status") == "ok", res_unprot
        res_full = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
        assert res_full.get("status") == "ok", res_full
        assert _visible_paras(doc) == ["Replaced"], _visible_paras(doc)


@native_test
def test_user_recording_with_review_off_reports_tracked_uno(ctx):
    from collections import Counter

    from plugin.framework.config import get_config, save
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer import review_authors

    def _type_author_counts(doc):
        return Counter((r["type"], r["RedlineAuthor"]) for r in list_redlines(doc))

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    save({flag: "off"})
    try:
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            _reset_three_paras(doc)
            doc.setPropertyValue("RecordChanges", True)
            try:
                tctx = native_writer_tool_context(doc, ctx)
                tool = ApplyDocumentContent()
                expected_author = review_authors.office_author(ctx)

                before = _type_author_counts(doc)
                res = tool.execute(tctx, target="search", old_content="Alpha one.", content="Alpha updated.")
                assert res.get("status") == "ok", res
                assert res.get("tracked") is True, res
                assert res.get("pending_review") is True, res
                assert "review_mode" not in res, res

                after = _type_author_counts(doc)
                assert after - before == Counter({("Insert", expected_author): 1, ("Delete", expected_author): 1}), (
                    after - before
                )

                # Writing back the same text leaves no new redline and no pending_review.
                before_noop = after
                res_noop = tool.execute(tctx, target="search", old_content="Outro paragraph.", content="Outro paragraph.")
                assert res_noop.get("status") == "ok", res_noop
                assert "pending_review" not in res_noop, res_noop
                assert "tracked" not in res_noop and "review_mode" not in res_noop, res_noop
                assert _type_author_counts(doc) == before_noop

                reject_all_changes(doc, ctx)
                assert _visible_paras(doc) == [
                    "Intro paragraph here.",
                    "Alpha one. Beta two.",
                    "Outro paragraph.",
                ], _visible_paras(doc)
            finally:
                doc.setPropertyValue("RecordChanges", False)
    finally:
        save({flag: prev})


@native_test
@with_native_doc("writer")
@roundtrip
def test_recorded_whole_block_replace_does_not_claim_formatting_preserved_uno(ctx, doc):
    """A recorded whole-paragraph plain replace over bold and plain runs gives the new text one run's look; say so."""
    from plugin.framework.config import get_config, save
    from plugin.framework.uno_context import enum_has_more

    text = doc.getText()
    text.setString("The Supplier shall deliver the Goods within thirty days.")
    for word in ("Supplier", "Goods"):
        sd = doc.createSearchDescriptor()
        sd.setSearchString(word)
        doc.findFirst(sd).setPropertyValue("CharWeight", 150.0)
    tool_ctx = native_writer_tool_context(doc, ctx)

    prev_thresh = get_config("doc.agent_edit_diff_threshold")
    save({"doc.agent_edit_diff_threshold": 0.0})
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content="The Supplier shall deliver the Goods within thirty days.",
            content=["The Supplier shall deliver the Goods within forty days."],
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_diff_threshold": prev_thresh})
    assert res["status"] == "ok", res
    assert "(formatting preserved)" not in res["message"], res
    assert "gone after Accept" in res["message"], res
    accept_all_changes(doc, ctx)
    enum = body_paragraphs(doc.getText())[0].createEnumeration()
    while enum_has_more(enum):
        portion = enum.nextElement()
        if portion.getPropertyValue("TextPortionType") == "Text" and portion.getString():
            assert portion.getPropertyValue("CharWeight") <= 100, portion.getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_content_recorded_surgical_keeps_other_author_change_uno(ctx, doc):
    """apply_content with RecordChanges on and another author's change in the block edits surgically and keeps Alice's redlines."""
    def seed():
        doc.getText().setString("Alpha beta gamma delta epsilon.")
        with recording_as(doc, ctx, "Alice"):
            sd = doc.createSearchDescriptor()
            sd.setSearchString("beta")
            f = doc.findFirst(sd)
            tc = f.getText().createTextCursorByRange(f)
            tc.setString("")
            f.getText().insertString(tc, "BETA", False)

    with review_mode("off"):
        seed()
        tool_ctx = native_writer_tool_context(doc, ctx)
        with recording_as(doc, ctx, "Bob"):
            res = ApplyDocumentContent().execute(
                tool_ctx,
                target="search",
                old_content="Alpha BETA gamma delta epsilon.",
                content=["Alpha BETA gamma DELTA epsilon."],
            )
        assert res["status"] == "ok", res
        assert "(formatting preserved)" in res["message"], res
        assert "gone after Accept" not in res["message"], res
        pairs = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
        assert ("Insert", "Alice") in pairs and ("Delete", "Alice") in pairs
        assert pairs.count(("Delete", "Bob")) == 1 and pairs.count(("Insert", "Bob")) == 1
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha BETA gamma DELTA epsilon."

        seed()
        with recording_as(doc, ctx, "Bob"):
            res2 = ApplyDocumentContent().execute(
                tool_ctx,
                target="search",
                old_content="Alpha BETA gamma delta epsilon.",
                content=["Alpha BETA gamma DELTA epsilon."],
            )
        assert res2["status"] == "ok", res2
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha beta gamma delta epsilon."


@native_test
@with_native_doc("writer")
@roundtrip
def test_untracked_whole_block_replace_does_not_claim_formatting_preserved_uno(ctx, doc):
    """An untracked whole-block replace over several runs remaps boundaries by position and drops '(formatting preserved)'."""
    from plugin.framework.config import get_config, save
    from plugin.framework.uno_context import enum_has_more

    text = doc.getText()
    text.setString("Within thirty days the Supplier shall deliver the Goods.")
    for word in ("Supplier", "Goods"):
        sd = doc.createSearchDescriptor()
        sd.setSearchString(word)
        doc.findFirst(sd).setPropertyValue("CharWeight", 150.0)
    tool_ctx = native_writer_tool_context(doc, ctx)

    prev_thresh = get_config("doc.agent_edit_diff_threshold")
    save({"doc.agent_edit_diff_threshold": 0.0})
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content="Within thirty days the Supplier shall deliver the Goods.",
            content=["Within forty days the Supplier shall deliver the Goods."],
        )
    finally:
        save({"doc.agent_edit_diff_threshold": prev_thresh})
    assert res["status"] == "ok", res
    assert doc.getText().getString() == "Within forty days the Supplier shall deliver the Goods."
    assert "(formatting preserved)" not in res["message"], res
    assert "gone after Accept" not in res["message"], res
    assert write_report.REMAPPED_WARNING in res["message"], res
    bold_runs = []
    enum = body_paragraphs(doc.getText())[0].createEnumeration()
    while enum_has_more(enum):
        portion = enum.nextElement()
        if portion.getPropertyValue("TextPortionType") == "Text" and portion.getPropertyValue("CharWeight") > 100:
            bold_runs.append(portion.getString())
    assert "Supplier" not in bold_runs, bold_runs


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_content_untracked_whole_paragraph_keeps_links_uno(ctx, doc):
    """Default untracked apply_content over a formatted clause keeps bold, italic and link boundaries."""
    clause = (
        "The Supplier shall deliver the Goods to the Buyer within thirty days of the Order Date, "
        "and the Buyer shall pay the Price as set out in Schedule A within sixty days after delivery."
    )
    new = clause.replace("thirty", "forty")
    reset_body(doc, ctx, clause)
    for word in ("Supplier", "Goods"):
        find_first(doc, word).setPropertyValue("CharWeight", 150.0)
    find_first(doc, "Order Date").setPropertyValue("CharPosture", uno.Enum("com.sun.star.awt.FontSlant", "ITALIC"))
    find_first(doc, "Schedule A").setPropertyValue("HyperLinkURL", "https://example.org/sched-a")

    before = tagged_runs(doc)
    with review_mode("off"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content=clause,
            content=[new],
        )
    assert res["status"] == "ok", res
    assert "(formatting preserved)" in res["message"], res
    assert tagged_runs(doc) == before, tagged_runs(doc)


@native_test
@with_native_doc("writer", reuse=False)
def test_search_edit_skips_table_of_contents_entries_uno(ctx, doc):
    """Renaming a heading by old_content edits the heading, not its TOC entry, which comes first."""
    from plugin.writer.specialized.indexes import IndexesCreate, IndexesListTocEntries

    reset_body(doc, ctx, "Definitions", "Body text.")
    heading = body_paragraphs(doc.getText())[0]
    heading.setPropertyValue("ParaStyleName", "Heading 1")
    tctx = native_writer_tool_context(doc, ctx)
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"

    tool = ApplyDocumentContent()
    # An anchor range inside the TOC is refused, and the advice is about the index, not unprotecting it.
    anchored = tool.execute(
        tctx, target="search", start_anchor="Definitions", end_anchor="Definitions", content="Defined Terms")
    assert anchored.get("code") == "PROTECTED_SECTION", anchored
    assert "section_set_protection" not in anchored["message"], anchored

    res = tool.execute(tctx, target="search", old_content="Definitions", content="Defined Terms")
    assert res["status"] == "ok", res
    assert heading.getString() == "Defined Terms"
    entries = IndexesListTocEntries().execute(tctx, include_links=False)["entries"]
    assert [row["text"].split("\t")[0] for row in entries] == ["Definitions"], entries


@native_test
@with_native_doc("writer", reuse=False)
def test_search_edit_of_index_text_leaves_similar_body_text_uno(ctx, doc):
    """Text that exists only in an index is a miss; the edit does not move to body text of another case."""
    from plugin.writer.specialized.indexes import IndexesCreate
    from tests.writer.doc_builders import reset_body

    sentence = "See the table of contents first."
    reset_body(doc, ctx, "Definitions", sentence)
    heading, body = body_paragraphs(doc.getText())
    heading.setPropertyValue("ParaStyleName", "Heading 1")
    tctx = native_writer_tool_context(doc, ctx)
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"
    title = body_paragraphs(doc.getText())[0].getString()
    assert title == "Table of Contents"

    for extra in ({}, {"all_matches": True}):
        res = ApplyDocumentContent().execute(tctx, target="search", old_content=title, content="Overview", **extra)
        assert res.get("status") == "error" or res.get("replaced_count") == 0, res
        assert "table of contents / index" in res["message"], res
        assert body.getString() == sentence, res


@native_test
def test_search_edit_with_block_old_content_takes_the_whole_paragraph_uno(ctx):
    """``old_content`` copied as ``<p>...</p>`` names a paragraph, not the start of an earlier, longer one."""
    longer = "E-mail: name@example.com"
    for old, kwargs, expected in (
        ("<p>E-mail:</p>", {}, [longer, "Phone:", "E-mail:"]),
        ("<p>E-mail:</p>", {"position": "after"}, [longer, "\tE-mail:", "Phone:", "E-mail:"]),
        # An occurrence, or plain text, still counts every match.
        ("<p>E-mail:</p>", {"occurrence": 0}, ["Phone: name@example.com", "\tE-mail:", "E-mail:"]),
        ("E-mail:", {}, ["Phone: name@example.com", "\tE-mail:", "E-mail:"]),
        # With no whole paragraph to take, the first match is edited as before.
        ("<p>name</p>", {}, ["E-mail: Phone:@example.com", "\tE-mail:", "E-mail:"]),
    ):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            text = doc.getText()
            text.setString("\r".join((longer, "\tE-mail:", "E-mail:")))
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx), target="search", old_content=old, content="<p>Phone:</p>", **kwargs
            )
            assert res["status"] == "ok", (old, kwargs, res)
            assert body_texts(text) == expected, (old, kwargs, body_texts(text))


@native_test
@with_native_doc("writer", reuse=False)
def test_search_edit_with_block_old_content_looks_past_struck_text_uno(ctx, doc):
    """The read leaves struck text out, so a paragraph that shows only the copied words is the one meant."""
    longer = "E-mail: name@example.com"
    text = doc.getText()
    text.setString("\r".join((longer, "E-mail: old", "End")))
    struck = text.createTextCursorByRange(body_paragraphs(text)[1].getEnd())
    struck.goLeft(len(" old"), True)
    doc.setPropertyValue("RecordChanges", True)
    struck.setString("")
    doc.setPropertyValue("RecordChanges", False)
    args = {"target": "search", "old_content": "<p>E-mail:</p>", "content": "Phone:"}
    tctx = native_writer_tool_context(doc, ctx)
    preview = ApplyDocumentContent().execute(tctx, dry_run=True, **args)
    assert preview["selected_occurrence"] == 1, preview
    res = ApplyDocumentContent().execute(tctx, **args)
    assert res["status"] == "ok", res
    assert body_texts(text)[0] == longer, body_texts(text)
    assert body_texts(text)[1].startswith("Phone:"), body_texts(text)


@native_test
@with_native_doc("writer", reuse=False)
def test_search_edit_with_block_old_content_stays_on_a_bookmarked_paragraph_uno(ctx, doc):
    """A bookmark in front of the words does not send the edit to the same words in the footer."""
    text = doc.getText()
    text.setString("\tConfidential\rBody")
    bookmark = doc.createInstance("com.sun.star.text.Bookmark")
    bookmark.setName("Mark")
    text.insertTextContent(text.getStart(), bookmark, False)
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Confidential")
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="<p>Confidential</p>",
        content='<p><a id="Mark"></a>Private</p>',
    )
    assert res["status"] == "ok", res
    assert footer.getString() == "Confidential"
    assert body_texts(text) == ["Private", "Body"], body_texts(text)


@native_test
@with_native_doc("writer", reuse=False)
def test_search_edit_with_block_keeps_a_bookmark_in_the_edge_space_uno(ctx, doc):
    """A bookmark after the words, in white space the edit could take along, stays in the document."""
    text = doc.getText()
    text.setString("Hello  \rBody")
    at = text.createTextCursorByRange(text.getStart())
    at.goRight(len("Hello "), False)
    bookmark = doc.createInstance("com.sun.star.text.Bookmark")
    bookmark.setName("Mark")
    text.insertTextContent(at, bookmark, False)
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="search", old_content="<p>Hello</p>", content="<p>Bye</p>"
    )
    assert res["status"] == "ok", res
    assert "Bye" in body_texts(text)[0], body_texts(text)
    assert doc.getBookmarks().hasByName("Mark"), body_texts(text)


@native_test
def test_search_edit_refuses_protected_and_linked_sections_uno(ctx):
    """A match inside a protected or file-linked section is refused and the text stays."""
    import os
    import shutil
    import tempfile

    tmpdir = tempfile.mkdtemp(prefix="wa-linked-section-")
    try:
        _check_section_refusals(ctx, uno.systemPathToFileUrl(os.path.join(tmpdir, "source.odt")))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _check_section_refusals(ctx, source_url):
    from plugin.framework.uno_context import create_property_value
    from plugin.tests.testing_utils import TestingFactory

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as source:
        source.getText().setString("Linked source text.")
        source.storeToURL(source_url, (create_property_value("FilterName", "writer8"),))

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        reset_body(doc, ctx, "Open text.", "Locked text.", "Link holder.", "Tail.")
        text = doc.getText()
        paras = body_paragraphs(text)
        sections = {}
        for name, para in (("Locked", paras[1]), ("Linked", paras[2])):
            section = doc.createInstance("com.sun.star.text.TextSection")
            cur = text.createTextCursorByRange(para.getStart())
            cur.gotoEndOfParagraph(True)
            text.insertTextContent(cur, section, True)
            section.setName(name)
            sections[name] = section
        sections["Locked"].setPropertyValue("IsProtected", True)
        link = uno.createUnoStruct("com.sun.star.text.SectionFileLink")
        link.FileURL = source_url
        link.FilterName = "writer8"
        sections["Linked"].setPropertyValue("FileLink", link)
        assert "Linked source text." in text.getString()

        tctx = native_writer_tool_context(doc, ctx)
        tool = ApplyDocumentContent()
        before = text.getString()
        for needle, code in (("Locked text", "PROTECTED_SECTION"), ("Linked source", "LINKED_SECTION")):
            res = tool.execute(tctx, target="search", old_content=needle, content="Changed")
            assert res.get("code") == code, res
            preview = tool.execute(tctx, target="search", old_content=needle, content="Changed", dry_run=True)
            assert [row.get("edit_refused") for row in preview["replaceable"]] == [code], preview
        assert text.getString() == before
        assert tool.execute(tctx, target="search", old_content="Open text", content="Free text")["status"] == "ok"

        # all_matches edits the open match and skips the two locked ones, as it skips crossing matches.
        many = tool.execute(tctx, target="search", old_content="text.", content="words.", all_matches=True)
        assert many["status"] == "ok" and many["replaced_count"] == 1, many
        assert "Locked" in many["message"] and "Linked" in many["message"], many["message"]
        assert [p.getString() for p in body_paragraphs(text)][:3] == ["Free words.", "Locked text.", "Linked source text."]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_refuses_over_foreign_format_change_uno(ctx, doc):
    """A recorded replace over another author's pending bold would delete that Format redline,
    so the bold could no longer be rejected; the edit is refused and the redline stays."""
    reset_body(doc, ctx, "Alpha one.", "Beta two plain text.")
    with recording_as(doc, ctx, "Alice"):
        find_first(doc, "plain").setPropertyValue("CharWeight", 150.0)
    before = list_redlines(doc)
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="search", old_content="two plain text", content="two simple text"
        )
    assert res.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res
    assert list_redlines(doc) == before
    assert body_texts(doc.getText()) == ["Alpha one.", "Beta two plain text."]


@native_test
@with_native_doc("writer", reuse=False)
def test_unrecorded_replace_refuses_over_foreign_format_change_uno(ctx, doc):
    """With Track Changes off, replacing over another author's pending Format redline is refused (and skipped by all_matches), including value-cell resets."""
    reset_body(doc, ctx, "Beta two plain text.", "Gamma two plain text.")
    with recording_as(doc, ctx, "Alice"):
        find_first(doc, "plain").setPropertyValue("CharWeight", 150.0)
    before = list_redlines(doc)
    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        dry = ApplyDocumentContent().execute(
            tctx, target="search", old_content="two plain text", content="two simple text", dry_run=True, occurrence=0
        )
        assert dry["status"] == "ok", dry
        assert dry["replaceable"][0].get("edit_refused") == "MATCH_CROSSES_FORMAT_CHANGE", dry
        assert dry["selected_match"].get("edit_refused") == "MATCH_CROSSES_FORMAT_CHANGE", dry
        assert "edit_refused" not in dry["replaceable"][1], dry

        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="two plain text", content="two simple text"
        )
        assert res.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res
        assert list_redlines(doc) == before
        assert body_texts(doc.getText()) == ["Beta two plain text.", "Gamma two plain text."]

        many = ApplyDocumentContent().execute(
            tctx, target="search", old_content="two plain text", content="two simple text", all_matches=True
        )
        assert many["status"] == "ok", many
        assert many["replaced_count"] == 1, many
        assert "formatting change" in many["message"], many
        assert body_texts(doc.getText()) == ["Beta two plain text.", "Gamma two simple text."]

    # Reject All still undoes Alice's pending bold.
    reject_all_changes(doc, ctx)
    assert find_first(doc, "plain").getPropertyValue("CharWeight") == 100.0

    # Whole-cell value/formula reset also refuses another author's Format redline elsewhere in the cell.
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    doc.getText().insertTextContent(doc.getText().getEnd(), tbl, False)
    cell = tbl.getCellByName("A1")
    cell.setValue(1234.0)
    assert cell.getString() == "1234"
    cur = cell.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(2, True)
    with recording_as(doc, ctx, "Alice"):
        cur.setPropertyValue("CharWeight", 150.0)
    cell_redlines = list_redlines(doc)
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        val_res = ApplyDocumentContent().execute_safe(
            tctx, target="search", old_content="34", content="99"
        )
    assert val_res["status"] == "error", val_res
    assert val_res.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", val_res
    assert "rewrites the whole cell" in val_res["message"], val_res
    assert "edit text outside" not in val_res["message"], val_res
    assert cell.getString() == "1234"
    assert list_redlines(doc) == cell_redlines
    reject_all_changes(doc, ctx)
    after_cur = cell.createTextCursor()
    after_cur.gotoStart(False)
    after_cur.goRight(2, True)
    assert after_cur.getPropertyValue("CharWeight") == 100.0


@native_test
@with_native_doc("writer", reuse=False)
def test_dry_run_selected_match_past_preview_refuses_foreign_format_change_uno(ctx, doc):
    """A selected occurrence beyond the previewed rows still reports another author's pending Format change."""
    reset_body(doc, ctx, *(["Beta two plain text."] * 20 + ["Gamma two plain text."]))
    with recording_as(doc, ctx, "Alice"):
        find_first(doc, "Gamma two plain text").setPropertyValue("CharWeight", 150.0)
    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        dry = ApplyDocumentContent().execute(
            tctx, target="search", old_content="two plain text", content="two simple text", dry_run=True, occurrence=20
        )
    assert dry["status"] == "ok", dry
    assert len(dry["replaceable"]) == 20, dry
    assert all("edit_refused" not in row for row in dry["replaceable"]), dry["replaceable"]
    assert dry["selected_match"].get("edit_refused") == "MATCH_CROSSES_FORMAT_CHANGE", dry["selected_match"]


@native_test
@with_native_doc("writer", reuse=False)
def test_dry_run_reports_the_lock_the_edit_refuses_with_uno(ctx, doc):
    """A protected match that also holds another author's Format change previews the code the edit returns."""
    reset_body(doc, ctx, "Alpha one.", "Beta two plain text.")
    with recording_as(doc, ctx, "Alice"):
        find_first(doc, "plain").setPropertyValue("CharWeight", 150.0)
    text = doc.getText()
    section = doc.createInstance("com.sun.star.text.TextSection")
    cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
    cur.gotoEndOfParagraph(True)
    text.insertTextContent(cur, section, True)
    section.setPropertyValue("IsProtected", True)
    args = {"target": "search", "old_content": "two plain text", "content": "two simple text"}
    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("off"):
        for recording in (False, True):
            doc.setPropertyValue("RecordChanges", recording)
            res = ApplyDocumentContent().execute(tctx, **args)
            dry = ApplyDocumentContent().execute(tctx, dry_run=True, **args)
            assert res.get("code") == "PROTECTED_SECTION", (recording, res)
            assert dry["replaceable"][0].get("edit_refused") == res["code"], (recording, dry)
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_over_own_format_change_flags_style_unreviewed_uno(ctx, doc):
    """Over the agent's own pending Format redline the replace goes ahead and says Reject All keeps the formatting."""
    reset_body(doc, ctx, "Alpha one.", "Beta two plain text.")
    with recording_as(doc, ctx, review_authors.INSERT_AUTHOR):
        find_first(doc, "plain").setPropertyValue("CharWeight", 150.0)
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="search", old_content="two plain text", content="two simple text"
        )
    assert res.get("status") == "ok", res
    assert res.get("style_unreviewed") is True, res
    assert res.get("warnings"), res


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_recorded_full_document_refuses_over_foreign_format_change_uno(ctx, doc):
    """Recorded full_document replace refuses over another author's Format redline; after Reject All, Track Changes off proceeds."""
    reset_body(doc, ctx, "Alpha one.", "Beta two plain text.")
    with recording_as(doc, ctx, "Alice"):
        find_first(doc, "plain").setPropertyValue("CharWeight", 150.0)
    before = list_redlines(doc)
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="full_document", content="<p>Replaced all.</p>"
        )
    assert res.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res
    assert list_redlines(doc) == before
    assert body_texts(doc.getText()) == ["Alpha one.", "Beta two plain text."]

    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        res_off = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="full_document", content="<p>Replaced all.</p>"
        )
    assert res_off.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res_off
    assert list_redlines(doc) == before
    assert body_texts(doc.getText()) == ["Alpha one.", "Beta two plain text."]

    reject_all_changes(doc, ctx)
    assert find_first(doc, "plain").getPropertyValue("CharWeight") == 100.0

    with review_mode("off"):
        plain_res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="full_document", content="<p>Replaced all.</p>"
        )
    assert plain_res.get("status") == "ok", plain_res
    assert body_texts(doc.getText()) == ["Replaced all."]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_full_document_refuses_over_foreign_format_in_leading_table_uno(ctx, doc):
    """Recorded full_document replace checks leading-table cells for foreign Format redlines."""
    text = doc.getText()
    text.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    text.insertTextContent(text.getStart(), table, False)
    table.getCellByName("A1").setString("Lead cell plain")
    table.getCellByName("B1").setString("Other")
    with recording_as(doc, ctx, "Alice"):
        cell_cursor = table.getCellByName("A1").createTextCursor()
        cell_cursor.gotoStart(False)
        cell_cursor.gotoEnd(True)
        cell_cursor.setPropertyValue("CharWeight", 150.0)
    before = list_redlines(doc)
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="full_document", content="<p>Replaced all.</p>"
        )
    assert res.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res
    assert list_redlines(doc) == before


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_recorded_selection_replace_refuses_over_foreign_format_change_uno(ctx, doc):
    """Recorded non-collapsed selection replace refuses over another author's pending Format redline."""
    reset_body(doc, ctx, "Alpha one.", "Beta two plain text.")
    with recording_as(doc, ctx, "Alice"):
        find_first(doc, "plain").setPropertyValue("CharWeight", 150.0)
    before = list_redlines(doc)
    doc.getCurrentController().select(find_first(doc, "two plain text"))
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="selection", content="two simple text"
        )
    assert res.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res
    assert list_redlines(doc) == before
    assert body_texts(doc.getText()) == ["Alpha one.", "Beta two plain text."]
    reject_all_changes(doc, ctx)
    assert find_first(doc, "plain").getPropertyValue("CharWeight") == 100.0


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_full_document_over_own_format_change_flags_style_unreviewed_uno(ctx, doc):
    """Recorded full_document replace over the agent's own Format redline warns that Reject All keeps it."""
    reset_body(doc, ctx, "Alpha one.", "Beta two plain text.")
    with recording_as(doc, ctx, review_authors.INSERT_AUTHOR):
        find_first(doc, "plain").setPropertyValue("CharWeight", 150.0)
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="full_document", content="<p>Replaced all.</p>"
        )
    assert res.get("status") == "ok", res
    assert res.get("style_unreviewed") is True, res
    assert res.get("warnings"), res


@native_test
@with_native_doc("writer", reuse=False)
def test_text_edit_that_accepts_paragraph_style_change_flags_style_unreviewed_uno(ctx, doc):
    """A recorded word edit in a paragraph with a pending style change makes LibreOffice accept
    that change (tdf#119019), so Reject All keeps the new style; the result says so."""
    reset_body(doc, ctx, "Alpha one.", "Beta two plain text.")
    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("record"):
        styled = ApplyStyle().execute(tctx, style="Heading 1", target="search", old_content="Beta two")
        assert styled.get("status") == "ok", styled
        assert "ParagraphFormat" in list_redline_types(doc)
        res = ApplyDocumentContent().execute(tctx, target="search", old_content="two", content="2")
    assert res.get("status") == "ok", res
    assert res.get("style_unreviewed") is True, res
    assert res.get("warnings"), res


@native_test
@with_native_doc("writer", reuse=False)
def test_all_matches_skips_match_over_foreign_format_change_across_texts_uno(ctx, doc):
    """all_matches where only the frame match lies under Alice's pending bold: that match is
    skipped and her Format redline kept, while the body matches are still replaced."""
    reset_body(doc, ctx, "Alpha Vendor.", "Beta Vendor.")
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    doc.getText().insertTextContent(doc.getText().getEnd(), frame, False)
    frame_text = frame.getText()
    frame_text.setString("Gamma Vendor.")
    with recording_as(doc, ctx, "Alice"):
        bold = frame_text.createTextCursor()
        bold.gotoEnd(True)
        bold.setPropertyValue("CharWeight", 150.0)
    alice = [r for r in list_redlines(doc) if r["RedlineAuthor"] == "Alice"]
    assert alice, list_redlines(doc)
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="search", old_content="Vendor", content="Supplier", all_matches=True
        )
    assert res.get("status") == "ok", res
    assert [r for r in list_redlines(doc) if r["RedlineAuthor"] == "Alice"] == alice
    assert frame_text.getString() == "Gamma Vendor."
    assert all("Supplier" in t for t in body_texts(doc.getText())), body_texts(doc.getText())


@native_test
@with_native_doc("writer", reuse=False)
def test_accepted_one_of_two_same_signature_paragraph_style_changes_is_flagged_uno(ctx, doc):
    """Two paragraphs restyled in one go carry ParagraphFormat redlines with the same author and
    date; a word edit in one makes LibreOffice accept that one, and the result still says so."""
    reset_body(doc, ctx, "Alpha one.", "Beta two plain text.", "Gamma three end.")
    stamp = uno.createUnoStruct("com.sun.star.util.DateTime")
    stamp.Year, stamp.Month, stamp.Day, stamp.Hours = 2026, 11, 27, 10
    props = (
        uno.createUnoStruct("com.sun.star.beans.PropertyValue", "RedlineAuthor", 0, "Counsel", 0),
        uno.createUnoStruct("com.sun.star.beans.PropertyValue", "RedlineDateTime", 0, stamp, 0),
    )
    doc.setPropertyValue("RecordChanges", True)
    try:
        for needle in ("Beta two plain text.", "Gamma three end."):
            found = find_first(doc, needle)
            found.getText().createTextCursorByRange(found).makeRedline("ParagraphFormat", props)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert list_redline_types(doc).count("ParagraphFormat") == 2
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="search", old_content="two", content="2"
        )
    assert res.get("status") == "ok", res
    assert list_redline_types(doc).count("ParagraphFormat") == 1
    assert res.get("style_unreviewed") is True, res


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_apply_content_regex_refuses_crossing_deletion_unless_recorded_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.writer import review_authors

    prev_mode = get_config("doc.agent_edit_review_mode")
    prev_author = review_authors.begin(ctx)
    save({"doc.agent_edit_review_mode": "off"})
    try:
        review_authors.set_office_author(ctx, "Alice")
        text = doc.getText()
        text.setString("Intro keeps DELINLINE word here.\nSecond keeps clean word here.")
        strike_substring(doc, text, "DELINLINE ")

        tctx = native_writer_tool_context(doc, ctx)
        tool = ApplyDocumentContent()

        res = tool.execute(tctx, target="search", old_content="keeps.*word", regex=True, content="REPLACED")
        assert res.get("status") == "error", res
        assert res.get("code") == "MATCH_CROSSES_DELETION", res
        assert "DELINLINE " in text.getString()
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Delete", "Alice")]

        dry = tool.execute(
            tctx, target="search", old_content="keeps.*word", regex=True, content="REPLACED", dry_run=True
        )
        assert dry.get("status") == "ok", dry
        assert dry["replaceable"][0].get("edit_refused") == "MATCH_CROSSES_DELETION", dry

        all_res = tool.execute(
            tctx, target="search", old_content="keeps.*word", regex=True, all_matches=True, content="REPLACED"
        )
        assert all_res.get("status") == "ok", all_res
        assert all_res.get("replaced_count") == 1, all_res
        assert "pending tracked deletion" in all_res.get("message", ""), all_res
        assert "Second REPLACED here." in text.getString()
        assert "Intro keeps DELINLINE word here." in text.getString()

        doc.setPropertyValue("RecordChanges", True)
        try:
            rec = tool.execute(tctx, target="search", old_content="keeps.*word", regex=True, content="REPLACED")
            assert rec.get("status") == "ok", rec
        finally:
            doc.setPropertyValue("RecordChanges", False)

        reject_all_changes(doc, ctx)
        assert _visible_paras(doc)[0].startswith("Intro keeps DELINLINE word here."), _visible_paras(doc)
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prev_author)
        save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_apply_content_selection_refuses_crossing_deletion_unless_recorded_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.writer import review_authors

    prev_mode = get_config("doc.agent_edit_review_mode")
    prev_author = review_authors.begin(ctx)
    save({"doc.agent_edit_review_mode": "off"})
    try:
        review_authors.set_office_author(ctx, "Alice")
        text = doc.getText()
        text.setString("Intro keeps DELINLINE word here.")
        strike_substring(doc, text, "DELINLINE ")

        def _select_span(needle: str) -> None:
            raw = text.getString()
            idx = raw.index(needle)
            cur = text.createTextCursor()
            cur.gotoStart(False)
            cur.goRight(idx, False)
            cur.goRight(len(needle), True)
            doc.getCurrentController().select(cur)

        _select_span("keeps DELINLINE word")
        tctx = native_writer_tool_context(doc, ctx)
        tool = ApplyDocumentContent()

        res = tool.execute(tctx, target="selection", content="REPLACED")
        assert res.get("status") == "error", res
        assert res.get("code") == "MATCH_CROSSES_DELETION", res
        assert text.getString() == "Intro keeps DELINLINE word here."
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Delete", "Alice")]

        # Collapsed caret inside the same paragraph still inserts.
        caret = text.createTextCursor()
        caret.gotoStart(False)
        doc.getCurrentController().select(caret)
        caret_res = tool.execute(tctx, target="selection", content="Lead ")
        assert caret_res.get("status") == "ok", caret_res
        assert text.getString().startswith("Lead Intro "), text.getString()

        _select_span("keeps DELINLINE word")
        doc.setPropertyValue("RecordChanges", True)
        try:
            rec = tool.execute(tctx, target="selection", content="REPLACED")
            assert rec.get("status") == "ok", rec
        finally:
            doc.setPropertyValue("RecordChanges", False)

        reject_all_changes(doc, ctx)
        assert text.getString() == "Lead Intro keeps DELINLINE word here.", text.getString()
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prev_author)
        save({"doc.agent_edit_review_mode": prev_mode})


def _insert_section_between(doc, head: str, sec_name: str, sec_text: str, tail: str, *, protected: bool = True):
    from plugin.doc.text_helpers import iter_elements

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    words = [head, sec_text, tail] if tail else [head, sec_text]
    for idx, word in enumerate(words):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, word, False)
    els = list(iter_elements(text.createEnumeration()))
    sec_cur = text.createTextCursorByRange(els[1].getStart())
    sec_cur.gotoRange(els[1].getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName(sec_name)
    text.insertTextContent(sec_cur, sec, True)
    if protected:
        sec.setPropertyValue("IsProtected", True)
    return sec


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_selection_edit_refuses_protected_section_uno(ctx, doc):
    sec = _insert_section_between(doc, "Head", "SelSec", "Locked body", "Tail")
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    try:
        # Pinned selection inside the protected section is refused.
        inside = sec.getAnchor().getStart()
        doc.getCurrentController().select(inside)
        res_in = tool.execute(tctx, target="selection", content="NEWSEL")
        assert res_in.get("code") == "PROTECTED_SECTION", res_in
        assert body_texts(text) == ["Head", "Locked body", "Tail"]

        # Select-All spanning the protected section is refused and keeps protection intact.
        whole = text.createTextCursor()
        whole.gotoStart(False)
        whole.gotoEnd(True)
        doc.getCurrentController().select(whole)
        res_all = tool.execute(tctx, target="selection", content="REPLACED")
        assert res_all.get("code") == "PROTECTED_SECTION", res_all
        assert sec.getPropertyValue("IsProtected") is True
        assert body_texts(text) == ["Head", "Locked body", "Tail"]

        # Unprotecting lets the same selection edit succeed.
        sec.setPropertyValue("IsProtected", False)
        res_ok = tool.execute(tctx, target="selection", content="REPLACED")
        assert res_ok.get("status") == "ok", res_ok
        assert body_texts(text) == ["REPLACED"]
    finally:
        sec.setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_object_selected_in_protected_section_refuses_uno(ctx, doc):
    sec = _insert_section_between(doc, "Head", "ObjSec", "In section ", "Tail", protected=False)
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("AnchorType", AS_CHARACTER)
    pic.setPropertyValue("Width", 500)
    pic.setPropertyValue("Height", 500)
    sec.getAnchor().getText().insertTextContent(sec.getAnchor().getEnd(), pic, False)
    sec.setPropertyValue("IsProtected", True)
    try:
        doc.getCurrentController().select(pic)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="selection", content="AFTER_PIC"
        )
        assert res.get("code") == "PROTECTED_SECTION", res
        assert "AFTER_PIC" not in doc.getText().getString()
    finally:
        sec.setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_insert_at_end_and_beginning_land_outside_protected_section_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements
    from plugin.writer.edit_locks import sections_at

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    # A trailing protected section gets the text after it.
    tail_sec = _insert_section_between(doc, "Lead", "TailSec", "Tail locked", "")
    try:
        res_end = tool.execute(tctx, target="end", content="Appended")
        assert res_end.get("status") == "ok", res_end
        assert body_texts(text) == ["Lead", "Tail locked", "Appended"]
        assert sections_at(list(iter_elements(text.createEnumeration()))[-1]) == []
    finally:
        tail_sec.setPropertyValue("IsProtected", False)

    # A leading protected section gets the text before it.
    reset_body(doc, ctx, "")
    cur = text.createTextCursor()
    text.insertString(cur, "Head locked", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Tail", False)
    els = list(iter_elements(text.createEnumeration()))
    sec_cur = text.createTextCursorByRange(els[0].getStart())
    sec_cur.gotoRange(els[0].getEnd(), True)
    head_sec = doc.createInstance("com.sun.star.text.TextSection")
    head_sec.setName("HeadSec")
    text.insertTextContent(sec_cur, head_sec, True)
    head_sec.setPropertyValue("IsProtected", True)
    try:
        res_beg = tool.execute(tctx, target="beginning", content="Prepended")
        assert res_beg.get("status") == "ok", res_beg
        assert body_texts(text) == ["Prepended", "Head locked", "Tail"]
        assert sections_at(next(iter_elements(text.createEnumeration()))) == []
    finally:
        head_sec.setPropertyValue("IsProtected", False)

    # Without a protected section, both edges accept inserts.
    reset_body(doc, ctx, "Plain")
    assert tool.execute(tctx, target="end", content="Appended").get("status") == "ok"
    assert tool.execute(tctx, target="beginning", content="Prepended").get("status") == "ok"


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_anchors_enclosing_protected_section_refuse_uno(ctx, doc):
    sec = _insert_section_between(doc, "START_ANCHOR", "SpanSec", "Protected middle", "END_ANCHOR")
    try:
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            start_anchor="START_ANCHOR",
            end_anchor="END_ANCHOR",
            content="WIPED",
        )
        assert res.get("code") == "PROTECTED_SECTION", res
        assert body_texts(doc.getText()) == ["START_ANCHOR", "Protected middle", "END_ANCHOR"]
    finally:
        sec.setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_refuses_protected_table_cell_uno(ctx, doc):
    text = doc.getText()
    text.setString("Intro\n")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    tbl.setName("Fees")
    text.insertTextContent(text.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("Locked fee")
    tbl.getCellByName("B1").setString("100")
    tbl.getCellByName("A1").setPropertyValue("IsProtected", True)
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    for recording in (False, True):
        doc.setPropertyValue("RecordChanges", recording)
        try:
            res = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
            assert res.get("code") == "CELLS_PROTECTED", (recording, res)
            assert doc.getTextTables().hasByName("Fees")
            assert doc.getRedlines().getCount() == 0
        finally:
            doc.setPropertyValue("RecordChanges", False)

    tbl.getCellByName("A1").setPropertyValue("IsProtected", False)
    ok = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert ok.get("status") == "ok", ok
    assert doc.getTextTables().getCount() == 0

    # Leading table (delete_leading_tables path) with a protected cell is also refused in both modes.
    reset_body(doc, ctx, "")
    lead_tbl = doc.createInstance("com.sun.star.text.TextTable")
    lead_tbl.initialize(1, 2)
    lead_tbl.setName("LeadFees")
    text.insertTextContent(text.getStart(), lead_tbl, False)
    lead_tbl.getCellByName("A1").setString("Locked fee")
    lead_tbl.getCellByName("A1").setPropertyValue("IsProtected", True)
    try:
        for recording in (False, True):
            doc.setPropertyValue("RecordChanges", recording)
            try:
                res = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
                assert res.get("code") == "CELLS_PROTECTED", (recording, res)
                assert doc.getTextTables().hasByName("LeadFees")
                assert doc.getRedlines().getCount() == 0
            finally:
                doc.setPropertyValue("RecordChanges", False)
    finally:
        lead_tbl.getCellByName("A1").setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_apply_content_refuses_while_undo_locked_uno(ctx, doc):
    from plugin.doc.compound_undo import undo_unavailable_message
    from plugin.framework.config import get_config, save

    prev_mode = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        text = doc.getText()
        text.setString("First clause.")
        um = doc.getUndoManager()
        um.enterUndoContext("User edit")
        text.insertString(text.getEnd(), " Second clause.", False)
        um.leaveUndoContext()

        snap_text = text.getString()
        snap_titles = tuple(um.getAllUndoActionTitles() or ())
        tctx = native_writer_tool_context(doc, ctx)
        tool = ApplyDocumentContent()
        search_msg = undo_unavailable_message("this content edit")
        insert_msg = undo_unavailable_message("this edit")

        um.lock()
        try:
            plain_res = tool.execute(tctx, target="search", old_content="Second", content="Updated")
            html_res = tool.execute(tctx, target="search", old_content="Second", content="<b>Updated</b>")
            insert_res = tool.execute(tctx, target="end", content="<p>Tail</p>")
        finally:
            um.unlock()

        for res in (plain_res, html_res):
            assert res.get("status") == "error", res
            assert res.get("code") == "UNDO_UNAVAILABLE", res
            assert res.get("message") == search_msg, res
        assert insert_res.get("status") == "error", insert_res
        assert insert_res.get("code") == "UNDO_UNAVAILABLE", insert_res
        assert insert_res.get("message") == insert_msg, insert_res
        assert text.getString() == snap_text
        assert tuple(um.getAllUndoActionTitles() or ()) == snap_titles

        # Unlocked: plain search replace succeeds and is undoable in one step.
        ok_res = tool.execute(tctx, target="search", old_content="Second", content="Updated")
        assert ok_res.get("status") == "ok", ok_res
        assert text.getString() == "First clause. Updated clause."
        um.undo()
        assert text.getString() == snap_text
    finally:
        save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_insert_at_end_is_one_undo_step_uno(ctx, doc):
    """An end insert is one undo entry titled "WriterAgent edit", and Undo removes the whole insert."""
    from plugin.doc.compound_undo import AGENT_EDIT_UNDO_TITLE

    tctx = native_writer_tool_context(doc, ctx)
    for mode in ("off", "record"):
        with review_mode(mode):
            reset_body(doc, ctx, "Original body.")
            original = doc.getText().getString()
            um = doc.getUndoManager()
            um.clear()
            res = ApplyDocumentContent().execute(tctx, target="end", content="<p>Tail.</p>")
            assert res.get("status") == "ok", (mode, res)
            titles = tuple(um.getAllUndoActionTitles() or ())
            assert titles == (AGENT_EDIT_UNDO_TITLE,), (mode, titles)
            um.undo()
            assert doc.getText().getString() == original, mode
            assert list_redlines(doc) == [], mode


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_unrecorded_replace_refuses_other_authors_insertion_uno(ctx, doc):
    """With Track Changes off, replacing another author's pending insertion is refused (search, anchors, dry_run, all_matches), while WriterAgent's own insertion and recorded edits work."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    def _insert_after(needle: str, inserted: str, author: str) -> None:
        anchor = find_first(doc, needle)
        cur = doc.getText().createTextCursorByRange(anchor.getEnd())
        with recording_as(doc, ctx, author=author):
            doc.getText().insertString(cur, inserted, False)

    with review_mode("off"):
        reset_body(doc, ctx, "Alpha beta gamma")
        _insert_after("Alpha ", "NEW ", "Alice")
        redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
        assert redlines_before == [("Insert", "Alice")], redlines_before

        # (a) Search replace over Alice's insertion is refused.
        res_search = tool.execute(tctx, target="search", old_content="NEW", content="OLD")
        assert res_search.get("status") == "error", res_search
        assert res_search.get("code") == "MATCH_IN_PENDING_INSERTION", res_search
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        # (b) Anchor replace over Alice's insertion is refused.
        res_anchor = tool.execute(
            tctx,
            target="search",
            start_anchor="NEW",
            end_anchor="beta",
            content="X",
        )
        assert res_anchor.get("status") == "error", res_anchor
        assert res_anchor.get("code") == "MATCH_IN_PENDING_INSERTION", res_anchor
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        # (c) Dry run tags the match with edit_refused.
        dry = tool.execute(tctx, target="search", old_content="NEW", content="OLD", dry_run=True)
        assert dry.get("status") == "ok", dry
        assert dry["replaceable"][0].get("edit_refused") == "MATCH_IN_PENDING_INSERTION", dry

        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha beta gamma"

        # (d) all_matches skips Alice's insertion, edits the plain match, and counts the skip.
        reset_body(doc, ctx, "fee ")
        _insert_after("fee ", "fee ", "Alice")
        res_all = tool.execute(
            tctx, target="search", old_content="fee", content="cost", all_matches=True
        )
        assert res_all.get("status") == "ok", res_all
        assert res_all.get("replaced_count") == 1, res_all
        assert "1 more match(es) are part of another author's pending tracked insertion" in res_all.get("message", ""), res_all
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "cost ", repr(doc.getText().getString())

        # (e) WriterAgent's own pending insertion stays editable with Track Changes off.
        reset_body(doc, ctx, "Alpha beta gamma")
        _insert_after("Alpha ", "NEW ", review_authors.INSERT_AUTHOR)
        res_own = tool.execute(tctx, target="search", old_content="NEW", content="OWN")
        assert res_own.get("status") == "ok", res_own

        # (f) With Track Changes on, Alice's insertion can be replaced and Reject All restores the base text.
        reset_body(doc, ctx, "Alpha beta gamma")
        _insert_after("Alpha ", "NEW ", "Alice")
        doc.setPropertyValue("RecordChanges", True)
        try:
            res_rec = tool.execute(tctx, target="search", old_content="NEW", content="OLD")
            assert res_rec.get("status") == "ok", res_rec
        finally:
            doc.setPropertyValue("RecordChanges", False)
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha beta gamma", repr(doc.getText().getString())


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_apply_content_selection_refuses_other_authors_insertion_unless_recorded_uno(ctx, doc):
    """Non-collapsed selection replace refuses another author's pending insertion with Track Changes off, and succeeds while recording."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    def _setup_selection():
        reset_body(doc, ctx, "Intro text here.")
        anchor = find_first(doc, "Intro ")
        cur = doc.getText().createTextCursorByRange(anchor.getEnd())
        with recording_as(doc, ctx, author="Alice"):
            doc.getText().insertString(cur, "ALICEINS ", False)
        sel = find_first(doc, "ALICE")
        doc.getCurrentController().select(sel)

    with review_mode("off"):
        _setup_selection()
        redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
        assert redlines_before == [("Insert", "Alice")], redlines_before

        res = tool.execute(tctx, target="selection", content="BOB")
        assert res.get("status") == "error", res
        assert res.get("code") == "MATCH_IN_PENDING_INSERTION", res
        assert doc.getText().getString() == "Intro ALICEINS text here."
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Intro text here."

        _setup_selection()
        doc.setPropertyValue("RecordChanges", True)
        try:
            res_rec = tool.execute(tctx, target="selection", content="BOB")
            assert res_rec.get("status") == "ok", res_rec
        finally:
            doc.setPropertyValue("RecordChanges", False)
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Intro text here."


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_write_back_keeps_heading_numbers_and_blank_lines_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.uno_context import supports_service
    from plugin.writer.get_document_content import GetDocumentContent
    from tests.writer.chapter_numbering_fixtures import (
        enable_chapter_numbering,
        insert_chapter_heading_fixture,
    )

    def _seed() -> None:
        _clear_body(doc)
        insert_chapter_heading_fixture(doc)
        enable_chapter_numbering(doc, suffix=".")
        text = doc.getText()
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        text.insertControlCharacter(cur, 0, False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Keep\xa0nbsp here", False)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 2)
        text.insertTextContent(text.getEnd(), tbl, False)
        tbl.getCellByName("A1").setString("CellA")
        tbl.getCellByName("B1").setString("")

    def _para_snapshot() -> list[tuple[str, str, str]]:
        return [
            (
                el.getPropertyValue("ParaStyleName"),
                el.getPropertyValue("ListLabelString"),
                el.getString(),
            )
            for el in iter_elements(doc.getText().createEnumeration())
            if not supports_service(el, "com.sun.star.text.TextTable")
        ]

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()

    for record in (False, True):
        _seed()
        snap_before = _para_snapshot()
        got = get_tool.execute(tctx, scope="full")
        assert got.get("status") == "ok", got

        doc.setPropertyValue("RecordChanges", record)
        try:
            res = apply_tool.execute(tctx, target="full_document", content=got["content"])
            assert res.get("status") == "ok", res
            warnings = res.get("warnings") or []
            assert not any(w.get("code") == "NUMBERING_LOST" for w in warnings), warnings
            heading_texts = [h["text"] for h in (res.get("headings") or [])]
            assert "Chapter One" in heading_texts, res
            assert not any(h.startswith("1.") for h in heading_texts), res
            if record:
                from plugin.framework.uno_context import execute_dispatch
                execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        finally:
            doc.setPropertyValue("RecordChanges", False)

        assert _para_snapshot() == snap_before
        assert any(s == "" for _, _, s in snap_before)
        assert any(s == "Keep\xa0nbsp here" for _, _, s in snap_before)
        tables = doc.getTextTables()
        assert tables.getCount() == 1
        tbl = tables.getByIndex(0)
        assert tbl.getCellByName("A1").getString() == "CellA"
        assert tbl.getCellByName("B1").getString() == ""
        assert doc.getBookmarks().getElementNames() == ()


@native_test
def test_full_document_warns_when_clause_numbers_are_lost_uno(ctx):
    import tempfile
    from pathlib import Path
    import uno
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.uno_context import supports_service
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.tests.testing_utils import TestingFactory
    from tests.writer.corpus_fixture import para, run, write_docx

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "clauses.docx"
        write_docx(
            path,
            para(run("Intro."))
            + para(run("Definitions"), "Heading1")
            + para(run("First clause."), "Clause")
            + para(run("Second clause."), "Clause"),
        )
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as loaded:
            tctx = native_writer_tool_context(loaded, ctx)
            got = GetDocumentContent().execute(tctx, scope="full")
            assert got.get("status") == "ok", got
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=got["content"])
            assert res.get("status") == "ok", res
            warnings = [w for w in (res.get("warnings") or []) if w.get("code") == "NUMBERING_LOST"]
            assert len(warnings) == 1, res
            msg = warnings[0]["message"]
            assert "3 paragraphs" in msg and "1 have them" in msg, msg
            paras = [
                el for el in iter_elements(loaded.getText().createEnumeration())
                if not supports_service(el, "com.sun.star.text.TextTable")
            ]
            headings = [p for p in paras if p.getPropertyValue("ParaStyleName") == "Heading 1"]
            assert len(headings) == 1
            assert headings[0].getPropertyValue("ListLabelString") == "1."
            clauses = [p for p in paras if p.getPropertyValue("ParaStyleName") == "Clause"]
            assert len(clauses) == 2
            assert all(c.getPropertyValue("ListLabelString") == "" for c in clauses)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_refuses_other_authors_pending_leading_table_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.uno_context import supports_service

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    reset_body(doc, ctx, "Body one")
    text = doc.getText()
    cur = text.getEnd()
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Body two", False)
    with recording_as(doc, ctx, author="Alice"):
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.setName("AliceT")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)

    def _elements():
        return [
            f"T:{el.getName()}" if supports_service(el, "com.sun.star.text.TextTable") else f"P:{el.getString()}"
            for el in iter_elements(text.createEnumeration())
        ]

    before = _elements()
    for mode in ("record", "user"):
        with review_mode("record" if mode == "record" else "off"):
            doc.setPropertyValue("RecordChanges", mode == "user")
            try:
                res = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
            finally:
                doc.setPropertyValue("RecordChanges", False)
        assert res.get("status") == "error", res
        assert res.get("code") == "TABLE_DELETE_NOT_TRACKABLE", res
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Insert", "Alice")]
        assert _elements() == before

    reject_all_changes(doc, ctx)
    assert _elements() == ["P:Body one", "P:Body two"]


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_refuses_leading_table_holding_pending_row_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.uno_context import execute_dispatch, supports_service

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    reset_body(doc, ctx, "Body one")
    text = doc.getText()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.setName("LT")
    tbl.initialize(2, 2)
    text.insertTextContent(text.getStart(), tbl, False)

    def _elements():
        return [
            f"T:{el.getName()}" if supports_service(el, "com.sun.star.text.TextTable") else f"P:{el.getString()}"
            for el in iter_elements(text.createEnumeration())
        ]

    with recording_as(doc, ctx, author="Alice"):
        controller = doc.getCurrentController()
        controller.select(tbl.getCellByName("A1").getStart())
        execute_dispatch(ctx, controller, ".uno:InsertRowsAfter")
        b2 = tbl.getCellByName("B2")
        b2.insertString(b2.getEnd(), "alice", False)

    before_elements = _elements()
    before_redlines = list_redlines(doc)
    with review_mode("record"):
        res = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res.get("status") == "error", res
    assert res.get("code") == "TABLE_DELETE_NOT_TRACKABLE", res
    assert list_redlines(doc) == before_redlines
    assert _elements() == before_elements
    reject_all_changes(doc, ctx)
    assert tbl.getRows().getCount() == 2


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_full_document_refuses_leading_table_with_nested_pending_row_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.uno_context import execute_dispatch, supports_service

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    reset_body(doc, ctx, "Body one")
    text = doc.getText()
    host = doc.createInstance("com.sun.star.text.TextTable")
    host.setName("LH")
    host.initialize(2, 2)
    text.insertTextContent(text.getStart(), host, False)
    host.getCellByName("B1").setString("hb1")
    nested = insert_named_table(doc, "TN", 2, 2, at=host.getCellByName("A1").getEnd())

    def _elements():
        return [
            f"T:{el.getName()}" if supports_service(el, "com.sun.star.text.TextTable") else f"P:{el.getString()}"
            for el in iter_elements(text.createEnumeration())
        ]

    with recording_as(doc, ctx, author="Alice"):
        controller = doc.getCurrentController()
        controller.select(nested.getCellByName("A1").getStart())
        execute_dispatch(ctx, controller, ".uno:InsertRowsAfter")
        b2 = nested.getCellByName("B2")
        b2.insertString(b2.getEnd(), "alice", False)

    before_elements = _elements()
    before_redlines = list_redlines(doc)
    with review_mode("record"):
        res = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res.get("status") == "error", res
    assert res.get("code") == "TABLE_DELETE_NOT_TRACKABLE", res
    assert list_redlines(doc) == before_redlines
    assert _elements() == before_elements
    reject_all_changes(doc, ctx)
    assert nested.getRows().getCount() == 2


@native_test
@with_native_doc("writer", reuse=False)
def test_locked_undo_refusal_leaves_show_changes_off_uno(ctx, doc):
    """Refusing full_document or heading-touching selection under locked undo does not turn on ShowChanges."""
    from plugin.doc.compound_undo import undo_titles

    reset_body(doc, ctx, "Section One\nBody text here.")
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    text_before = doc.getText().getString()
    heading = find_first(doc, "Section One")
    doc.getCurrentController().select(heading)

    tctx = pinned_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    um = doc.getUndoManager()
    titles_before = undo_titles(doc)

    with review_mode("record"):
        doc.setPropertyValue("RedlineDisplayType", 1)
        assert doc.getPropertyValue("ShowChanges") is False
        um.lock()
        try:
            res_full = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
            res_sel = tool.execute(tctx, target="selection", content="New Heading")
        finally:
            um.unlock()

        assert res_full.get("code") == "UNDO_UNAVAILABLE", res_full
        assert res_sel.get("code") == "UNDO_UNAVAILABLE", res_sel
        assert doc.getText().getString() == text_before
        assert undo_titles(doc) == titles_before
        assert doc.getPropertyValue("ShowChanges") is False


def _host_block(content: str | list[str], needle: str) -> str:
    """Return the block in *content* (string or block list) containing *needle*."""
    if isinstance(content, list):
        return next(b for b in content if needle in b)
    start = content.index("<!--Next 'div' was a 'text:p'.-->")
    end = content.index('\n\n<p data-lo-style="Standard">Tail', start)
    block = content[start:end]
    assert needle in block
    return block


def _seed_host_doc(doc):
    _clear_body(doc)
    text = doc.getText()
    cur = text.createTextCursor()
    for idx, line in enumerate((
        "Intro paragraph one.",
        "The HOST paragraph holds the object here.",
        "Tail paragraph three.",
    )):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, line, False)
    return body_paragraphs(text)


def _add_text_frame(doc, rng, anchor, name="Box1", width=4000, height=1500):
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", anchor)
    sz = Size()
    sz.Width, sz.Height = width, height
    frame.setSize(sz)
    frame.setPropertyValue("HoriOrient", 2)
    frame.setPropertyValue("LeftMargin", 201)
    rng.getText().insertTextContent(rng, frame, False)
    frame.setName(name)
    return frame


@native_test
@with_native_doc("writer", reuse=False)
def test_search_block_rewrite_keeps_frames_shapes_and_math_without_duplicating_uno(ctx, doc):
    """Host-paragraph search block writes keep frames (with list, table, or caption), shapes, and math once."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    # 1. Paragraph-anchored frame holding a table (must neither duplicate Table1 nor fail has_table).
    paras = _seed_host_doc(doc)
    frame = _add_text_frame(doc, paras[1].getStart(), AT_PARAGRAPH, name="TabBox", width=6000, height=2500)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    frame.getText().insertTextContent(frame.getText().getStart(), tbl, False)
    tbl.getCellByName("A1").setString("cell A1")

    read = get_tool.execute(tctx, scope="full")
    block = _host_block(read["content"], "HOST")
    res = apply_tool.execute(tctx, target="search", old_content=host, content=block)
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["Intro paragraph one.", host, "Tail paragraph three."]
    assert list(doc.getTextFrames().getElementNames()) == ["TabBox"]
    assert list(doc.getTextTables().getElementNames()) == ["Table1"]

    # 2. Caption frame holding a picture and SetExpression sequence field.
    with TestingFactory.native_doc(ctx, reuse=False) as doc2:
        tctx2 = native_writer_tool_context(doc2, ctx)
        paras2 = _seed_host_doc(doc2)
        cap = _add_text_frame(doc2, paras2[1].getStart(), AT_PARAGRAPH, name="CapBox", width=3500, height=2600)
        ft = cap.getText()
        fc = ft.createTextCursor()
        fc.setPropertyValue("ParaStyleName", "Illustration")
        pic = doc2.createInstance("com.sun.star.text.TextGraphicObject")
        pic.setPropertyValue("AnchorType", AS_CHARACTER)
        pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(str(logo_32_path())))
        psz = Size()
        psz.Width, psz.Height = 1000, 1000
        pic.setSize(psz)
        ft.insertTextContent(fc, pic, False)
        pic.setName("CapPic")
        ft.insertString(fc, "Figure ", False)
        master = doc2.getTextFieldMasters().getByName("com.sun.star.text.fieldmaster.SetExpression.Figure")
        fld = doc2.createInstance("com.sun.star.text.textfield.SetExpression")
        fld.attachTextFieldMaster(master)
        fld.setPropertyValue("NumberingType", 4)
        fld.setPropertyValue("Content", "Figure+1")
        ft.insertTextContent(fc, fld, False)
        ft.insertString(fc, ": Caption text", False)
        doc2.getTextFields().refresh()

        read2 = get_tool.execute(tctx2, scope="full")
        block2 = _host_block(read2["content"], "HOST")
        res2 = apply_tool.execute(tctx2, target="search", old_content=host, content=block2)
        assert res2.get("status") == "ok", res2
        assert body_texts(doc2.getText()) == ["Intro paragraph one.", host, "Tail paragraph three."]
        assert list(doc2.getTextFrames().getElementNames()) == ["CapBox"]
        assert list(doc2.getGraphicObjects().getElementNames()) == ["CapPic"]

    # 3. Paragraph-anchored RectangleShape with text and paragraph-anchored Math formula.
    with TestingFactory.native_doc(ctx, reuse=False) as doc3:
        tctx3 = native_writer_tool_context(doc3, ctx)
        paras3 = _seed_host_doc(doc3)
        rect = doc3.createInstance("com.sun.star.drawing.RectangleShape")
        rsz = Size()
        rsz.Width, rsz.Height = 3000, 1200
        rect.setSize(rsz)
        rect.setPropertyValue("AnchorType", AT_PARAGRAPH)
        rect.setName("Shape1")
        doc3.getText().insertTextContent(paras3[1].getStart(), rect, False)
        rect.setString("Shape words")

        formula = doc3.createInstance("com.sun.star.text.TextEmbeddedObject")
        formula.setPropertyValue("CLSID", "078B7ABA-54FC-457F-8551-6147e776a997")
        formula.setPropertyValue("AnchorType", AT_PARAGRAPH)
        doc3.getText().insertTextContent(paras3[1].getStart(), formula, False)
        formula.Model.setPropertyValue("Formula", "a^2 + b^2")

        read3 = get_tool.execute(tctx3, scope="full")
        block3 = _host_block(read3["content"], "HOST")
        res3 = apply_tool.execute(tctx3, target="search", old_content=host, content=block3)
        assert res3.get("status") == "ok", res3
        assert body_texts(doc3.getText()) == ["Intro paragraph one.", host, "Tail paragraph three."]
        assert doc3.getTextFrames().getCount() == 0
        assert doc3.getEmbeddedObjects().getCount() == 1
        assert doc3.getDrawPage().getCount() == 2


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_rewrite_keeps_frames_all_anchors_and_body_list_slots_uno(ctx, doc):
    """full_document preserves AT_PARAGRAPH (with list), AT_CHARACTER, AS_CHARACTER, and AT_PAGE frames."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()

    paras = _seed_host_doc(doc)
    # AT_PARAGRAPH frame holding a named list (LISTS-07: must not stamp list style onto body paragraphs).
    f_para = _add_text_frame(doc, paras[0].getStart(), AT_PARAGRAPH, name="ListBox", width=5000, height=2000)
    ft = f_para.getText()
    fc = ft.createTextCursor()
    ft.insertString(fc, "Frame item one", False)
    fc.gotoStartOfParagraph(False)
    fc.setPropertyValue("ParaStyleName", "Frame contents")
    fc.setPropertyValue("NumberingStyleName", "Numbering 123")
    ft.insertControlCharacter(fc, 0, False)
    ft.insertString(fc, "Frame item two", False)

    # AS_CHARACTER frame mid-paragraph in paras[1].
    as_cur = doc.getText().createTextCursorByRange(paras[1].getStart())
    as_cur.goRight(8, False)
    f_as = _add_text_frame(doc, as_cur, AS_CHARACTER, name="InlineBox", width=3000, height=1200)
    f_as.getText().setString("Inline frame text")

    # AT_PAGE frame.
    f_page = _add_text_frame(doc, paras[0].getStart(), AT_PARAGRAPH, name="PageBox", width=3000, height=1200)
    f_page.setPropertyValue("AnchorType", AT_PAGE)
    f_page.getText().setString("Page frame text")

    read = get_tool.execute(tctx, scope="full")
    res = apply_tool.execute(tctx, target="full_document", content=read["content"])
    assert res.get("status") == "ok", res

    after_paras = body_paragraphs(doc.getText())
    assert [p.getString() for p in after_paras] == [
        "Intro paragraph one.",
        "The HOST paragraph holds the object here.",
        "Tail paragraph three.",
    ]
    # No body paragraph picked up the frame's style or numbering (LISTS-07).
    assert all(p.getPropertyValue("NumberingStyleName") == "" for p in after_paras)
    assert all(p.getPropertyValue("ParaStyleName") == "Standard" for p in after_paras)

    frames = doc.getTextFrames()
    assert set(frames.getElementNames()) == {"ListBox", "InlineBox", "PageBox"}
    restored_list_box = frames.getByName("ListBox")
    assert restored_list_box.getPropertyValue("AnchorType").value == "AT_PARAGRAPH"
    assert restored_list_box.getPropertyValue("HoriOrient") == 2
    assert restored_list_box.getSize().Height >= 1900
    assert restored_list_box.getText().createEnumeration().nextElement().getPropertyValue("ParaStyleName") == "Frame contents"
    assert frames.getByName("InlineBox").getPropertyValue("AnchorType").value == "AS_CHARACTER"
    assert frames.getByName("PageBox").getPropertyValue("AnchorType").value == "AT_PAGE"


@native_test
@with_native_doc("writer", reuse=False)
def test_at_character_object_at_paragraph_edge_leaves_no_empty_paragraph_uno(ctx, doc):
    """Rewriting a paragraph with an AT_CHARACTER picture at offset 0 or shape at end leaves 3 paragraphs."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    # 1. AT_CHARACTER picture at offset 0.
    paras = _seed_host_doc(doc)
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("AnchorType", AT_CHARACTER)
    pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(str(logo_32_path())))
    psz = Size()
    psz.Width, psz.Height = 1000, 1000
    pic.setSize(psz)
    doc.getText().insertTextContent(paras[1].getStart(), pic, False)
    pic.setName("EdgePic")

    read = get_tool.execute(tctx, scope="full")
    block = _host_block(read["content"], "HOST")
    res = apply_tool.execute(tctx, target="search", old_content=host, content=block)
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["Intro paragraph one.", host, "Tail paragraph three."]
    anc = doc.getGraphicObjects().getByName("EdgePic").getAnchor()
    anc_cur = doc.getText().createTextCursorByRange(anc.getStart())
    anc_cur.gotoStartOfParagraph(True)
    assert anc_cur.getString() == ""
    anc_cur.gotoEndOfParagraph(True)
    assert anc_cur.getString() == host

    # 2. AT_CHARACTER drawing shape at the paragraph end (how Word floating text boxes load).
    with TestingFactory.native_doc(ctx, reuse=False) as doc2:
        tctx2 = native_writer_tool_context(doc2, ctx)
        paras2 = _seed_host_doc(doc2)
        shape = doc2.createInstance("com.sun.star.drawing.CustomShape")
        ssz = Size()
        ssz.Width, ssz.Height = 2500, 1000
        shape.setSize(ssz)
        shape.setPropertyValue("AnchorType", AT_CHARACTER)
        shape.setName("WordBox")
        doc2.getText().insertTextContent(paras2[1].getEnd(), shape, False)

        doc2.setPropertyValue("RecordChanges", True)
        doc2.setPropertyValue("ShowChanges", True)
        try:
            res2 = apply_tool.execute(
                tctx2,
                target="search",
                old_content=host,
                content=f'<p data-lo-style="Standard">{host}</p>',
            )
            assert res2.get("status") == "ok", res2
            accept_all_changes(doc2, ctx)
        finally:
            doc2.setPropertyValue("RecordChanges", False)
        assert body_texts(doc2.getText()) == ["Intro paragraph one.", host, "Tail paragraph three."]
        s_anc = doc2.getDrawPage().getByIndex(0).getAnchor()
        s_cur = doc2.getText().createTextCursorByRange(s_anc.getStart())
        s_cur.gotoStartOfParagraph(False)
        s_cur.gotoEndOfParagraph(True)
        assert s_cur.getString() == host


@native_test
@with_native_doc("writer", reuse=False)
def test_range_object_guard_refuses_across_all_replace_paths_uno(ctx, doc):
    """Unrecorded selection, anchor, HTML old_content, regex, and full_document refuse and name objects."""
    from plugin.doc.text_helpers import iter_elements

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    chart_clsid = "12DCAE26-281F-416F-a234-c3086127382e"

    def _seed(kind: str):
        doc.setPropertyValue("RecordChanges", False)
        _clear_body(doc)
        bms = doc.getBookmarks()
        for name in list(bms.getElementNames()):
            bms.getByName(name).dispose()
        text.setString("Alpha beta gamma delta.")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("Alpha "), False)
        if kind == "comment":
            ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
            ann.setPropertyValue("Author", "Alice")
            ann.setPropertyValue("Content", "check")
            text.insertTextContent(cur, ann, False)
            return lambda: sum(
                1 for f in iter_elements(doc.getTextFields().createEnumeration())
                if f.supportsService("com.sun.star.text.textfield.Annotation")
            ), "Alice"
        if kind == "bookmark":
            cur.goRight(len("beta"), True)
            bm = doc.createInstance("com.sun.star.text.Bookmark")
            bm.setName("_Ref4711")
            text.insertTextContent(cur, bm, True)
            return lambda: int(doc.getBookmarks().hasByName("_Ref4711")), "_Ref4711"
        if kind == "field":
            fld = doc.createInstance("com.sun.star.text.textfield.PageNumber")
            text.insertTextContent(cur, fld, False)
            return lambda: sum(1 for _ in iter_elements(doc.getTextFields().createEnumeration())), "TextField"
        if kind == "content_control":
            cur.goRight(len("beta"), True)
            cc = doc.createInstance("com.sun.star.text.ContentControl")
            text.insertTextContent(cur, cc, True)
            return lambda: 1, "ContentControl"
        if kind == "frame_aschar":
            fr = doc.createInstance("com.sun.star.text.TextFrame")
            fr.setName("BoxAsChar")
            fr.setPropertyValue("AnchorType", AS_CHARACTER)
            text.insertTextContent(cur, fr, False)
            return lambda: doc.getTextFrames().getCount(), "BoxAsChar"
        if kind == "frame_atchar":
            fr = doc.createInstance("com.sun.star.text.TextFrame")
            fr.setName("BoxAtChar")
            fr.setPropertyValue("AnchorType", AT_CHARACTER)
            text.insertTextContent(cur, fr, False)
            return lambda: doc.getTextFrames().getCount(), "BoxAtChar"
        if kind == "chart":
            ch = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
            ch.setPropertyValue("CLSID", chart_clsid)
            ch.setPropertyValue("AnchorType", AS_CHARACTER)
            text.insertTextContent(cur, ch, False)
            return lambda: doc.getEmbeddedObjects().getCount(), "embedded object"
        raise AssertionError(kind)

    with review_mode("off"):
        for kind in ("comment", "bookmark", "field", "content_control", "frame_aschar", "frame_atchar", "chart"):
            count_fn, token = _seed(kind)
            before_text = text.getString()
            assert count_fn() == 1, kind

            # 1. Selection replace (non-collapsed)
            sel = text.createTextCursor()
            sel.gotoStart(False)
            sel.gotoEnd(True)
            doc.getCurrentController().select(sel)
            res_sel = tool.execute(tctx, target="selection", content="<p>Replaced</p>")
            assert res_sel.get("code") == "OBJECT_IN_REPLACE_RANGE", (kind, res_sel)
            assert token in res_sel.get("message", ""), (kind, token, res_sel)
            assert count_fn() == 1 and text.getString() == before_text, kind

            # 2. Anchors replace
            res_anc = tool.execute(tctx, target="search", start_anchor="Alpha", end_anchor="delta.", content="Replaced")
            assert res_anc.get("code") == "OBJECT_IN_ANCHOR_RANGE", (kind, res_anc)
            assert token in res_anc.get("message", ""), (kind, token, res_anc)
            assert count_fn() == 1 and text.getString() == before_text, kind

            # 3. full_document replace
            res_full = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
            assert res_full.get("code") == "OBJECT_IN_REPLACE_RANGE", (kind, res_full)
            assert token in res_full.get("message", ""), (kind, token, res_full)
            assert count_fn() == 1 and text.getString() == before_text, kind

            # 4. regex HTML replace across the object
            res_rex = tool.execute(tctx, target="search", old_content="Alpha.*delta\\.", content="<b>Replaced</b>", regex=True)
            assert res_rex.get("code") == "OBJECT_IN_REPLACE_RANGE", (kind, res_rex)
            assert token in res_rex.get("message", ""), (kind, token, res_rex)
            assert count_fn() == 1 and text.getString() == before_text, kind

        # 5. Literal old_content HTML replace over comment, bookmark, and AT_CHARACTER frame
        for kind in ("comment", "bookmark", "frame_atchar"):
            count_fn, token = _seed(kind)
            before_text = text.getString()
            res_html = tool.execute(
                tctx,
                target="search",
                old_content="Alpha beta gamma",
                content="Alpha <b>BETA</b> gamma",
            )
            assert res_html.get("code") == "OBJECT_IN_REPLACE_RANGE", (kind, res_html)
            assert token in res_html.get("message", ""), (kind, token, res_html)
            assert count_fn() == 1 and text.getString() == before_text, kind


@native_test
@with_native_doc("writer", reuse=False)
def test_range_replace_enclosing_toc_refused_uno(ctx, doc):
    """HEADINGS-06: anchors or selection enclosing a table of contents refuse with DOCUMENT_INDEX."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    doc.setPropertyValue("RecordChanges", False)
    _clear_body(doc)

    cur = text.createTextCursor()
    for idx, (line, style) in enumerate(
        [("Doc title", "Standard"), ("", "Standard"), ("Alpha chapter", "Heading 1"), ("Body alpha.", "Text body")]
    ):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", style)
        text.insertString(cur, line, False)
    paras = body_paragraphs(text)
    toc = doc.createInstance("com.sun.star.text.ContentIndex")
    toc.setPropertyValue("Title", "Table of Contents")
    toc.setPropertyValue("CreateFromOutline", True)
    text.insertTextContent(paras[1].getStart(), toc, False)
    toc.update()
    assert doc.getDocumentIndexes().getCount() == 1

    with review_mode("off"):
        # 1. Anchors on either side of the TOC
        res_anc = tool.execute(
            tctx,
            target="search",
            start_anchor="Doc title",
            end_anchor="Body alpha.",
            content="<p>Replaced</p>",
        )
        assert res_anc.get("code") == "DOCUMENT_INDEX", res_anc
        assert doc.getDocumentIndexes().getCount() == 1

        # 2. Selection spanning the TOC: replace refuses DOCUMENT_INDEX, while non-replace formatting succeeds.
        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        doc.getCurrentController().select(sel)
        res_sel = tool.execute(tctx, target="selection", content="<p>Replaced</p>")
        assert res_sel.get("code") == "DOCUMENT_INDEX", res_sel
        assert doc.getDocumentIndexes().getCount() == 1

        from plugin.writer.style_apply import StyleFormatText

        res_fmt = StyleFormatText().execute(
            tctx, target="selection", properties={"CharFontName": "Liberation Sans", "CharHeight": 11}
        )
        assert res_fmt.get("status") == "ok", res_fmt
        assert doc.getDocumentIndexes().getCount() == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_draw_layer_picture_refusal_names_draw_layer_uno(ctx, doc):
    """A draw-layer GraphicObjectShape refusal names it accurately instead of saying it does not exist."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    paras = _seed_host_doc(doc)
    shape = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    shape.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(str(logo_32_path())))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    ssz = Size()
    ssz.Width, ssz.Height = 2000, 1200
    shape.setSize(ssz)
    shape.setName("RotPic")
    doc.getText().insertTextContent(paras[1].getStart(), shape, False)

    read = GetDocumentContent().execute(tctx, scope="full")
    res = ApplyDocumentContent().execute(tctx, target="full_document", content=read["content"])
    assert res.get("status") == "error", res
    assert res.get("code") == "OBJECT_IN_REPLACE_RANGE", res
    msg = res.get("message", "")
    assert "RotPic" in msg and "drawing-layer picture" in msg and "target='search'" in msg, msg


@native_test
@with_native_doc("writer", reuse=False)
def test_search_rewrite_with_edited_frame_or_math_imports_edit_uno(ctx, doc):
    """Editing inner text of a frame or floating formula lets the edit import instead of discarding it."""
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.writer.math.math_mml_export import read_starmath

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    paras = _seed_host_doc(doc)
    box = _add_text_frame(doc, paras[1].getStart(), AT_PARAGRAPH, name="Box1", width=4000, height=1500)
    box.getText().setString("DRAFT")

    formula = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
    formula.setPropertyValue("CLSID", "078B7ABA-54FC-457F-8551-6147e776a997")
    formula.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[1].getStart(), formula, False)
    formula.Model.setPropertyValue("Formula", "x = 1")

    read = get_tool.execute(tctx, scope="full")
    block = _host_block(read["content"], "HOST")
    assert "DRAFT" in block and "x = 1" in block
    edited_block = block.replace("DRAFT", "FINAL").replace("x = 1", "x = 2")

    res = apply_tool.execute(tctx, target="search", old_content=host, content=edited_block)
    assert res.get("status") == "ok", res
    frames = doc.getTextFrames()
    frame_texts = [
        frames.getByIndex(i).getText().getString()
        for i in range(frames.getCount())
    ]
    assert any("FINAL" in t for t in frame_texts), frame_texts
    formulas = [
        read_starmath(doc.getEmbeddedObjects().getByName(n))
        for n in doc.getEmbeddedObjects().getElementNames()
    ]
    assert any("2" in f for f in formulas), formulas


@native_test
@with_native_doc("writer", reuse=False)
def test_writing_block_elsewhere_keeps_at_char_picture_and_copies_frame_uno(ctx, doc):
    """Writing a block carrying an AT_CHARACTER picture and a frame elsewhere does not steal the picture and copies the frame."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    paras = _seed_host_doc(doc)
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.setPropertyValue("AnchorType", AT_CHARACTER)
    pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(str(logo_32_path())))
    psz = Size()
    psz.Width, psz.Height = 1000, 1000
    pic.setSize(psz)
    doc.getText().insertTextContent(paras[1].getStart(), pic, False)
    pic.setName("EdgePic")

    box = _add_text_frame(doc, paras[1].getStart(), AT_PARAGRAPH, name="Box1", width=4000, height=1500)
    box.getText().setString("Clause note")

    read = get_tool.execute(tctx, scope="full")
    block = _host_block(read["content"], "HOST").replace(host, "Copied paragraph at end.")
    res = apply_tool.execute(tctx, target="end", content=block)
    assert res.get("status") == "ok", res

    # EdgePic must stay anchored on the original host paragraph, not move to the appended copy.
    pic_anc = doc.getGraphicObjects().getByName("EdgePic").getAnchor()
    pic_cur = doc.getText().createTextCursorByRange(pic_anc.getStart())
    pic_cur.gotoStartOfParagraph(False)
    pic_cur.gotoEndOfParagraph(True)
    assert pic_cur.getString() == host

    # Original Box1 stays on host and a copy is pasted on the appended paragraph.
    frame_names = list(doc.getTextFrames().getElementNames())
    assert len(frame_names) == 2 and "Box1" in frame_names, frame_names
    assert all("Clause note" in doc.getTextFrames().getByName(n).getText().getString() for n in frame_names)


@native_test
@with_native_doc("writer", reuse=False)
def test_word_named_text_box_and_deleted_shape_or_math_restore_uno(ctx, doc):
    """Word-named frames ('Text Box 1' -> id='Text_Box_1') do not duplicate, and full_document pastes back deleted shapes and math."""
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.writer.math.math_mml_export import read_starmath

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    paras = _seed_host_doc(doc)
    box = _add_text_frame(doc, paras[1].getStart(), AT_PARAGRAPH, name="Text Box 1", width=4000, height=1500)
    box.getText().setString("Word box")

    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    rsz = Size()
    rsz.Width, rsz.Height = 3000, 1200
    rect.setSize(rsz)
    rect.setPropertyValue("AnchorType", AT_PARAGRAPH)
    rect.setName("Callout 1")
    doc.getText().insertTextContent(paras[1].getStart(), rect, False)
    rect.setString("Shape words")

    formula = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
    formula.setPropertyValue("CLSID", "078B7ABA-54FC-457F-8551-6147e776a997")
    formula.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[1].getStart(), formula, False)
    formula.setName("Formula 1")
    formula.Model.setPropertyValue("Formula", "a over b")

    # 1. Host-paragraph search write resolves translated ids without duplicating any object.
    read = get_tool.execute(tctx, scope="full")
    assert 'id="Text_Box_1"' in read["content"]
    block = _host_block(read["content"], "HOST")
    res = apply_tool.execute(tctx, target="search", old_content=host, content=block)
    assert res.get("status") == "ok", res
    assert list(doc.getTextFrames().getElementNames()) == ["Text Box 1"]
    assert doc.getEmbeddedObjects().getCount() == 1
    assert doc.getDrawPage().getCount() == 3  # FrameShape + RectangleShape + Math OLE shape

    # 2. full_document deletes all three and pastes them back with their content and name.
    res_full = apply_tool.execute(tctx, target="full_document", content=read["content"])
    assert res_full.get("status") == "ok", res_full
    assert list(doc.getTextFrames().getElementNames()) == ["Text Box 1"]
    assert doc.getTextFrames().getByName("Text Box 1").getText().getString() == "Word box"
    assert doc.getEmbeddedObjects().getCount() == 1
    assert read_starmath(doc.getEmbeddedObjects().getByIndex(0)) == "a over b"
    draw_shapes = [doc.getDrawPage().getByIndex(i) for i in range(doc.getDrawPage().getCount())]
    rects = [s for s in draw_shapes if s.getShapeType() == "com.sun.star.drawing.RectangleShape"]
    assert len(rects) == 1 and rects[0].getString() == "Shape words"


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_frame_write_accept_and_reject_uno(ctx, doc):
    """Recorded search and full_document frame writes behave cleanly under Accept All and Reject All."""
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    def _seed_with_box() -> str:
        paras = _seed_host_doc(doc)
        box = _add_text_frame(doc, paras[1].getStart(), AT_PARAGRAPH, name="Box1", width=4000, height=1500)
        box.getText().setString("Box text")
        return get_tool.execute(tctx, scope="full")["content"]

    # 1. Recorded search rewrite of host paragraph leaves one frame with its content on Accept and Reject.
    # On Accept, LibreOffice keeps the pasted copy's generated name because the original "Box1" was
    # held by the pending deletion at paste time (same LO limit as pictures in _insert_copy).
    for action, expected_host, expect_original_name in (
        (".uno:AcceptAllTrackedChanges", "The UPDATED paragraph holds the object here.", False),
        (".uno:RejectAllTrackedChanges", host, True),
    ):
        html = _seed_with_box()
        block = _host_block(html, "HOST").replace("HOST", "UPDATED")
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = apply_tool.execute(tctx, target="search", old_content=host, content=block)
            assert res.get("status") == "ok", res
            execute_dispatch(ctx, doc.getCurrentController(), action)
            assert body_texts(doc.getText()) == ["Intro paragraph one.", expected_host, "Tail paragraph three."]
            names = list(doc.getTextFrames().getElementNames())
            assert len(names) == 1, (action, names)
            if expect_original_name:
                assert names == ["Box1"]
            assert doc.getTextFrames().getByName(names[0]).getText().getString() == "Box text"
        finally:
            doc.setPropertyValue("RecordChanges", False)

    # 2. Recorded full_document paste-restores Box1 cleanly on Accept All and restores original on Reject All.
    for action, expect_original_name in (
        (".uno:RejectAllTrackedChanges", True),
        (".uno:AcceptAllTrackedChanges", False),
    ):
        html = _seed_with_box()
        edited = html.replace("HOST", "REPLACED")
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = apply_tool.execute(tctx, target="full_document", content=edited)
            assert res.get("status") == "ok", res
            execute_dispatch(ctx, doc.getCurrentController(), action)
            names = list(doc.getTextFrames().getElementNames())
            assert len(names) == 1, (action, names)
            if expect_original_name:
                assert names == ["Box1"]
            assert doc.getTextFrames().getByName(names[0]).getText().getString() == "Box text"
        finally:
            doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_range_replace_hidden_linked_and_section_boundary_refused_uno(ctx, doc):
    """PAGE-04 and PAGE-05: crossing into/enclosing hidden, linked, or plain sections refuses cleanly."""
    import os
    import tempfile
    from plugin.framework.uno_context import create_property_value
    from plugin.tests.testing_utils import TestingFactory

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    with review_mode("off"):
        # 1. PAGE-04: range crossing into a hidden section refuses with HIDDEN_SECTION.
        doc.setPropertyValue("RecordChanges", False)
        _clear_body(doc)
        cur = text.createTextCursor()
        for idx, line in enumerate(["Before hide", "Hidden one", "Hidden two", "After hide"]):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, line, False)
        paras = body_paragraphs(text)
        sec_cur = text.createTextCursorByRange(paras[1].getStart())
        sec_cur.gotoRange(paras[2].getEnd(), True)
        sec_hide = doc.createInstance("com.sun.star.text.TextSection")
        sec_hide.setName("SecHide")
        sec_hide.setPropertyValue("IsVisible", False)
        text.insertTextContent(sec_cur, sec_hide, True)

        res_into_hide = tool.execute(
            tctx,
            target="search",
            old_content="Before hide\nHidden one",
            content=["<p>Ahead of hide</p>", "<p>Hidden one</p>"],
        )
        assert res_into_hide.get("code") == "HIDDEN_SECTION", res_into_hide
        assert "SecHide" in res_into_hide.get("message", ""), res_into_hide
        assert doc.getTextSections().getByName("SecHide").getPropertyValue("IsVisible") is False

        res_enclose_hide = tool.execute(
            tctx,
            target="search",
            start_anchor="Before hide",
            end_anchor="After hide",
            content="<p>Replaced</p>",
        )
        assert res_enclose_hide.get("code") == "HIDDEN_SECTION", res_enclose_hide
        assert "SecHide" in res_enclose_hide.get("message", ""), res_enclose_hide

        # 2. PAGE-05: range crossing into or out of a plain section refuses with SECTION_BOUNDARY.
        _clear_body(doc)
        cur = text.createTextCursor()
        for idx, line in enumerate(["Intro para", "Plain one", "Plain two", "Tail para"]):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, line, False)
        paras = body_paragraphs(text)
        sec_cur = text.createTextCursorByRange(paras[1].getStart())
        sec_cur.gotoRange(paras[2].getEnd(), True)
        sec_plain = doc.createInstance("com.sun.star.text.TextSection")
        sec_plain.setName("SecPlain")
        text.insertTextContent(sec_cur, sec_plain, True)

        res_into = tool.execute(
            tctx,
            target="search",
            old_content="Intro para\nPlain one",
            content=["<p>Intro para</p>", "<p>Plain 1ne</p>"],
        )
        assert res_into.get("code") == "SECTION_BOUNDARY", res_into
        assert "SecPlain" in res_into.get("message", ""), res_into

        res_out = tool.execute(
            tctx,
            target="search",
            old_content="Plain two\nTail para",
            content=["<p>Plain 2wo</p>", "<p>Tail para</p>"],
        )
        assert res_out.get("code") == "SECTION_BOUNDARY", res_out
        assert "SecPlain" in res_out.get("message", ""), res_out

        # Editing strictly inside the plain section still succeeds.
        res_inside = tool.execute(
            tctx,
            target="search",
            old_content="Plain one",
            content="Plain 1ne",
        )
        assert res_inside.get("status") == "ok", res_inside

        # 3. PAGE-05: range enclosing a linked section refuses with LINKED_SECTION.
        fd, src_path = tempfile.mkstemp(suffix=".odt")
        os.close(fd)
        src_url = uno.systemPathToFileUrl(src_path)
        try:
            with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as source:
                source.getText().setString("Linked source text.")
                source.storeToURL(src_url, (create_property_value("FilterName", "writer8"),))
            _clear_body(doc)
            cur = text.createTextCursor()
            for idx, line in enumerate(["Before link", "Holder", "After link"]):
                if idx:
                    text.insertControlCharacter(cur, 0, False)
                text.insertString(cur, line, False)
            paras = body_paragraphs(text)
            sec_cur = text.createTextCursorByRange(paras[1].getStart())
            sec_cur.gotoRange(paras[1].getEnd(), True)
            sec_lnk = doc.createInstance("com.sun.star.text.TextSection")
            sec_lnk.setName("SecLink")
            text.insertTextContent(sec_cur, sec_lnk, True)
            link = uno.createUnoStruct("com.sun.star.text.SectionFileLink")
            link.FileURL = src_url
            link.FilterName = "writer8"
            sec_lnk.setPropertyValue("FileLink", link)

            res_lnk = tool.execute(
                tctx,
                target="search",
                start_anchor="Before link",
                end_anchor="After link",
                content="<p>Replaced</p>",
            )
            assert res_lnk.get("code") == "LINKED_SECTION", res_lnk
            assert "SecLink" in res_lnk.get("message", ""), res_lnk
            assert doc.getTextSections().hasByName("SecLink")
        finally:
            if os.path.exists(src_path):
                os.unlink(src_path)

        # 4. PAGE-05-nested: replacing across a nested plain section inside an outer section refuses.
        _clear_body(doc)
        cur = text.createTextCursor()
        for idx, line in enumerate(["Outer one", "Inner one", "Outer two"]):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, line, False)
        paras = body_paragraphs(text)
        outer_cur = text.createTextCursorByRange(paras[0].getStart())
        outer_cur.gotoRange(paras[2].getEnd(), True)
        sec_outer = doc.createInstance("com.sun.star.text.TextSection")
        sec_outer.setName("SecOuter")
        text.insertTextContent(outer_cur, sec_outer, True)

        paras = body_paragraphs(text)
        inner_cur = text.createTextCursorByRange(paras[1].getStart())
        inner_cur.gotoRange(paras[1].getEnd(), True)
        sec_inner = doc.createInstance("com.sun.star.text.TextSection")
        sec_inner.setName("SecInner")
        text.insertTextContent(inner_cur, sec_inner, True)

        res_nested = tool.execute(
            tctx,
            target="search",
            old_content="Outer one\nInner one\nOuter two",
            content=["<p>Outer one</p>", "<p>Inner 1ne</p>", "<p>Outer two</p>"],
        )
        assert res_nested.get("code") == "SECTION_BOUNDARY", res_nested
        assert "SecInner" in res_nested.get("message", ""), res_nested
        assert doc.getTextSections().hasByName("SecInner")


@native_test
@with_native_doc("writer", reuse=False)
def test_search_rewrite_adding_paragraph_keeps_frame_on_host_paragraph_uno(ctx, doc):
    """A multi-paragraph search rewrite of a frame's host keeps one frame anchored in the host paragraph."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    paras = _seed_host_doc(doc)
    box = _add_text_frame(doc, paras[1].getStart(), AT_PARAGRAPH, name="Box1", width=4000, height=1500)
    box.getText().setString("Clause box")

    read = get_tool.execute(tctx, scope="full")
    block = _host_block(read["content"], "HOST")
    res = apply_tool.execute(
        tctx,
        target="search",
        old_content=host,
        content=block + '<p data-lo-style="Standard">New para</p>',
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == [
        "Intro paragraph one.",
        host,
        "New para",
        "Tail paragraph three.",
    ]
    assert list(doc.getTextFrames().getElementNames()) == ["Box1"]
    anc = doc.getTextFrames().getByName("Box1").getAnchor()
    anc_cur = doc.getText().createTextCursorByRange(anc.getStart())
    anc_cur.gotoStartOfParagraph(False)
    anc_cur.gotoEndOfParagraph(True)
    assert anc_cur.getString() == host


@native_test
@with_native_doc("writer", reuse=False)
def test_duplicate_shape_names_not_refused_and_disambiguated_by_range_uno(ctx, doc):
    """Duplicate SdrObject names ('Text Box 2') never refuse a write and disambiguate on targeted search edits."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    paras = _seed_host_doc(doc)
    for para, label in ((paras[0], "First dup"), (paras[1], "Second dup")):
        rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
        rsz = Size()
        rsz.Width, rsz.Height = 3000, 1200
        rect.setSize(rsz)
        rect.setPropertyValue("AnchorType", AT_PARAGRAPH)
        rect.setName("Text Box 2")
        doc.getText().insertTextContent(para.getStart(), rect, False)
        rect.setString(label)

    read = get_tool.execute(tctx, scope="full")
    block = _host_block(read["content"], "HOST")

    # 1. Search rewrite on paras[1] disambiguates by target_range and keeps both shapes without duplicating.
    res = apply_tool.execute(tctx, target="search", old_content=host, content=block)
    assert res.get("status") == "ok", res
    rects = [
        doc.getDrawPage().getByIndex(i)
        for i in range(doc.getDrawPage().getCount())
        if doc.getDrawPage().getByIndex(i).getShapeType() == "com.sun.star.drawing.RectangleShape"
    ]
    assert len(rects) == 2

    # 2. full_document cannot disambiguate two identical names, so it leaves them unswapped instead of refusing.
    res_full = apply_tool.execute(tctx, target="full_document", content=read["content"])
    assert res_full.get("status") == "ok", res_full


@native_test
@with_native_doc("writer", reuse=False)
def test_search_rewrite_with_formatting_only_frame_edit_imports_format_uno(ctx, doc):
    """A formatting-only edit inside a kept frame (such as bolding text) is not silently dropped."""
    from plugin.doc.text_helpers import iter_elements
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    host = "The HOST paragraph holds the object here."

    paras = _seed_host_doc(doc)
    box = _add_text_frame(doc, paras[1].getStart(), AT_PARAGRAPH, name="Box1", width=4000, height=1500)
    box.getText().setString("DRAFT")

    read = get_tool.execute(tctx, scope="full")
    block = _host_block(read["content"], "HOST")
    bold_block = block.replace("DRAFT", "<b>DRAFT</b>")
    res = apply_tool.execute(tctx, target="search", old_content=host, content=bold_block)
    assert res.get("status") == "ok", res

    has_bold_draft = False
    frames = doc.getTextFrames()
    for idx in range(frames.getCount()):
        frame = frames.getByIndex(idx)
        for para in iter_elements(frame.getText().createEnumeration()):
            for portion in iter_elements(para.createEnumeration()):
                if "DRAFT" in portion.getString() and portion.getPropertyValue("CharWeight") >= 150.0:
                    has_bold_draft = True
    assert has_bold_draft, "Expected bold 'DRAFT' imported into a frame"


@native_test
@with_native_doc("writer", reuse=False)
def test_empty_replace_keeps_table_with_picture_or_frame_cell_uno(ctx, doc):
    """TABLES-07: clearing the only text in a table keeps the table when another cell holds a picture or frame."""
    import os

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    img_path = _write_tiny_png()
    try:
        with review_mode("off"):
            for mode in ("pic_aschar", "pic_atpara", "frame_aschar"):
                doc.setPropertyValue("RecordChanges", False)
                _clear_body(doc)
                tbl = doc.createInstance("com.sun.star.text.TextTable")
                tbl.initialize(1, 2)
                text.insertTextContent(text.getStart(), tbl, False)
                tbl.getCellByName("A1").setString("Signature:")
                b1 = tbl.getCellByName("B1")
                b1.setString("")
                if mode.startswith("pic_"):
                    g = doc.createInstance("com.sun.star.text.TextGraphicObject")
                    g.setName("SigPic")
                    g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
                    g.setPropertyValue("AnchorType", AS_CHARACTER if mode == "pic_aschar" else AT_PARAGRAPH)
                    g.setPropertyValue("Width", 400)
                    g.setPropertyValue("Height", 400)
                    b1.insertTextContent(b1.getStart(), g, False)
                else:
                    fr = doc.createInstance("com.sun.star.text.TextFrame")
                    fr.setName("SigFrame")
                    fr.setPropertyValue("AnchorType", AS_CHARACTER)
                    b1.insertTextContent(b1.getStart(), fr, False)

                res = tool.execute(tctx, target="search", old_content="Signature:", content="")
                assert res.get("status") == "ok", (mode, res)
                assert "table_deleted" not in res, (mode, res)
                assert doc.getTextTables().getCount() == 1, mode
                assert tbl.getCellByName("A1").getString() == "", mode
                if mode.startswith("pic_"):
                    assert doc.getGraphicObjects().getCount() == 1, mode
                else:
                    assert doc.getTextFrames().getCount() == 1, mode
    finally:
        if os.path.exists(img_path):
            os.unlink(img_path)


@native_test
@with_native_doc("writer", reuse=False)
def test_plain_replace_bookmark_boundaries_and_goback_uno(ctx, doc):
    """Plain-text replaces respect half-open point-bookmark bounds, exempt _GoBack, and refuse range-bookmark drops."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _seed(body: str) -> None:
        doc.setPropertyValue("RecordChanges", False)
        _clear_body(doc)
        bms = doc.getBookmarks()
        for name in list(bms.getElementNames()):
            bms.getByName(name).dispose()
        text.setString(body)

    def _add_point_bm(name: str, offset: int) -> None:
        c = text.createTextCursor()
        c.gotoStart(False)
        if offset:
            c.goRight(offset, False)
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName(name)
        text.insertTextContent(c, bm, False)

    def _add_range_bm(name: str, start: int, length: int) -> None:
        c = text.createTextCursor()
        c.gotoStart(False)
        if start:
            c.goRight(start, False)
        c.goRight(length, True)
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName(name)
        text.insertTextContent(c, bm, True)

    with review_mode("off"):
        # 1. Word's _GoBack point bookmark never blocks ordinary deletes (start, inside, or after).
        for pos in (3, 5, 7):
            _seed("Do not pay today.")
            _add_point_bm("_GoBack", pos)
            res = tool.execute(tctx, target="search", old_content="Do not pay today.", content="Do pay today.")
            assert res.get("status") == "ok", (pos, res)
            assert body_texts(text) == ["Do pay today."]

        # 2. User point bookmark strictly at i2 (right after deleted "not ", mid-paragraph) survives in Writer.
        _seed("Do not pay today.")
        _add_point_bm("KeepAfterNot", 7)
        res_keep = tool.execute(tctx, target="search", old_content="Do not pay today.", content="Do pay today.")
        assert res_keep.get("status") == "ok", res_keep
        assert body_texts(text) == ["Do pay today."]
        assert doc.getBookmarks().hasByName("KeepAfterNot")

        # 3. User point bookmark at i1 (start of deleted "not ") or inside it refuses naming the bookmark.
        for pos in (3, 5):
            _seed("Do not pay today.")
            _add_point_bm("AtOrInNot", pos)
            res_ref = tool.execute(tctx, target="search", old_content="Do not pay today.", content="Do pay today.")
            assert res_ref.get("code") == "OBJECT_IN_REPLACE_RANGE", (pos, res_ref)
            assert "AtOrInNot" in res_ref.get("message", ""), res_ref
            assert doc.getBookmarks().hasByName("AtOrInNot")
            assert body_texts(text) == ["Do not pay today."]

        # 4. User point bookmark at paragraph end (i2 == para_len) is deleted by Writer's lcl_Lower, so refuse.
        _seed("Do pay today.")
        _add_point_bm("AtParaEnd", len("Do pay today."))
        res_end = tool.execute(tctx, target="search", old_content="Do pay today.", content="Do pay")
        assert res_end.get("code") == "OBJECT_IN_REPLACE_RANGE", res_end
        assert "AtParaEnd" in res_end.get("message", ""), res_end
        assert doc.getBookmarks().hasByName("AtParaEnd")
        assert body_texts(text) == ["Do pay today."]

        # 5. Range bookmark: editing inside succeeds, while deleting or strictly crossing both ends refuses.
        _seed("Alpha the Goods tail")
        _add_range_bm("_Ref500", len("Alpha "), len("the Goods"))
        res_in = tool.execute(tctx, target="search", old_content="Alpha the Goods tail", content="Alpha the Products tail")
        assert res_in.get("status") == "ok", res_in
        assert doc.getBookmarks().getByName("_Ref500").getAnchor().getString() == "the Products"

        res_del = tool.execute(tctx, target="search", old_content="Alpha the Products tail", content="Alpha  tail")
        assert res_del.get("code") == "OBJECT_IN_REPLACE_RANGE", res_del
        assert "_Ref500" in res_del.get("message", ""), res_del
        assert doc.getBookmarks().hasByName("_Ref500")

        res_cross = tool.execute(tctx, target="search", old_content="Alpha the Products tail", content="Replaced")
        assert res_cross.get("code") == "OBJECT_IN_REPLACE_RANGE", res_cross
        assert "_Ref500" in res_cross.get("message", ""), res_cross
        assert doc.getBookmarks().hasByName("_Ref500")


@native_test
@with_native_doc("writer")
def test_full_document_refuses_uncarried_at_paragraph_image_and_allows_carried_uno(ctx, doc):
    import os
    import tempfile
    from plugin.framework.config import get_config, save
    from plugin.writer.html_export import document_to_content

    png = _TINY_PNG
    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "off"})
        _clear_body(doc)
        text = doc.getText()
        cur = text.createTextCursor()
        text.insertString(cur, "First para.", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        para2_start = cur.getEnd()
        text.insertString(cur, "Second para.", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        text.insertString(cur, "Third para.", False)

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(png)
            img_path = f.name
        try:
            g = doc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            g.setPropertyValue("AnchorType", AT_PARAGRAPH)
            g.setPropertyValue("Width", 500)
            g.setPropertyValue("Height", 500)
            g.setName("Pic1")
            text.insertTextContent(para2_start, g, False)
        finally:
            os.unlink(img_path)

        res_err = ApplyDocumentContent().execute(tctx, target="full_document", content="<p>New body.</p>")
        assert res_err.get("status") == "error", res_err
        assert res_err.get("code") == "OBJECT_IN_REPLACE_RANGE", res_err
        assert "Pic1" in res_err.get("message", ""), res_err
        assert doc.getGraphicObjects().getCount() == 1

        carried = document_to_content(doc, ctx, scope="full", include_images=False)
        res_ok = ApplyDocumentContent().execute(tctx, target="full_document", content=carried)
        assert res_ok.get("status") == "ok", res_ok
        assert doc.getGraphicObjects().getCount() == 1
    finally:
        save({flag: prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_and_multiblock_gate_refuses_breaks_sections_and_formatted_tables_uno(ctx, doc):
    """R4: full_document (and multi-block search) refuses direct breaks, formatted sections, and formatted tables."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    # 1a. Style-inherited BreakType=PAGE_BEFORE succeeds on full_document and two-paragraph search;
    # a direct BreakType=PAGE_BEFORE on the same paragraph is refused on both.
    h1_style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
    prev_h1_break = h1_style.getPropertyValue("BreakType")
    h1_style.setPropertyValue("BreakType", PAGE_BEFORE)
    try:
        seed_styled_body(doc, [("Standard", "Alpha one"), ("Heading 1", "Schedule"), ("Standard", "Body text")])
        read_style = GetDocumentContent().execute(tctx, scope="full")
        assert read_style.get("status") == "ok", read_style
        assert tool.execute(tctx, target="full_document", content=read_style["content"]).get("status") == "ok"
        assert tool.execute(
            tctx,
            target="search",
            old_content="Alpha one\nSchedule",
            content=["<p>Alpha one</p>", '<h1 data-lo-style="Heading1">Schedule 1</h1>'],
        ).get("status") == "ok"

        paras = body_paragraphs(text)
        paras[1].setPropertyValue("BreakType", PAGE_BEFORE)
        # Replacing 3 paragraphs with 1 cannot restore paragraph 2's direct break: rolls back.
        res_direct = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
        assert res_direct.get("code") == "OBJECT_IN_REPLACE_RANGE", res_direct
        assert "target='search'" in res_direct.get("message", ""), res_direct
        paras = body_paragraphs(text)
        assert [p.getString() for p in paras] == ["Alpha one", "Schedule 1", "Body text"]
        assert paras[1].getPropertyValue("BreakType") == PAGE_BEFORE
        # Same count and style on 2-para search keeps the direct break instead of refusing pre-import.
        res_mb = tool.execute(
            tctx,
            target="search",
            old_content="Alpha one\nSchedule 1",
            content=["<p>Alpha one</p>", '<h1 data-lo-style="Heading1">Schedule 2</h1>'],
        )
        assert res_mb.get("status") == "ok", res_mb
        assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE
        assert body_paragraphs(text)[1].getPropertyState("BreakType").value == "DIRECT_VALUE"
        # Collapsing those two paragraphs into one drops the direct break and rolls back.
        res_mb_drop = tool.execute(
            tctx,
            target="search",
            old_content="Alpha one\nSchedule 2",
            content="<p>Collapsed</p>",
        )
        assert res_mb_drop.get("code") == "OBJECT_IN_REPLACE_RANGE", res_mb_drop
        assert [p.getString() for p in body_paragraphs(text)] == ["Alpha one", "Schedule 2", "Body text"]
        assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE
        res_single = tool.execute(tctx, target="search", old_content="Schedule 2", content="Schedule 3")
        assert res_single.get("status") == "ok", res_single
    finally:
        h1_style.setPropertyValue("BreakType", prev_h1_break)

    # 1b. PAGE-01: direct PageDescName switch after paragraph 1 rolls back if dropped, succeeds when restored.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "Alpha one"), ("Standard", "Gamma three")])
    body_paragraphs(text)[1].setPropertyValue("PageDescName", "Landscape")
    res_pd = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res_pd.get("code") == "OBJECT_IN_REPLACE_RANGE", res_pd
    assert "Landscape" in res_pd.get("message", ""), res_pd
    assert [p.getString() for p in body_paragraphs(text)] == ["Alpha one", "Gamma three"]
    assert body_paragraphs(text)[1].getPropertyValue("PageDescName") == "Landscape"
    res_pd_ok = tool.execute(
        tctx,
        target="full_document",
        content='<p data-lo-style="Standard">Alpha two</p><p data-lo-style="Standard">Gamma four</p>',
    )
    assert res_pd_ok.get("status") == "ok", res_pd_ok
    assert [p.getString() for p in body_paragraphs(text)] == ["Alpha two", "Gamma four"]
    assert body_paragraphs(text)[1].getPropertyValue("PageDescName") == "Landscape"

    # 2. PAGE-06: leading two-column section is refused by full_document with SECTION_BOUNDARY.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "Lead cols"), ("Standard", "Tail")])
    paras = body_paragraphs(text)
    sec_cur = text.createTextCursorByRange(paras[0].getStart())
    sec_cur.gotoRange(paras[0].getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("SecCols")
    text.insertTextContent(sec_cur, sec, True)
    tcols = sec.getPropertyValue("TextColumns")
    tcols.setColumnCount(2)
    sec.setPropertyValue("TextColumns", tcols)
    res_sec = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res_sec.get("code") == "SECTION_BOUNDARY", res_sec
    assert "SecCols" in res_sec.get("message", ""), res_sec

    # 2b. Search crossing into a two-column section (and enclosing a nested two-column section) refuses.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "Before cols"), ("Standard", "Cols one"), ("Standard", "Cols two")])
    paras = body_paragraphs(text)
    sec_cur = text.createTextCursorByRange(paras[1].getStart())
    sec_cur.gotoRange(paras[2].getEnd(), True)
    sec_b = doc.createInstance("com.sun.star.text.TextSection")
    sec_b.setName("SecColsCross")
    text.insertTextContent(sec_cur, sec_b, True)
    tc_b = sec_b.getPropertyValue("TextColumns")
    tc_b.setColumnCount(2)
    sec_b.setPropertyValue("TextColumns", tc_b)
    res_cross = tool.execute(
        tctx,
        target="search",
        old_content="Before cols\nCols one",
        content=["<p>Before cols</p>", "<p>Cols 1ne</p>"],
    )
    assert res_cross.get("code") == "SECTION_BOUNDARY", res_cross
    assert "SecColsCross" in res_cross.get("message", ""), res_cross

    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "Outer one"), ("Standard", "Inner cols"), ("Standard", "Outer two")])
    paras = body_paragraphs(text)
    outer_cur = text.createTextCursorByRange(paras[0].getStart())
    outer_cur.gotoRange(paras[2].getEnd(), True)
    sec_outer = doc.createInstance("com.sun.star.text.TextSection")
    sec_outer.setName("SecOuter")
    text.insertTextContent(outer_cur, sec_outer, True)
    paras = body_paragraphs(text)
    inner_cur = text.createTextCursorByRange(paras[1].getStart())
    inner_cur.gotoRange(paras[1].getEnd(), True)
    sec_inner = doc.createInstance("com.sun.star.text.TextSection")
    sec_inner.setName("SecInnerCols")
    text.insertTextContent(inner_cur, sec_inner, True)
    tc_i = sec_inner.getPropertyValue("TextColumns")
    tc_i.setColumnCount(2)
    sec_inner.setPropertyValue("TextColumns", tc_i)
    res_nested = tool.execute(
        tctx,
        target="search",
        old_content="Outer one\nInner cols\nOuter two",
        content=["<p>Outer one</p>", "<p>Inner 1</p>", "<p>Outer two</p>"],
    )
    assert res_nested.get("code") == "SECTION_BOUNDARY", res_nested
    assert "SecInnerCols" in res_nested.get("message", ""), res_nested

    # 3a. TABLES-10: RepeatHeadline alone is refused by full_document.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "Before table"), ("Standard", "After table")])
    tbl_rep = insert_named_table(doc, "RepeatTbl", 1, 2, {"A1": "H1", "B1": "H2"}, at=body_paragraphs(text)[0].getEnd())
    tbl_rep.setPropertyValue("RepeatHeadline", True)
    res_rep = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res_rep.get("code") == "OBJECT_IN_REPLACE_RANGE", res_rep
    assert "RepeatTbl" in res_rep.get("message", ""), res_rep

    # 3b. TABLES-02: formula cell alone is refused by full_document.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "Before calc"), ("Standard", "After calc")])
    tbl_calc = insert_named_table(doc, "CalcFees", 1, 2, {"A1": "10", "B1": "20"}, at=body_paragraphs(text)[0].getEnd())
    tbl_calc.getCellByName("A1").setValue(10.0)
    tbl_calc.getCellByName("B1").setFormula("=<A1>*2")
    res_calc = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res_calc.get("code") == "OBJECT_IN_REPLACE_RANGE", res_calc
    assert "CalcFees" in res_calc.get("message", ""), res_calc

    # 3c. Negative test: a plain HTML table written by full_document passes a second full_document.
    _clear_body(doc)
    first_write = tool.execute(
        tctx, target="full_document", content="<p>Intro</p><table><tr><td>A</td><td>B</td></tr></table>"
    )
    assert first_write.get("status") == "ok", first_write
    read_back = GetDocumentContent().execute(tctx, scope="full")
    assert read_back.get("status") == "ok", read_back
    second_write = tool.execute(tctx, target="full_document", content=read_back["content"])
    assert second_write.get("status") == "ok", second_write


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_leading_tables_and_first_break_uno(ctx, doc):
    """full_document refuses formatted leading tables (body or section) and keeps a first-paragraph break."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    # 1. Leading formula table in the body is refused and survives.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "After table")])
    lead_tbl = insert_named_table(doc, "LeadCalc", 1, 2, {"A1": "10", "B1": "20"}, at=text.getStart())
    lead_tbl.getCellByName("A1").setValue(10.0)
    lead_tbl.getCellByName("B1").setFormula("=<A1>*2")
    res_lead = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res_lead.get("code") == "OBJECT_IN_REPLACE_RANGE", res_lead
    assert "LeadCalc" in res_lead.get("message", ""), res_lead
    assert "LeadCalc" in list(doc.getTextTables().getElementNames())

    # 2. Leading formula table inside a plain section is refused and survives.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "In section"), ("Standard", "Tail")])
    first_para = body_paragraphs(text)[0]
    sec_cur = text.createTextCursorByRange(first_para.getStart())
    sec_cur.gotoRange(first_para.getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("Plain")
    text.insertTextContent(sec_cur, sec, True)
    sec_tbl = insert_named_table(
        doc, "LeadSecCalc", 1, 2, {"A1": "10", "B1": "20"}, at=body_paragraphs(text)[0].getStart()
    )
    sec_tbl.getCellByName("A1").setValue(10.0)
    sec_tbl.getCellByName("B1").setFormula("=<A1>*2")
    res_sec = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
    assert res_sec.get("code") == "OBJECT_IN_REPLACE_RANGE", res_sec
    assert "LeadSecCalc" in res_sec.get("message", ""), res_sec
    assert "LeadSecCalc" in list(doc.getTextTables().getElementNames())

    # 3. Direct BreakType=PAGE_BEFORE on the first paragraph succeeds and survives full_document.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "First"), ("Standard", "Second")])
    body_paragraphs(text)[0].setPropertyValue("BreakType", PAGE_BEFORE)
    res_first_brk = tool.execute(tctx, target="full_document", content="<p>NEW</p><p>two</p>")
    assert res_first_brk.get("status") == "ok", res_first_brk
    assert body_paragraphs(text)[0].getPropertyValue("BreakType") == PAGE_BEFORE


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_untracked_page_break_relax_and_rollback_uno(ctx, doc):
    """Untracked writes restore direct breaks on paragraph 2+ or roll back cleanly inside the undo group."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    # 1. full_document keeps BreakType + PageDescName + PageNumberOffset when count/style match,
    # and rolls back when style changes or the count changes and no old line survives.
    seed_styled_body(doc, [("Standard", "Alpha"), ("Standard", "Bravo"), ("Standard", "Charlie")])
    paras = body_paragraphs(text)
    paras[1].setPropertyValue("BreakType", PAGE_BEFORE)
    paras[2].setPropertyValue("PageDescName", "Landscape")
    paras[2].setPropertyValue("PageNumberOffset", 5)

    ok_full = tool.execute(
        tctx,
        target="full_document",
        content=(
            '<p data-lo-style="Standard">Alpha 1</p>'
            '<p data-lo-style="Standard">Bravo 1</p>'
            '<p data-lo-style="Standard">Charlie 1</p>'
        ),
    )
    assert ok_full.get("status") == "ok", ok_full
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Alpha 1", "Bravo 1", "Charlie 1"]
    assert paras[1].getPropertyValue("BreakType") == PAGE_BEFORE
    assert paras[2].getPropertyValue("PageDescName") == "Landscape"
    assert paras[2].getPropertyValue("PageNumberOffset") == 5

    # Changing Bravo's style drops its direct break -> rolls back cleanly.
    restyle_full = tool.execute(
        tctx,
        target="full_document",
        content=(
            '<p data-lo-style="Standard">Alpha 2</p>'
            '<h1 data-lo-style="Heading1">Bravo 2</h1>'
            '<p data-lo-style="Standard">Charlie 2</p>'
        ),
    )
    assert restyle_full.get("code") == "OBJECT_IN_REPLACE_RANGE", restyle_full
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Alpha 1", "Bravo 1", "Charlie 1"]
    assert paras[1].getPropertyValue("BreakType") == PAGE_BEFORE
    assert paras[2].getPropertyValue("PageDescName") == "Landscape"
    assert paras[2].getPropertyValue("PageNumberOffset") == 5

    # Count changed (3 -> 4) and no old line survives, so the rewrite is refused and rolls back.
    grow_full = tool.execute(
        tctx,
        target="full_document",
        content=(
            '<p data-lo-style="Standard">A</p>'
            '<p data-lo-style="Standard">B</p>'
            '<p data-lo-style="Standard">C</p>'
            '<p data-lo-style="Standard">D</p>'
        ),
    )
    assert grow_full.get("code") == "OBJECT_IN_REPLACE_RANGE", grow_full
    assert [p.getString() for p in body_paragraphs(text)] == ["Alpha 1", "Bravo 1", "Charlie 1"]
    assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE

    # 2. dry_run on multi-paragraph search: block replacement does not tag edit_refused, while
    # inline replacement (which collapses paragraphs) refuses pre-import and tags edit_refused.
    preview = tool.execute(
        tctx,
        target="search",
        old_content="Alpha 1\nBravo 1",
        content='<p data-lo-style="Standard">Alpha 1</p><p data-lo-style="Standard">Bravo 2</p>',
        dry_run=True,
    )
    assert preview.get("status") == "ok", preview
    assert "edit_refused" not in preview["replaceable"][0], preview

    preview_inline = tool.execute(
        tctx,
        target="search",
        old_content="Alpha 1\nBravo 1",
        content="<b>Collapsed</b>",
        dry_run=True,
    )
    assert preview_inline.get("status") == "ok", preview_inline
    assert preview_inline["replaceable"][0].get("edit_refused") == "OBJECT_IN_REPLACE_RANGE", preview_inline

    # 3. Anchor replace: succeeds when count/style match, rolls back with OBJECT_IN_ANCHOR_RANGE
    # when block count shrinks or inline plain text collapses the paragraphs.
    anc_ok = tool.execute(
        tctx,
        target="search",
        start_anchor="Alpha 1",
        end_anchor="Bravo 1",
        content='<p data-lo-style="Standard">Alpha A</p><p data-lo-style="Standard">Bravo A</p>',
    )
    assert anc_ok.get("status") == "ok", anc_ok
    assert [p.getString() for p in body_paragraphs(text)] == ["Alpha A", "Bravo A", "Charlie 1"]
    assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE

    anc_shrink = tool.execute(
        tctx,
        target="search",
        start_anchor="Alpha A",
        end_anchor="Bravo A",
        content="<p>One block</p>",
    )
    assert anc_shrink.get("code") == "OBJECT_IN_ANCHOR_RANGE", anc_shrink
    assert [p.getString() for p in body_paragraphs(text)] == ["Alpha A", "Bravo A", "Charlie 1"]
    assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE

    anc_inline = tool.execute(
        tctx,
        target="search",
        start_anchor="Alpha A",
        end_anchor="Bravo A",
        content="Collapsed inline",
    )
    assert anc_inline.get("code") == "OBJECT_IN_ANCHOR_RANGE", anc_inline
    assert [p.getString() for p in body_paragraphs(text)] == ["Alpha A", "Bravo A", "Charlie 1"]
    assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE

    # 4. Selection: partial multi-paragraph block replace keeps para 2's break (without stamping para 1);
    # collapsing to 1 block or inline replace across the break rolls back cleanly.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "Lead one"), ("Standard", "Break two tail")])
    body_paragraphs(text)[1].setPropertyValue("BreakType", PAGE_BEFORE)

    def _select_lead_to_mid() -> None:
        ps = body_paragraphs(text)
        cur = text.createTextCursorByRange(ps[0].getStart())
        end = text.createTextCursorByRange(ps[1].getStart())
        end.goRight(len("Break two"), False)
        cur.gotoRange(end.getStart(), True)
        doc.getCurrentController().select(cur)

    _select_lead_to_mid()
    sel_ok = tool.execute(tctx, target="selection", content="<p>Lead NEW</p><p>Break NEW</p>")
    assert sel_ok.get("status") == "ok", sel_ok
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Lead NEW", "Break NEW tail"]
    assert paras[0].getPropertyValue("BreakType").value == "NONE"
    assert paras[1].getPropertyValue("BreakType") == PAGE_BEFORE

    _select_lead_to_mid()
    sel_collapse = tool.execute(tctx, target="selection", content="<p>Only one</p>")
    assert sel_collapse.get("code") == "OBJECT_IN_REPLACE_RANGE", sel_collapse
    assert [p.getString() for p in body_paragraphs(text)] == ["Lead NEW", "Break NEW tail"]
    assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE

    _select_lead_to_mid()
    sel_inline = tool.execute(tctx, target="selection", content="Inline wipe")
    assert sel_inline.get("code") == "OBJECT_IN_REPLACE_RANGE", sel_inline
    assert [p.getString() for p in body_paragraphs(text)] == ["Lead NEW", "Break NEW tail"]
    assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE

    # 5. A plain TextTable with direct BreakType=PAGE_BEFORE at element 2+ still refuses pre-import.
    _clear_body(doc)
    seed_styled_body(doc, [("Standard", "Before table"), ("Standard", "After table")])
    tbl_brk = insert_named_table(doc, "BreakTbl", 1, 2, {"A1": "X", "B1": "Y"}, at=body_paragraphs(text)[0].getEnd())
    tbl_brk.setPropertyValue("BreakType", PAGE_BEFORE)
    res_tbl = tool.execute(
        tctx,
        target="full_document",
        content="<p>Before table</p><table><tr><td>X</td><td>Y</td></tr></table><p>After table</p>",
    )
    assert res_tbl.get("code") == "OBJECT_IN_REPLACE_RANGE", res_tbl
    assert "PAGE_BEFORE" in res_tbl.get("message", ""), res_tbl
    assert "BreakTbl" in list(doc.getTextTables().getElementNames())

    # 6. all_matches with two multi-paragraph matches where match 2 has a direct PAGE_BEFORE on para 2:
    # - inline content skips match 2 pre-import (editing match 1 and keeping match 2's break),
    # - block content shrinking count skips match 2 pre-import (editing match 1 and keeping match 2's break),
    # - block content changing para 2's style at equal count rolls the batch back via the post-import backstop,
    # - block content matching count/style edits both and keeps match 2's break.
    _clear_body(doc)
    seed_styled_body(
        doc,
        [
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
            ("Standard", "Separator"),
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
        ],
    )
    body_paragraphs(text)[4].setPropertyValue("BreakType", PAGE_BEFORE)

    all_inline = tool.execute(
        tctx,
        target="search",
        old_content="Pair head\nPair tail",
        content="<b>Inline merged</b>",
        all_matches=True,
    )
    assert all_inline.get("status") == "ok", all_inline
    assert all_inline.get("replaced_count") == 1, all_inline
    assert "could not be replaced" in all_inline.get("message", ""), all_inline
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Inline merged", "Separator", "Pair head", "Pair tail"]
    assert paras[3].getPropertyValue("BreakType") == PAGE_BEFORE

    _clear_body(doc)
    seed_styled_body(
        doc,
        [
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
            ("Standard", "Separator"),
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
        ],
    )
    body_paragraphs(text)[4].setPropertyValue("BreakType", PAGE_BEFORE)

    all_block_shrink_preview = tool.execute(
        tctx,
        target="search",
        old_content="Pair head\nPair tail",
        content='<p data-lo-style="Standard">Collapsed</p>',
        all_matches=True,
        dry_run=True,
    )
    assert all_block_shrink_preview.get("status") == "ok", all_block_shrink_preview
    assert "edit_refused" not in all_block_shrink_preview["replaceable"][0], all_block_shrink_preview
    assert (
        all_block_shrink_preview["replaceable"][1].get("edit_refused") == "OBJECT_IN_REPLACE_RANGE"
    ), all_block_shrink_preview

    all_block_shrink = tool.execute(
        tctx,
        target="search",
        old_content="Pair head\nPair tail",
        content='<p data-lo-style="Standard">Collapsed</p>',
        all_matches=True,
    )
    assert all_block_shrink.get("status") == "ok", all_block_shrink
    assert all_block_shrink.get("replaced_count") == 1, all_block_shrink
    assert "could not be replaced" in all_block_shrink.get("message", ""), all_block_shrink
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Collapsed", "Separator", "Pair head", "Pair tail"]
    assert paras[3].getPropertyValue("BreakType") == PAGE_BEFORE

    _clear_body(doc)
    seed_styled_body(
        doc,
        [
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
            ("Standard", "Separator"),
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
        ],
    )
    body_paragraphs(text)[4].setPropertyValue("BreakType", PAGE_BEFORE)

    all_block_restyle = tool.execute(
        tctx,
        target="search",
        old_content="Pair head\nPair tail",
        content='<p data-lo-style="Standard">New head</p><h1 data-lo-style="Heading1">New tail</h1>',
        all_matches=True,
    )
    assert all_block_restyle.get("code") == "OBJECT_IN_REPLACE_RANGE", all_block_restyle
    assert all_block_restyle.get("replaced_count") == 0, all_block_restyle
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Pair head", "Pair tail", "Separator", "Pair head", "Pair tail"]
    assert paras[4].getPropertyValue("BreakType") == PAGE_BEFORE

    _clear_body(doc)
    seed_styled_body(
        doc,
        [
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
            ("Standard", "Separator"),
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
        ],
    )
    body_paragraphs(text)[1].setPropertyValue("BreakType", PAGE_BEFORE)

    all_block_restyle_late = tool.execute(
        tctx,
        target="search",
        old_content="Pair head\nPair tail",
        content='<p data-lo-style="Standard">New head</p><h1 data-lo-style="Heading1">New tail</h1>',
        all_matches=True,
    )
    assert all_block_restyle_late.get("code") == "OBJECT_IN_REPLACE_RANGE", all_block_restyle_late
    assert all_block_restyle_late.get("replaced_count") == 0, all_block_restyle_late
    assert all_block_restyle_late.get("attempted") == 1, all_block_restyle_late
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Pair head", "Pair tail", "Separator", "Pair head", "Pair tail"]
    assert paras[1].getPropertyValue("BreakType") == PAGE_BEFORE

    _clear_body(doc)
    seed_styled_body(
        doc,
        [
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
            ("Standard", "Separator"),
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
        ],
    )
    body_paragraphs(text)[4].setPropertyValue("BreakType", PAGE_BEFORE)

    all_block_table = tool.execute(
        tctx,
        target="search",
        old_content="Pair head\nPair tail",
        content="<p>New head</p><table><tr><td>X</td></tr></table><p>New tail</p>",
        all_matches=True,
    )
    assert all_block_table.get("status") == "ok", all_block_table
    assert all_block_table.get("replaced_count") == 1, all_block_table
    assert "could not be replaced" in all_block_table.get("message", ""), all_block_table
    assert doc.getTextTables().getCount() == 1
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras[-2:]] == ["Pair head", "Pair tail"]
    assert paras[-1].getPropertyValue("BreakType") == PAGE_BEFORE

    _clear_body(doc)
    seed_styled_body(
        doc,
        [
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
            ("Standard", "Separator"),
            ("Standard", "Pair head"),
            ("Standard", "Pair tail"),
        ],
    )
    body_paragraphs(text)[4].setPropertyValue("BreakType", PAGE_BEFORE)

    all_block_ok = tool.execute(
        tctx,
        target="search",
        old_content="Pair head\nPair tail",
        content='<p data-lo-style="Standard">New head</p><p data-lo-style="Standard">New tail</p>',
        all_matches=True,
    )
    assert all_block_ok.get("status") == "ok", all_block_ok
    assert all_block_ok.get("replaced_count") == 2, all_block_ok
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["New head", "New tail", "Separator", "New head", "New tail"]
    assert paras[4].getPropertyValue("BreakType") == PAGE_BEFORE

    # 7. Untracked selection wholly enclosing a two-column section refuses with SECTION_BOUNDARY
    # and keeps the section, while editing a single paragraph inside that section succeeds.
    _clear_body(doc)
    seed_styled_body(
        doc,
        [
            ("Standard", "Before cols"),
            ("Standard", "In cols one"),
            ("Standard", "In cols two"),
            ("Standard", "After cols"),
        ],
    )
    paras = body_paragraphs(text)
    sec_cur = text.createTextCursorByRange(paras[1].getStart())
    sec_cur.gotoRange(paras[2].getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("SelTwoCols")
    text.insertTextContent(sec_cur, sec, True)
    tcols = sec.getPropertyValue("TextColumns")
    tcols.setColumnCount(2)
    sec.setPropertyValue("TextColumns", tcols)

    paras = body_paragraphs(text)
    enclose_cur = text.createTextCursorByRange(paras[0].getStart())
    enclose_cur.gotoRange(paras[3].getEnd(), True)
    doc.getCurrentController().select(enclose_cur)
    sel_sec = tool.execute(
        tctx,
        target="selection",
        content="<p>Before cols</p><p>In cols 1</p><p>In cols 2</p><p>After cols</p>",
    )
    assert sel_sec.get("code") == "SECTION_BOUNDARY", sel_sec
    assert "SelTwoCols" in sel_sec.get("message", ""), sel_sec
    assert doc.getTextSections().hasByName("SelTwoCols")

    paras = body_paragraphs(text)
    inside_cur = text.createTextCursorByRange(paras[1].getStart())
    inside_cur.gotoRange(paras[1].getEnd(), True)
    doc.getCurrentController().select(inside_cur)
    sel_inside = tool.execute(tctx, target="selection", content="In cols edited")
    assert sel_inside.get("status") == "ok", sel_inside
    assert doc.getTextSections().hasByName("SelTwoCols")
    assert body_paragraphs(text)[1].getString() == "In cols edited"

    # Re-seed four-paragraph two-column section and verify untracked anchor, search, and
    # dry_run search also refuse wholly enclosing a column section with SECTION_BOUNDARY.
    _clear_body(doc)
    seed_styled_body(
        doc,
        [
            ("Standard", "Before cols"),
            ("Standard", "In cols one"),
            ("Standard", "In cols two"),
            ("Standard", "After cols"),
        ],
    )
    paras = body_paragraphs(text)
    sec_cur = text.createTextCursorByRange(paras[1].getStart())
    sec_cur.gotoRange(paras[2].getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("SearchTwoCols")
    text.insertTextContent(sec_cur, sec, True)
    tcols = sec.getPropertyValue("TextColumns")
    tcols.setColumnCount(2)
    sec.setPropertyValue("TextColumns", tcols)

    sec_replace_html = (
        '<p data-lo-style="Standard">Before cols</p>'
        '<p data-lo-style="Standard">In cols 1</p>'
        '<p data-lo-style="Standard">In cols 2</p>'
        '<p data-lo-style="Standard">After cols</p>'
    )
    expected_sec_body = ["Before cols", "In cols one", "In cols two", "After cols"]

    anchor_sec = tool.execute(
        tctx,
        target="search",
        start_anchor="Before cols",
        end_anchor="After cols",
        content=sec_replace_html,
    )
    assert anchor_sec.get("code") == "SECTION_BOUNDARY", anchor_sec
    assert "SearchTwoCols" in anchor_sec.get("message", ""), anchor_sec
    assert doc.getTextSections().hasByName("SearchTwoCols")
    assert [p.getString() for p in body_paragraphs(text)] == expected_sec_body

    search_sec = tool.execute(
        tctx,
        target="search",
        old_content="Before cols\nIn cols one\nIn cols two\nAfter cols",
        content=sec_replace_html,
    )
    assert search_sec.get("code") == "SECTION_BOUNDARY", search_sec
    assert "SearchTwoCols" in search_sec.get("message", ""), search_sec
    assert doc.getTextSections().hasByName("SearchTwoCols")
    assert [p.getString() for p in body_paragraphs(text)] == expected_sec_body

    preview_sec = tool.execute(
        tctx,
        target="search",
        old_content="Before cols\nIn cols one\nIn cols two\nAfter cols",
        content=sec_replace_html,
        dry_run=True,
    )
    assert preview_sec.get("status") == "ok", preview_sec
    assert preview_sec["replaceable"][0].get("edit_refused") == "SECTION_BOUNDARY", preview_sec


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_numbering_lost_warns_when_labels_change_uno(ctx, doc):
    """HEADINGS-03: NUMBERING_LOST warns when an unnumbered heading gains a number on full_document."""
    from plugin.writer.get_document_content import GetDocumentContent
    from tests.writer.chapter_numbering_fixtures import enable_chapter_numbering

    seed_styled_body(
        doc,
        [
            ("Heading 1", "Chapter One"),
            ("Heading 1", "Recitals"),
            ("Heading 1", "Chapter Two"),
        ],
    )
    enable_chapter_numbering(doc, suffix=".")
    paras = body_paragraphs(doc.getText())
    paras[1].setPropertyValue("NumberingIsNumber", False)
    assert [p.getPropertyValue("ListLabelString") for p in paras] == ["1.", "", "2."]

    tctx = native_writer_tool_context(doc, ctx)
    got = GetDocumentContent().execute(tctx, scope="full")
    assert got.get("status") == "ok", got
    res = ApplyDocumentContent().execute(tctx, target="full_document", content=got["content"])
    assert res.get("status") == "ok", res
    warnings = [w for w in (res.get("warnings") or []) if w.get("code") == "NUMBERING_LOST"]
    assert len(warnings) == 1, res


@native_test
@with_native_doc("writer")
def test_plain_text_list_newline_rules_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    reset_body(doc, ctx, "Hello world")
    res_anchor = tool.execute(
        tctx,
        target="search",
        start_anchor="Hello",
        end_anchor="world",
        content=["One", "Two"],
    )
    assert res_anchor.get("status") == "ok", res_anchor
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["One", "Two"]

    reset_body(doc, ctx, "Hello world")
    res_search = tool.execute(
        tctx,
        target="search",
        old_content="world",
        content=["One", "", "Two"],
    )
    assert res_search.get("status") == "ok", res_search
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Hello One\n\nTwo"]

    reset_body(doc, ctx, "Hello world")
    res_end = tool.execute(tctx, target="end", content=["One", "", "Two"])
    assert res_end.get("status") == "ok", res_end
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Hello world", "One", "Two"]


@native_test
@with_native_doc("writer", reuse=False)
def test_value_cell_reset_all_matches_rich_refusal_and_formatting_claim_uno(ctx, doc):
    """Value-cell reset runs once per cell in all_matches, refuses rich results, and drops the kept-formatting claim."""
    from plugin.writer import apply_document_content as adc_mod

    doc.setPropertyValue("RecordChanges", False)
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    def _make_table_doc():
        _clear_body(doc)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(2, 2)
        doc.getText().insertTextContent(doc.getText().getStart(), tbl, False)
        return tbl

    # (a) all_matches updates once per cell after all matches are replaced and keeps VALUE when numeric.
    tbl = _make_table_doc()
    tbl.getCellByName("A1").setValue(123123)
    res_all = tool.execute(
        tctx, target="search", old_content="123", content="9", all_matches=True
    )
    assert res_all.get("status") == "ok", res_all
    assert res_all.get("replaced_count") == 2, res_all
    cell_a1 = tbl.getCellByName("A1")
    assert cell_a1.getString() == "99"
    assert cell_a1.getType().value == "VALUE"
    assert cell_a1.getValue() == 99.0

    # (b) Picture in replacement refuses with RICH_CONTENT_NOT_SUPPORTED and rolls back.
    tbl = _make_table_doc()
    tbl.getCellByName("A1").setValue(500)
    png_b64 = _TINY_PNG_B64
    res_img = tool.execute(
        tctx,
        target="search",
        old_content="500",
        content=f'<p>600 <img src="data:image/png;base64,{png_b64}" width="10" height="10"/></p>',
    )
    assert res_img.get("status") == "error", res_img
    assert res_img.get("code") == "RICH_CONTENT_NOT_SUPPORTED", res_img
    # LibreOffice's undo of insertDocumentFromURL restores the cell text "500" as TEXT (getValue() == 0.0).
    a1 = tbl.getCellByName("A1")
    assert a1.getString() == "500", (a1.getValue(), a1.getString(), a1.getType().value)
    assert doc.getGraphicObjects().getCount() == 0

    # (c) Hyperlink in replacement refuses with RICH_CONTENT_NOT_SUPPORTED (both changed and same text) and rolls back.
    tbl = _make_table_doc()
    tbl.getCellByName("A1").setValue(500)
    res_link = tool.execute(
        tctx,
        target="search",
        old_content="500",
        content='<p><a href="http://example.com/">600</a></p>',
    )
    assert res_link.get("status") == "error", res_link
    assert res_link.get("code") == "RICH_CONTENT_NOT_SUPPORTED", res_link
    assert tbl.getCellByName("A1").getString() == "500"

    tbl = _make_table_doc()
    tbl.getCellByName("A1").setValue(500)
    res_same_link = tool.execute(
        tctx,
        target="search",
        old_content="500",
        content='<p><a href="http://example.com/">500</a></p>',
    )
    assert res_same_link.get("status") == "error", res_same_link
    assert res_same_link.get("code") == "RICH_CONTENT_NOT_SUPPORTED", res_same_link
    assert tbl.getCellByName("A1").getString() == "500"

    # (d) Numeric value-cell replace keeps VALUE with no reset warning; non-numeric replace resets and drops formatting claim.
    tbl = _make_table_doc()
    tbl.getCellByName("A1").setValue(500)
    tbl.getCellByName("B1").setString("plain")
    orig_fn = adc_mod.record_preserve_replace

    def _wrapped(*args, **kwargs):
        orig_fn(*args, **kwargs)
        return write_report.FORMATTING_KEPT

    adc_mod.record_preserve_replace = _wrapped
    try:
        res_num = tool.execute(tctx, target="search", old_content="500", content="600")
        assert res_num.get("status") == "ok", res_num
        assert write_report.CELL_RESET_WARNING not in res_num.get("message", ""), res_num
        assert tbl.getCellByName("A1").getType().value == "VALUE"

        res_val = tool.execute(tctx, target="search", old_content="600", content="600 net")
        assert res_val.get("status") == "ok", res_val
        assert "(formatting preserved)" not in res_val.get("message", ""), res_val
        assert write_report.CELL_RESET_WARNING in res_val.get("message", ""), res_val
        assert tbl.getCellByName("A1").getType().value == "TEXT"

        res_txt = tool.execute(tctx, target="search", old_content="plain", content="other")
        assert res_txt.get("status") == "ok", res_txt
        assert "(formatting preserved)" in res_txt.get("message", ""), res_txt
    finally:
        adc_mod.record_preserve_replace = orig_fn


@native_test
@with_native_doc("writer", reuse=False)
def test_value_cell_refuses_untracked_replace_over_pending_changes_uno(ctx, doc):
    """Untracked search replace in a value cell refuses when the cell holds a pending deletion or foreign insertion."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    # Deletion elsewhere in the value cell.
    _clear_body(doc)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    doc.getText().insertTextContent(doc.getText().getStart(), tbl, False)
    cell = tbl.getCellByName("A1")
    cell.setValue(1234)
    cur = cell.createTextCursor()
    cur.gotoEnd(False)
    cur.goLeft(1, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    res_del = tool.execute(tctx, target="search", old_content="12", content="99")
    assert res_del.get("status") == "error", res_del
    assert res_del.get("code") == "MATCH_CROSSES_DELETION", res_del
    assert doc.getRedlines().getCount() == 1
    assert cell.getValue() == 1234

    # Foreign insertion elsewhere in the value cell.
    _clear_body(doc)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    doc.getText().insertTextContent(doc.getText().getStart(), tbl, False)
    cell = tbl.getCellByName("A1")
    cell.setValue(1234)
    ins_cur = cell.createTextCursor()
    ins_cur.gotoEnd(False)
    with recording_as(doc, ctx, "Alice"):
        cell.insertString(ins_cur, "5", False)

    res_ins = tool.execute(tctx, target="search", old_content="12", content="99")
    assert res_ins.get("status") == "error", res_ins
    assert res_ins.get("code") == "MATCH_IN_PENDING_INSERTION", res_ins
    assert doc.getRedlines().getCount() == 1
    assert cell.getValue() == 1234


@native_test
@with_native_doc("writer", reuse=False)
def test_value_cell_keeps_paragraph_anchored_graphic_on_plain_replace_uno(ctx, doc):
    """Plain search replace in a value cell keeps an AT_PARAGRAPH graphic anchored in the cell."""
    import os
    import tempfile
    from plugin.framework.uno_context import uno_same

    doc.setPropertyValue("RecordChanges", False)
    _clear_body(doc)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    doc.getText().insertTextContent(doc.getText().getStart(), tbl, False)
    cell = tbl.getCellByName("A1")
    cell.setValue(500)

    png = _TINY_PNG
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(png)
    try:
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", AT_PARAGRAPH)
        g.setPropertyValue("Width", 400)
        g.setPropertyValue("Height", 400)
        cell.insertTextContent(cell.getStart(), g, False)
    finally:
        os.unlink(img_path)

    assert cell.getType().value == "VALUE"
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="500",
        content="600",
    )
    assert res.get("status") == "ok", res
    assert cell.getString() == "600"
    assert cell.getType().value == "TEXT"
    assert doc.getGraphicObjects().getCount() == 1
    graphic = doc.getGraphicObjects().getByIndex(0)
    assert uno_same(graphic.getAnchor().getText(), cell)
    assert graphic.getPropertyValue("AnchorType") == AT_PARAGRAPH

    doc.getUndoManager().undo()
    assert doc.getGraphicObjects().getCount() == 1
    assert cell.getString() == "500"


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_block_search_write_keeps_edge_line_breaks_uno(ctx, doc):
    """Block search and anchor writes expand over edge line breaks without doubling or leaking them.

    A read block with a spaced mid-paragraph line break (``one <br/> two``) is also found."""
    from plugin.writer.get_document_content import GetDocumentContent

    rows = (
        "Alpha before.",
        "Sig line\n",
        "\nLead text",
        "Two trail\n\n",
        "one \n two",
        "Omega after.",
    )
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _read_blocks() -> list[str]:
        got = GetDocumentContent().execute(tctx, scope="full")
        assert got.get("status") == "ok", got
        return [line for line in got["content"].splitlines() if line.strip()]

    # Single-block search writes for trailing, leading, and double-trailing breaks.
    for recording, resolve in (
        (False, None),
        (True, accept_all_changes),
        (True, reject_all_changes),
    ):
        reset_body(doc, ctx, *rows)
        blocks = _read_blocks()
        assert len(blocks) == len(rows), blocks
        doc.setPropertyValue("RecordChanges", recording)
        try:
            for idx in (1, 2, 3, 4):
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content=blocks[idx], content=blocks[idx]
                )
                assert res.get("status") == "ok", (recording, idx, res)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        if resolve is not None:
            resolve(doc, ctx)
        assert body_texts(text) == list(rows), (recording, resolve, body_texts(text))

    # A block with a spaced mid-paragraph line break is found and edited in place.
    reset_body(doc, ctx, *rows)
    blocks = _read_blocks()
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content=blocks[4], content=blocks[4].replace("two", "TWO")
    )
    assert res.get("status") == "ok", res
    assert body_texts(text)[4] == "one \n TWO", body_texts(text)

    # A plain-text replace keeps the document's spaces beside the matched line break.
    reset_body(doc, ctx, *rows)
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="one\ntwo", content="one\nTWO"
    )
    assert res.get("status") == "ok", res
    assert body_texts(text)[4] == "one \n TWO", body_texts(text)

    # Anchor write over a paragraph ending with a manual line break.
    for recording, resolve in (
        (False, None),
        (True, accept_all_changes),
        (True, reject_all_changes),
    ):
        reset_body(doc, ctx, *rows)
        blocks = _read_blocks()
        doc.setPropertyValue("RecordChanges", recording)
        try:
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                start_anchor="Alpha before.",
                end_anchor="Sig line",
                content="\n".join(blocks[:2]),
            )
            assert res.get("status") == "ok", (recording, res)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        if resolve is not None:
            resolve(doc, ctx)
        assert body_texts(text) == list(rows), (recording, resolve, body_texts(text))

    # Writing a block without the paragraph's trailing <br> removes that trailing line break.
    reset_body(doc, ctx, *rows)
    res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Sig line",
        content='<p data-lo-style="Standard">NEW</p>',
    )
    assert res.get("status") == "ok", res
    assert body_texts(text) == [
        "Alpha before.",
        "NEW",
        "\nLead text",
        "Two trail\n\n",
        "one \n two",
        "Omega after.",
    ]


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_multi_paragraph_old_content_with_line_break_uno(ctx, doc):
    """Multi-paragraph old_content matches across manual line breaks in any paragraph position."""
    from plugin.writer.get_document_content import GetDocumentContent

    rows = ("a", "one \n two", "b", "z")
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _read_blocks() -> list[str]:
        got = GetDocumentContent().execute(tctx, scope="full")
        assert got.get("status") == "ok", got
        return [line for line in got["content"].splitlines() if line.strip()]

    for recording, resolve in (
        (False, None),
        (True, accept_all_changes),
        (True, reject_all_changes),
    ):
        expected_edit_one = ["a", "one \n TWO", "b", "z"]
        expected_after_resolve = list(rows) if resolve is reject_all_changes else expected_edit_one

        # (a) Literal multi-paragraph HTML with <br/>.
        reset_body(doc, ctx, *rows)
        doc.setPropertyValue("RecordChanges", recording)
        try:
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="<p>a</p><p>one <br/> two</p>",
                content="<p>a</p><p>one <br/> TWO</p>",
            )
            assert res.get("status") == "ok", (recording, res)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        if resolve is not None:
            resolve(doc, ctx)
        assert body_texts(text) == expected_after_resolve, (recording, resolve, body_texts(text))

        # (b) Read and send back, break paragraph last.
        reset_body(doc, ctx, *rows)
        blocks = _read_blocks()
        doc.setPropertyValue("RecordChanges", recording)
        try:
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content=blocks[0] + blocks[1],
                content=blocks[0] + blocks[1].replace("two", "TWO"),
            )
            assert res.get("status") == "ok", (recording, res)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        if resolve is not None:
            resolve(doc, ctx)
        assert body_texts(text) == expected_after_resolve, (recording, resolve, body_texts(text))

        # (c) Read and send back, break paragraph first.
        reset_body(doc, ctx, *rows)
        blocks = _read_blocks()
        doc.setPropertyValue("RecordChanges", recording)
        try:
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content=blocks[1] + blocks[2],
                content=blocks[1] + blocks[2].replace(">b<", ">B<"),
            )
            assert res.get("status") == "ok", (recording, res)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        if resolve is not None:
            resolve(doc, ctx)
        expected_b = list(rows) if resolve is reject_all_changes else ["a", "one \n two", "B", "z"]
        assert body_texts(text) == expected_b, (recording, resolve, body_texts(text))

    # (d) Anchor on a non-zero line in its paragraph ("a" is line 1 of "q \n a").
    reset_body(doc, ctx, "q \n a", "one \n two", "z")
    res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="a\none",
        content="A\none",
    )
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["q \n A", "one \n two", "z"], body_texts(text)



@native_test
@with_native_doc("writer", reuse=False)
def test_selection_write_over_formatted_table_is_refused_uno(ctx, doc):
    """Selection write over a formatted table refuses with OBJECT_IN_REPLACE_RANGE; plain 1x3 passes."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    text = doc.getText()

    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Intro", False)
        text.insertControlCharacter(cur, 0, False)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(2, 2)
        tbl.setName("Fees")
        text.insertTextContent(cur, tbl, False)
        for name in tbl.getCellNames():
            tbl.getCellByName(name).setString("cell" + name)
        tbl.getCellByName("A2").setPropertyValue("BackColor", 0xDDEEFF)
        cur.gotoEnd(False)
        text.insertString(cur, "Outro", False)

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        doc.getCurrentController().select(sel)

        read = get_tool.execute(tctx, scope="selection")
        assert read.get("status") == "ok", read
        wrote = apply_tool.execute(tctx, target="selection", content=read["content"])
        assert wrote.get("status") == "error", wrote
        assert wrote.get("code") == "OBJECT_IN_REPLACE_RANGE", wrote
        assert "Fees" in wrote.get("message", ""), wrote

        assert doc.getTextTables().getCount() == 1
        kept_tbl = doc.getTextTables().getByIndex(0)
        assert kept_tbl.getName() == "Fees"
        assert kept_tbl.getCellByName("A2").getPropertyValue("BackColor") == 0xDDEEFF
        assert body_texts(text) == ["Intro", "Outro"]

        # Negative case: a plain 1x3 initialize table (no headline row or formatting) still passes.
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Before", False)
        text.insertControlCharacter(cur, 0, False)
        plain_tbl = doc.createInstance("com.sun.star.text.TextTable")
        plain_tbl.initialize(1, 3)
        text.insertTextContent(cur, plain_tbl, False)
        for name in plain_tbl.getCellNames():
            plain_tbl.getCellByName(name).setString("v" + name)
        cur.gotoEnd(False)
        text.insertString(cur, "After", False)

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        doc.getCurrentController().select(sel)
        plain_read = get_tool.execute(tctx, scope="selection")
        assert plain_read.get("status") == "ok", plain_read
        plain_wrote = apply_tool.execute(tctx, target="selection", content=plain_read["content"])
        assert plain_wrote.get("status") == "ok", plain_wrote
        assert doc.getTextTables().getCount() == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_plain_nested_table_refuses_full_document_and_selection_uno(ctx, doc):
    """A table hosting an unformatted nested table refuses full_document and a whole-body selection write."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Before", False)
        text.insertControlCharacter(cur, 0, False)
        outer = doc.createInstance("com.sun.star.text.TextTable")
        outer.initialize(1, 2)
        text.insertTextContent(cur, outer, False)
        outer.setName("Outer")
        # Inner has no background, borders, or value type. The host cell's enumeration
        # still contains that TextTable, so Outer counts as formatted.
        cell = outer.getCellByName("A1")
        inner = doc.createInstance("com.sun.star.text.TextTable")
        inner.initialize(1, 1)
        cell.insertTextContent(cell.getEnd(), inner, False)
        inner.setName("Inner")
        inner.getCellByName("A1").setString("Kept")
        cur.gotoEnd(False)
        text.insertString(cur, "After", False)

        def unchanged() -> None:
            assert doc.getTextTables().hasByName("Inner")
            assert doc.getTextTables().getByName("Inner").getCellByName("A1").getString() == "Kept"
            assert body_texts(text) == ["Before", "After"]

        res_full = tool.execute(tctx, target="full_document", content="<p>Replaced</p>")
        assert res_full.get("status") == "error", res_full
        assert res_full.get("code") == "OBJECT_IN_REPLACE_RANGE", res_full
        assert "Outer" in res_full.get("message", ""), res_full
        unchanged()

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        doc.getCurrentController().select(sel)
        res_sel = tool.execute(tctx, target="selection", content="<p>Replaced</p>")
        assert res_sel.get("status") == "error", res_sel
        assert res_sel.get("code") == "OBJECT_IN_REPLACE_RANGE", res_sel
        assert "Outer" in res_sel.get("message", ""), res_sel
        unchanged()


@native_test
@with_native_doc("writer", reuse=False)
def test_search_replace_unrestorable_field_span_refused_and_rolled_back_uno(ctx, doc):
    """Search replace with an exported field span outside HEADER_FIELD_SPECS fails with FIELD_NOT_RESTORED and leaves body text unchanged."""
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        text.setString("Alpha target Omega")
        res = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="target",
            content='<span title="description">d</span>',
        )
        assert res.get("status") == "error", res
        assert res.get("code") == "FIELD_NOT_RESTORED", res
        assert text.getString() == "Alpha target Omega"


@native_test
@with_native_doc("writer", reuse=False)
def test_selection_and_full_document_keep_enclosed_plain_table_names_uno(ctx, doc):
    """Plain tables enclosed by selection or full_document writes keep their original names."""
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    controller = doc.getCurrentController()
    apply_tool = ApplyDocumentContent()

    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)

        # 1. Selection enclosing a custom-named plain table keeps its name.
        _clear_body(doc)
        cur = text.createTextCursor()
        text.insertString(cur, "Before", False)
        text.insertControlCharacter(cur, 0, False)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(cur, tbl, False)
        tbl.setName("Pricing")
        tbl.getCellByName("A1").setString("Old")
        cur.gotoEnd(False)
        text.insertString(cur, "After", False)

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        controller.select(sel)

        res = apply_tool.execute(
            tctx,
            target="selection",
            content="<p>Before</p><table><tr><td>Updated</td></tr></table><p>After</p>",
        )
        assert res.get("status") == "ok", res
        assert doc.getTextTables().hasByName("Pricing"), list(doc.getTextTables().getElementNames())
        assert doc.getTextTables().getByName("Pricing").getCellByName("A1").getString() == "Updated"

        # 2. Selection enclosing two plain tables in reverse default order ("Table2", "Table1") swaps cleanly.
        _clear_body(doc)
        cur = text.createTextCursor()
        text.insertString(cur, "Start", False)
        text.insertControlCharacter(cur, 0, False)
        t_first = doc.createInstance("com.sun.star.text.TextTable")
        t_first.initialize(1, 1)
        text.insertTextContent(cur, t_first, False)
        t_first.setName("Table2")
        cur.gotoEnd(False)
        text.insertString(cur, "Mid", False)
        text.insertControlCharacter(cur, 0, False)
        t_second = doc.createInstance("com.sun.star.text.TextTable")
        t_second.initialize(1, 1)
        text.insertTextContent(cur, t_second, False)
        if t_second.getName() != "Table1":
            t_second.setName("Table1")
        cur.gotoEnd(False)
        text.insertString(cur, "End", False)

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        controller.select(sel)

        res_swap = apply_tool.execute(
            tctx,
            target="selection",
            content="<p>Start</p><table><tr><td>First</td></tr></table><p>Mid</p><table><tr><td>Second</td></tr></table><p>End</p>",
        )
        assert res_swap.get("status") == "ok", res_swap
        assert doc.getTextTables().getByName("Table2").getCellByName("A1").getString() == "First"
        assert doc.getTextTables().getByName("Table1").getCellByName("A1").getString() == "Second"

        # 3. full_document with a leading plain table and a body plain table keeps both names (and undoes cleanly).
        _clear_body(doc)
        lead = doc.createInstance("com.sun.star.text.TextTable")
        lead.initialize(1, 1)
        text.insertTextContent(text.getStart(), lead, False)
        lead.setName("LeadTable")
        lead.getCellByName("A1").setString("OldLead")

        cur = text.createTextCursor()
        cur.gotoEnd(False)
        text.insertString(cur, "Mid", False)
        text.insertControlCharacter(cur, 0, False)
        body_tbl = doc.createInstance("com.sun.star.text.TextTable")
        body_tbl.initialize(1, 1)
        text.insertTextContent(cur, body_tbl, False)
        body_tbl.setName("BodyTable")
        body_tbl.getCellByName("A1").setString("OldBody")

        res_full = apply_tool.execute(
            tctx,
            target="full_document",
            content="<table><tr><td>NewLead</td></tr></table><p>Mid</p><table><tr><td>NewBody</td></tr></table>",
        )
        assert res_full.get("status") == "ok", res_full
        assert doc.getTextTables().hasByName("LeadTable"), list(doc.getTextTables().getElementNames())
        assert doc.getTextTables().hasByName("BodyTable"), list(doc.getTextTables().getElementNames())
        assert doc.getTextTables().getByName("LeadTable").getCellByName("A1").getString() == "NewLead"
        assert doc.getTextTables().getByName("BodyTable").getCellByName("A1").getString() == "NewBody"

        doc.getUndoManager().undo()
        assert doc.getTextTables().getByName("LeadTable").getCellByName("A1").getString() == "OldLead"
        assert doc.getTextTables().getByName("BodyTable").getCellByName("A1").getString() == "OldBody"

        # 4. Partial-paragraph selection starting mid-paragraph before a table and ending mid-paragraph after it.
        _clear_body(doc)
        cur = text.createTextCursor()
        text.insertString(cur, "Head keep", False)
        text.insertControlCharacter(cur, 0, False)
        part_tbl = doc.createInstance("com.sun.star.text.TextTable")
        part_tbl.initialize(1, 1)
        text.insertTextContent(cur, part_tbl, False)
        part_tbl.setName("PartialTable")
        cur.gotoEnd(False)
        text.insertString(cur, "drop Tail", False)

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.goRight(5, False)  # after "Head "
        end_cur = text.createTextCursor()
        end_cur.gotoEnd(False)
        end_cur.goLeft(5, False)  # before " Tail"
        sel.gotoRange(end_cur, True)
        controller.select(sel)

        res_part = apply_tool.execute(
            tctx,
            target="selection",
            content="<p>replaced</p><table><tr><td>PartNew</td></tr></table><p>done</p>",
        )
        assert res_part.get("status") == "ok", res_part
        assert doc.getTextTables().hasByName("PartialTable"), list(doc.getTextTables().getElementNames())
        assert doc.getTextTables().getByName("PartialTable").getCellByName("A1").getString() == "PartNew"

        # 5. Count mismatch (1 enclosed table replaced with 2 tables) leaves default names and does not raise.
        _clear_body(doc)
        cur = text.createTextCursor()
        text.insertString(cur, "Intro", False)
        text.insertControlCharacter(cur, 0, False)
        one_tbl = doc.createInstance("com.sun.star.text.TextTable")
        one_tbl.initialize(1, 1)
        text.insertTextContent(cur, one_tbl, False)
        one_tbl.setName("OnlyOne")
        cur.gotoEnd(False)
        text.insertString(cur, "Outro", False)

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        controller.select(sel)

        res_mismatch = apply_tool.execute(
            tctx,
            target="selection",
            content="<p>Intro</p><table><tr><td>A</td></tr></table><table><tr><td>B</td></tr></table><p>Outro</p>",
        )
        assert res_mismatch.get("status") == "ok", res_mismatch
        assert doc.getTextTables().getCount() == 2
        assert not doc.getTextTables().hasByName("OnlyOne")

        # 6. Section-led full_document holding a plain table is not double-counted and keeps its name.
        _clear_body(doc)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName("LeadSec")
        sec_cur = text.createTextCursor()
        sec_cur.gotoStart(False)
        sec_cur.gotoEnd(True)
        text.insertTextContent(sec_cur, sec, True)
        sec_tbl = doc.createInstance("com.sun.star.text.TextTable")
        sec_tbl.initialize(1, 1)
        text.insertTextContent(sec.getAnchor().getStart(), sec_tbl, False)
        sec_tbl.setName("SectionTable")
        sec_tbl.getCellByName("A1").setString("OldSec")

        res_sec = apply_tool.execute(
            tctx,
            target="full_document",
            content="<table><tr><td>NewSec</td></tr></table>",
        )
        assert res_sec.get("status") == "ok", res_sec
        assert doc.getTextTables().hasByName("SectionTable"), list(doc.getTextTables().getElementNames())
        assert doc.getTextTables().getByName("SectionTable").getCellByName("A1").getString() == "NewSec"


def _rewrite_two_table_fodt(ctx, first_name: str, second_name: str):
    import os
    import tempfile
    from plugin.framework.uno_context import create_property_value

    fodt_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<office:document
    xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    office:version="1.3"
    office:mimetype="application/vnd.oasis.opendocument.text">
  <office:body>
    <office:text>
      <text:p>A</text:p>
      <table:table table:name="{first_name}">
        <table:table-column/>
        <table:table-row>
          <table:table-cell office:value-type="string"><text:p>Old1</text:p></table:table-cell>
        </table:table-row>
      </table:table>
      <text:p>B</text:p>
      <table:table table:name="{second_name}">
        <table:table-column/>
        <table:table-row>
          <table:table-cell office:value-type="string"><text:p>Old2</text:p></table:table-cell>
        </table:table-row>
      </table:table>
    </office:text>
  </office:body>
</office:document>
"""
    fd, fodt_path = tempfile.mkstemp(suffix=".fodt")
    loaded = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(fodt_xml)
        desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        loaded = desktop.loadComponentFromURL(
            uno.systemPathToFileUrl(fodt_path),
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
        with review_mode("off"):
            loaded.setPropertyValue("RecordChanges", False)
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(loaded, ctx),
                target="full_document",
                content="<p>A</p><table><tr><td>N1</td></tr></table><p>B</p><table><tr><td>N2</td></tr></table>",
            )
        assert res.get("status") == "ok", res
        tables = loaded.getTextTables()
        names = list(tables.getElementNames())
        cells = {n: tables.getByName(n).getCellByName("A1").getString() for n in names}
        return names, cells
    finally:
        if loaded is not None:
            TestingFactory.close_doc(loaded)
        if os.path.exists(fodt_path):
            os.unlink(fodt_path)


@native_test
def test_full_document_refused_table_name_keeps_import_name_uno(ctx):
    """Refused SwXTextTable::setName (e.g. '.' from ODF) falls back to the import name, not __wa_tbl_."""
    names, cells = _rewrite_two_table_fodt(ctx, "Sales.2026", "Pricing")
    assert len(names) == 2, names
    assert not any(n.startswith("__wa_tbl_") for n in names), names
    assert cells.get("Pricing") == "N2", cells
    other = [n for n in names if n != "Pricing"]
    assert len(other) == 1 and cells[other[0]] == "N1", cells


@native_test
def test_full_document_refused_table_name_with_taken_import_name_uno(ctx):
    """Refused table names fall back to a free import name even when another target took their own."""
    # Table2 -> Table2 (taken by first table's target) forces second table (Sales.2026) onto free Table1.
    names1, cells1 = _rewrite_two_table_fodt(ctx, "Table2", "Sales.2026")
    assert len(names1) == 2, names1
    assert not any(n.startswith("__wa_tbl_") for n in names1), names1
    assert cells1.get("Table2") == "N1", cells1
    other1 = [n for n in names1 if n != "Table2"]
    assert len(other1) == 1 and cells1[other1[0]] == "N2", cells1

    # Sales.2026 -> Table1 must not steal Table1 from the second table.
    names2, cells2 = _rewrite_two_table_fodt(ctx, "Sales.2026", "Table1")
    assert len(names2) == 2, names2
    assert not any(n.startswith("__wa_tbl_") for n in names2), names2
    assert cells2.get("Table1") == "N2", cells2
    other2 = [n for n in names2 if n != "Table1"]
    assert len(other2) == 1 and cells2[other2[0]] == "N1", cells2


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_over_note_refuses_and_keeps_notes_uno(ctx, doc):
    """A recorded full-document or selection replace over a note refuses and leaves the notes in place.

    HTML import cannot recreate a footnote or endnote, so Accept All of that replace would delete
    each note. A selection that stays beside the note is still written.
    """
    reset_body(doc, ctx, "Plain clause.", "Noted clause.")
    text = doc.getText()
    endnote = doc.createInstance("com.sun.star.text.Endnote")
    text.insertTextContent(find_first(doc, "Plain clause.").getEnd(), endnote, False)
    endnote.getText().setString("Endnote body.")
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(find_first(doc, "Noted").getEnd(), footnote, False)
    footnote.getText().setString("Footnote body.")
    before = body_texts(text)
    assert before == ["Plain clause.i", "Noted1 clause."]

    def unchanged() -> None:
        assert list_redlines(doc) == []
        assert body_texts(text) == before
        assert doc.getFootnotes().getCount() == 1
        assert doc.getEndnotes().getCount() == 1

    with review_mode("record"):
        read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
        assert read.get("status") == "ok", read
        full = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {"target": "full_document", "content": read["content"]},
            doc_type="writer",
        )
        assert full.get("code") == "OBJECT_IN_REPLACE_RANGE", full
        assert "footnote_edit" in full.get("message", ""), full
        unchanged()

        noted = find_first(doc, "Noted")
        sel = text.createTextCursorByRange(noted.getStart())
        sel.gotoEndOfParagraph(True)
        doc.getCurrentController().select(sel)
        marked = TestingFactory.execute_tool(
            doc, ctx, "apply_content", {"target": "selection", "content": "Marked"}, doc_type="writer",
        )
        assert marked.get("code") == "OBJECT_IN_REPLACE_RANGE", marked
        assert "footnote_edit" in marked.get("message", ""), marked
        unchanged()

        doc.getCurrentController().select(find_first(doc, "Plain"))
        simple = TestingFactory.execute_tool(
            doc, ctx, "apply_content", {"target": "selection", "content": "Simple"}, doc_type="writer",
        )
        assert simple.get("status") == "ok", simple

    accept_all_changes(doc, ctx)
    assert body_texts(text) == ["Simple clause.i", "Noted1 clause."]
    assert doc.getFootnotes().getCount() == 1
    assert doc.getFootnotes().getByIndex(0).getString() == "Footnote body."
    assert doc.getEndnotes().getCount() == 1


def _seed_recorded_note_clauses(doc, ctx) -> list[str]:
    reset_body(doc, ctx, "Plain clause.", "Noted clause here.", "Ended clause.")
    text = doc.getText()
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(find_first(doc, "Noted").getEnd(), footnote, False)
    footnote.getText().setString("Footnote body.")
    endnote = doc.createInstance("com.sun.star.text.Endnote")
    text.insertTextContent(find_first(doc, "Ended").getEnd(), endnote, False)
    endnote.getText().setString("Endnote body.")
    before = body_texts(text)
    assert before == ["Plain clause.", "Noted1 clause here.", "Endedi clause."]
    return before


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_search_replace_strikes_dropped_note_and_reject_restores_it_uno(ctx, doc):
    """A recorded search or regex edit that drops a note number strikes the note cleanly; Reject restores it."""
    text = doc.getText()
    before = _seed_recorded_note_clauses(doc, ctx)

    with review_mode("record"):
        preview = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "target": "search",
                "old_content": "Noted.*here",
                "regex": True,
                "content": "Noted clause there",
                "dry_run": True,
            },
            doc_type="writer",
        )
        assert preview.get("status") == "ok", preview
        assert "edit_refused" not in preview["replaceable"][0], preview

        rx = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "target": "search",
                "old_content": "Noted.*here",
                "regex": True,
                "content": "Noted clause there",
            },
            doc_type="writer",
        )
        assert rx.get("status") == "ok", rx
        assert "deleted_notes" not in rx, rx
        assert not any(w.get("code") == "NOTES_DELETED" for w in rx.get("warnings", [])), rx

        en_drop = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "target": "search",
                "old_content": "Endedi clause.",
                "content": "Ended clause.",
            },
            doc_type="writer",
        )
        assert en_drop.get("status") == "ok", en_drop
        assert "Delete" in list_redline_types(doc), list_redline_types(doc)
        assert doc.getFootnotes().getCount() == 1
        assert doc.getEndnotes().getCount() == 1

    reject_all_changes(doc, ctx)
    assert body_texts(text) == before
    assert doc.getFootnotes().getCount() == 1
    assert doc.getFootnotes().getByIndex(0).getString() == "Footnote body."
    assert doc.getFootnotes().getByIndex(0).getAnchor().getString() == "1"
    assert doc.getEndnotes().getCount() == 1
    assert doc.getEndnotes().getByIndex(0).getString() == "Endnote body."

    _seed_recorded_note_clauses(doc, ctx)
    with review_mode("record"):
        batch = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "target": "search",
                "old_content": "^.* clause",
                "regex": True,
                "all_matches": True,
                "content": "Changed clause",
            },
            doc_type="writer",
        )
        assert batch.get("status") == "ok", batch
        assert batch.get("replaced_count") == 3, batch

    accept_all_changes(doc, ctx)
    assert body_texts(text) == ["Changed clause.", "Changed clause here.", "Changed clause."]
    assert doc.getFootnotes().getCount() == 0
    assert doc.getEndnotes().getCount() == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_over_note_html_strikes_and_plain_or_markup_refuses_uno(ctx, doc):
    """Recorded HTML anchor/selection without note link markup strikes notes; plain text or read markup refuses."""
    text = doc.getText()
    before = _seed_recorded_note_clauses(doc, ctx)

    def _select_ended_para() -> None:
        ended = find_first(doc, "Ended")
        sel = text.createTextCursorByRange(ended.getStart())
        sel.gotoEndOfParagraph(True)
        doc.getCurrentController().select(sel)

    with review_mode("record"):
        anchor_html = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "start_anchor": "Noted",
                "end_anchor": "here.",
                "content": "<p>Changed clause here.</p>",
            },
            doc_type="writer",
        )
        assert anchor_html.get("status") == "ok", anchor_html
        assert "deleted_notes" not in anchor_html, anchor_html
        assert not any(w.get("code") == "NOTES_DELETED" for w in anchor_html.get("warnings", [])), anchor_html
        fn_list = TestingFactory.execute_tool(doc, ctx, "footnote_list", {"note": "footnote"}, doc_type="writer")
        assert fn_list.get("status") == "ok" and fn_list["notes"][0].get("pending_deletion") is True, fn_list

        _select_ended_para()
        sel_html = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {"target": "selection", "content": "<p>Marked</p>"},
            doc_type="writer",
        )
        assert sel_html.get("status") == "ok", sel_html
        assert "deleted_notes" not in sel_html, sel_html
        assert not any(w.get("code") == "NOTES_DELETED" for w in sel_html.get("warnings", [])), sel_html
        en_list = TestingFactory.execute_tool(doc, ctx, "footnote_list", {"note": "endnote"}, doc_type="writer")
        assert en_list.get("status") == "ok" and en_list["notes"][0].get("pending_deletion") is True, en_list

    reject_all_changes(doc, ctx)
    assert body_texts(text) == before
    assert doc.getFootnotes().getCount() == 1
    assert doc.getFootnotes().getByIndex(0).getString() == "Footnote body."
    assert doc.getEndnotes().getCount() == 1
    assert doc.getEndnotes().getByIndex(0).getString() == "Endnote body."

    with review_mode("record"):
        anchor_markup = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "start_anchor": "Noted",
                "end_anchor": "here.",
                "content": '<p>Noted<a id="body_ftn1" href="#ftn1">1</a> clause here.</p>',
            },
            doc_type="writer",
        )
        assert anchor_markup.get("code") == "OBJECT_IN_ANCHOR_RANGE", anchor_markup
        assert list_redlines(doc) == []

        anchor_plain = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "start_anchor": "Noted",
                "end_anchor": "here.",
                "content": "Changed clause here.",
            },
            doc_type="writer",
        )
        assert anchor_plain.get("code") == "OBJECT_IN_ANCHOR_RANGE", anchor_plain
        assert list_redlines(doc) == []

        _select_ended_para()
        sel_plain = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {"target": "selection", "content": "Marked"},
            doc_type="writer",
        )
        assert sel_plain.get("code") == "OBJECT_IN_REPLACE_RANGE", sel_plain
        assert list_redlines(doc) == []


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_plain_search_keeps_note_whose_number_is_kept_uno(ctx, doc):
    """A recorded plain search keeping a note number stays surgical in one paragraph and refuses a whole-para strike."""
    text = doc.getText()
    _seed_recorded_note_clauses(doc, ctx)

    with review_mode("record"):
        rx = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "target": "search",
                "old_content": "Noted.*here",
                "regex": True,
                "content": "Noted1 clause there",
            },
            doc_type="writer",
        )
        assert rx.get("status") == "ok", rx
        assert "deleted_notes" not in rx, rx
        assert not any(w.get("code") == "NOTES_DELETED" for w in rx.get("warnings", [])), rx

    accept_all_changes(doc, ctx)
    assert body_texts(text) == ["Plain clause.", "Noted1 clause there.", "Endedi clause."]
    assert doc.getFootnotes().getCount() == 1
    assert doc.getFootnotes().getByIndex(0).getString() == "Footnote body."

    # Glued word directly before a note number: _trim_to_segment cuts the unchanged "1" suffix so
    # the edit stays surgical and keeps the footnote on Accept All.
    _seed_recorded_note_clauses(doc, ctx)
    with review_mode("record"):
        glued = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "target": "search",
                "old_content": "Noted1 clause here.",
                "content": "Notes1 clause here.",
            },
            doc_type="writer",
        )
        assert glued.get("status") == "ok", glued

    accept_all_changes(doc, ctx)
    assert body_texts(text) == ["Plain clause.", "Notes1 clause here.", "Endedi clause."]
    assert doc.getFootnotes().getCount() == 1
    assert doc.getFootnotes().getByIndex(0).getString() == "Footnote body."

    _seed_recorded_note_clauses(doc, ctx)
    with review_mode("record"):
        multi = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "target": "search",
                "old_content": "Plain clause.\nNoted1 clause here.",
                "content": "Plain clause.\nNoted1 clause there.",
            },
            doc_type="writer",
        )
        assert multi.get("status") == "error", multi
        assert multi.get("code") == "OBJECT_IN_REPLACE_RANGE", multi
        assert "Footnote" in multi.get("message", ""), multi
        assert list_redlines(doc) == []
        assert doc.getFootnotes().getCount() == 1

        # Whole-block single-paragraph fallback (>60% words changed) that keeps the note number refuses too.
        whole = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {
                "target": "search",
                "old_content": "Noted.*here",
                "regex": True,
                "content": "Different1 words there",
            },
            doc_type="writer",
        )
        assert whole.get("status") == "error", whole
        assert whole.get("code") == "OBJECT_IN_REPLACE_RANGE", whole
        assert "Footnote" in whole.get("message", ""), whole
        assert list_redlines(doc) == []
        assert doc.getFootnotes().getCount() == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_refuses_note_after_section_in_leading_table_cell_uno(ctx, doc):
    """A leading-table cell starting with a TextSection still covers later paragraphs and their notes."""
    reset_body(doc, ctx, "Tail.")
    text = doc.getText()
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    text.insertTextContent(text.getStart(), table, False)
    table.getCellByName("A1").setString("Plain")
    cell = table.getCellByName("B1")
    cur = cell.createTextCursor()
    cell.insertString(cur, "Sec", False)
    cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cell.insertString(cur, "After", False)
    sec_cur = cell.createTextCursor()
    sec_cur.gotoStart(False)
    sec_cur.gotoEndOfParagraph(True)
    section = doc.createInstance("com.sun.star.text.TextSection")
    section.setName("LeadCellSec")
    cell.insertTextContent(sec_cur, section, True)
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    cell.insertTextContent(find_first(doc, "After").getEnd(), footnote, False)
    footnote.getText().setString("Cell note.")

    for mode in ("record", "off"):
        with review_mode(mode):
            res = TestingFactory.execute_tool(
                doc,
                ctx,
                "apply_content",
                {"target": "full_document", "content": "<p>New body.</p>"},
                doc_type="writer",
            )
            assert res.get("code") == "OBJECT_IN_REPLACE_RANGE", (mode, res)
            assert "footnote" in res.get("message", "").lower(), (mode, res)
            assert list_redlines(doc) == [], mode
            assert doc.getFootnotes().getCount() == 1, mode


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_refuses_note_inside_content_control_uno(ctx, doc):
    """A recorded full-document or selection replace refuses a footnote nested in a ContentControl."""
    reset_body(doc, ctx, "Alpha beta.", "Other.")
    text = doc.getText()
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(find_first(doc, "Alpha").getEnd(), footnote, False)
    footnote.getText().setString("Nested note.")
    cc_cur = text.createTextCursor()
    cc_cur.gotoStart(False)
    cc_cur.gotoEndOfParagraph(True)
    cc = doc.createInstance("com.sun.star.text.ContentControl")
    text.insertTextContent(cc_cur, cc, True)

    with review_mode("record"):
        full = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {"target": "full_document", "content": "<p>New body.</p>"},
            doc_type="writer",
        )
        assert full.get("code") == "OBJECT_IN_REPLACE_RANGE", full
        assert "footnote" in full.get("message", "").lower(), full
        assert list_redlines(doc) == []
        assert doc.getFootnotes().getCount() == 1

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEndOfParagraph(True)
        doc.getCurrentController().select(sel)
        marked = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {"target": "selection", "content": "X"},
            doc_type="writer",
        )
        assert marked.get("code") == "OBJECT_IN_REPLACE_RANGE", marked
        assert "footnote" in marked.get("message", "").lower(), marked
        assert list_redlines(doc) == []
        assert doc.getFootnotes().getCount() == 1


def _seed_noted_clauses(doc, ctx) -> None:
    reset_body(doc, ctx, "Plain clause.", "Noted clause here.", "Ended clause.")
    text = doc.getText()
    body_paragraphs(text)[0].setPropertyValue("ParaStyleName", "Heading 2")
    fn = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(find_first(doc, "Noted").getEnd(), fn, False)
    fn.getText().setString("Footnote body.")
    en = doc.createInstance("com.sun.star.text.Endnote")
    text.insertTextContent(find_first(doc, "Ended").getEnd(), en, False)
    en.getText().setString("Endnote body.")


@native_test
@with_native_doc("writer", reuse=False)
def test_unrecorded_plain_search_deletes_spanned_note_uno(ctx, doc):
    """With Track Changes off, plain search/regex deletes covered notes, keeps preserved numbers, and undoes cleanly."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    with review_mode("off"):
        # Multi-paragraph plain replace dropping the footnote number deletes the footnote and keeps styles/undo.
        _seed_noted_clauses(doc, ctx)
        res = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
            content="Plain clause.\nNoted clause there.",
        )
        assert res.get("status") == "ok", res
        assert doc.getFootnotes().getCount() == 0
        assert doc.getEndnotes().getCount() == 1
        assert body_texts(text) == ["Plain clause.", "Noted clause there.", "Endedi clause."]
        assert body_paragraphs(text)[0].getPropertyValue("ParaStyleName") == "Heading 2"
        doc.getUndoManager().undo()
        assert doc.getFootnotes().getCount() == 1
        assert doc.getFootnotes().getByIndex(0).getText().getString() == "Footnote body."

        # Keeping the note number keeps the footnote intact.
        kept = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
            content="Plain clause.\nNoted1 clause there.",
        )
        assert kept.get("status") == "ok", kept
        assert doc.getFootnotes().getCount() == 1
        assert doc.getEndnotes().getCount() == 1

        # Dropping the whole note paragraph deletes the note with it.
        _seed_noted_clauses(doc, ctx)
        dropped_para = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
            content="Plain clause.",
        )
        assert dropped_para.get("status") == "ok", dropped_para
        assert body_texts(text) == ["Plain clause.", "Endedi clause."]
        assert doc.getFootnotes().getCount() == 0
        assert doc.getEndnotes().getCount() == 1

        # Editing out one note while deleting a second note's paragraph in the same replace deletes both.
        _seed_noted_clauses(doc, ctx)
        both = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.\nEndedi clause.",
            content="Plain clause.\nNoted clause there.",
        )
        assert both.get("status") == "ok", both
        assert body_texts(text) == ["Plain clause.", "Noted clause there."]
        assert doc.getFootnotes().getCount() == 0
        assert doc.getEndnotes().getCount() == 0

        # Plain regex with all_matches deletes both footnote and endnote.
        _seed_noted_clauses(doc, ctx)
        rex = tool.execute(
            tctx,
            target="search",
            old_content=r"(Noted|Ended).* clause",
            content="Marked clause",
            regex=True,
            all_matches=True,
        )
        assert rex.get("status") == "ok", rex
        assert rex.get("replaced_count") == 2, rex
        assert doc.getFootnotes().getCount() == 0
        assert doc.getEndnotes().getCount() == 0

        # When the second planning pass refuses (bookmark inside the same span), rollback restores the note.
        _seed_noted_clauses(doc, ctx)
        bm_cur = find_first(doc, "clause here")
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName("_NoteRollbackBm")
        text.insertTextContent(bm_cur, bm, True)
        before_texts = body_texts(text)
        refused_bm = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
            content="Plain clause.\nXYZ",
        )
        assert refused_bm.get("code") == "OBJECT_IN_REPLACE_RANGE", refused_bm
        assert "_NoteRollbackBm" in refused_bm.get("message", ""), refused_bm
        assert doc.getFootnotes().getCount() == 1
        assert doc.getFootnotes().getByIndex(0).getText().getString() == "Footnote body."
        assert doc.getBookmarks().hasByName("_NoteRollbackBm")
        assert body_texts(text) == before_texts


@native_test
@with_native_doc("writer", reuse=False)
def test_unrecorded_plain_search_renumbers_kept_note_uno(ctx, doc):
    """Deleting an earlier automatic footnote in a plain search replace keeps a surviving renumbered note."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    with review_mode("off"):
        reset_body(doc, ctx, "Alpha clause and Beta clause.")
        fn1 = doc.createInstance("com.sun.star.text.Footnote")
        text.insertTextContent(find_first(doc, "Alpha").getEnd(), fn1, False)
        fn1.getText().setString("A body.")
        fn2 = doc.createInstance("com.sun.star.text.Footnote")
        text.insertTextContent(find_first(doc, "Beta").getEnd(), fn2, False)
        fn2.getText().setString("B body.")

        res = tool.execute(
            tctx,
            target="search",
            old_content="Alpha1 clause and Beta2 clause.",
            content="Alpha clause and Beta2 clause.",
        )
        assert res.get("status") == "ok", res
        assert doc.getFootnotes().getCount() == 1
        assert doc.getFootnotes().getByIndex(0).getText().getString() == "B body."
        assert body_texts(text) == ["Alpha clause and Beta1 clause."]


@native_test
@with_native_doc("writer", reuse=False)
def test_unrecorded_html_replace_deletes_note_unless_markup_carried_uno(ctx, doc):
    """With Track Changes off, HTML search/regex, dry_run, anchor, and selection delete covered notes unless read note markup is written back; plain anchor/selection and full_document refuse."""
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    with review_mode("off"):
        # HTML search/regex (and dry_run preview) over a note deletes it unless read note markup is carried.
        _seed_noted_clauses(doc, ctx)
        preview_ok = tool.execute(
            tctx,
            target="search",
            old_content=r"Noted.*here\.",
            content="<b>Changed</b> clause here.",
            regex=True,
            dry_run=True,
        )
        assert preview_ok.get("status") == "ok", preview_ok
        assert preview_ok["replaceable"] and "edit_refused" not in preview_ok["replaceable"][0], preview_ok
        preview_ref = tool.execute(
            tctx,
            target="search",
            old_content=r"Noted.*here\.",
            content='<b>Noted</b><a href="#ftn0" id="body_ftn0">1</a> clause here.',
            regex=True,
            dry_run=True,
        )
        assert preview_ref.get("status") == "ok", preview_ref
        assert preview_ref["replaceable"][0].get("edit_refused") == "OBJECT_IN_REPLACE_RANGE", preview_ref
        rex_ref = tool.execute(
            tctx,
            target="search",
            old_content=r"Noted.*here\.",
            content='<b>Noted</b><a href="#ftn0" id="body_ftn0">1</a> clause here.',
            regex=True,
        )
        assert rex_ref.get("code") == "OBJECT_IN_REPLACE_RANGE", rex_ref
        assert doc.getFootnotes().getCount() == 1
        rex_ok = tool.execute(
            tctx,
            target="search",
            old_content=r"Noted.*here\.",
            content="<b>Changed</b> clause here.",
            regex=True,
        )
        assert rex_ok.get("status") == "ok", rex_ok
        assert doc.getFootnotes().getCount() == 0
        assert doc.getEndnotes().getCount() == 1

        # HTML anchor replace over a note deletes it; plain anchor replace refuses even when keeping the note number.
        _seed_noted_clauses(doc, ctx)
        before_anc = body_texts(text)
        anc_plain = tool.execute(
            tctx,
            target="search",
            start_anchor="Noted",
            end_anchor="here.",
            content="Noted1 clause there.",
        )
        assert anc_plain.get("code") == "OBJECT_IN_ANCHOR_RANGE", anc_plain
        assert doc.getFootnotes().getCount() == 1
        assert body_texts(text) == before_anc
        anc = tool.execute(
            tctx,
            target="search",
            start_anchor="Noted",
            end_anchor="here.",
            content="<b>Changed</b> clause here.",
        )
        assert anc.get("status") == "ok", anc
        assert doc.getFootnotes().getCount() == 0
        assert doc.getEndnotes().getCount() == 1

        # HTML selection replace over a note deletes it; plain selection replace refuses even when keeping the note number.
        _seed_noted_clauses(doc, ctx)
        p1 = body_paragraphs(text)[1]
        sel = text.createTextCursorByRange(p1.getStart())
        sel.gotoRange(p1.getEnd(), True)
        doc.getCurrentController().select(sel)
        before_sel = body_texts(text)
        sel_plain = tool.execute(tctx, target="selection", content="Noted1 clause there.")
        assert sel_plain.get("code") == "OBJECT_IN_REPLACE_RANGE", sel_plain
        assert doc.getFootnotes().getCount() == 1
        assert body_texts(text) == before_sel
        sel_res = tool.execute(tctx, target="selection", content="<b>Marked</b>")
        assert sel_res.get("status") == "ok", sel_res
        assert doc.getFootnotes().getCount() == 0
        assert doc.getEndnotes().getCount() == 1

        # Reading the selection and writing the same HTML back refuses because it carries read note markup.
        _seed_noted_clauses(doc, ctx)
        p1 = body_paragraphs(text)[1]
        sel = text.createTextCursorByRange(p1.getStart())
        sel.gotoRange(p1.getEnd(), True)
        doc.getCurrentController().select(sel)
        before = body_texts(text)
        got = GetDocumentContent().execute(tctx, scope="selection")
        assert got.get("status") == "ok", got
        ref = tool.execute(tctx, target="selection", content=got["content"])
        assert ref.get("code") == "OBJECT_IN_REPLACE_RANGE", ref
        assert doc.getFootnotes().getCount() == 1
        assert body_texts(text) == before

        # full_document still refuses notes.
        full = tool.execute(tctx, target="full_document", content="<p>New body.</p>")
        assert full.get("code") == "OBJECT_IN_REPLACE_RANGE", full
        assert doc.getFootnotes().getCount() == 1
        assert doc.getEndnotes().getCount() == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_unrecorded_note_delete_reports_deleted_notes_uno(ctx, doc):
    """Unrecorded apply_content writes that delete notes report deleted_notes and a NOTES_DELETED warning."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _warn_codes(res: dict) -> list[str]:
        return [w.get("code") for w in res.get("warnings", [])]

    with review_mode("off"):
        # 1. Plain search, number dropped (single/multi-para doomed path).
        _seed_noted_clauses(doc, ctx)
        res = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
            content="Plain clause.\nNoted clause there.",
        )
        assert res.get("status") == "ok", res
        assert res["deleted_notes"] == ["footnote 1"], res
        assert "NOTES_DELETED" in _warn_codes(res), res
        assert doc.getFootnotes().getCount() == 0

        # 2. Plain search, number kept: no deleted_notes and no NOTES_DELETED.
        _seed_noted_clauses(doc, ctx)
        kept = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
            content="Plain clause.\nNoted1 clause there.",
        )
        assert kept.get("status") == "ok", kept
        assert "deleted_notes" not in kept, kept
        assert "NOTES_DELETED" not in _warn_codes(kept), kept

        # 3. Dropped paragraph holding a note.
        _seed_noted_clauses(doc, ctx)
        dropped = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
            content="Plain clause.",
        )
        assert dropped.get("status") == "ok", dropped
        assert dropped["deleted_notes"] == ["footnote 1"], dropped
        assert "NOTES_DELETED" in _warn_codes(dropped), dropped

        # 4. Emptied paragraphs holding a note.
        _seed_noted_clauses(doc, ctx)
        emptied = tool.execute(
            tctx,
            target="search",
            old_content="Plain clause.\nNoted1 clause here.",
            content="",
        )
        assert emptied.get("status") == "ok", emptied
        assert emptied["deleted_notes"] == ["footnote 1"], emptied
        assert "NOTES_DELETED" in _warn_codes(emptied), emptied

        # 5. Labels are read before deleting, so two footnotes report pre-renumbering marks.
        reset_body(doc, ctx, "Alpha clause and Beta clause.")
        fn1 = doc.createInstance("com.sun.star.text.Footnote")
        text.insertTextContent(find_first(doc, "Alpha").getEnd(), fn1, False)
        fn1.getText().setString("A body.")
        fn2 = doc.createInstance("com.sun.star.text.Footnote")
        text.insertTextContent(find_first(doc, "Beta").getEnd(), fn2, False)
        fn2.getText().setString("B body.")
        two = tool.execute(
            tctx,
            target="search",
            old_content="Alpha1 clause and Beta2 clause.",
            content="Alpha clause and Beta clause.",
        )
        assert two.get("status") == "ok", two
        assert two["deleted_notes"] == ["footnote 1", "footnote 2"], two
        assert "NOTES_DELETED" in _warn_codes(two), two
        assert doc.getFootnotes().getCount() == 0

        # 6. Plain regex with all_matches deletes both footnote and endnote.
        _seed_noted_clauses(doc, ctx)
        rex_all = tool.execute(
            tctx,
            target="search",
            old_content=r"(Noted|Ended).* clause",
            content="Marked clause",
            regex=True,
            all_matches=True,
        )
        assert rex_all.get("status") == "ok", rex_all
        assert sorted(rex_all["deleted_notes"]) == ["endnote i", "footnote 1"], rex_all
        assert "NOTES_DELETED" in _warn_codes(rex_all), rex_all

        # 7. With all_matches, each note is named by the number it had before the edit.
        def _seed_two_notes() -> None:
            reset_body(doc, ctx, "Alpha clause.", "Beta clause.")
            for word in ("Alpha", "Beta"):
                note = doc.createInstance("com.sun.star.text.Footnote")
                text.insertTextContent(find_first(doc, word).getEnd(), note, False)
                note.getText().setString(f"{word} body.")

        _seed_two_notes()
        ordered = tool.execute(
            tctx,
            target="search",
            old_content=r"(Alpha|Beta). clause",
            content="<b>Changed</b> clause",
            regex=True,
            all_matches=True,
        )
        assert ordered.get("status") == "ok", ordered
        assert ordered["deleted_notes"] == ["footnote 2", "footnote 1"], ordered

        # A replacement holding a later note's number keeps that note.
        _seed_two_notes()
        numbered = tool.execute(
            tctx,
            target="search",
            old_content=r"(Alpha|Beta). clause",
            content="Changed2 clause",
            regex=True,
            all_matches=True,
        )
        assert numbered.get("status") == "ok", numbered
        assert numbered["deleted_notes"] == ["footnote 1"], numbered
        assert doc.getFootnotes().getCount() == 1

        # 8. HTML regex.
        _seed_noted_clauses(doc, ctx)
        html_rex = tool.execute(
            tctx,
            target="search",
            old_content=r"Noted.*here\.",
            content="<b>Changed</b> clause here.",
            regex=True,
        )
        assert html_rex.get("status") == "ok", html_rex
        assert html_rex["deleted_notes"] == ["footnote 1"], html_rex
        assert "NOTES_DELETED" in _warn_codes(html_rex), html_rex

        # 9. HTML anchor.
        _seed_noted_clauses(doc, ctx)
        html_anc = tool.execute(
            tctx,
            target="search",
            start_anchor="Noted",
            end_anchor="here.",
            content="<i>Changed</i> here.",
        )
        assert html_anc.get("status") == "ok", html_anc
        assert html_anc["deleted_notes"] == ["footnote 1"], html_anc
        assert "NOTES_DELETED" in _warn_codes(html_anc), html_anc

        # 10. HTML selection.
        _seed_noted_clauses(doc, ctx)
        p1 = body_paragraphs(text)[1]
        sel = text.createTextCursorByRange(p1.getStart())
        sel.gotoRange(p1.getEnd(), True)
        doc.getCurrentController().select(sel)
        html_sel = tool.execute(tctx, target="selection", content="<b>Marked</b>")
        assert html_sel.get("status") == "ok", html_sel
        assert html_sel["deleted_notes"] == ["footnote 1"], html_sel
        assert "NOTES_DELETED" in _warn_codes(html_sel), html_sel


@native_test
@with_native_doc("writer")
def test_full_document_adjacent_tables_before_kept_list_report_no_numbering_loss_uno(ctx, doc):
    """The paragraph that keeps two tables apart does not shift which paragraphs are compared."""
    tctx = native_writer_tool_context(doc, ctx)
    table = "<table><tr><td>x</td></tr></table>"
    items = "<ol><li>one</li><li>two</li><li>three</li></ol>"
    for recording in (False, True):
        for between in ("", "<p></p>", "<p>&nbsp;</p>"):
            reset_body(doc, ctx, "one", "two", "three")
            for para in body_paragraphs(doc.getText()):
                para.setPropertyValue("NumberingStyleName", "Numbering 123")
            doc.setPropertyValue("RecordChanges", recording)
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=[table + between + table + items])
            assert res.get("status") == "ok", res
            assert not any(w.get("code") == "NUMBERING_LOST" for w in res.get("warnings") or []), (recording, between, res)
    doc.setPropertyValue("RecordChanges", False)


def _read_line(tctx, needle: str) -> str:
    """The one line of a full ``get_content`` read that holds *needle*."""
    content = GetDocumentContent().execute(tctx, scope="full")["content"]
    return next(line.strip() for line in content.splitlines() if needle in line)


@native_test(nightly=True)
@with_native_doc("writer")
def test_rewrite_keeps_whole_paragraph_underline_and_letter_spacing_uno(ctx, doc):
    """Underline and kerning set on a whole paragraph are read and survive a rewrite of that paragraph."""
    tctx = native_writer_tool_context(doc, ctx)
    doc.setPropertyValue("RecordChanges", False)
    cases = (
        ("Standard", "", {"CharUnderline": 1}),
        ("Heading 1", "", {"CharUnderline": 1}),
        ("Standard", "Numbering 123", {"CharUnderline": 1}),
        ("Standard", "", {"CharKerning": 100}),
        ("Standard", "", {"CharUnderline": 1, "CharStrikeout": 1}),
        ("Standard", "", {"CharUnderline": 2}),
    )
    for style, numbering, props in cases:
        reset_body(doc, ctx, "Lead", "Middle words here", "Tail")
        para = body_paragraphs(doc.getText())[1]
        para.setPropertyValue("ParaStyleName", style)
        if numbering:
            para.setPropertyValue("NumberingStyleName", numbering)
        cursor = doc.getText().createTextCursorByRange(para.getStart())
        cursor.gotoEndOfParagraph(True)
        for name, value in props.items():
            cursor.setPropertyValue(name, value)

        line = _read_line(tctx, "Middle words here")
        # A selection read goes through a scratch copy, which has to report the same formatting.
        doc.getCurrentController().select(cursor)
        selected = GetDocumentContent().execute(pinned_writer_tool_context(doc, ctx), scope="selection")["content"]
        for name, css in (("CharUnderline", "text-decoration:underline"), ("CharKerning", "letter-spacing:")):
            assert name not in props or css in selected, (style, numbering, name, selected)
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content=line, content=[line.replace("words", "terms")]
        )
        assert res.get("status") == "ok", (style, numbering, props, line, res)

        after = body_paragraphs(doc.getText())[1]
        assert after.getString() == "Middle terms here", (style, numbering, props, line)
        check = doc.getText().createTextCursorByRange(after.getStart())
        check.gotoEndOfParagraph(True)
        for name, value in props.items():
            got = check.getPropertyValue(name)
            if name == "CharKerning":
                assert abs(got - value) <= 1, (line, got)
            else:
                assert got == value, (style, numbering, name, line, got)


@native_test
@with_native_doc("writer")
def test_rewrite_keeps_underline_in_a_table_cell_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    reset_body(doc, ctx, "Lead")
    table = insert_named_table(doc, "Cells", 1, 1, {"A1": "Middle words here"})
    cell = table.getCellByName("A1")
    cursor = cell.createTextCursor()
    cursor.gotoEnd(True)
    cursor.setPropertyValue("CharUnderline", 1)

    line = _read_line(tctx, "Middle words here")
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content=line, content=[line.replace("words", "terms")]
    )

    assert res.get("status") == "ok", (line, res)
    check = cell.createTextCursor()
    check.gotoEnd(True)
    assert (check.getString(), check.getPropertyValue("CharUnderline")) == ("Middle terms here", 1), line


@native_test
@with_native_doc("writer")
def test_rewrite_keeps_underline_on_the_unstruck_word_of_a_struck_paragraph_uno(ctx, doc):
    """Cancelling the paragraph's strikethrough on a word must not cancel its underline."""
    tctx = native_writer_tool_context(doc, ctx)
    for underline_on_word in (1, 0):
        reset_body(doc, ctx, "Lead", "Middle words here", "Tail")
        para = body_paragraphs(doc.getText())[1]
        cursor = doc.getText().createTextCursorByRange(para.getStart())
        cursor.gotoEndOfParagraph(True)
        cursor.setPropertyValue("CharUnderline", 1)
        cursor.setPropertyValue("CharStrikeout", 1)
        word = doc.getText().createTextCursorByRange(para.getStart())
        word.goRight(6, True)
        word.setPropertyValue("CharStrikeout", 0)
        word.setPropertyValue("CharUnderline", underline_on_word)

        line = _read_line(tctx, "words here")
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content=line, content=[line.replace("words", "terms")]
        )

        assert res.get("status") == "ok", (line, res)
        check = doc.getText().createTextCursorByRange(body_paragraphs(doc.getText())[1].getStart())
        check.goRight(6, True)
        assert check.getPropertyValue("CharUnderline") == underline_on_word, line
        assert check.getPropertyValue("CharStrikeout") == 0, line


@native_test
@with_native_doc("writer")
def test_strike_turned_off_inside_a_struck_character_style_uno(ctx, doc):
    style = doc.createInstance("com.sun.star.style.CharacterStyle")
    doc.getStyleFamilies().getByName("CharacterStyles").insertByName("Struck", style)
    style.setPropertyValue("CharStrikeout", 1)
    body = doc.getText()
    body.setString("Options under any equity plan are out.")
    words = body.createTextCursor()
    words.gotoStart(False)
    words.goRight(14, False)
    words.goRight(15, True)
    words.setPropertyValue("CharStyleName", "Struck")
    words.setPropertyValue("CharStrikeout", 0)

    html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    args = {"target": "full_document", "content": html}
    assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"

    words = body.createTextCursor()
    words.gotoStart(False)
    words.goRight(20, False)
    words.goRight(3, True)
    assert words.getPropertyValue("CharStrikeout") == 0, html


@native_test
@with_native_doc("writer")
def test_strike_turned_off_keeps_enclosing_underline_uno(ctx, doc):
    """Turning off strikethrough inside a struck character style preserves the effective enclosing underline (or absence of one)."""
    for para_style, char_style, link, link_ul, underline in (
        (None, "StruckUnder", None, None, 1),
        (None, "Struck", (14, 15), None, 1),
        ("UnderPara", "Struck", None, None, 1),
        ("UnderPara", "StruckNoUnder", None, None, 0),
        (None, "StruckNoUnder", (14, 15), None, 1),
        (None, "StruckNoUnder", (6, 28), None, 0),
        (None, "StruckUnder", (6, 28), 0, 1),
    ):
        _clear_body(doc)
        families = doc.getStyleFamilies()
        for fam, name, strike, ul in (
            ("Character", "Struck", 1, None),
            ("Character", "StruckNoUnder", 1, 0),
            ("Character", "StruckUnder", 1, 1),
            ("Paragraph", "UnderPara", 0, 1),
        ):
            container = families.getByName(fam + "Styles")
            if not container.hasByName(name):
                st = doc.createInstance(f"com.sun.star.style.{fam}Style")
                container.insertByName(name, st)
                if strike:
                    st.setPropertyValue("CharStrikeout", 1)
                if ul is not None:
                    st.setPropertyValue("CharUnderline", ul)
        internet_link = families.getByName("CharacterStyles").getByName("Internet link")
        saved_link_ul = internet_link.getPropertyValue("CharUnderline")
        try:
            if link_ul is not None:
                internet_link.setPropertyValue("CharUnderline", link_ul)
            body = doc.getText()
            body.setString("Options under any equity plan are out.")
            words = body.createTextCursor()
            words.gotoStart(False)
            words.goRight(14, False)
            words.goRight(15, True)
            if para_style:
                words.setPropertyValue("ParaStyleName", para_style)
            if link is not None:
                link_cur = body.createTextCursor()
                link_cur.gotoStart(False)
                link_cur.goRight(link[0], False)
                link_cur.goRight(link[1], True)
                link_cur.setPropertyValue("HyperLinkURL", "https://example.com/")
            words.setPropertyValue("CharStyleName", char_style)
            words.setPropertyValue("CharStrikeout", 0)

            before = body.createTextCursor()
            before.gotoStart(False)
            before.goRight(20, False)
            before.goRight(3, True)
            assert before.getPropertyValue("CharUnderline") == underline, (para_style, char_style, link, link_ul)

            html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
            args = {"target": "full_document", "content": html}
            assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"
        finally:
            if link_ul is not None:
                internet_link.setPropertyValue("CharUnderline", saved_link_ul)

        check = body.createTextCursor()
        check.gotoStart(False)
        check.goRight(20, False)
        check.goRight(3, True)
        assert check.getPropertyValue("CharStrikeout") == 0, (para_style, char_style, link, link_ul, html)
        assert check.getPropertyValue("CharUnderline") == underline, (para_style, char_style, link, link_ul, html)


@native_test
@with_native_doc("writer")
def test_edge_soft_hyphen_growth_stays_out_of_another_authors_change_uno(ctx, doc):
    """A struck or inserted ``old~`` / ``new~`` before the live hyphen does not get the edit refused."""
    tctx = native_writer_tool_context(doc, ctx)
    shy = "\u00ad"
    for kind in ("struck", "inserted"):
        if kind == "struck":
            reset_body(doc, ctx, f"old{shy}{shy}Request for repairs")
            strike_substring(doc, doc.getText(), f"old{shy}", ctx=ctx, author="Alice")
            expected = f"old{shy}{shy}Request for fixes"
        else:
            reset_body(doc, ctx, f"{shy}Request for repairs")
            with recording_as(doc, ctx):
                doc.getText().insertString(doc.getText().getStart(), f"new{shy}", False)
            expected = f"new{shy}{shy}Request for fixes"

        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content=f"{shy}Request for repairs", content=[f"{shy}Request for fixes"]
        )

        assert res.get("status") == "ok", (kind, res)
        assert body_texts(doc.getText()) == [expected], kind
        assert len(list_redlines(doc)) == 1, kind


@native_test
@with_native_doc("writer")
def test_all_matches_keeps_both_replacements_around_a_shared_soft_hyphen_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    shy = "\u00ad"
    reset_body(doc, ctx, f"foo{shy}foo{shy}")

    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content=f"foo{shy}", content=[f"<b>bar</b>{shy}"], all_matches=True
    )

    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == [f"bar{shy}bar{shy}"], res

    # Here the grown ranges would overlap, so both matches stay as found.
    reset_body(doc, ctx, f"{shy}foo{shy}foo{shy}")
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content=f"{shy}foo{shy}", content=[f"{shy}<b>bar</b>{shy}"], all_matches=True
    )

    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == [f"{shy}{shy}bar{shy}{shy}{shy}bar{shy}{shy}"], res


@native_test
@with_native_doc("writer")
def test_all_matches_html_keeps_every_touching_replacement_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)

    for body, old, new, expected in (
        ("Pay [X][X] now", "[X]", "<b>10</b>", "Pay 1010 now"),
        ("Say foofoofoo bar.", "foo", "<b>qux</b>", "Say quxquxqux bar."),
    ):
        reset_body(doc, ctx, body)
        res = ApplyDocumentContent().execute(tctx, target="search", old_content=old, content=[new], all_matches=True)

        assert res.get("status") == "ok", res
        assert body_texts(doc.getText()) == [expected], res


@native_test
@with_native_doc("writer")
def test_dry_run_previews_the_range_with_its_edge_soft_hyphens_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    shy = "\u00ad"
    needle = f"{shy}Request for repairs{shy}"
    reset_body(doc, ctx, f"{shy}{shy}Request for repairs{shy}")

    preview = ApplyDocumentContent().execute(tctx, target="search", old_content=needle, content=["x"], dry_run=True)
    res = ApplyDocumentContent().execute(tctx, target="search", old_content=needle, content=["x"])

    assert [row["text"] for row in preview["replaceable"]] == [needle], preview
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == [f"{shy}x"], res


@native_test
@with_native_doc("writer")
def test_selection_read_reports_paragraph_underline_and_spacing_beside_a_bold_word_uno(ctx, doc):
    """With a second run in the paragraph, the scratch copy still reports both on the paragraph."""
    reset_body(doc, ctx, "Lead", "Middle words here", "Tail")
    para = body_paragraphs(doc.getText())[1]
    cursor = doc.getText().createTextCursorByRange(para.getStart())
    cursor.gotoEndOfParagraph(True)
    cursor.setPropertyValue("CharUnderline", 1)
    cursor.setPropertyValue("CharKerning", 100)
    word = doc.getText().createTextCursorByRange(para.getStart())
    word.goRight(6, True)
    word.setPropertyValue("CharWeight", 150.0)
    doc.getCurrentController().select(cursor)

    tctx = pinned_writer_tool_context(doc, ctx)
    selected = GetDocumentContent().execute(tctx, scope="selection")["content"]

    start = selected[: selected.index(">") + 1]
    assert "text-decoration:underline" in start and "letter-spacing:" in start, selected


@native_test
@with_native_doc("writer")
def test_rewrite_does_not_double_edge_soft_hyphens_uno(ctx, doc):
    """Search ignores soft hyphens, so the replaced range takes in the ones old_content names."""
    tctx = native_writer_tool_context(doc, ctx)
    doc.setPropertyValue("RecordChanges", False)
    shy = "\u00ad"
    for lead, trail, markup in (
        (shy, "", False),
        ("", shy, False),
        (shy + shy, shy, False),
        (shy, shy, True),
    ):
        reset_body(doc, ctx, "Lead", f"{lead}Request for repairs{trail}", "Tail")
        old = f"{lead}Request for repairs{trail}"
        new = f"{lead}Request for fixes{trail}"
        if markup:
            old, new = f"<p>{old}</p>", f"<p>{new}</p>"
        res = ApplyDocumentContent().execute(tctx, target="search", old_content=old, content=[new])
        assert res.get("status") == "ok", (lead, trail, markup, res)
        assert body_texts(doc.getText()) == ["Lead", f"{lead}Request for fixes{trail}", "Tail"], (lead, trail, markup)


def _seed_contents_table_paragraph(doc, ctx, *, lead: list[str], style: str):
    """*lead* paragraphs, a contents list titled "Contents", a table, and the paragraph "Amber p3" in *style*."""
    reset_body(doc, ctx, *lead, "", "Amber p3")
    text = doc.getText()
    paras = body_paragraphs(text)
    # Updated before the table exists and before the heading style is set, so the list has no
    # entry that the search would also find.
    insert_toc(doc, paras[len(lead)].getStart()).update()
    empty = next(p for p in body_paragraphs(text) if p.getString() == "")
    insert_named_table(doc, "T1", 1, 1, at=empty.getStart())
    next(p for p in body_paragraphs(text) if p.getString() == "").dispose()
    target = next(p for p in body_paragraphs(text) if p.getString() == "Amber p3")
    target.setPropertyValue("ParaStyleName", style)


def _paragraph_styles(doc):
    return [(p.getString(), p.getPropertyValue("ParaStyleName")) for p in body_paragraphs(doc.getText())]


@native_test(nightly=True)
def test_rewrite_after_contents_list_and_table_styles_the_new_paragraph_uno(ctx):
    """A contents list and a table before the insert point leave no cursor one step left of it."""
    cases = [
        ([], "Standard", "replace", '<p data-lo-style="Quotations">New <b>words</b></p>'),
        (["Intro"], "Standard", "replace", '<p data-lo-style="Quotations">New <b>words</b></p>'),
        ([], "Heading 1", "replace", '<p data-lo-style="Quotations">New <b>words</b></p>'),
        ([], "Standard", "before", '<p data-lo-style="Quotations">New <b>words</b></p>'),
        (["Intro"], "Standard", "before", '<p data-lo-style="Quotations">New <b>words</b></p>'),
        ([], "Standard", "replace", '<table><tr><td>x</td></tr></table><p data-lo-style="Quotations">New words</p>'),
        ([], "Standard", "after", '<p data-lo-style="Quotations">New <b>words</b></p>'),
    ]
    for recording, (lead, style, position, content) in itertools.product((False, True), cases):
        case = (recording, lead, style, position, content)
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            tctx = native_writer_tool_context(doc, ctx)
            _seed_contents_table_paragraph(doc, ctx, lead=lead, style=style)
            before = _paragraph_styles(doc)
            assert ("Contents", "Contents Heading") in before, (case, before)
            doc.setPropertyValue("RecordChanges", recording)

            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="Amber p3", position=position, content=content
            )

            assert res.get("status") == "ok", (case, res)
            after = _paragraph_styles(doc)
            assert ("Contents", "Contents Heading") in after, (case, after)
            assert ("New words", "Quotations") in after, (case, after)
            if position != "replace":
                assert ("Amber p3", style) in after, (case, after)

            doc.getUndoManager().undo()
            assert _paragraph_styles(doc) == before, (case, _paragraph_styles(doc))
            assert doc.getTextTables().getElementNames() == ("T1",), case


def _shape_runs(xtext):
    return [
        (port.getString(), float(port.getPropertyValue("CharWeight")))
        for _para, portions in settled_text(xtext)
        for port in portions
    ]


def _add_writer_rect_shape(doc, name, *, is_text_box=False):
    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shape.setName(name)
    shape.setSize(Size(6000, 2000))
    shape.setPosition(Point(1000, 1000))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(doc.getText().getStart(), shape, False)
    if is_text_box:
        shape.setPropertyValue("TextBox", True)
        return shape, shape.getPropertyValue("TextBoxContent").getText()
    return shape, shape.getText()


@native_test
@with_native_doc("writer", reuse=False)
def test_drawing_shape_text_replace_undo_all_matches_and_markup_warning_uno(ctx, doc):
    """Drawing-shape replace supports Undo/Redo (preserving bold runs), all_matches, and markup warnings; text boxes stay on the Writer path."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    um = doc.getUndoManager()

    with review_mode("off"):
        # 1. Single match in a drawing shape with a bold run: Undo restores text and runs, Redo reapplies.
        shape, xtext = _add_writer_rect_shape(doc, "PlainShape")
        cur = xtext.createTextCursor()
        cur.setPropertyValue("CharWeight", NORMAL)
        xtext.insertString(cur, "Keep ", False)
        cur.gotoEnd(False)
        cur.setPropertyValue("CharWeight", BOLD)
        xtext.insertString(cur, "bold", False)
        cur.gotoEnd(False)
        cur.setPropertyValue("CharWeight", NORMAL)
        xtext.insertString(cur, " end", False)

        before_runs = _shape_runs(xtext)
        assert any(txt == "bold" and w == float(BOLD) for txt, w in before_runs), before_runs
        um.clear()

        settle_urp()
        res = tool.execute(tctx, target="search", old_content="bold", content="new")
        assert res.get("status") == "ok", res
        assert res.get("replaced_count") == 1, res
        assert "warnings" not in res, res
        assert xtext.getString() == "Keep new end"
        assert len(um.getAllUndoActionTitles()) == 1, um.getAllUndoActionTitles()

        um.undo()
        assert xtext.getString() == "Keep bold end"
        assert _shape_runs(xtext) == before_runs

        settle_urp()
        um.redo()
        assert xtext.getString() == "Keep new end"

        # 2. all_matches=True replaces every match in the shape (last to first) in one Undo step.
        xtext.setString("")
        cur = xtext.createTextCursor()
        cur.setPropertyValue("CharWeight", NORMAL)
        xtext.insertString(cur, "Dup ", False)
        cur.gotoEnd(False)
        cur.setPropertyValue("CharWeight", BOLD)
        xtext.insertString(cur, "dup", False)
        cur.gotoEnd(False)
        cur.setPropertyValue("CharWeight", NORMAL)
        xtext.insertString(cur, " dup", False)

        before_dup_runs = _shape_runs(xtext)
        um.clear()

        settle_urp()
        res_all = tool.execute(tctx, target="search", old_content="dup", content="longer", all_matches=True)
        assert res_all.get("status") == "ok", res_all
        assert res_all.get("replaced_count") == 3, res_all
        assert "Replaced 3 occurrences" in res_all.get("message", ""), res_all
        assert xtext.getString() == "longer longer longer"
        assert len(um.getAllUndoActionTitles()) == 1, um.getAllUndoActionTitles()

        um.undo()
        assert xtext.getString() == "Dup dup dup"
        assert _shape_runs(xtext) == before_dup_runs

        settle_urp()
        um.redo()
        assert xtext.getString() == "longer longer longer"

        # 3. HTML formatting in content warns that formatting was not applied.
        res_fmt = tool.execute(tctx, target="search", old_content="longer", content="<b>new</b>")
        assert res_fmt.get("status") == "ok", res_fmt
        assert res_fmt.get("replaced_count") == 1, res_fmt
        warnings = res_fmt.get("warnings") or []
        assert any(isinstance(w, dict) and w.get("code") == "SHAPE_FORMATTING_DROPPED" for w in warnings), res_fmt
        assert xtext.getString() == "new longer longer"

        # 4. A text field that shifts either end of any match refuses cleanly, even when an empty
        # field and a two-character field cancel out by the last match.
        for parts, old_content, all_matches in (
            ([("text", "See "), ("field", "linktext"), ("text", " dup and dup end")], "dup", True),
            ([("field", "12345"), ("text", "dup dup dup dup")], "dup", False),
            ([("text", "dup "), ("field", ""), ("text", "dup "), ("field", "ab"), ("text", " dup")], "dup", True),
            ([("field", "ab"), ("text", "x"), ("field", ""), ("text", "yy")], "x", False),
        ):
            xtext.setString("")
            cur = xtext.createTextCursor()
            for kind, value in parts:
                if kind == "text":
                    xtext.insertString(cur, value, False)
                else:
                    field = doc.createInstance("com.sun.star.text.TextField.URL")
                    field.setPropertyValue("URL", "https://example.com" if value else "")
                    field.setPropertyValue("Representation", value)
                    xtext.insertTextContent(cur, field, False)
                cur.gotoEnd(False)
            expected_text = "".join(value for _kind, value in parts)
            assert xtext.getString() == expected_text
            um.clear()

            res_field = tool.execute(
                tctx, target="search", old_content=old_content, content="NEW", all_matches=all_matches
            )
            assert res_field.get("status") == "error", (expected_text, res_field)
            assert res_field.get("code") == "SHAPE_TEXT_NEEDS_DELEGATION", (expected_text, res_field)
            assert res_field.get("replaced_count") == 0, (expected_text, res_field)
            assert xtext.getString() == expected_text

        # 5. Word text box inside a shape stays on the Writer path (formats bold, no review_bypassed).
        _tb_shape, tb_text = _add_writer_rect_shape(doc, "BoxShape", is_text_box=True)
        tb_text.setString("Box target text")
        um.clear()

        res_tb = tool.execute(tctx, target="search", old_content="target", content="<b>bolded</b>")
        assert res_tb.get("status") == "ok", res_tb
        assert "review_bypassed" not in res_tb, res_tb
        assert tb_text.getString() == "Box bolded text"
        assert any(txt == "bolded" and w == float(BOLD) for txt, w in _shape_runs(tb_text)), _shape_runs(tb_text)
        um.undo()
        assert tb_text.getString() == "Box target text"
        um.redo()
        assert tb_text.getString() == "Box bolded text"

        # 6. all_matches=True across two plain drawing shapes uses a single Undo step.
        _second_shape, second_text = _add_writer_rect_shape(doc, "SecondPlainShape")
        xtext.setString("First tokx and tokx")
        second_text.setString("Second tokx")
        um.clear()

        settle_urp()
        res_multi = tool.execute(tctx, target="search", old_content="tokx", content="repz", all_matches=True)
        assert res_multi.get("status") == "ok", res_multi
        assert res_multi.get("replaced_count") == 3, res_multi
        assert xtext.getString() == "First repz and repz"
        assert second_text.getString() == "Second repz"
        assert len(um.getAllUndoActionTitles()) == 1, um.getAllUndoActionTitles()

        um.undo()
        assert xtext.getString() == "First tokx and tokx"
        assert second_text.getString() == "Second tokx"

        settle_urp()
        um.redo()
        assert xtext.getString() == "First repz and repz"
        assert second_text.getString() == "Second repz"
