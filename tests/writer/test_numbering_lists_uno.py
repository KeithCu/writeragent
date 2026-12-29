# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""List-only multi-level numbering after apply_content HTML.

Scope is nested Writer *lists* (NumberingRules / NumberingLevel / ListId /
generated labels). This suite does not enable or assert Tools → Chapter
Numbering (heading outline numbers). There is no numbering_inspect tool —
tests read UNO paragraph props and XHTML export directly.

Live lock (StarWriter HTML import on a default Writer doc):
- Nested ``<ol>`` items share one ListId and NumberingStyleName; levels are 0/1/2.
- ListLabelString and XHTML ``Numbering_20_Symbols`` show ``1.`` / ``2.`` —
  nested levels are *not* hierarchical ``1.2.3``.
- A second ``<ol>`` after a body paragraph is a new ListId and starts at ``1.``
  (ParaIsNumberingRestart stays false; restart is the new list instance).
- ``search("1.")`` / ``("1.2")`` miss generated labels (known
  XSearchable blind spot). Item *text* still matches.
- Title-only search replace keeps NumberingLevel / style / ListId on the item.
- Mixed ``<ul>`` + nested ``<ol>`` works; the following normal paragraph is
  not a leftover list item.
"""

from __future__ import annotations

import base64
import contextlib
import os
import re
import shutil
import tempfile
from typing import Any

import uno  # noqa: F401
from com.sun.star.beans import PropertyValue

# com.sun.star.style.ParagraphAdjust.BLOCK
_PARA_ADJUST_BLOCK = 2

from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, native_writer_tool_context, with_native_doc
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from plugin.writer.search import SearchInDocument
from tests.writer.doc_builders import (
    accept_all_changes,
    body_paragraphs,
    reject_all_changes,
    reloaded_as_docx,
    seed_styled_body,
)
from tests.writer.roundtrip import roundtrip

# com.sun.star.style.NumberingType — same constants as rich_text_paste.
_NUMBERING_ARABIC = 4
_NUMBERING_CHAR_SPECIAL = 6

_NUMBERING_SYMBOL_SPAN = re.compile(
    r'class="Numbering_20_Symbols"[^>]*>([^<]*)'
)
_BULLET_SYMBOL_SPAN = re.compile(
    r'class="Bullet_20_Symbols"[^>]*>([^<]*)'
)

# In-test fixture (no committed .fodt). One HTML fragment per block so a nested
# <ol>/<ul> stays one StarWriter import and keeps NumberingLevel.
_LIST_FIXTURE_HTML = [
    "<h2>List numbering boundary</h2>",
    (
        "<ol>"
        "<li>Outer one"
        "<ol><li>Nested two"
        "<ol><li>Nested three</li></ol>"
        "</li></ol>"
        "</li>"
        "<li>Outer two</li>"
        "</ol>"
    ),
    "<p>Body paragraph after nested list.</p>",
    "<ol><li>Restarted alpha</li><li>Restarted beta</li></ol>",
    (
        "<ul><li>Bullet parent"
        "<ol><li>Nested numbered under bullet</li></ol>"
        "</li></ul>"
    ),
    "<p>Normal paragraph after mixed list.</p>",
]


def _rule_prop(rules, level, name):
    """Read one NumberingRules level property (NumberingType, BulletChar, …)."""
    if rules is None:
        return None
    try:
        props = rules.getByIndex(int(level))
    except Exception:
        return None
    for prop in props:
        if getattr(prop, "Name", None) == name:
            return prop.Value
    return None


def _iter_body_para_elements(doc):
    """Yield every body ``com.sun.star.text.Paragraph`` element."""
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        try:
            if hasattr(el, "supportsService") and not el.supportsService(
                "com.sun.star.text.Paragraph"
            ):
                continue
        except Exception:
            continue
        yield el


def _iter_paras(doc):
    """Non-empty body paragraphs with list props. Trailing empty Standard is skipped."""
    for el in _iter_body_para_elements(doc):
        text = str(el.getString() or "")
        if not text.strip():
            continue
        level = el.getPropertyValue("NumberingLevel") or 0
        rules = el.getPropertyValue("NumberingRules")
        yield {
            "text": text,
            "ParaStyleName": str(el.getPropertyValue("ParaStyleName") or ""),
            "ParaAdjust": int(el.getPropertyValue("ParaAdjust") or 0),
            "ParaLeftMargin": int(el.getPropertyValue("ParaLeftMargin") or 0),
            "NumberingStyleName": str(el.getPropertyValue("NumberingStyleName") or ""),
            "NumberingLevel": int(level),
            "ListId": str(el.getPropertyValue("ListId") or ""),
            "ListLabelString": str(el.getPropertyValue("ListLabelString") or ""),
            "ParaIsNumberingRestart": bool(el.getPropertyValue("ParaIsNumberingRestart")),
            "NumberingIsNumber": bool(el.getPropertyValue("NumberingIsNumber")),
            "NumberingRules": rules,
            "NumberingType": _rule_prop(rules, level, "NumberingType"),
        }


def _para(doc, needle):
    snaps = list(_iter_paras(doc))
    for snap in snaps:
        if snap["text"] == needle:
            return snap
    raise AssertionError(
        "paragraph %r not found; texts=%s" % (needle, [s["text"] for s in snaps])
    )


def _apply_list_fixture(doc, ctx):
    tool_ctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(
        tool_ctx, target="full_document", content=_LIST_FIXTURE_HTML
    )
    assert res.get("status") == "ok", res
    return tool_ctx


def _assert_not_list_item(snap, label):
    """Body/heading paragraphs after a list must not inherit leftover NumberingRules."""
    assert not (snap["NumberingStyleName"] or "").strip(), (
        "%s still has NumberingStyleName=%r" % (label, snap["NumberingStyleName"])
    )
    assert not (snap["ListId"] or "").strip(), (
        "%s still has ListId=%r" % (label, snap["ListId"])
    )
    assert not (snap["ListLabelString"] or "").strip(), (
        "%s still has ListLabelString=%r" % (label, snap["ListLabelString"])
    )
    assert snap["NumberingRules"] is None, "%s still has NumberingRules" % label
    assert snap["NumberingIsNumber"] is False, label


def _assert_list_item(
    snap,
    *,
    level,
    label=None,
    list_id=None,
    style=None,
    numbering_type=None,
):
    # NumberingStyleName / ListId are generated per import — assert non-empty
    # and equality across items, never a literal id.
    assert (snap["NumberingStyleName"] or "").strip(), snap
    assert snap["NumberingStyleName"].strip().lower() != "outline", (
        "list item picked up chapter Outline numbering: %s" % snap
    )
    assert (snap["ListId"] or "").strip(), snap
    assert snap["NumberingLevel"] == level, snap
    if label is not None:
        assert snap["ListLabelString"] == label, snap
    if list_id is not None:
        assert snap["ListId"] == list_id, snap
    if style is not None:
        assert snap["NumberingStyleName"] == style, snap
    if numbering_type is not None:
        assert snap["NumberingType"] == numbering_type, snap


@native_test
@with_native_doc("writer")
def test_nested_ol_levels_share_list_id_uno(ctx, doc):
    """3-level nested <ol> becomes real NumberingLevel 0/1/2 on one ListId."""
    _apply_list_fixture(doc, ctx)
    heading = _para(doc, "List numbering boundary")
    assert heading["ParaStyleName"] == "Heading 2", heading

    outer_one = _para(doc, "Outer one")
    nested_two = _para(doc, "Nested two")
    nested_three = _para(doc, "Nested three")
    outer_two = _para(doc, "Outer two")

    _assert_list_item(
        outer_one, level=0, label="1.", numbering_type=_NUMBERING_ARABIC
    )
    list_id = outer_one["ListId"]
    style = outer_one["NumberingStyleName"]
    # The heading must stay out of the imported list. It may still sit in the
    # "Outline" chapter list: LibreOffice links a built-in Heading N style to
    # Outline when the style is first created by name (lcl_SetHeadline in
    # sw/source/core/doc/DocumentStylePoolManager.cxx). A pooled Writer keeps
    # that style once any earlier test applied "Heading 2", so whether the
    # heading reads as Outline here depends on test order.
    assert heading["NumberingStyleName"] in ("", "Outline"), heading
    assert heading["ListId"] != list_id, heading
    _assert_list_item(
        nested_two,
        level=1,
        label="1.",
        list_id=list_id,
        style=style,
        numbering_type=_NUMBERING_ARABIC,
    )
    _assert_list_item(
        nested_three,
        level=2,
        label="1.",
        list_id=list_id,
        style=style,
        numbering_type=_NUMBERING_ARABIC,
    )
    _assert_list_item(
        outer_two,
        level=0,
        label="2.",
        list_id=list_id,
        style=style,
        numbering_type=_NUMBERING_ARABIC,
    )
    # Default imported list style is per-level 1/2/3, not hierarchical 1.2.3.
    assert nested_two["ListLabelString"] != "1.2", nested_two
    assert nested_three["ListLabelString"] != "1.2.3", nested_three


@native_test
@with_native_doc("writer")
def test_xhtml_export_shows_list_markers_not_hierarchy_uno(ctx, doc):
    """get_content XHTML paints Numbering_20_Symbols / Bullet_20_Symbols."""
    tool_ctx = _apply_list_fixture(doc, ctx)
    exported = GetDocumentContent().execute(tool_ctx, scope="full")
    assert exported.get("status") == "ok", exported
    xhtml = exported.get("content") or ""
    numbered = _NUMBERING_SYMBOL_SPAN.findall(xhtml)
    bullets = _BULLET_SYMBOL_SPAN.findall(xhtml)
    assert "1." in numbered, xhtml
    assert "2." in numbered, xhtml
    assert "1.2" not in numbered, numbered
    assert "1.2.3" not in numbered, numbered
    assert any("\u2022" in mark for mark in bullets), (
        bullets,
        xhtml,
    )
    assert "Outer one" in xhtml and "Restarted alpha" in xhtml, xhtml


@native_test
@with_native_doc("writer")
def test_search_misses_generated_list_labels_uno(ctx, doc):
    """Known blind spot: XSearchable does not see generated list labels.

    search uses the document text, not ListLabelString / XHTML
    Numbering_20_Symbols. ``1.`` and hierarchical ``1.2`` therefore return 0
    even though the on-screen / export markers exist. Item text still hits.
    """
    tool_ctx = _apply_list_fixture(doc, ctx)
    search = SearchInDocument()
    generated = search.execute(tool_ctx, pattern="1.", max_results=20, regex=False, return_offsets=False)
    hierarchical = search.execute(tool_ctx, pattern="1.2", max_results=20, regex=False, return_offsets=False)
    item_text = search.execute(tool_ctx, pattern="Outer one", max_results=20, regex=False, return_offsets=False)
    assert generated.get("status") == "ok", generated
    assert generated.get("count") == 0, generated
    assert hierarchical.get("status") == "ok", hierarchical
    assert hierarchical.get("count") == 0, hierarchical
    assert item_text.get("status") == "ok", item_text
    assert item_text.get("count") == 1, item_text


@native_test
@with_native_doc("writer")
def test_replace_item_text_preserves_numbering_uno(ctx, doc):
    """Title-only search replace must keep the item's list level and style."""
    tool_ctx = _apply_list_fixture(doc, ctx)
    before = _para(doc, "Outer one")
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content="Outer one",
        content=["Outer renamed"],
    )
    assert res.get("status") == "ok", res
    after = _para(doc, "Outer renamed")
    _assert_list_item(
        after,
        level=before["NumberingLevel"],
        label=before["ListLabelString"],
        list_id=before["ListId"],
        style=before["NumberingStyleName"],
        numbering_type=_NUMBERING_ARABIC,
    )
    nested = _para(doc, "Nested two")
    _assert_list_item(
        nested, level=1, list_id=before["ListId"], style=before["NumberingStyleName"]
    )


@native_test
@with_native_doc("writer")
def test_second_ol_restarts_with_new_list_id_uno(ctx, doc):
    """Body paragraph exits the list; the next <ol> is a new ListId starting at 1."""
    _apply_list_fixture(doc, ctx)
    body = _para(doc, "Body paragraph after nested list.")
    _assert_not_list_item(body, "body after first list")

    first = _para(doc, "Outer one")
    alpha = _para(doc, "Restarted alpha")
    beta = _para(doc, "Restarted beta")
    _assert_list_item(
        alpha, level=0, label="1.", numbering_type=_NUMBERING_ARABIC
    )
    _assert_list_item(
        beta,
        level=0,
        label="2.",
        list_id=alpha["ListId"],
        style=alpha["NumberingStyleName"],
        numbering_type=_NUMBERING_ARABIC,
    )
    assert alpha["ListId"] != first["ListId"], (alpha["ListId"], first["ListId"])
    assert alpha["NumberingStyleName"] != first["NumberingStyleName"], (
        alpha["NumberingStyleName"],
        first["NumberingStyleName"],
    )
    # StarWriter import restarts by starting a new list, not ParaIsNumberingRestart.
    assert alpha["ParaIsNumberingRestart"] is False, alpha


@native_test
@with_native_doc("writer")
def test_mixed_bullet_nested_number_does_not_leak_uno(ctx, doc):
    """Bullet + nested number share a ListId; the following normal para is not a list."""
    _apply_list_fixture(doc, ctx)
    bullet = _para(doc, "Bullet parent")
    nested = _para(doc, "Nested numbered under bullet")
    trailing = _para(doc, "Normal paragraph after mixed list.")

    _assert_list_item(
        bullet,
        level=0,
        label="",
        numbering_type=_NUMBERING_CHAR_SPECIAL,
    )
    _assert_list_item(
        nested,
        level=1,
        label="1.",
        list_id=bullet["ListId"],
        style=bullet["NumberingStyleName"],
        numbering_type=_NUMBERING_ARABIC,
    )
    _assert_not_list_item(trailing, "para after mixed list")


@native_test
@with_native_doc("writer")
@roundtrip
def test_read_then_write_native_numbered_list_keeps_label_out_of_text_uno(ctx, doc):
    """Read-then-write of a native numbered list keeps '1.'/'2.' as list numbering, not text."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
    for idx, label in enumerate(("Item one", "Item two")):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, label, False)

    tool_ctx = native_writer_tool_context(doc, ctx)
    read_res = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_res.get("status") == "ok", read_res
    xhtml = read_res.get("content") or ""
    assert "Numbering_20_Symbols" in xhtml, xhtml

    write_res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=xhtml)
    assert write_res.get("status") == "ok", write_res

    paras = list(_iter_paras(doc))
    assert len(paras) == 2, paras
    one, two = paras
    assert one["text"] == "Item one", one
    assert two["text"] == "Item two", two
    _assert_list_item(
        one, level=0, label="1.", style="Numbering 123", numbering_type=_NUMBERING_ARABIC
    )
    _assert_list_item(
        two,
        level=0,
        label="2.",
        list_id=one["ListId"],
        style="Numbering 123",
        numbering_type=_NUMBERING_ARABIC,
    )


def _create_custom_numbering_style(doc, name, numbering_type, list_format, char_style=""):
    families = doc.getStyleFamilies()
    num_styles = families.getByName("NumberingStyles")
    if not num_styles.hasByName(name):
        style = doc.createInstance("com.sun.star.style.NumberingStyle")
        num_styles.insertByName(name, style)
    style = num_styles.getByName(name)
    rules = style.getPropertyValue("NumberingRules")
    overrides = {"NumberingType": numbering_type, "ListFormat": list_format}
    if char_style:
        char_styles = families.getByName("CharacterStyles")
        if not char_styles.hasByName(char_style):
            char_styles.insertByName(char_style, doc.createInstance("com.sun.star.style.CharacterStyle"))
        overrides["CharStyleName"] = char_style
    props = []
    seen = set()
    for p in rules.getByIndex(0):
        if p.Name in overrides:
            pv = PropertyValue()
            pv.Name = p.Name
            pv.Value = overrides[p.Name]
            props.append(pv)
            seen.add(p.Name)
        else:
            props.append(p)
    for k, v in overrides.items():
        if k not in seen:
            pv = PropertyValue()
            pv.Name = k
            pv.Value = v
            props.append(pv)
    uno.invoke(rules, "replaceByIndex", (0, uno.Any("[]com.sun.star.beans.PropertyValue", tuple(props))))
    style.setPropertyValue("NumberingRules", rules)


@native_test
@with_native_doc("writer")
def test_read_then_write_custom_list_styles_and_bullets_uno(ctx, doc):
    """Read-then-write preserves Word-origin (a), (i), §1 numbering formats, restarts, and bullet style."""
    _create_custom_numbering_style(doc, "WWNum1", 1, "(%1%)", char_style="ListLabel 1")
    _create_custom_numbering_style(doc, "WWNum2", 3, "(%1%)")
    _create_custom_numbering_style(doc, "WWNum3", 4, "§%1%")

    def _seed():
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        blocks = [
            ("WWNum1", "Alpha one"),
            ("WWNum1", "Alpha two"),
            ("", "Explanatory paragraph"),
            ("WWNum1", "Alpha continues"),
            ("", "Between alpha lists"),
            ("WWNum1", "Alpha restart"),
            ("", "Before roman"),
            ("WWNum2", "Roman one"),
            ("WWNum2", "Roman two"),
            ("", "Before section"),
            ("WWNum3", "Section one"),
            ("WWNum3", "Section two"),
            ("", "Before bullets"),
            ("List 1", "Bullet one"),
            ("List 1", "Bullet two"),
        ]
        for idx, (nstyle, body) in enumerate(blocks):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            cur.setPropertyValue("NumberingStyleName", nstyle)
            if body == "Alpha restart":
                cur.setPropertyValue("ParaIsNumberingRestart", True)
            text.insertString(cur, body, False)

    tool_ctx = native_writer_tool_context(doc, ctx)
    for record in (False, True):
        _seed()
        read_res = GetDocumentContent().execute(tool_ctx, scope="full")
        assert read_res.get("status") == "ok", read_res
        xhtml = read_res.get("content") or ""
        assert 'data-lo-list="WWNum1"' in xhtml, xhtml
        assert 'data-lo-list="WWNum2"' in xhtml, xhtml
        assert 'data-lo-list="WWNum3"' in xhtml, xhtml
        assert 'data-lo-list="List 1"' in xhtml, xhtml
        assert 'data-lo-list-restart="1"' in xhtml, xhtml
        assert "ListLabel_20_1" in xhtml, xhtml

        doc.setPropertyValue("RecordChanges", record)
        try:
            write_res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=xhtml)
            assert write_res.get("status") == "ok", write_res
            if record:
                accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        by_text = {p["text"]: p for p in _iter_paras(doc)}
        _assert_list_item(by_text["Alpha one"], level=0, label="(a)", style="WWNum1", numbering_type=1)
        _assert_list_item(by_text["Alpha two"], level=0, label="(b)", style="WWNum1", numbering_type=1)
        _assert_list_item(by_text["Alpha continues"], level=0, label="(c)", style="WWNum1", numbering_type=1)
        _assert_list_item(by_text["Alpha restart"], level=0, label="(a)", style="WWNum1", numbering_type=1)
        _assert_list_item(by_text["Roman one"], level=0, label="(i)", style="WWNum2", numbering_type=3)
        _assert_list_item(by_text["Roman two"], level=0, label="(ii)", style="WWNum2", numbering_type=3)
        _assert_list_item(by_text["Section one"], level=0, label="§1", style="WWNum3", numbering_type=4)
        _assert_list_item(by_text["Section two"], level=0, label="§2", style="WWNum3", numbering_type=4)
        _assert_list_item(
            by_text["Bullet one"], level=0, label="", style="List 1", numbering_type=_NUMBERING_CHAR_SPECIAL
        )
        _assert_list_item(
            by_text["Bullet two"], level=0, label="", style="List 1", numbering_type=_NUMBERING_CHAR_SPECIAL
        )


@native_test
@with_native_doc("writer")
@roundtrip
def test_read_back_list_markup_matches_old_content_dry_run_and_anchors_uno(ctx, doc):
    """Pasting read-back list markup into old_content or anchors matches the item text without its label."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
    for idx, body in enumerate(("Clause alpha", "Clause beta", "Clause gamma")):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, body, False)

    tool_ctx = native_writer_tool_context(doc, ctx)
    read_res = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_res.get("status") == "ok", read_res
    items = re.findall(r"<li>.*?</li>", read_res["content"], re.DOTALL)
    assert len(items) == 3, read_res["content"]
    assert "Numbering_20_Symbols" in items[0], items[0]

    dry = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content=items[0], content=items[0].replace("alpha", "ALPHA"), dry_run=True
    )
    assert dry.get("status") == "ok" and dry.get("replaceable_count") == 1, dry
    assert dry.get("normalized_old_content") == "Clause alpha", dry

    rep = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content=items[0], content="Clause ALPHA"
    )
    assert rep.get("status") == "ok", rep
    assert _para(doc, "Clause ALPHA")["ListLabelString"] == "1."

    anc = ApplyDocumentContent().execute(
        tool_ctx, target="search", start_anchor=items[1], end_anchor=items[2], content="Clause merged"
    )
    assert anc.get("status") == "ok", anc
    texts = [p["text"] for p in _iter_paras(doc)]
    assert texts == ["Clause ALPHA", "Clause merged"], texts


def _seed_separate_lists_fixture(doc):
    """Build case 1b (two Numbering 123 lists) and case 2 (WWNum2 sharing WWNum1's ListId)."""
    doc.setPropertyValue("RecordChanges", False)
    _create_custom_numbering_style(doc, "WWNum1", _NUMBERING_ARABIC, "%1%.")
    _create_custom_numbering_style(doc, "WWNum2", _NUMBERING_ARABIC, "%1%.")
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    if not para_styles.hasByName("List Paragraph"):
        para_styles.insertByName("List Paragraph", doc.createInstance("com.sun.star.style.ParagraphStyle"))

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()

    def _add_para(body, *, para_style="Standard", num_style="", list_id="", restart=False, adjust=None):
        if text.getString():
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", para_style)
        if adjust is not None:
            cur.setPropertyValue("ParaAdjust", adjust)
        if list_id and num_style:
            cur.setPropertyValues(("ListId", "NumberingStyleName"), (list_id, num_style))
        else:
            cur.setPropertyValue("NumberingStyleName", num_style)
        if restart:
            cur.setPropertyValue("ParaIsNumberingRestart", True)
        text.insertString(cur, body, False)

    for body in ("Alpha one", "Alpha two", "Alpha three"):
        _add_para(body, num_style="Numbering 123")
    _add_para("Between 1b")
    for idx, body in enumerate(("Beta one", "Beta two", "Beta three", "Beta four", "Beta five")):
        _add_para(body, num_style="Numbering 123", list_id="listBetaFixture", restart=(idx == 0))
    _add_para("Before case 2")
    for body in ("X one", "X two", "X three"):
        _add_para(body, num_style="WWNum1")

    x_id = _para(doc, "X one")["ListId"]
    _add_para("Between case 2")
    for idx, body in enumerate(("Y one", "Y two", "Y three", "Y four", "Y five")):
        _add_para(
            body,
            para_style="List Paragraph",
            num_style="WWNum2",
            list_id=x_id,
            restart=(idx == 0),
            adjust=_PARA_ADJUST_BLOCK,
        )
    return _para(doc, "Alpha one")["ListId"], "listBetaFixture", x_id


@native_test(nightly=True)
@with_native_doc("writer")
@roundtrip
def test_subrange_rewrite_keeps_items_in_their_own_list_uno(ctx, doc):
    """Lifting items 2-4 from a full read and rewriting via search keeps ListId, style, and no NBSP."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    for record in (False, True):
        _alpha_id, beta_id, x_id = _seed_separate_lists_fixture(doc)
        read_res = GetDocumentContent().execute(tool_ctx, scope="full")
        assert read_res.get("status") == "ok", read_res
        xhtml = read_res.get("content") or ""

        lis = re.findall(r"<li\b[^>]*>.*?</li>", xhtml, re.DOTALL)
        by_needle = {n: next(li for li in lis if n in li) for n in ("Alpha one", "Beta two", "X one", "Y two")}
        assert "data-lo-list-id" not in by_needle["Alpha one"], by_needle["Alpha one"]
        assert "data-lo-list-id" not in by_needle["X one"], by_needle["X one"]
        assert f'data-lo-list-id="{beta_id}"' in by_needle["Beta two"], by_needle["Beta two"]
        assert f'data-lo-list-id="{x_id}"' in by_needle["Y two"], by_needle["Y two"]

        beta_slice = "".join(li for li in lis if any(k in li for k in ("Beta two", "Beta three", "Beta four")))
        y_slice = "".join(li for li in lis if any(k in li for k in ("Y two", "Y three", "Y four")))

        doc.setPropertyValue("RecordChanges", record)
        try:
            res_b = ApplyDocumentContent().execute(
                tool_ctx,
                target="search",
                old_content=f"<ol>{beta_slice}</ol>",
                content=f"<ol>{beta_slice.replace('Beta three', 'Beta three edited')}</ol>",
            )
            assert res_b.get("status") == "ok", res_b
            res_y = ApplyDocumentContent().execute(
                tool_ctx,
                target="search",
                old_content=f"<ol>{y_slice}</ol>",
                content=f"<ol>{y_slice.replace('Y three', 'Y three edited')}</ol>",
            )
            assert res_y.get("status") == "ok", res_y
            if record:
                accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        by_text = {p["text"]: p for p in _iter_paras(doc)}
        for idx, name in enumerate(("Alpha one", "Alpha two", "Alpha three"), start=1):
            assert by_text[name]["ListLabelString"] == f"{idx}.", by_text[name]
        for idx, name in enumerate(("Beta one", "Beta two", "Beta three edited", "Beta four", "Beta five"), start=1):
            snap = by_text[name]
            assert snap["ListLabelString"] == f"{idx}.", snap
            assert snap["ListId"] == beta_id, snap
            assert snap["ParaStyleName"] == "Standard", snap
        for idx, name in enumerate(("X one", "X two", "X three"), start=1):
            assert by_text[name]["ListLabelString"] == f"{idx}.", by_text[name]
            assert by_text[name]["ListId"] == x_id, by_text[name]
        for idx, name in enumerate(("Y one", "Y two", "Y three edited", "Y four", "Y five"), start=1):
            snap = by_text[name]
            assert snap["ListLabelString"] == f"{idx}.", snap
            assert snap["ListId"] == x_id, snap
            assert snap["ParaStyleName"] == "List Paragraph", snap
            assert snap["ParaAdjust"] == _PARA_ADJUST_BLOCK, snap


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_document_roundtrip_keeps_separate_lists_uno(ctx, doc):
    """Full-document read-then-write preserves separate ListIds, restarts, styles, and exact text."""
    _seed_separate_lists_fixture(doc)
    tool_ctx = native_writer_tool_context(doc, ctx)
    read_res = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_res.get("status") == "ok", read_res
    write_res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=read_res["content"])
    assert write_res.get("status") == "ok", write_res

    by_text = {p["text"]: p for p in _iter_paras(doc)}
    alpha_id = by_text["Alpha one"]["ListId"]
    beta_id = by_text["Beta one"]["ListId"]
    x_id = by_text["X one"]["ListId"]
    assert alpha_id != beta_id
    for idx, name in enumerate(("Alpha one", "Alpha two", "Alpha three"), start=1):
        assert by_text[name]["ListLabelString"] == f"{idx}.", by_text[name]
        assert by_text[name]["ListId"] == alpha_id, by_text[name]
    for idx, name in enumerate(("Beta one", "Beta two", "Beta three", "Beta four", "Beta five"), start=1):
        snap = by_text[name]
        assert snap["ListLabelString"] == f"{idx}.", snap
        assert snap["ListId"] == beta_id, snap
        assert snap["ParaStyleName"] == "Standard", snap
    for idx, name in enumerate(("X one", "X two", "X three"), start=1):
        assert by_text[name]["ListLabelString"] == f"{idx}.", by_text[name]
        assert by_text[name]["ListId"] == x_id, by_text[name]
    for idx, name in enumerate(("Y one", "Y two", "Y three", "Y four", "Y five"), start=1):
        snap = by_text[name]
        assert snap["ListLabelString"] == f"{idx}.", snap
        assert snap["ListId"] == x_id, snap
        assert snap["ParaStyleName"] == "List Paragraph", snap
        assert snap["ParaAdjust"] == int(_PARA_ADJUST_BLOCK), snap


@native_test
@with_native_doc("writer")
def test_unknown_list_id_starts_its_own_list_uno(ctx, doc):
    """Writing an unknown data-lo-list-id starts a new list with that ListId instead of joining A."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
    for idx, body in enumerate(("Alpha one", "Alpha two")):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, body, False)

    tool_ctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="end",
        content='<ol><li><p data-lo-style="Standard" data-lo-list="Numbering 123" data-lo-list-id="listFromElsewhere">Fresh</p></li></ol>',
    )
    assert res.get("status") == "ok", res

    by_text = {p["text"]: p for p in _iter_paras(doc)}
    assert by_text["Alpha one"]["ListLabelString"] == "1."
    assert by_text["Alpha two"]["ListLabelString"] == "2."
    assert by_text["Fresh"]["ListLabelString"] == "1."
    assert by_text["Fresh"]["ListId"] == "listFromElsewhere"
    assert by_text["Fresh"]["ListId"] != by_text["Alpha one"]["ListId"]


@native_test
@with_native_doc("writer")
@roundtrip
def test_list_item_with_inline_image_preserves_other_list_ids_uno(ctx, doc):
    """An inline image in one list item exports as a <div> that must still count toward list IDs."""
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(png)
        img_path = f.name

    try:
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        text.insertString(cur, "Alpha one", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Alpha two", False)

        graphic = doc.createInstance("com.sun.star.text.TextGraphicObject")
        graphic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        graphic.setPropertyValue(
            "AnchorType", uno.Enum("com.sun.star.text.TextContentAnchorType", "AS_CHARACTER")
        )
        text.insertTextContent(cur, graphic, False)

        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("NumberingStyleName", "")
        text.insertString(cur, "Separator", False)

        for idx, body in enumerate(("Beta one", "Beta two")):
            text.insertControlCharacter(cur, 0, False)
            cur.setPropertyValues(("ListId", "NumberingStyleName"), ("listBetaImage", "Numbering 123"))
            if idx == 0:
                cur.setPropertyValue("ParaIsNumberingRestart", True)
            text.insertString(cur, body, False)

        tool_ctx = native_writer_tool_context(doc, ctx)
        read_res = GetDocumentContent().execute(tool_ctx, scope="full")
        assert read_res.get("status") == "ok", read_res
        xhtml = read_res.get("content") or ""
        assert 'data-lo-list-id="listBetaImage"' in xhtml, xhtml

        write_res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=xhtml)
        assert write_res.get("status") == "ok", write_res

        by_text = {p["text"]: p for p in _iter_paras(doc)}
        alpha_id = by_text["Alpha one"]["ListId"]
        beta_id = by_text["Beta one"]["ListId"]
        assert alpha_id and beta_id and alpha_id != beta_id
        assert by_text["Alpha two"]["ListId"] == alpha_id
        assert by_text["Beta two"]["ListId"] == beta_id
        assert by_text["Alpha one"]["ListLabelString"] == "1."
        assert by_text["Alpha two"]["ListLabelString"] == "2."
        assert by_text["Beta one"]["ListLabelString"] == "1."
        assert by_text["Beta two"]["ListLabelString"] == "2."
    finally:
        if os.path.exists(img_path):
            os.unlink(img_path)


def _create_hierarchical_named_style(doc, name: str) -> None:
    """Create a 3-level hierarchical named numbering style (1. / 1.1. / 1.1.1.)."""
    num_styles = doc.getStyleFamilies().getByName("NumberingStyles")
    if num_styles.hasByName(name):
        return
    style = doc.createInstance("com.sun.star.style.NumberingStyle")
    num_styles.insertByName(name, style)
    rules = style.getPropertyValue("NumberingRules")
    for lvl in range(3):
        props = list(rules.getByIndex(lvl))
        fmt = ".".join(f"%{i + 1}%" for i in range(lvl + 1)) + "."
        for pv in props:
            if pv.Name == "NumberingType":
                pv.Value = 4  # ARABIC
            elif pv.Name == "ParentNumbering":
                pv.Value = lvl + 1
            elif pv.Name == "Suffix":
                pv.Value = "."
            elif pv.Name == "ListFormat":
                pv.Value = fmt
        uno.invoke(rules, "replaceByIndex", (lvl, uno.Any("[]com.sun.star.beans.PropertyValue", tuple(props))))
    style.setPropertyValue("NumberingRules", rules)


@native_test
@with_native_doc("writer")
@roundtrip
def test_inner_list_subrange_rewrite_preserves_numbering_level_uno(ctx, doc):
    """LISTS-01: Lifting an inner <ol> of sub-items and rewriting it preserves NumberingLevel and labels."""
    _create_hierarchical_named_style(doc, "ClausesR6")
    tool_ctx = native_writer_tool_context(doc, ctx)
    items = (
        ("Alpha clause", 0, "1."),
        ("Bravo sub", 1, "1.1."),
        ("Charlie sub", 1, "1.2."),
        ("Delta sub", 1, "1.3."),
        ("Echo clause", 0, "2."),
        ("Foxtrot sub", 1, "2.1."),
    )
    for record in (False, True):
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        for idx, (body, lvl, _lbl) in enumerate(items):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            cur.setPropertyValue("NumberingStyleName", "ClausesR6")
            cur.setPropertyValue("NumberingLevel", lvl)
            text.insertString(cur, body, False)

        read_res = GetDocumentContent().execute(tool_ctx, scope="full")
        assert read_res.get("status") == "ok", read_res
        xhtml = read_res.get("content") or ""
        assert 'data-lo-list-level="1"' in xhtml, xhtml

        inner_match = next(
            m.group(0)
            for m in re.finditer(r"<ol\b[^>]*>(?:(?!</?ol\b).)*?</ol>", xhtml, re.DOTALL)
            if "Charlie sub" in m.group(0)
        )
        doc.setPropertyValue("RecordChanges", record)
        try:
            res = ApplyDocumentContent().execute(
                tool_ctx,
                target="search",
                old_content=inner_match,
                content=inner_match.replace("Charlie sub", "Charlie sub edited"),
            )
            assert res.get("status") == "ok", res
            if record:
                accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        by_text = {p["text"]: p for p in _iter_paras(doc)}
        expected = (
            ("Alpha clause", 0, "1."),
            ("Bravo sub", 1, "1.1."),
            ("Charlie sub edited", 1, "1.2."),
            ("Delta sub", 1, "1.3."),
            ("Echo clause", 0, "2."),
            ("Foxtrot sub", 1, "2.1."),
        )
        for body, lvl, lbl in expected:
            snap = by_text[body]
            assert snap["NumberingLevel"] == lvl, snap
            assert snap["ListLabelString"] == lbl, snap


@native_test
@with_native_doc("writer")
@roundtrip
def test_auto_list_subrange_and_full_roundtrip_preserve_identity_and_format_uno(ctx, doc):
    """LISTS-02/03/10 & D6: Automatic lists keep ListId, custom format, restarts, and zero direct indent without becoming named styles."""
    tool_ctx = native_writer_tool_context(doc, ctx)

    # Part A (LISTS-02 + LISTS-10): HTML-created <ol>, lift items 2-4, edit item 3, write back.
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="full_document",
        content=[
            "<p>Intro</p>",
            "<ol><li>One</li><li>Two</li><li>Three</li><li>Four</li><li>Five</li></ol>",
            "<p>Outro</p>",
        ],
    )
    assert res.get("status") == "ok", res
    before_paras = {p["text"]: p for p in _iter_paras(doc)}
    orig_lid = before_paras["One"]["ListId"]
    num_styles = doc.getStyleFamilies().getByName("NumberingStyles")
    assert before_paras["One"]["NumberingStyleName"] not in set(num_styles.getElementNames())

    read_res = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_res.get("status") == "ok", read_res
    xhtml = read_res.get("content") or ""
    assert f'data-lo-list-id="{orig_lid}"' in xhtml, xhtml
    assert "data-lo-list=" not in xhtml, xhtml
    assert "margin-left:" not in xhtml, xhtml

    lis = re.findall(r"<li\b[^>]*>.*?</li>", xhtml, re.DOTALL)
    middle = "".join(li for li in lis if any(w in li for w in ("Two", "Three", "Four")))
    old_frag = f"<ol>{middle}</ol>"
    edit_res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=old_frag,
        content=old_frag.replace("Three", "Third"),
    )
    assert edit_res.get("status") == "ok", edit_res
    after_a = {p["text"]: p for p in _iter_paras(doc)}
    named_after_a = set(num_styles.getElementNames())
    for idx, label in enumerate(("One", "Two", "Third", "Four", "Five"), start=1):
        snap = after_a[label]
        assert snap["ListId"] == orig_lid, snap
        assert snap["ListLabelString"] == f"{idx}.", snap
        assert snap["ParaLeftMargin"] == 0, snap
        assert snap["NumberingStyleName"] not in named_after_a, snap

    # Part B (LISTS-03): Custom automatic NumberingRules with (a) format, restart, start value, and interruption.
    text = doc.getText()
    text.setString("")
    rules = doc.createInstance("com.sun.star.text.NumberingRules")
    lvl0 = list(rules.getByIndex(0))
    for pv in lvl0:
        if pv.Name == "NumberingType":
            pv.Value = 1  # CHARS_LOWER_LETTER
        elif pv.Name == "Prefix":
            pv.Value = "("
        elif pv.Name == "Suffix":
            pv.Value = ")"
        elif pv.Name == "ListFormat":
            pv.Value = "(%1%)"
    uno.invoke(rules, "replaceByIndex", (0, uno.Any("[]com.sun.star.beans.PropertyValue", tuple(lvl0))))
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingRules", rules)
    text.insertString(cur, "Auto A", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Auto B", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("NumberingStyleName", "")
    text.insertString(cur, "Interrupting paragraph", False)
    auto_rule_name = _para(doc, "Auto A")["NumberingStyleName"]
    auto_lid = _para(doc, "Auto A")["ListId"]
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValues(("ListId", "NumberingStyleName"), (auto_lid, auto_rule_name))
    text.insertString(cur, "Auto C", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaIsNumberingRestart", True)
    text.insertString(cur, "Auto Restart", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaIsNumberingRestart", True)
    cur.setPropertyValue("NumberingStartValue", 5)
    text.insertString(cur, "Auto Fifth", False)

    read_b = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_b.get("status") == "ok", read_b
    write_b = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=read_b["content"])
    assert write_b.get("status") == "ok", write_b
    after_b = {p["text"]: p for p in _iter_paras(doc)}
    named_after_b = set(num_styles.getElementNames())
    for body, lbl in (
        ("Auto A", "(a)"),
        ("Auto B", "(b)"),
        ("Auto C", "(c)"),
        ("Auto Restart", "(a)"),
        ("Auto Fifth", "(e)"),
    ):
        snap = after_b[body]
        assert snap["ListLabelString"] == lbl, snap
        assert snap["ListId"] == auto_lid, snap
        assert snap["NumberingStyleName"] not in named_after_b, snap


@native_test
@with_native_doc("writer")
@roundtrip
def test_auto_list_restart_at_one_overrides_non_one_rule_start_uno(ctx, doc):
    """Automatic-list item explicitly restarted at 1 keeps label '1.' instead of the rule's StartWith."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    rules = doc.createInstance("com.sun.star.text.NumberingRules")
    lvl0 = list(rules.getByIndex(0))
    for pv in lvl0:
        if pv.Name == "NumberingType":
            pv.Value = 4  # ARABIC
        elif pv.Name == "StartWith":
            pv.Value = 5
    uno.invoke(rules, "replaceByIndex", (0, uno.Any("[]com.sun.star.beans.PropertyValue", tuple(lvl0))))

    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingRules", rules)
    text.insertString(cur, "Item A", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Item B", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaIsNumberingRestart", True)
    cur.setPropertyValue("NumberingStartValue", 1)
    text.insertString(cur, "Item Restart", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaIsNumberingRestart", False)
    text.insertString(cur, "Item After", False)

    read_res = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_res.get("status") == "ok", read_res
    xhtml = read_res.get("content") or ""
    assert 'data-lo-list-restart="1"' in xhtml, xhtml

    write_res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=xhtml)
    assert write_res.get("status") == "ok", write_res
    for body, lbl in (
        ("Item A", "5."),
        ("Item B", "6."),
        ("Item Restart", "1."),
        ("Item After", "2."),
    ):
        snap = _para(doc, body)
        assert snap["ListLabelString"] == lbl, snap


@native_test
@with_native_doc("writer")
def test_append_after_list_clears_inherited_numbering_uno(ctx, doc):
    """LISTS-04: Appending <p>, plain text, or <h2> after a list item clears inherited numbering; <ol> stays numbered."""
    tool_ctx = native_writer_tool_context(doc, ctx)

    for content, kwargs in (
        ("<p>Closing paragraph</p>", {"target": "end"}),
        ("Closing plain text", {"target": "end"}),
        ("<h2>Closing heading</h2>", {"target": "end"}),
        ("<p>After last item</p>", {"target": "search", "old_content": "Item two", "position": "after"}),
    ):
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        text.insertString(cur, "Item one", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Item two", False)

        res = ApplyDocumentContent().execute(tool_ctx, content=content, **kwargs)
        assert res.get("status") == "ok", res
        paras = list(_iter_paras(doc))
        last = paras[-1]
        expected_nums = ("", "Outline") if last["ParaStyleName"].startswith("Heading") else ("",)
        assert last["NumberingStyleName"] in expected_nums, (content, last)
        assert last["ListLabelString"] == "", (content, last)

    # HTML-made list at end + <p> and <ol> appended.
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="full_document",
        content=["<p>Intro</p>", "<ol><li>One</li><li>Two</li></ol>"],
    )
    assert res.get("status") == "ok", res
    res_p = ApplyDocumentContent().execute(tool_ctx, target="end", content="<p>Closing after auto</p>")
    assert res_p.get("status") == "ok", res_p
    closing = _para(doc, "Closing after auto")
    assert closing["NumberingStyleName"] == "", closing
    assert closing["ListLabelString"] == "", closing

    # Appending an <ol> after a list still produces a numbered item.
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
    text.insertString(cur, "Item one", False)
    res_ol = ApplyDocumentContent().execute(tool_ctx, target="end", content="<ol><li>Added item</li></ol>")
    assert res_ol.get("status") == "ok", res_ol
    added = _para(doc, "Added item")
    assert added["NumberingStyleName"] != "", added
    assert added["ListLabelString"] != "", added

    # Appending or inserting a heading after a list must keep the heading style's own
    # numbering (both style-linked numbering and Tools -> Chapter Numbering).
    from plugin.doc.text_helpers import clear_direct_numbering

    _create_custom_numbering_style(doc, "ArticleNumR6", _NUMBERING_ARABIC, "Article %1%")
    h1_style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
    orig_h1_num = h1_style.getPropertyValue("NumberingStyleName")
    cn = doc.getChapterNumberingRules()
    orig_cn_lvl0 = tuple(cn.getByIndex(0))
    try:
        # (a) Heading 1 style linked to a named numbering style (Word-origin contract pattern).
        h1_style.setPropertyValue("NumberingStyleName", "ArticleNumR6")
        for kwargs in (
            {"target": "end"},
            {"target": "search", "old_content": "Item two", "position": "after"},
        ):
            text = doc.getText()
            text.setString("")
            cur = text.createTextCursor()
            clear_direct_numbering(cur)
            cur.setPropertyValue("ParaStyleName", "Heading 1")
            text.insertString(cur, "First Article", False)
            text.insertControlCharacter(cur, 0, False)
            cur.setPropertyValue("ParaStyleName", "Standard")
            cur.setPropertyValue("NumberingStyleName", "Numbering 123")
            text.insertString(cur, "Item one", False)
            text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, "Item two", False)

            res_h1 = ApplyDocumentContent().execute(tool_ctx, content="<h1>Second Article</h1>", **kwargs)
            assert res_h1.get("status") == "ok", res_h1
            assert _para(doc, "First Article")["ListLabelString"] == "Article 1"
            h1_snap = _para(doc, "Second Article")
            assert h1_snap["NumberingStyleName"] == "ArticleNumR6", (kwargs, h1_snap)
            assert h1_snap["ListLabelString"] == "Article 2", (kwargs, h1_snap)

        # (b) Heading 1 numbered via Tools -> Chapter Numbering (Outline).
        h1_style.setPropertyValue("NumberingStyleName", orig_h1_num)
        cn_props = list(cn.getByIndex(0))
        for pv in cn_props:
            if pv.Name == "HeadingStyleName":
                pv.Value = "Heading 1"
            elif pv.Name == "NumberingType":
                pv.Value = _NUMBERING_ARABIC
            elif pv.Name == "Prefix":
                pv.Value = "Chapter "
        uno.invoke(cn, "replaceByIndex", (0, uno.Any("[]com.sun.star.beans.PropertyValue", tuple(cn_props))))

        for kwargs in (
            {"target": "end"},
            {"target": "search", "old_content": "Item two", "position": "after"},
        ):
            text = doc.getText()
            text.setString("")
            cur = text.createTextCursor()
            clear_direct_numbering(cur)
            cur.setPropertyValue("ParaStyleName", "Heading 1")
            text.insertString(cur, "Opening", False)
            text.insertControlCharacter(cur, 0, False)
            cur.setPropertyValue("ParaStyleName", "Standard")
            cur.setPropertyValue("NumberingStyleName", "Numbering 123")
            text.insertString(cur, "Item one", False)
            text.insertControlCharacter(cur, 0, False)
            cur.setPropertyValue("ParaLeftMargin", 3000)
            text.insertString(cur, "Item two", False)

            res_ch = ApplyDocumentContent().execute(
                tool_ctx, content='<h1 align="center">Closing</h1>', **kwargs
            )
            assert res_ch.get("status") == "ok", res_ch
            assert _para(doc, "Opening")["ListLabelString"] == "Chapter 1"
            ch_snap = _para(doc, "Closing")
            assert ch_snap["NumberingStyleName"] == "Outline", (kwargs, ch_snap)
            assert ch_snap["NumberingIsNumber"] is True, (kwargs, ch_snap)
            assert ch_snap["ListLabelString"] == "Chapter 2", (kwargs, ch_snap)
            # ParagraphAdjust.CENTER == 3; direct indent from "Item two" does not leak onto "Closing".
            assert ch_snap["ParaAdjust"] == 3, (kwargs, ch_snap)
            assert ch_snap["ParaLeftMargin"] == 0, (kwargs, ch_snap)
    finally:
        h1_style.setPropertyValue("NumberingStyleName", orig_h1_num)
        uno.invoke(cn, "replaceByIndex", (0, uno.Any("[]com.sun.star.beans.PropertyValue", orig_cn_lvl0)))


@native_test
@with_native_doc("writer")
@roundtrip
def test_leading_unnumbered_list_header_roundtrip_uno(ctx, doc):
    """LISTS-08: A leading unnumbered list entry stays unnumbered across full read and write-back."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for idx, (body, is_num) in enumerate((
        ("Unnumbered lead-in", False),
        ("Alpha one", True),
        ("Alpha two", True),
        ("Unnumbered middle", False),
        ("Alpha three", True),
    )):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        cur.setPropertyValue("NumberingIsNumber", is_num)
        text.insertString(cur, body, False)

    read_res = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_res.get("status") == "ok", read_res
    assert 'data-lo-list-unnumbered="true"' in (read_res.get("content") or ""), read_res
    write_res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=read_res["content"])
    assert write_res.get("status") == "ok", write_res

    by_text = {p["text"]: p for p in _iter_paras(doc)}
    assert by_text["Unnumbered lead-in"]["NumberingIsNumber"] is False
    assert by_text["Unnumbered lead-in"]["ListLabelString"] == ""
    assert by_text["Alpha one"]["ListLabelString"] == "1."
    assert by_text["Alpha two"]["ListLabelString"] == "2."
    assert by_text["Unnumbered middle"]["NumberingIsNumber"] is False
    assert by_text["Unnumbered middle"]["ListLabelString"] == ""
    assert by_text["Alpha three"]["ListLabelString"] == "3."


@native_test
@with_native_doc("writer")
@roundtrip
def test_recorded_whole_para_list_item_replace_keeps_list_id_uno(ctx, doc):
    """Recorded whole-paragraph replacement of a list item keeps its ListId (not the rule default)."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    alpha_id, beta_id, _x_id = _seed_separate_lists_fixture(doc)
    assert beta_id != alpha_id

    try:
        doc.setPropertyValue("RecordChanges", True)
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content="Beta two",
            content="<p>Beta two revised</p>",
        )
        assert res.get("status") == "ok", res
        pending = _para(doc, "Beta two revised")
        assert pending["ListId"] == beta_id, pending
        assert pending["NumberingStyleName"] == "Numbering 123", pending

        accept_all_changes(doc, ctx)
        by_text = {p["text"]: p for p in _iter_paras(doc)}
        assert by_text["Beta two revised"]["ListId"] == beta_id, by_text["Beta two revised"]
        assert by_text["Beta two revised"]["NumberingStyleName"] == "Numbering 123", by_text["Beta two revised"]
        assert by_text["Beta two revised"]["ListLabelString"] == "2.", by_text["Beta two revised"]
        assert by_text["Beta three"]["ListLabelString"] == "3.", by_text["Beta three"]

        res_rej = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content="Beta four",
            content="<p>Beta four revised</p>",
        )
        assert res_rej.get("status") == "ok", res_rej
        reject_all_changes(doc, ctx)
        after_rej = _para(doc, "Beta four")
        assert after_rej["ListId"] == beta_id, after_rej
        assert after_rej["ListLabelString"] == "4.", after_rej
    finally:
        doc.setPropertyValue("RecordChanges", False)


def _list_rows(doc, prefix: str = "Y "):
    """Return ``(text, NumberingLevel, ParaIsNumberingRestart, ListLabelString)`` for matching items."""
    return [
        (p["text"], p["NumberingLevel"], p["ParaIsNumberingRestart"], p["ListLabelString"])
        for p in _iter_paras(doc)
        if p["text"].startswith(prefix)
    ]


@native_test
@with_native_doc("writer")
def test_recorded_list_writeback_struck_items_keep_numbering_after_reload_uno(ctx, doc):
    """Struck items of a recorded list write-back keep their numbering while pending and after .docx reload."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    _seed_separate_lists_fixture(doc)
    orig_rows = _list_rows(doc)

    read_res = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_res.get("status") == "ok", read_res
    xhtml = read_res.get("content") or ""
    lis = re.findall(r"<li\b[^>]*>.*?</li>", xhtml, re.DOTALL)
    y_slice = "".join(li for li in lis if any(k in li for k in ("Y two", "Y three", "Y four")))

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content=f"<ol>{y_slice}</ol>",
            content=f"<ol>{y_slice.replace('Y three', 'Y three edited')}</ol>",
        )
        assert res.get("status") == "ok", res

        pending_rows = _list_rows(doc)
        assert pending_rows[:4] == orig_rows[:4], pending_rows

        with reloaded_as_docx(ctx, doc) as reloaded:
            reject_all_changes(reloaded, ctx)
            assert _list_rows(reloaded) == orig_rows
            for snap in _iter_paras(reloaded):
                if snap["text"].startswith("Y "):
                    assert snap["ParaStyleName"] == "List Paragraph", snap
                    assert snap["ParaAdjust"] == _PARA_ADJUST_BLOCK, snap

        with reloaded_as_docx(ctx, doc) as reloaded:
            accept_all_changes(reloaded, ctx)
            assert _list_rows(reloaded) == [
                ("Y one", 0, True, "1."),
                ("Y two", 0, False, "2."),
                ("Y three edited", 0, False, "3."),
                ("Y four", 0, False, "4."),
                ("Y five", 0, False, "5."),
            ]

        reject_all_changes(doc, ctx)
        assert _list_rows(doc) == orig_rows
    finally:
        doc.setPropertyValue("RecordChanges", False)


def _clause_rows(doc: Any) -> list[tuple[str, str, int, str]]:
    """``(text, ParaStyleName, ParaAdjust, ListLabelString)`` for non-empty body paragraphs."""
    return [
        (p["text"], p["ParaStyleName"], p["ParaAdjust"], p["ListLabelString"])
        for p in _iter_paras(doc)
    ]


def _body_para_texts(doc: Any) -> list[str]:
    """Every body paragraph string, including the empty ones ``_iter_paras`` skips."""
    return [para.getString() for para in body_paragraphs(doc.getText())]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_clause_rewrite_rejects_after_docx_reload_uno(ctx, doc):
    """Reject All of a recorded ``<p>`` clause rewrite restores text, style, alignment and labels.

    The check runs after a DOCX reload and again in the same session. Numbering style names
    are omitted because a DOCX import renames ``Numbering 123``.
    """
    seed_styled_body(
        doc,
        [
            ("Text body", "Y one"),
            ("Text body", "Y two clause"),
            ("Text body", "Y three"),
            ("Text body", "Tail"),
        ],
    )
    for para in body_paragraphs(doc.getText())[:3]:
        para.setPropertyValue("NumberingStyleName", "Numbering 123")
        para.setPropertyValue("ParaAdjust", _PARA_ADJUST_BLOCK)
    baseline = _clause_rows(doc)
    baseline_texts = _body_para_texts(doc)
    assert baseline[:3] == [
        ("Y one", "Text body", _PARA_ADJUST_BLOCK, "1."),
        ("Y two clause", "Text body", _PARA_ADJUST_BLOCK, "2."),
        ("Y three", "Text body", _PARA_ADJUST_BLOCK, "3."),
    ]
    assert baseline[3][:2] == ("Tail", "Text body")
    tool_ctx = native_writer_tool_context(doc, ctx)
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content="Y two clause",
            content="<p>Y two rewritten</p>",
        )
        assert res.get("status") == "ok", res
        assert doc.getRedlines().getCount() > 0
        with reloaded_as_docx(ctx, doc) as reloaded:
            reject_all_changes(reloaded, ctx)
            assert _clause_rows(reloaded) == baseline
            assert _body_para_texts(reloaded) == baseline_texts
        reject_all_changes(doc, ctx)
        assert _clause_rows(doc) == baseline
        assert _body_para_texts(doc) == baseline_texts
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_recorded_item_replace_keeps_level_and_restart_of_struck_item_uno(ctx, doc):
    """Recorded whole-paragraph replacement keeps the struck item's level, restart, and start value."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    _seed_separate_lists_fixture(doc)
    by_para = {str(el.getString() or ""): el for el in _iter_body_para_elements(doc)}
    by_para["Y two"].setPropertyValue("NumberingLevel", 1)
    by_para["Y four"].setPropertyValue("ParaIsNumberingRestart", True)
    by_para["Y four"].setPropertyValue("NumberingStartValue", 7)
    orig_rows = _list_rows(doc)

    doc.setPropertyValue("RecordChanges", True)
    try:
        res_two = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content="Y two",
            content="<p>Y two revised</p>",
        )
        assert res_two.get("status") == "ok", res_two
        res_four = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content="Y four",
            content="<p>Y four revised</p>",
        )
        assert res_four.get("status") == "ok", res_four

        pending_by_text = {row[0]: row for row in _list_rows(doc)}
        assert pending_by_text["Y two"][1] == 1, pending_by_text["Y two"]
        assert pending_by_text["Y four"][2] is True, pending_by_text["Y four"]
        assert pending_by_text["Y four"][3] == "7.", pending_by_text["Y four"]

        with reloaded_as_docx(ctx, doc) as reloaded:
            reject_all_changes(reloaded, ctx)
            assert _list_rows(reloaded) == orig_rows

        accept_all_changes(doc, ctx)
        swapped = {"Y two": "Y two revised", "Y four": "Y four revised"}
        expected_accepted = [
            (swapped.get(text, text), lvl, rst, lbl)
            for text, lvl, rst, lbl in orig_rows
        ]
        assert _list_rows(doc) == expected_accepted
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_recorded_first_items_replace_keeps_restart_uno(ctx, doc):
    """Recorded replacement at the top of the body ('following' shape) restores restart on the first struck item."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for idx, body in enumerate(("Top one", "Top two", "Top three", "Top four")):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        if idx == 0:
            cur.setPropertyValue("ParaIsNumberingRestart", True)
        text.insertString(cur, body, False)
    orig_rows = _list_rows(doc, "Top ")
    assert orig_rows == [
        ("Top one", 0, True, "1."),
        ("Top two", 0, False, "2."),
        ("Top three", 0, False, "3."),
        ("Top four", 0, False, "4."),
    ], orig_rows

    read_res = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read_res.get("status") == "ok", read_res
    xhtml = read_res.get("content") or ""
    lis = re.findall(r"<li\b[^>]*>.*?</li>", xhtml, re.DOTALL)
    top_slice = "".join(li for li in lis if any(k in li for k in ("Top one", "Top two", "Top three")))

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="search",
            old_content=f"<ol>{top_slice}</ol>",
            content=f"<ol>{top_slice.replace('Top two', 'Top two edited')}</ol>",
        )
        assert res.get("status") == "ok", res

        pending = _list_rows(doc, "Top ")
        struck = pending[3:6]
        assert [row[0] for row in struck] == ["Top one", "Top two", "Top three"], pending
        assert [row[2] for row in struck] == [True, False, False], pending

        with reloaded_as_docx(ctx, doc) as reloaded:
            reject_all_changes(reloaded, ctx)
            assert _list_rows(reloaded, "Top ") == orig_rows
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_untracked_partial_range_block_replace_keeps_tail_level_and_restart_uno(ctx, doc):
    """Untracked partial-range block replace ending inside a list item keeps the tail's level and restart."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for idx, (body, lvl, restart, start) in enumerate(
        (
            ("First alpha", 0, False, None),
            ("Second tail", 1, True, 7),
            ("Third after", 1, False, None),
        )
    ):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        cur.setPropertyValue("NumberingLevel", lvl)
        if restart:
            cur.setPropertyValue("ParaIsNumberingRestart", True)
            cur.setPropertyValue("NumberingStartValue", start)
        text.insertString(cur, body, False)

    by_para = {str(el.getString() or ""): el for el in _iter_body_para_elements(doc)}
    sel = text.createTextCursorByRange(by_para["First alpha"].getStart())
    sel.goRight(len("First "), False)
    end_cur = text.createTextCursorByRange(by_para["Second tail"].getStart())
    end_cur.goRight(len("Second"), False)
    sel.gotoRange(end_cur.getStart(), True)
    doc.getCurrentController().select(sel)

    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="selection",
        content="<p>One</p><p>Two</p>",
    )
    assert res.get("status") == "ok", res

    tail = _para(doc, "Two tail")
    assert tail["NumberingLevel"] == 1, tail
    assert tail["ParaIsNumberingRestart"] is True, tail
    assert tail["ListLabelString"] == "7.", tail
    assert _para(doc, "Third after")["ListLabelString"] == "8.", _para(doc, "Third after")


def _seed_partial_clause_fixture(doc, *, non_list_first: bool = False) -> None:
    """Seed numbered clauses with varied level/restart (and optional plain intro) for partial replace tests."""
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    if not para_styles.hasByName("List Paragraph"):
        para_styles.insertByName("List Paragraph", doc.createInstance("com.sun.star.style.ParagraphStyle"))
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", "")
    cur.setPropertyValue("ParaStyleName", "Standard")
    if non_list_first:
        items = [
            ("Intro alpha", None, 0, False, None),
            ("C one first", "Numbering 123", 0, True, None),
            ("C two middle", "Numbering 123", 1, False, None),
            ("C three end", "Numbering 123", 0, False, None),
            ("C four after", "Numbering 123", 0, False, None),
        ]
    else:
        items = [
            ("C one alpha", "Numbering 123", 0, True, None),
            ("C two middle", "Numbering 123", 1, False, None),
            ("C three end", "Numbering 123", 0, True, 7),
            ("C four after", "Numbering 123", 0, False, None),
        ]
    for idx, (body, style, lvl, restart, start) in enumerate(items):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        if style is not None:
            cur.setPropertyValue("ParaStyleName", "List Paragraph")
            cur.setPropertyValue("ParaAdjust", _PARA_ADJUST_BLOCK)
            cur.setPropertyValue("NumberingStyleName", style)
            cur.setPropertyValue("NumberingLevel", lvl)
            if restart:
                cur.setPropertyValue("ParaIsNumberingRestart", True)
                if start is not None:
                    cur.setPropertyValue("NumberingStartValue", start)
        else:
            cur.setPropertyValue("NumberingStyleName", "")
        text.insertString(cur, body, False)


@native_test(nightly=True)
@with_native_doc("writer")
def test_recorded_partial_block_replace_keeps_struck_clause_numbering_uno(ctx, doc):
    """Recorded partial block replace starting mid-paragraph keeps struck clause numbers on reload + Reject All."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    for mode, partial_end in (
        ("search", False),
        ("search", True),
        ("selection", False),
        ("selection", True),
    ):
        _seed_partial_clause_fixture(doc)
        orig_rows = _list_rows(doc, "C ")
        assert orig_rows == [
            ("C one alpha", 0, True, "1."),
            ("C two middle", 1, False, "1."),
            ("C three end", 0, True, "7."),
            ("C four after", 0, False, "8."),
        ], orig_rows

        doc.setPropertyValue("RecordChanges", True)
        try:
            if mode == "selection":
                by_para = {str(el.getString() or ""): el for el in _iter_body_para_elements(doc)}
                sel = text.createTextCursorByRange(by_para["C one alpha"].getStart())
                sel.goRight(len("C one "), False)
                if partial_end:
                    end_cur = text.createTextCursorByRange(by_para["C three end"].getStart())
                    end_cur.goRight(len("C three "), False)
                    sel.gotoRange(end_cur.getStart(), True)
                else:
                    sel.gotoRange(by_para["C three end"].getEnd(), True)
                doc.getCurrentController().select(sel)
                res = ApplyDocumentContent().execute(
                    tool_ctx,
                    target="selection",
                    content="<p>NEW A</p><p>NEW B</p>",
                )
            else:
                old_c = (
                    "alpha\nC two middle\nC three "
                    if partial_end
                    else "alpha\nC two middle\nC three end"
                )
                res = ApplyDocumentContent().execute(
                    tool_ctx,
                    target="search",
                    old_content=old_c,
                    content="<p>NEW A</p><p>NEW B</p>",
                )
            assert res.get("status") == "ok", (mode, partial_end, res)

            pending_by_text = {row[0]: row for row in _list_rows(doc, "C ")}
            assert pending_by_text["C two middle"] == ("C two middle", 1, False, "1."), (
                mode,
                partial_end,
                pending_by_text,
            )
            struck_end_key = (
                "C three end"
                if mode == "selection"
                else ("C three NEW A" if partial_end else "C three endNEW A")
            )
            assert pending_by_text[struck_end_key][1:] == (0, True, "7."), (
                mode,
                partial_end,
                pending_by_text,
            )

            with reloaded_as_docx(ctx, doc) as reloaded:
                reject_all_changes(reloaded, ctx)
                assert _list_rows(reloaded, "C ") == orig_rows, (mode, partial_end)
                for snap in _iter_paras(reloaded):
                    if snap["text"].startswith("C "):
                        assert snap["ParaStyleName"] == "List Paragraph", (mode, partial_end, snap)
                        assert snap["ParaAdjust"] == _PARA_ADJUST_BLOCK, (mode, partial_end, snap)

            with reloaded_as_docx(ctx, doc) as reloaded:
                accept_all_changes(reloaded, ctx)
                accepted_rows = [
                    (
                        p["text"],
                        p["ParaStyleName"],
                        p["NumberingLevel"],
                        p["ParaIsNumberingRestart"],
                        p["ListLabelString"],
                    )
                    for p in _iter_paras(reloaded)
                ]
                expected_accepted = (
                    [
                        ("C one NEW A", "List Paragraph", 0, True, "1."),
                        ("NEW Bend", "List Paragraph", 0, True, "7."),
                        ("C four after", "List Paragraph", 0, False, "8."),
                    ]
                    if partial_end
                    else [
                        ("C one NEW A", "List Paragraph", 0, True, "1."),
                        ("NEW B", "Text body", 0, False, ""),
                        ("C four after", "List Paragraph", 0, False, "2."),
                    ]
                )
                assert accepted_rows == expected_accepted, (mode, partial_end, accepted_rows)

            reject_all_changes(doc, ctx)
            assert _list_rows(doc, "C ") == orig_rows, (mode, partial_end)
        finally:
            doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
def test_recorded_partial_block_replace_from_clause_start_keeps_numbering_uno(ctx: Any) -> None:
    """Recorded partial replace from a clause start keeps the end restart on Accept and the seed on Reject.

    Each case uses a fresh document. Re-seeding one document leaves a numbering restart on "C one alpha".
    """
    for mode in ("selection", "search"):
        for resolve in (accept_all_changes, reject_all_changes):
            with TestingFactory.native_doc(ctx, reuse=False) as doc:
                _seed_partial_clause_fixture(doc)
                seed_rows = _list_rows(doc, "C ")
                text = doc.getText()
                tool_ctx = native_writer_tool_context(doc, ctx)
                doc.setPropertyValue("RecordChanges", True)
                try:
                    if mode == "selection":
                        by_para = {str(el.getString() or ""): el for el in _iter_body_para_elements(doc)}
                        sel = text.createTextCursorByRange(by_para["C one alpha"].getStart())
                        end_cur = text.createTextCursorByRange(by_para["C three end"].getStart())
                        end_cur.goRight(len("C three "), False)
                        sel.gotoRange(end_cur.getStart(), True)
                        doc.getCurrentController().select(sel)
                        res = ApplyDocumentContent().execute(
                            tool_ctx,
                            target="selection",
                            content="<p>NEW A</p><p>NEW B </p>",
                        )
                    else:
                        res = ApplyDocumentContent().execute(
                            tool_ctx,
                            target="search",
                            old_content="C one alpha\nC two middle\nC three ",
                            content="<p>NEW A</p><p>NEW B </p>",
                        )
                    assert res.get("status") == "ok", (mode, res)
                finally:
                    doc.setPropertyValue("RecordChanges", False)
                resolve(doc, ctx)
                if resolve is accept_all_changes:
                    rows = [(p["text"], p["ListLabelString"]) for p in _iter_paras(doc)]
                    assert rows == [
                        ("NEW A", ""),
                        ("NEW B end", "7."),
                        ("C four after", "8."),
                    ], (mode, rows)
                else:
                    # _list_rows includes ParaIsNumberingRestart, so Reject must match the seed rows.
                    rejected = _list_rows(doc, "C ")
                    assert rejected == seed_rows, (mode, rejected)


@native_test
@with_native_doc("writer")
def test_recorded_partial_block_replace_across_pending_insertion_keeps_clause_numbers_uno(ctx, doc):
    """Crossing an agent's own pending insertion during a partial replace does not shift struck formats."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    _seed_partial_clause_fixture(doc)
    orig_rows = _list_rows(doc, "C ")
    assert orig_rows == [
        ("C one alpha", 0, True, "1."),
        ("C two middle", 1, False, "1."),
        ("C three end", 0, True, "7."),
        ("C four after", 0, False, "8."),
    ], orig_rows

    doc.setPropertyValue("RecordChanges", True)
    try:
        # Edit 1: insert a pending clause paragraph as the same author so Edit 2's clear
        # physically removes it via PreAppendDeleteRedline (Insert case).
        by_para = {str(el.getString() or ""): el for el in _iter_body_para_elements(doc)}
        ins_cur = text.createTextCursorByRange(by_para["C one alpha"].getEnd())
        doc.getCurrentController().select(ins_cur)
        res_edit1 = ApplyDocumentContent().execute(
            tool_ctx,
            target="selection",
            content="<p>Pending clause</p>",
        )
        assert res_edit1.get("status") == "ok", res_edit1

        # Edit 2: partial block replace from mid-"C one alpha" across "Pending clause" to "C three end".
        by_para = {str(el.getString() or ""): el for el in _iter_body_para_elements(doc)}
        assert "Pending clause" in by_para, list(by_para)
        pending_para = by_para["Pending clause"]
        sel = text.createTextCursorByRange(by_para["C one alpha"].getStart())
        sel.goRight(len("C one "), False)
        sel.gotoRange(by_para["C three end"].getEnd(), True)
        doc.getCurrentController().select(sel)
        res_edit2 = ApplyDocumentContent().execute(
            tool_ctx,
            target="selection",
            content="<p>NEW A</p><p>NEW B</p>",
        )
        assert res_edit2.get("status") == "ok", res_edit2
        assert not pending_para.hasElements(), "edit 2 should physically remove the pending insertion"

        pending_by_text = {row[0]: row for row in _list_rows(doc, "C ")}
        assert pending_by_text["C two middle"] == ("C two middle", 1, False, "1."), pending_by_text
        assert pending_by_text["C three end"] == ("C three end", 0, True, "7."), pending_by_text
        assert pending_by_text["C four after"] == ("C four after", 0, False, "8."), pending_by_text

        with reloaded_as_docx(ctx, doc) as reloaded:
            reject_all_changes(reloaded, ctx)
            assert _list_rows(reloaded, "C ") == orig_rows

        reject_all_changes(doc, ctx)
        assert _list_rows(doc, "C ") == orig_rows
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_recorded_partial_block_replace_in_table_cell_keeps_struck_clause_numbering_uno(ctx, doc):
    """Recorded partial block replace inside a multi-paragraph table cell keeps struck clause numbering."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(text.createTextCursor(), table, False)

    def _cell_rows(target_doc) -> list[tuple[str, int, bool, str]]:
        tbl = target_doc.getTextTables().getByIndex(0)
        cell_text = tbl.getCellByName("A1").getText()
        rows: list[tuple[str, int, bool, str]] = []
        enum = cell_text.createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            rows.append(
                (
                    str(el.getString() or ""),
                    int(el.getPropertyValue("NumberingLevel") or 0),
                    bool(el.getPropertyValue("ParaIsNumberingRestart")),
                    str(el.getPropertyValue("ListLabelString") or ""),
                )
            )
        return rows

    cell_text = table.getCellByName("A1").getText()
    cur = cell_text.createTextCursor()
    for idx, (body, style, lvl, restart, start) in enumerate(
        (
            ("Cell intro alpha", None, 0, False, None),
            ("Cell one first", "Numbering 123", 0, True, None),
            ("Cell two mid", "Numbering 123", 1, False, None),
            ("Cell three end", "Numbering 123", 0, True, 7),
            ("Cell four after", "Numbering 123", 0, False, None),
        )
    ):
        if idx:
            cell_text.insertControlCharacter(cur, 0, False)
        if style is not None:
            cur.setPropertyValue("NumberingStyleName", style)
            cur.setPropertyValue("NumberingLevel", lvl)
            if restart:
                cur.setPropertyValue("ParaIsNumberingRestart", True)
                if start is not None:
                    cur.setPropertyValue("NumberingStartValue", start)
        else:
            cur.setPropertyValue("NumberingStyleName", "")
        cell_text.insertString(cur, body, False)

    orig_rows = _cell_rows(doc)
    assert orig_rows == [
        ("Cell intro alpha", 0, False, ""),
        ("Cell one first", 0, True, "1."),
        ("Cell two mid", 1, False, "1."),
        ("Cell three end", 0, True, "7."),
        ("Cell four after", 0, False, "8."),
    ], orig_rows

    cell_paras: list[Any] = []
    enum = cell_text.createEnumeration()
    while enum_has_more(enum):
        cell_paras.append(enum.nextElement())

    doc.setPropertyValue("RecordChanges", True)
    try:
        sel = cell_text.createTextCursorByRange(cell_paras[0].getStart())
        sel.goRight(len("Cell intro "), False)
        sel.gotoRange(cell_paras[3].getEnd(), True)
        doc.getCurrentController().select(sel)
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="selection",
            content="NEW A\nNEW B",
        )
        assert res.get("status") == "ok", res

        pending_by_text = {row[0]: row for row in _cell_rows(doc)}
        assert pending_by_text["Cell one first"] == ("Cell one first", 0, True, "1."), pending_by_text
        assert pending_by_text["Cell two mid"] == ("Cell two mid", 1, False, "1."), pending_by_text
        assert pending_by_text["Cell three end"] == ("Cell three end", 0, True, "7."), pending_by_text
        assert pending_by_text["Cell four after"] == ("Cell four after", 0, False, "8."), pending_by_text

        with reloaded_as_docx(ctx, doc) as reloaded:
            reject_all_changes(reloaded, ctx)
            assert _cell_rows(reloaded) == orig_rows

        reject_all_changes(doc, ctx)
        assert _cell_rows(doc) == orig_rows
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_recorded_partial_block_replace_from_plain_para_keeps_struck_list_uno(ctx, doc):
    """Recorded partial block replace starting inside a plain paragraph keeps numbering on struck list items."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    for mode, partial_end in (("search", False), ("selection", True)):
        _seed_partial_clause_fixture(doc, non_list_first=True)
        orig_rows = _list_rows(doc, "C ")
        assert orig_rows == [
            ("C one first", 0, True, "1."),
            ("C two middle", 1, False, "1."),
            ("C three end", 0, False, "2."),
            ("C four after", 0, False, "3."),
        ], orig_rows

        doc.setPropertyValue("RecordChanges", True)
        try:
            if mode == "selection":
                by_para = {str(el.getString() or ""): el for el in _iter_body_para_elements(doc)}
                sel = text.createTextCursorByRange(by_para["Intro alpha"].getStart())
                sel.goRight(len("Intro "), False)
                end_cur = text.createTextCursorByRange(by_para["C three end"].getStart())
                end_cur.goRight(len("C three "), False)
                sel.gotoRange(end_cur.getStart(), True)
                doc.getCurrentController().select(sel)
                res = ApplyDocumentContent().execute(
                    tool_ctx,
                    target="selection",
                    content="<p>NEW A</p><p>NEW B</p>",
                )
            else:
                res = ApplyDocumentContent().execute(
                    tool_ctx,
                    target="search",
                    old_content="alpha\nC one first\nC two middle\nC three end",
                    content="<p>NEW A</p><p>NEW B</p>",
                )
            assert res.get("status") == "ok", (mode, partial_end, res)

            pending_by_text = {row[0]: row for row in _list_rows(doc, "C ")}
            assert pending_by_text["C one first"] == ("C one first", 0, True, "1."), pending_by_text
            assert pending_by_text["C two middle"] == ("C two middle", 1, False, "1."), pending_by_text
            assert pending_by_text["C four after"] == ("C four after", 0, False, "3."), pending_by_text

            with reloaded_as_docx(ctx, doc) as reloaded:
                reject_all_changes(reloaded, ctx)
                assert _para(reloaded, "Intro alpha")["NumberingStyleName"] == ""
                assert _list_rows(reloaded, "C ") == orig_rows, (mode, partial_end)

            reject_all_changes(doc, ctx)
            assert _para(doc, "Intro alpha")["NumberingStyleName"] == ""
            assert _list_rows(doc, "C ") == orig_rows, (mode, partial_end)
        finally:
            doc.setPropertyValue("RecordChanges", False)


def _build_word_redlined_list_docx(docx_path: str, *, include_cross_item: bool) -> None:
    """Build a Word-origin .docx with two WWNum lists sharing one abstractNum and tracked deletions."""
    from pathlib import Path
    from tests.writer import corpus_fixture as cf

    # Put numId 1 (WWNum1) and numId 2 (WWNum2) on the same abstractNumId 0 so LibreOffice gives
    # Alpha and Beta one shared ListId (AbstractListDef::MapListId,
    # sw/source/writerfilter/dmapper/NumberingManager.cxx:405), making data-lo-list-id appear on Beta.
    numbering = (
        '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>'
        '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/>'
        '<w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr></w:lvl>'
        '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%2."/>'
        '<w:pPr><w:ind w:left="1440" w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        '<w:num w:numId="2"><w:abstractNumId w:val="0"/></w:num>'
    )
    w = cf.Word()
    if include_cross_item:
        cross_items = (
            cf.word_list_para(
                "",
                1,
                0,
                props=w.deleted_mark("Ana"),
                content=cf.run("Alpha crossA") + w.delete("Ana", " tailA"),
            ),
            cf.word_list_para(
                "",
                1,
                0,
                content=w.delete("Ana", "headB ") + cf.run("Alpha crossB"),
            ),
        )
    else:
        cross_items = (cf.word_list_para("Alpha two", 1, 0),)

    body = "".join((
        cf.word_list_para("Intro", style="Normal"),
        cf.word_list_para("Alpha one", 1, 0),
        cf.word_list_para("", 1, 0, props=w.deleted_mark("Ana"), content=w.delete("Ana", "Alpha deleted")),
        cf.word_list_para("Alpha sub", 1, 1),
        cf.word_list_para("Alpha unnumbered", 1, 0),
        *cross_items,
        cf.word_list_para("Middle", style="Normal"),
        cf.word_list_para("Beta one", 2, 0),
        cf.word_list_para("", 2, 0, props=w.deleted_mark("Ana"), content=w.delete("Ana", "Beta deleted")),
        cf.word_list_para("Beta two", 2, 0),
        cf.word_list_para("Outro", style="Normal"),
    ))
    cf.write_docx(Path(docx_path), body, styles=cf.WORD_LIST_STYLES, numbering=numbering)


def _load_word_redlined_list_doc(ctx, docx_path: str):
    """Load *docx_path* hidden and mark ``Alpha unnumbered`` unnumbered over UNO."""
    desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    hidden = PropertyValue()
    hidden.Name, hidden.Value = "Hidden", True
    doc = desktop.loadComponentFromURL(uno.systemPathToFileUrl(docx_path), "_blank", 0, (hidden,))
    # Fail at load time with the path, earlier than the doc_builders guard.
    if doc.isReadonly():
        TestingFactory.close_doc(doc)
        raise AssertionError(f"Loaded read-only (blocks .uno:AcceptAllTrackedChanges): {docx_path}")

    by_obj: dict[str, object] = {}
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if el.supportsService("com.sun.star.text.Paragraph"):
            by_obj[el.getString()] = el
    # Alpha unnumbered is made unnumbered over UNO after load (not in the .docx XML).
    by_obj["Alpha unnumbered"].setPropertyValue("NumberingIsNumber", False)
    return doc, by_obj


def _list_snapshot(doc) -> list[tuple[str, str, int | None, int, bool, str]]:
    """Normalized list snapshot per paragraph, mapping ListId to order-of-appearance ordinal."""
    id_map: dict[str, int] = {}
    rows: list[tuple[str, str, int | None, int, bool, str]] = []
    for snap in _iter_paras(doc):
        lid = snap["ListId"]
        norm_id = id_map.setdefault(lid, len(id_map)) if lid else None
        rows.append((
            snap["text"],
            snap["NumberingStyleName"],
            norm_id,
            snap["NumberingLevel"],
            snap["NumberingIsNumber"],
            snap["ListLabelString"],
        ))
    return rows


def _assert_word_list_tokens(html: str, shared_id: str, live_needles: tuple[str, ...]) -> None:
    """Verify read HTML omits deleted text and emits expected data-lo-list* tokens."""
    for deleted in ("Alpha deleted", "Beta deleted", "tailA", "headB"):
        assert deleted not in html, html
    paras = re.findall(r"<p\b[^>]*>.*?</p>", html, re.DOTALL)
    by_needle = {n: next(p for p in paras if n in p) for n in live_needles}
    assert 'data-lo-list="WWNum1"' in by_needle["Alpha one"], by_needle["Alpha one"]
    # data-lo-list-id is omitted when a paragraph is in its style's default list.
    assert "data-lo-list-id" not in by_needle["Alpha one"], by_needle["Alpha one"]
    assert 'data-lo-list="WWNum1"' in by_needle["Alpha sub"], by_needle["Alpha sub"]
    assert 'data-lo-list-level="1"' in by_needle["Alpha sub"], by_needle["Alpha sub"]
    assert 'data-lo-list="WWNum1"' in by_needle["Alpha unnumbered"], by_needle["Alpha unnumbered"]
    assert 'data-lo-list-unnumbered="true"' in by_needle["Alpha unnumbered"], by_needle["Alpha unnumbered"]
    for extra in live_needles:
        if extra.startswith("Alpha cross") or extra == "Alpha two":
            assert 'data-lo-list="WWNum1"' in by_needle[extra], by_needle[extra]
    if "Alpha crossA" in by_needle and "Alpha crossB" in by_needle:
        assert by_needle["Alpha crossA"] == by_needle["Alpha crossB"], (
            by_needle["Alpha crossA"],
            by_needle["Alpha crossB"],
        )
    for beta_key in ("Beta one", "Beta two"):
        assert 'data-lo-list="WWNum2"' in by_needle[beta_key], by_needle[beta_key]
        assert f'data-lo-list-id="{shared_id}"' in by_needle[beta_key], by_needle[beta_key]


@contextlib.contextmanager
def _word_redlined_list_docs(
    ctx,
    *,
    include_cross_item: bool,
    live_needles: tuple[str, ...],
):
    """Build a redlined .docx, compute its accepted baseline, verify full/range reads, and clean up."""
    # Give base_doc and doc separate copies inside one TemporaryDirectory so Windows'
    # system file lock on the first open (SfxMedium::LockOrigFileOnDemand,
    # sfx2/source/doc/docfile.cxx) cannot force the second load read-only, which
    # silently disables .uno:AcceptAllTrackedChanges (ReadOnlyDoc = FALSE in
    # sw/sdi/swriter.sdi). Close both docs inside the directory block before cleanup.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
        base_path = os.path.join(tmp_dir, "base.docx")
        doc_path = os.path.join(tmp_dir, "work.docx")
        _build_word_redlined_list_docx(base_path, include_cross_item=include_cross_item)
        shutil.copyfile(base_path, doc_path)

        base_doc = None
        try:
            base_doc, _unused = _load_word_redlined_list_doc(ctx, base_path)
            accept_all_changes(base_doc, ctx)
            baseline = _list_snapshot(base_doc)
        finally:
            if base_doc is not None:
                TestingFactory.close_doc(base_doc)

        doc = None
        try:
            doc, by_obj = _load_word_redlined_list_doc(ctx, doc_path)
            shared_id = by_obj["Alpha one"].getPropertyValue("ListId")
            assert shared_id and by_obj["Beta one"].getPropertyValue("ListId") == shared_id

            tctx = native_writer_tool_context(doc, ctx)
            get_tool = GetDocumentContent()
            full_res = get_tool.execute(tctx, scope="full")
            assert full_res.get("status") == "ok", full_res
            _assert_word_list_tokens(full_res.get("content") or "", shared_id, live_needles)

            range_res = get_tool.execute(
                tctx,
                scope="range",
                start=len("Intro"),
                end=full_res["document_length"] - len("Outro"),
            )
            assert range_res.get("status") == "ok", range_res
            _assert_word_list_tokens(range_res.get("content") or "", shared_id, live_needles)

            yield (doc, by_obj, baseline, shared_id, tctx)
        finally:
            if doc is not None:
                TestingFactory.close_doc(doc)


@native_test(nightly=True)
def test_word_redlined_list_ids_and_selection_roundtrip_uno(ctx):
    """Word-origin WWNum lists with wholly deleted items keep list-id, level, unnumbered tokens, and accepted baseline."""
    live_needles = ("Alpha one", "Alpha sub", "Alpha unnumbered", "Alpha two", "Beta one", "Beta two")
    with _word_redlined_list_docs(ctx, include_cross_item=False, live_needles=live_needles) as (
        doc,
        by_obj,
        baseline,
        shared_id,
        tctx,
    ):
        get_tool = GetDocumentContent()
        apply_tool = ApplyDocumentContent()

        # Both Alpha and Beta selection reads + write-backs run while Ana's deletions are still pending,
        # then accept_all_changes runs once and the result must match the untouched accepted baseline.
        text = doc.getText()
        sel_alpha = text.createTextCursorByRange(by_obj["Alpha one"].getStart())
        sel_alpha.gotoRange(by_obj["Alpha two"].getEnd(), True)
        doc.getCurrentController().select(sel_alpha)
        sel_alpha_res = get_tool.execute(tctx, scope="selection")
        assert sel_alpha_res.get("status") == "ok", sel_alpha_res
        sel_alpha_html = sel_alpha_res.get("content") or ""
        assert "Alpha deleted" not in sel_alpha_html, sel_alpha_html
        assert 'data-lo-list-level="1"' in sel_alpha_html, sel_alpha_html
        assert 'data-lo-list-unnumbered="true"' in sel_alpha_html, sel_alpha_html

        doc.setPropertyValue("RecordChanges", True)
        try:
            w_alpha = apply_tool.execute(tctx, target="selection", content=sel_alpha_html)
            assert w_alpha.get("status") == "ok", w_alpha

            # Re-resolve Beta paragraphs before accepting changes so Beta selection spans pending Beta deleted.
            live_paras: dict[str, object] = {}
            enum2 = text.createEnumeration()
            while enum_has_more(enum2):
                el = enum2.nextElement()
                if el.supportsService("com.sun.star.text.Paragraph"):
                    live_paras[el.getString()] = el
            sel_beta = text.createTextCursorByRange(live_paras["Beta one"].getStart())
            sel_beta.gotoRange(live_paras["Beta two"].getEnd(), True)
            doc.getCurrentController().select(sel_beta)
            sel_beta_res = get_tool.execute(tctx, scope="selection")
            assert sel_beta_res.get("status") == "ok", sel_beta_res
            sel_beta_html = sel_beta_res.get("content") or ""
            assert "Beta deleted" not in sel_beta_html, sel_beta_html
            assert f'data-lo-list-id="{shared_id}"' in sel_beta_html, sel_beta_html

            w_beta = apply_tool.execute(tctx, target="selection", content=sel_beta_html)
            assert w_beta.get("status") == "ok", w_beta
            accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        after_snap = _list_snapshot(doc)
        assert after_snap == baseline, (after_snap, baseline)
        after = {p["text"]: p for p in _iter_paras(doc)}
        for key in live_needles:
            assert after[key]["ListId"] == shared_id, after[key]


@native_test(nightly=True)
def test_word_redlined_cross_item_list_read_and_writeback_uno(ctx):
    """Cross-item tracked deletion in a WWNum list: reads merge the deleted break and write-back matches the accepted baseline."""
    live_needles = ("Alpha one", "Alpha sub", "Alpha unnumbered", "Alpha crossA", "Alpha crossB", "Beta one", "Beta two")
    with _word_redlined_list_docs(ctx, include_cross_item=True, live_needles=live_needles) as (
        doc,
        by_obj,
        baseline,
        shared_id,
        tctx,
    ):
        get_tool = GetDocumentContent()
        apply_tool = ApplyDocumentContent()

        text = doc.getText()
        sel_alpha = text.createTextCursorByRange(by_obj["Alpha one"].getStart())
        sel_alpha.gotoRange(by_obj["headB Alpha crossB"].getEnd(), True)
        doc.getCurrentController().select(sel_alpha)
        sel_alpha_res = get_tool.execute(tctx, scope="selection")
        assert sel_alpha_res.get("status") == "ok", sel_alpha_res
        sel_alpha_html = sel_alpha_res.get("content") or ""
        for deleted in ("Alpha deleted", "tailA", "headB"):
            assert deleted not in sel_alpha_html, sel_alpha_html
        sel_paras = re.findall(r"<p\b[^>]*>.*?</p>", sel_alpha_html, re.DOTALL)
        assert any("Alpha crossA" in p and "Alpha crossB" in p for p in sel_paras), sel_alpha_html

        doc.setPropertyValue("RecordChanges", True)
        try:
            w_alpha = apply_tool.execute(tctx, target="selection", content=sel_alpha_html)
            assert w_alpha.get("status") == "ok", w_alpha
            accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        after = _list_snapshot(doc)
        assert after == baseline, (after, baseline)
        assert [r[-1] for r in after if r[-1]] == ["1.", "a.", "2.", "3.", "4."], after
        after_by_text = {p["text"]: p for p in _iter_paras(doc)}
        for key in ("Alpha one", "Alpha sub", "Alpha unnumbered", "Alpha crossAAlpha crossB", "Beta one", "Beta two"):
            assert after_by_text[key]["ListId"] == shared_id, after_by_text[key]


@native_test
@with_native_doc("writer")
def test_empty_insert_before_list_clause_adds_no_undo_uno(ctx, doc):
    """Empty <p></p> or a comment before a list clause leaves numbering and adds no undo step."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    seed = tool.execute(
        tctx,
        target="full_document",
        content="<ol><li>Alpha clause</li><li>Beta clause</li><li>Gamma clause</li></ol>",
    )
    assert seed.get("status") == "ok", seed
    undo_mgr = doc.getUndoManager()
    before = _para(doc, "Beta clause")
    list_id = before["ListId"]
    style = before["NumberingStyleName"]

    for content in ("<p></p>", "<!-- empty -->", "<!-- costs $$ -->"):
        undo_mgr.clear()
        res = tool.execute(
            tctx, target="search", old_content="Beta clause", position="before", content=content
        )
        assert res.get("status") == "ok", (content, res)
        after = _para(doc, "Beta clause")
        _assert_list_item(after, level=0, label="2.", list_id=list_id, style=style)
        _assert_list_item(_para(doc, "Alpha clause"), level=0, label="1.", list_id=list_id, style=style)
        _assert_list_item(_para(doc, "Gamma clause"), level=0, label="3.", list_id=list_id, style=style)
        assert undo_mgr.isUndoPossible() is False, (content, undo_mgr.getAllUndoActionTitles())


@native_test
@with_native_doc("writer")
def test_replace_with_empty_paragraph_keeps_number_on_undo_and_heading_style_uno(ctx, doc):
    """Whole-paragraph <p></p> replace: Undo restores list item 2.; a Heading 1 stays Heading 1."""
    doc.setPropertyValue("RecordChanges", False)
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    seed = tool.execute(
        tctx,
        target="full_document",
        content="<ol><li>Alpha clause</li><li>Beta clause</li><li>Gamma clause</li></ol>",
    )
    assert seed.get("status") == "ok", seed
    undo_mgr = doc.getUndoManager()
    undo_mgr.clear()
    before = _para(doc, "Beta clause")
    list_id = before["ListId"]
    style = before["NumberingStyleName"]
    res = tool.execute(
        tctx, target="search", old_content="Beta clause", content="<p></p>"
    )
    assert res.get("status") == "ok", res
    undo_mgr.undo()
    after = _para(doc, "Beta clause")
    _assert_list_item(after, level=0, label="2.", list_id=list_id, style=style)
    _assert_list_item(_para(doc, "Alpha clause"), level=0, label="1.", list_id=list_id, style=style)
    _assert_list_item(_para(doc, "Gamma clause"), level=0, label="3.", list_id=list_id, style=style)

    seed_styled_body(
        doc,
        [("Standard", "Alpha"), ("Heading 1", "Chapter title"), ("Standard", "Gamma")],
    )
    heading_res = tool.execute(
        tctx, target="search", old_content="Chapter title", content="<p></p>"
    )
    assert heading_res.get("status") == "ok", heading_res
    paras = body_paragraphs(doc.getText())
    assert [p.getString() for p in paras] == ["Alpha", "", "Gamma"], [
        p.getString() for p in paras
    ]
    heading_style = str(paras[1].getPropertyValue("ParaStyleName") or "")
    assert heading_style == "Heading 1", heading_style
