# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for field_restore flattened-field preservation on recorded writes."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import uno

from plugin.doc.text_helpers import iter_elements, iter_portions, textfield_service_name
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, pinned_writer_tool_context, with_native_doc
from plugin.writer import field_restore
from plugin.writer.range_copy import copy_field_into
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from tests.writer import corpus_fixture
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    body_paragraphs,
    clear_bookmarks,
    insert_named_table,
    reject_all_changes,
    review_mode,
    seed_styled_body,
)
from tests.writer.roundtrip import block_span_for
from tests.writer.test_corpus_uno import _opened


def _insert_user_field(
    doc: Any, host_text: Any, at: Any, name: str = "ClientName", content: str = "Acme Ltd"
) -> Any:
    user = doc.createInstance("com.sun.star.text.textfield.User")
    masters = doc.getTextFieldMasters()
    master_key = f"com.sun.star.text.fieldmaster.User.{name}"
    if masters.hasByName(master_key):
        master = masters.getByName(master_key)
    else:
        master = doc.createInstance("com.sun.star.text.fieldmaster.User")
        master.setPropertyValue("Name", name)
    master.setPropertyValue("Content", content)
    user.attachTextFieldMaster(master)
    host_text.insertTextContent(at, user, False)
    return user


def _seed_user_and_xref_doc(doc: Any) -> None:
    text = doc.getText()
    seed_styled_body(
        doc,
        [
            ("Heading 1", "Definitions"),
            ("Standard", "HOST client  end, see Clause  of this."),
            ("Standard", "Closing."),
        ],
    )
    clear_bookmarks(doc)
    paras = body_paragraphs(text)
    add_range_bookmark(doc, text, paras[0].getStart(), paras[0].getEnd(), "_Ref100")

    # Insert the later field first so the earlier offset stays exact.
    xref_cur = text.createTextCursorByRange(paras[1].getStart())
    xref_cur.goRight(len("HOST client  end, see Clause "), False)
    xref = doc.createInstance("com.sun.star.text.textfield.GetReference")
    uno.invoke(xref, "setPropertyValue", ("ReferenceFieldSource", uno.Any("short", 2)))
    uno.invoke(xref, "setPropertyValue", ("ReferenceFieldPart", uno.Any("short", 2)))
    xref.setPropertyValue("SourceName", "_Ref100")
    text.insertTextContent(xref_cur, xref, False)

    user_cur = text.createTextCursorByRange(paras[1].getStart())
    user_cur.goRight(len("HOST client "), False)
    user = _insert_user_field(doc, text, user_cur)
    user.getAnchor().setPropertyValue("CharWeight", 150.0)

    doc.getTextFields().refresh()
    assert body_paragraphs(text)[1].getString() == "HOST client Acme Ltd end, see Clause Definitions of this."


def _count_flattened_fields(doc: Any) -> dict[str, int]:
    counts = {
        "com.sun.star.text.textfield.User": 0,
        "com.sun.star.text.textfield.GetReference": 0,
    }
    for fld in iter_elements(doc.getTextFields().createEnumeration()):
        svc = textfield_service_name(fld)
        if svc in counts:
            counts[svc] += 1
    return counts


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_block_write_keeps_user_field_and_cross_reference_uno(ctx: Any, doc: Any) -> None:
    """Recorded whole-paragraph and full_document HTML writes keep User and GetReference fields without trailing nbsp."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    expected_accepted = "HOSTx client Acme Ltd end, see Clause Definitions of this."
    expected_rejected = "HOST client Acme Ltd end, see Clause Definitions of this."

    with review_mode("off"):
        for shape in ("search", "full_document"):
            for mode in ("accept", "reject"):
                _seed_user_and_xref_doc(doc)
                read = GetDocumentContent().execute(tctx)
                assert read.get("status") == "ok", read
                html = read["content"]
                assert isinstance(html, str), type(html)

                doc.setPropertyValue("RecordChanges", True)
                if shape == "search":
                    span = block_span_for(html, "HOST client")
                    assert span is not None, html
                    old_block = span[2]
                    res = ApplyDocumentContent().execute(
                        tctx,
                        target="search",
                        old_content=old_block,
                        content=old_block.replace("HOST", "HOSTx", 1),
                    )
                else:
                    res = ApplyDocumentContent().execute(
                        tctx,
                        target="full_document",
                        content=html.replace("HOST", "HOSTx", 1),
                    )
                assert res.get("status") == "ok", (shape, mode, res)

                pending_paras = [p.getString() for p in body_paragraphs(text) if "HOSTx" in p.getString()]
                assert len(pending_paras) == 1, (shape, mode, [p.getString() for p in body_paragraphs(text)])
                assert "\xa0" not in pending_paras[0], (shape, mode, pending_paras[0])

                if mode == "accept":
                    accept_all_changes(doc, ctx)
                    doc.getTextFields().refresh()
                    paras = body_paragraphs(text)
                    target = next((p for p in paras if "HOSTx" in p.getString()), None)
                    assert target is not None, (shape, [p.getString() for p in paras])
                    assert target.getString() == expected_accepted, (shape, target.getString())

                    portions = list(iter_portions(target.createEnumeration()))
                    seen_user = False
                    seen_xref = False
                    for idx, (portion, kind) in enumerate(portions):
                        if kind != "TextField":
                            continue
                        fld = portion.getPropertyValue("TextField")
                        svc = textfield_service_name(fld)
                        pres = fld.getPresentation(False)
                        after_text = next(
                            (p for p, k in portions[idx + 1 :] if k == "Text" and p.getString()),
                            None,
                        )
                        assert after_text is not None, (shape, svc)
                        assert after_text.getString().startswith(" "), (shape, svc, after_text.getString())
                        assert after_text.getPropertyValue("CharWeight") != 150.0, (
                            shape,
                            svc,
                            after_text.getPropertyValue("CharWeight"),
                        )
                        if svc == "com.sun.star.text.textfield.User":
                            seen_user = True
                            assert pres == "Acme Ltd", (shape, pres)
                            assert portion.getPropertyValue("CharWeight") == 150.0, (
                                shape,
                                portion.getPropertyValue("CharWeight"),
                            )
                        elif svc == "com.sun.star.text.textfield.GetReference":
                            seen_xref = True
                            assert pres == "Definitions", (shape, pres)
                            assert str(portion.getPropertyValue("HyperLinkURL") or "") == "", (
                                shape,
                                portion.getPropertyValue("HyperLinkURL"),
                            )
                    assert seen_user and seen_xref, (shape, seen_user, seen_xref)
                else:
                    reject_all_changes(doc, ctx)
                    counts = _count_flattened_fields(doc)
                    assert counts == {
                        "com.sun.star.text.textfield.User": 1,
                        "com.sun.star.text.textfield.GetReference": 1,
                    }, (shape, counts)
                    paras = body_paragraphs(text)
                    # full_document also replaces Heading 1 holding _Ref100, so Reject All drops
                    # the clipped bookmark (isDeleteMark, same as test_bookmark_restore_uno.py).
                    exp_rej = (
                        expected_rejected
                        if shape == "search"
                        else expected_rejected.replace("Definitions", "Error: Reference source not found")
                    )
                    assert paras[1].getString() == exp_rej, (shape, paras[1].getString())


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_block_write_keeps_formatted_numeric_user_field_uno(ctx: Any, doc: Any) -> None:
    """A numeric User field with a currency NumberFormat keeps its formatted text across a recorded block write."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    nf = doc.getNumberFormats()
    en_us = uno.createUnoStruct("com.sun.star.lang.Locale")
    en_us.Language = "en"
    en_us.Country = "US"
    fmt_str = "$#,##0.00"
    currency_key = nf.queryKey(fmt_str, en_us, False)
    if currency_key == -1:
        currency_key = nf.addNew(fmt_str, en_us)

    def _seed() -> None:
        seed_styled_body(
            doc,
            [
                ("Standard", "Intro."),
                ("Standard", "HOST fee  due."),
                ("Standard", "Closing."),
            ],
        )
        cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
        cur.goRight(len("HOST fee "), False)
        user = doc.createInstance("com.sun.star.text.textfield.User")
        masters = doc.getTextFieldMasters()
        master_key = "com.sun.star.text.fieldmaster.User.FeeAmount"
        if masters.hasByName(master_key):
            master = masters.getByName(master_key)
        else:
            master = doc.createInstance("com.sun.star.text.fieldmaster.User")
            master.setPropertyValue("Name", "FeeAmount")
        master.setPropertyValue("IsExpression", True)
        master.setPropertyValue("Value", 1000.0)
        user.attachTextFieldMaster(master)
        user.setPropertyValue("NumberFormat", currency_key)
        text.insertTextContent(cur, user, False)
        doc.getTextFields().refresh()
        assert body_paragraphs(text)[1].getString() == "HOST fee $1,000.00 due."

    with review_mode("off"):
        for mode in ("accept", "reject"):
            _seed()
            read = GetDocumentContent().execute(tctx)
            assert read.get("status") == "ok", read
            html = read["content"]
            assert isinstance(html, str), type(html)
            span = block_span_for(html, "HOST fee")
            assert span is not None, html
            old_block = span[2]

            doc.setPropertyValue("RecordChanges", True)
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content=old_block,
                content=old_block.replace("HOST", "HOSTx", 1),
            )
            assert res.get("status") == "ok", (mode, res)
            pending = [p.getString() for p in body_paragraphs(text) if "HOSTx" in p.getString()]
            assert len(pending) == 1 and "\xa0" not in pending[0], (mode, pending)

            if mode == "accept":
                accept_all_changes(doc, ctx)
                doc.getTextFields().refresh()
                target = body_paragraphs(text)[1]
                assert target.getString() == "HOSTx fee $1,000.00 due.", target.getString()
                user_fields = [
                    portion.getPropertyValue("TextField")
                    for portion, kind in iter_portions(target.createEnumeration())
                    if kind == "TextField"
                    and textfield_service_name(portion.getPropertyValue("TextField"))
                    == "com.sun.star.text.textfield.User"
                ]
                assert len(user_fields) == 1, user_fields
                assert user_fields[0].getPresentation(False) == "$1,000.00"
                assert user_fields[0].getPropertyValue("NumberFormat") == currency_key
            else:
                reject_all_changes(doc, ctx)
                doc.getTextFields().refresh()
                assert _count_flattened_fields(doc)["com.sun.star.text.textfield.User"] == 1
                assert body_paragraphs(text)[1].getString() == "HOST fee $1,000.00 due."


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_inline_and_partial_writes_keep_user_field_and_cross_reference_uno(ctx: Any, doc: Any) -> None:
    """Recorded anchor-range, inline/plain selection, and partial block writes keep User and GetReference fields."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    expected_rejected = "HOST client Acme Ltd end, see Clause Definitions of this."
    # Cursor units count each text field as one character.
    sel_len = len("client ") + 1 + len(" end, see Clause ") + 1 + len(" of this")
    shapes = (
        ("anchor_inline", expected_rejected),
        ("selection_inline", expected_rejected),
        ("selection_plain", "HOST clientx Acme Ltd end, see Clause Definitions of this."),
        ("selection_readback", "HOST clientx Acme Ltd end, see Clause Definitions of this."),
        ("span", "HOSTx client Acme Ltd end, see Clause Definitions of this."),
    )

    def _select_mid_para() -> Any:
        paras = body_paragraphs(text)
        cur = text.createTextCursorByRange(paras[1].getStart())
        cur.goRight(len("HOST "), False)
        cur.goRight(sel_len, True)
        doc.getCurrentController().select(cur)
        return pinned_writer_tool_context(doc, ctx)

    with review_mode("off"):
        for shape, expected_accepted in shapes:
            for mode in ("accept", "reject"):
                _seed_user_and_xref_doc(doc)
                if shape == "anchor_inline":
                    doc.setPropertyValue("RecordChanges", True)
                    res = ApplyDocumentContent().execute(
                        tctx,
                        target="search",
                        start_anchor="client",
                        end_anchor="of this",
                        content="<b>client</b> Acme Ltd end, see Clause Definitions of this",
                    )
                elif shape == "selection_inline":
                    sel_ctx = _select_mid_para()
                    doc.setPropertyValue("RecordChanges", True)
                    res = ApplyDocumentContent().execute(
                        sel_ctx,
                        target="selection",
                        content="<i>client</i> Acme Ltd end, see Clause Definitions of this",
                    )
                elif shape == "selection_plain":
                    sel_ctx = _select_mid_para()
                    doc.setPropertyValue("RecordChanges", True)
                    res = ApplyDocumentContent().execute(
                        sel_ctx,
                        target="selection",
                        content="clientx Acme Ltd end, see Clause Definitions of this",
                    )
                elif shape == "selection_readback":
                    sel_ctx = _select_mid_para()
                    read = GetDocumentContent().execute(sel_ctx, scope="selection")
                    assert read.get("status") == "ok", (shape, mode, read)
                    sel_html = read["content"]
                    assert isinstance(sel_html, str) and "client" in sel_html, (shape, sel_html)
                    doc.setPropertyValue("RecordChanges", True)
                    res = ApplyDocumentContent().execute(
                        sel_ctx,
                        target="selection",
                        content=sel_html.replace("client", "clientx", 1),
                    )
                else:
                    paras = body_paragraphs(text)
                    cur = text.createTextCursorByRange(paras[0].getStart())
                    cur.goRight(1, False)
                    end_cur = text.createTextCursorByRange(paras[2].getEnd())
                    end_cur.goLeft(1, False)
                    cur.gotoRange(end_cur, True)
                    doc.getCurrentController().select(cur)
                    sel_ctx = pinned_writer_tool_context(doc, ctx)
                    read = GetDocumentContent().execute(sel_ctx, scope="selection")
                    assert read.get("status") == "ok", (shape, mode, read)
                    span_html = read["content"]
                    assert isinstance(span_html, str) and "HOST" in span_html, (shape, span_html)
                    doc.setPropertyValue("RecordChanges", True)
                    res = ApplyDocumentContent().execute(
                        sel_ctx,
                        target="selection",
                        content=span_html.replace("HOST", "HOSTx", 1),
                    )
                assert res.get("status") == "ok", (shape, mode, res)

                assert all("\xa0" not in p.getString() for p in body_paragraphs(text)), (
                    shape,
                    mode,
                    [p.getString() for p in body_paragraphs(text)],
                )

                if mode == "accept":
                    accept_all_changes(doc, ctx)
                    doc.getTextFields().refresh()
                    target = body_paragraphs(text)[1]
                    assert target.getString() == expected_accepted, (shape, target.getString())

                    seen_user = False
                    seen_xref = False
                    for portion, kind in iter_portions(target.createEnumeration()):
                        if kind != "TextField":
                            continue
                        fld = portion.getPropertyValue("TextField")
                        svc = textfield_service_name(fld)
                        pres = fld.getPresentation(False)
                        if svc == "com.sun.star.text.textfield.User":
                            seen_user = True
                            assert pres == "Acme Ltd", (shape, pres)
                        elif svc == "com.sun.star.text.textfield.GetReference":
                            seen_xref = True
                            assert pres == "Definitions", (shape, pres)
                    assert seen_user and seen_xref, (shape, seen_user, seen_xref)
                else:
                    reject_all_changes(doc, ctx)
                    doc.getTextFields().refresh()
                    counts = _count_flattened_fields(doc)
                    assert counts == {
                        "com.sun.star.text.textfield.User": 1,
                        "com.sun.star.text.textfield.GetReference": 1,
                    }, (shape, counts)
                    assert body_paragraphs(text)[1].getString() == expected_rejected, (
                        shape,
                        body_paragraphs(text)[1].getString(),
                    )


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_search_writes_in_table_cell_keep_user_field_uno(ctx: Any, doc: Any) -> None:
    """Recorded inline, partial-block, and whole-paragraph search writes inside a table cell keep a User field."""
    tctx = native_writer_tool_context(doc, ctx)
    expected_rejected = "HOST client Acme Ltd end of this."
    cases = (
        (
            "inline",
            "client.*end",
            "<b>clientx</b> Acme Ltd end",
            "HOST clientx Acme Ltd end of this.",
        ),
        (
            "partial_block",
            "client.*end",
            "<p>clientx Acme Ltd end</p><p>second</p>",
            "HOST clientx Acme Ltd end\nsecond of this.",
        ),
        (
            "whole_paragraph",
            r"HOST.*this\.",
            "<p>HOSTx client Acme Ltd end of this.</p>",
            "HOSTx client Acme Ltd end of this.",
        ),
    )

    def _seed_cell() -> Any:
        seed_styled_body(doc, [("Standard", "Intro.")])
        table = insert_named_table(doc, "T1", 1, 1, {"A1": "HOST client  end of this."})
        cell = table.getCellByName("A1")
        cur = cell.createTextCursorByRange(cell.getStart())
        cur.goRight(len("HOST client "), False)
        _insert_user_field(doc, cell, cur)
        doc.getTextFields().refresh()
        assert cell.getString() == expected_rejected
        return cell

    with review_mode("off"):
        for shape, old_content, new_content, expected_accepted in cases:
            for mode in ("accept", "reject"):
                cell = _seed_cell()
                doc.setPropertyValue("RecordChanges", True)
                res = ApplyDocumentContent().execute(
                    tctx,
                    target="search",
                    regex=True,
                    old_content=old_content,
                    content=new_content,
                )
                assert res.get("status") == "ok", (shape, mode, res)

                if mode == "accept":
                    accept_all_changes(doc, ctx)
                    doc.getTextFields().refresh()
                    cell_paras = body_paragraphs(cell)
                    if shape == "whole_paragraph":
                        assert cell_paras[0].getString() == expected_accepted, (
                            shape,
                            [p.getString() for p in cell_paras],
                        )
                    else:
                        joined = "\n".join(p.getString() for p in cell_paras)
                        assert joined == expected_accepted, (shape, joined)

                    user_fields = [
                        portion.getPropertyValue("TextField")
                        for para in cell_paras
                        for portion, kind in iter_portions(para.createEnumeration())
                        if kind == "TextField"
                        and textfield_service_name(portion.getPropertyValue("TextField"))
                        == "com.sun.star.text.textfield.User"
                    ]
                    assert len(user_fields) == 1, (shape, user_fields)
                    assert user_fields[0].getPresentation(False) == "Acme Ltd", (
                        shape,
                        user_fields[0].getPresentation(False),
                    )
                else:
                    reject_all_changes(doc, ctx)
                    doc.getTextFields().refresh()
                    assert cell.getString() == expected_rejected, (shape, cell.getString())
                    assert _count_flattened_fields(doc)["com.sun.star.text.textfield.User"] == 1, (
                        shape,
                        _count_flattened_fields(doc),
                    )


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_search_write_after_spanning_deletion_keeps_user_field_uno(ctx: Any, doc: Any) -> None:
    """A recorded partial write starting after a multi-paragraph deletion still restores a live User field."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _seed() -> None:
        seed_styled_body(
            doc,
            [
                ("Standard", "Alpha one two"),
                ("Standard", "three four  five"),
            ],
        )
        paras = body_paragraphs(text)
        field_cur = text.createTextCursorByRange(paras[1].getStart())
        field_cur.goRight(len("three four "), False)
        _insert_user_field(doc, text, field_cur, content="Acme")
        doc.getTextFields().refresh()
        assert body_paragraphs(text)[1].getString() == "three four Acme five"

        doc.setPropertyValue("RecordChanges", True)
        paras = body_paragraphs(text)
        del_start = text.createTextCursorByRange(paras[0].getStart())
        del_start.goRight(len("Alpha "), False)
        del_end = text.createTextCursorByRange(paras[1].getStart())
        del_end.goRight(len("three "), False)
        del_start.gotoRange(del_end, True)
        del_start.setString("")
        assert doc.getRedlines().getCount() == 1

    with review_mode("off"):
        for mode in ("accept", "reject"):
            _seed()
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                regex=True,
                old_content="our.*five",
                content="<b>ourx</b> Acme five",
            )
            assert res.get("status") == "ok", (mode, res)

            if mode == "accept":
                accept_all_changes(doc, ctx)
                doc.getTextFields().refresh()
                paras = body_paragraphs(text)
                assert [p.getString() for p in paras] == ["Alpha fourx Acme five"], [
                    p.getString() for p in paras
                ]
                user_fields = [
                    portion.getPropertyValue("TextField")
                    for portion, kind in iter_portions(paras[0].createEnumeration())
                    if kind == "TextField"
                    and textfield_service_name(portion.getPropertyValue("TextField"))
                    == "com.sun.star.text.textfield.User"
                ]
                assert len(user_fields) == 1, user_fields
                assert user_fields[0].getPresentation(False) == "Acme"
            else:
                reject_all_changes(doc, ctx)
                doc.getTextFields().refresh()
                paras = body_paragraphs(text)
                assert [p.getString() for p in paras] == ["Alpha one two", "three four Acme five"], [
                    p.getString() for p in paras
                ]
                assert _count_flattened_fields(doc)["com.sun.star.text.textfield.User"] == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_range_fields_skips_field_struck_before_range_start_uno(ctx: Any, doc: Any) -> None:
    """range_fields masks a field already inside a deletion that began before the range start."""
    text = doc.getText()
    seed_styled_body(
        doc,
        [
            ("Standard", "Alpha one  two"),
            ("Standard", "three four five"),
        ],
    )
    paras = body_paragraphs(text)
    field_cur = text.createTextCursorByRange(paras[0].getStart())
    field_cur.goRight(len("Alpha one "), False)
    _insert_user_field(doc, text, field_cur, content="Acme")
    doc.getTextFields().refresh()
    assert body_paragraphs(text)[0].getString() == "Alpha one Acme two"

    doc.setPropertyValue("RecordChanges", True)
    paras = body_paragraphs(text)
    del_start = text.createTextCursorByRange(paras[0].getStart())
    del_start.goRight(len("Alpha "), False)
    del_end = text.createTextCursorByRange(paras[1].getStart())
    del_end.goRight(len("three "), False)
    del_start.gotoRange(del_end, True)
    del_start.setString("")
    assert doc.getRedlines().getCount() == 1

    # Partial range starting at the struck field in paragraph 1 (after the deletion began).
    paras = body_paragraphs(text)
    cur = text.createTextCursorByRange(paras[0].getStart())
    cur.goRight(len("Alpha one "), False)
    cur.gotoRange(paras[1].getEnd(), True)
    assert field_restore.range_fields(doc, cur) is None

    # Control: range starting inside the struck portion of paragraph 2.
    ctrl = text.createTextCursorByRange(paras[1].getStart())
    ctrl.goRight(2, False)
    ctrl.gotoRange(paras[1].getEnd(), True)
    assert field_restore.range_fields(doc, ctrl) is None

    # Search hit inside a table cell where a deletion began before the hit:
    # cursor seeding reads the cell deletion state instead of the outer table anchor.
    seed_styled_body(doc, [("Standard", "Intro.")])
    table = insert_named_table(doc, "T1", 1, 1, {"A1": "Alpha one mid  end"})
    cell = table.getCellByName("A1")
    cell_field_cur = cell.createTextCursorByRange(cell.getStart())
    cell_field_cur.goRight(len("Alpha one mid "), False)
    _insert_user_field(doc, cell, cell_field_cur, content="Acme")
    doc.getTextFields().refresh()
    assert cell.getString() == "Alpha one mid Acme end"

    doc.setPropertyValue("RecordChanges", True)
    cell_del = cell.createTextCursorByRange(cell.getStart())
    cell_del.goRight(len("Alpha "), False)
    cell_del.gotoEnd(True)
    cell_del.setString("")
    assert doc.getRedlines().getCount() == 1

    sd = doc.createSearchDescriptor()
    sd.SearchRegularExpression = True
    sd.SearchString = "mid.*end"
    found = doc.findFirst(sd)
    assert found is not None
    assert field_restore.range_fields(doc, found) is None


@native_test
def test_html_write_beside_a_wrapped_word_table_uno(ctx: Any) -> None:
    """A Word table with text wrapping loads as a frame that holds only the table; HTML edits work around and in it."""
    grid = corpus_fixture.table(corpus_fixture.row(corpus_fixture.cell(corpus_fixture.run("Cell words"))))
    wrap = '<w:tblpPr w:vertAnchor="text" w:horzAnchor="margin" w:tblpY="200"/>'
    wrapped = grid.replace("<w:tblPr>", "<w:tblPr>" + wrap)
    assert wrapped != grid
    lines = [corpus_fixture.para(corpus_fixture.run(words)) for words in ("Body words", "Last line")]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "wrapped.docx"
        corpus_fixture.write_docx(path, lines[0] + wrapped + lines[1])
        with _opened(ctx, path) as doc:
            assert doc.getTextFrames().getCount() == 1
            for old, new in (("Body words", "New body"), ("Cell words", "New cell")):
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx), target="search", old_content=old, content=f"<p>{new}</p>"
                )
                assert res["status"] == "ok", (old, res)
            assert [p.getString() for p in body_paragraphs(doc.getText())] == ["New body", "Last line"]
            assert doc.getTextTables().getByIndex(0).getCellByName("A1").getString() == "New cell"


@native_test
@with_native_doc("writer", reuse=False)
def test_html_edit_without_fields_walks_the_text_once_uno(ctx: Any, doc: Any) -> None:
    """The check for leftover import tokens is the only walk through the whole text when the content brings no field."""
    seed_styled_body(doc, [("Standard", f"Line {n} here.") for n in range(1, 21)])
    edits: tuple[tuple[dict[str, str], str], ...] = (
        ({"old_content": "Line 5 here.", "content": "<p>Line <b>five</b> here.</p>"}, "Line five here."),
        ({"old_content": "7", "content": "<b>seven</b>"}, "Line seven here."),
        ({"old_content": "Line 9", "position": "after", "content": " <b>nine</b>"}, "Line 9 nine here."),
    )
    for args, expected in edits:
        with (
            patch.object(field_restore, "find_tokens", wraps=field_restore.find_tokens) as finds,
            patch.object(field_restore, "first_remaining_token", wraps=field_restore.first_remaining_token) as checks,
        ):
            res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="search", **args)
        assert res["status"] == "ok", (args, res)
        assert expected in [p.getString() for p in body_paragraphs(doc.getText())]
        assert (finds.call_count, checks.call_count) == (0, 1), (args, finds.call_count, checks.call_count)


@native_test
@with_native_doc("writer", reuse=False)
def test_html_edit_with_a_field_still_places_it_uno(ctx: Any, doc: Any) -> None:
    seed_styled_body(doc, [("Standard", f"Line {n} here.") for n in range(1, 21)])
    field = '<span title="page-number"/>'
    edits: tuple[dict[str, str], ...] = (
        {"old_content": "Line 5 here.", "content": f"<p>Page {field}</p>"},
        {"old_content": "7", "content": f"<b>{field}</b>"},
        {"old_content": "Line 9", "position": "after", "content": f" <b>{field}</b>"},
    )
    for count, args in enumerate(edits, 1):
        res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="search", **args)
        assert res["status"] == "ok", (args, res)
        fields = list(iter_elements(doc.getTextFields().createEnumeration()))
        assert [textfield_service_name(f) for f in fields] == ["com.sun.star.text.textfield.PageNumber"] * count, args
        assert "WA-FIELD" not in doc.getText().getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_invalid_fixed_datetime_warns_on_all_edit_shapes_uno(ctx: Any, doc: Any) -> None:
    seed_styled_body(doc, [("Standard", f"Line {n} here.") for n in range(1, 21)])
    bad_dt = "2024-03-24T10:00"
    field = f'<span title="date" data-fixed="true" data-datetime="{bad_dt}">3/24/24</span>'
    edits: tuple[dict[str, str], ...] = (
        {"old_content": "Line 5 here.", "content": f"<p>Date {field}</p>"},
        {"old_content": "7", "content": f"<b>{field}</b>"},
        {"old_content": "Line 9", "position": "after", "content": f" <b>{field}</b>"},
    )
    for args in edits:
        res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="search", **args)
        assert res["status"] == "ok", (args, res)
        warnings = [w for w in res.get("warnings", []) if w["code"] == "FIELD_DATETIME_INVALID"]
        assert warnings and bad_dt in warnings[0]["message"], (args, res)


def _fixed_date_field(doc: Any, month: int, day: int) -> Any:
    """Return a new fixed 2024 date field shown like ``24 December 2024``."""
    field = doc.createInstance("com.sun.star.text.textfield.DateTime")
    field.setPropertyValue("IsFixed", True)
    field.setPropertyValue("IsDate", True)
    when: Any = uno.createUnoStruct("com.sun.star.util.DateTime")
    when.Year, when.Month, when.Day = 2024, month, day
    field.setPropertyValue("DateTimeValue", when)
    formats = doc.getNumberFormats()
    locale: Any = uno.createUnoStruct("com.sun.star.lang.Locale")
    locale.Language, locale.Country = "en", "US"
    key = formats.queryKey("D MMMM YYYY", locale, False)
    field.setPropertyValue("NumberFormat", key if key != -1 else formats.addNew("D MMMM YYYY", locale))
    return field


def _shown_dates(doc: Any) -> list[str]:
    return [
        f.getPresentation(False)
        for f in iter_elements(doc.getTextFields().createEnumeration())
        if textfield_service_name(f) == "com.sun.star.text.textfield.DateTime"
    ]


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_html_edit_inside_date_field_text_is_refused_uno(ctx: Any, doc: Any) -> None:
    """Editing a date field's shown text refuses, while an unedited span, a changed date attribute, and a new field still write."""
    tctx = native_writer_tool_context(doc, ctx)
    old = "Dated on 24 December 2024 ok"

    def _seed() -> str:
        """Fill the document and return the date paragraph's HTML as a read shows it."""
        doc.setPropertyValue("RecordChanges", False)
        seed_styled_body(doc, [("Standard", "Intro."), ("Standard", "Dated on  ok")])
        text = doc.getText()
        cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
        cur.goRight(len("Dated on "), False)
        text.insertTextContent(cur, _fixed_date_field(doc, 12, 24), False)
        assert body_paragraphs(text)[1].getString() == old
        read = GetDocumentContent().execute(tctx)
        span = block_span_for(str(read["content"]), "Dated on")
        assert span is not None and ">24 December 2024</span>" in span[2], read
        return span[2]

    with review_mode("off"):
        for recording in (False, True):
            for extra in ({}, {"all_matches": True}, {"old_content": "html"}, {"dry_run": True}):
                block = _seed()
                args: dict[str, Any] = {"old_content": old, **extra}
                if args["old_content"] == "html":
                    args["old_content"] = block
                doc.setPropertyValue("RecordChanges", recording)
                res = ApplyDocumentContent().execute(
                    tctx, target="search", content=block.replace(">24 December", ">24 March"), **args
                )
                label = (recording, extra, res)
                if "dry_run" in extra:
                    assert res["replaceable"][0]["edit_refused"] == "OBJECT_IN_REPLACE_RANGE", label
                else:
                    assert res["status"] == "error", label
                    assert res["code"] == "OBJECT_IN_REPLACE_RANGE", label
                    assert "24 December 2024" in res["message"], label
                assert _shown_dates(doc) == ["24 December 2024"], label
                assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Intro.", old], label
                assert not doc.getRedlines().createEnumeration().hasMoreElements(), label

            for before, after, dates in (
                ("Dated on", "Signed on", ["24 December 2024"]),
                ("2024-12-24T", "2024-03-24T", ["24 March 2024"]),
                ('en-US">24 December', 'de-DE">24 Dezember', ["24 Dezember 2024"]),
                (" ok</p>", ' ok, page <span title="page-number">7</span></p>', ["24 December 2024"]),
            ):
                block = _seed()
                assert before in block, block
                doc.setPropertyValue("RecordChanges", recording)
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content=old, content=block.replace(before, after)
                )
                assert res["status"] == "ok", (recording, after, res)
                accept_all_changes(doc, ctx)
                assert _shown_dates(doc) == dates, (recording, after)
    doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_html_field_text_check_ignores_struck_date_uno(ctx: Any, doc: Any) -> None:
    """A date struck by a tracked deletion neither hides an edit to the live date nor blocks a new date field."""
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    def _seed(replacement: Any) -> str:
        """Strike 24 December, insert *replacement* after it, and return the paragraph as a read shows it."""
        accept_all_changes(doc, ctx)
        doc.setPropertyValue("RecordChanges", False)
        seed_styled_body(doc, [("Standard", "Intro."), ("Standard", "Dated on  ok")])
        cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
        cur.goRight(len("Dated on "), False)
        text.insertTextContent(cur, _fixed_date_field(doc, 12, 24), False)
        struck = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
        struck.goRight(len("Dated on "), False)
        struck.goRight(1, True)
        doc.setPropertyValue("RecordChanges", True)
        after = struck.getEnd()
        struck.setString("")
        if isinstance(replacement, str):
            text.insertString(after, replacement, False)
        else:
            text.insertTextContent(after, replacement, False)
        span = block_span_for(str(GetDocumentContent().execute(tctx)["content"]), "Dated on")
        assert span is not None and "December" not in span[2], span
        return span[2]

    with review_mode("off"):
        block = _seed(_fixed_date_field(doc, 3, 24))
        assert ">24 March 2024</span>" in block, block
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content=block, content=block.replace(">24 March", ">24 December")
        )
        assert res.get("code") == "OBJECT_IN_REPLACE_RANGE", res
        assert "'24 March 2024' is inside" in res["message"], res

        block = _seed("a day")
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content=block,
            content=block.replace("a day", '<span title="date">today</span>'),
        )
        assert res["status"] == "ok", res
        accept_all_changes(doc, ctx)
        assert len(_shown_dates(doc)) == 1, _shown_dates(doc)
    doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_html_field_text_refusal_names_attributes_that_work_uno(ctx: Any, doc: Any) -> None:
    """Following the refusal's data-fixed / data-content advice makes the field show the new text."""
    tctx = native_writer_tool_context(doc, ctx)
    doc.getDocumentProperties().Title = "Old name"
    doc.getDocumentProperties().Subject = "Old name"
    with review_mode("off"):
        for service, title in (("docinfo.Title", "title"), ("docinfo.Subject", "subject"), ("Author", "author-name")):
            seed_styled_body(doc, [("Standard", "Intro."), ("Standard", "Signed ")])
            field = doc.createInstance(f"com.sun.star.text.textfield.{service}")
            if service == "Author":
                field.setPropertyValue("FullName", True)
                field.setPropertyValue("IsFixed", True)
                field.setPropertyValue("Content", "Old name")
            text = doc.getText()
            text.insertTextContent(text.getEnd(), field, False)
            doc.getTextFields().refresh()
            old = body_paragraphs(text)[1].getString()
            assert old == "Signed Old name", (title, old)
            sent = f'<p>Signed <span title="{title}">New name</span></p>'
            res = ApplyDocumentContent().execute(tctx, target="search", old_content=old, content=sent)
            assert res["status"] == "error" and 'data-content="the new text"' in res["message"], (title, res)
            sent = sent.replace(">New", ' data-fixed="true" data-content="New name">New')
            res = ApplyDocumentContent().execute(tctx, target="search", old_content=old, content=sent)
            assert res["status"] == "ok", (title, res)
            assert body_paragraphs(text)[1].getString() == "Signed New name", title


@native_test
@with_native_doc("writer", reuse=False)
def test_copy_field_into_preserves_getref_flags_and_language_uno(ctx: Any, doc: Any) -> None:
    """copy_field_into keeps ReferenceFieldFlags and ReferenceFieldLanguage on GetReference fields."""
    text = doc.getText()
    seed_styled_body(doc, [("Heading 1", "Intro"), ("Standard", "See  and copy ")])
    paras = body_paragraphs(text)
    add_range_bookmark(doc, text, paras[0].getStart(), paras[0].getEnd(), "_RefFlags")

    src_cur = text.createTextCursorByRange(paras[1].getStart())
    src_cur.goRight(len("See "), False)
    src = doc.createInstance("com.sun.star.text.textfield.GetReference")
    uno.invoke(src, "setPropertyValue", ("ReferenceFieldSource", uno.Any("short", 2)))
    uno.invoke(src, "setPropertyValue", ("ReferenceFieldPart", uno.Any("short", 2)))
    src.setPropertyValue("SourceName", "_RefFlags")
    uno.invoke(src, "setPropertyValue", ("ReferenceFieldFlags", uno.Any("short", 1)))
    src.setPropertyValue("ReferenceFieldLanguage", "hu")
    text.insertTextContent(src_cur, src, False)

    dest_cur = text.createTextCursorByRange(paras[1].getEnd())
    created: list[Any] = []
    assert copy_field_into(doc, text, dest_cur, src, created_out=created) is True
    assert len(created) == 1
    copied = created[0]
    assert copied.getPropertyValue("ReferenceFieldFlags") == 1, copied.getPropertyValue("ReferenceFieldFlags")
    assert copied.getPropertyValue("ReferenceFieldLanguage") == "hu", copied.getPropertyValue("ReferenceFieldLanguage")
