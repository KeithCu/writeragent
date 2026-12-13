# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# apply_content returns a machine-readable replaced_count so the agent can tell whether
# an edit actually landed instead of always seeing status="ok": replaced_count == 0 -> status
# "error" (a silent no-op surfaced), N > 0 -> "ok". (No target/formatting_preserved/matched_count/
# warning/partial-replace — minimal per maintainer request; a replace that raises mid-all_matches
# keeps the existing abort behavior.) These tests cover single-match, all_matches, and no-match.
import uno  # noqa: F401

from plugin.doc.text_helpers import normalize_linebreaks
from plugin.testing_runner import native_test
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.math.math_mml_convert import MATH_CLSID
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from tests.writer.doc_builders import insert_named_table, set_body_text
from tests.writer.roundtrip import roundtrip


def _math_objects(doc):
    eo = doc.getEmbeddedObjects()
    return [
        eo.getByName(n)
        for n in eo.getElementNames()
        if str(getattr(eo.getByName(n), "CLSID", "")).lower() == MATH_CLSID.lower()
    ]


@native_test
@with_native_doc("writer")
@roundtrip
def test_single_match_reports_replaced_count_uno(ctx, doc):
    set_body_text(doc, "alpha foo beta")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="foo", content="BAR")
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 1, res
    assert res.get("normalized_old_content") == "foo", res
    assert doc.getText().getString() == "alpha BAR beta"


@native_test
@with_native_doc("writer")
@roundtrip
def test_no_match_reports_zero_and_errors_uno(ctx, doc):
    """The anti silent-failure case: a search that matches nothing must report status=error."""
    set_body_text(doc, "nothing relevant here")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="zzz-not-present", content="BAR")
    assert res.get("status") == "error", res
    assert res.get("code") == "OLD_CONTENT_NOT_FOUND", res
    assert res.get("replaced_count") == 0, res
    assert res.get("normalized_old_content") == "zzz-not-present", res


@native_test
@with_native_doc("writer")
@roundtrip
def test_all_matches_reports_total_count_uno(ctx, doc):
    set_body_text(doc, "x foo y foo z foo w")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="foo", content="BAR", all_matches=True)
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 3, res


@native_test
@with_native_doc("writer")
@roundtrip
def test_all_matches_no_match_errors_uno(ctx, doc):
    set_body_text(doc, "nothing here")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="zzz", content="BAR", all_matches=True)
    assert res.get("status") == "error", res
    assert res.get("code") == "OLD_CONTENT_NOT_FOUND", res
    assert res.get("replaced_count") == 0, res
    assert res.get("normalized_old_content") == "zzz", res
    # The consumer's legacy string fallback relies on this exact prefix.
    assert res.get("message", "").startswith("Replaced 0 occurrence"), res


@native_test
@with_native_doc("writer")
@roundtrip
def test_insert_branch_succeeds_uno(ctx, doc):
    set_body_text(doc, "seed")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(tool_ctx, target="end", content="more")
    assert res.get("status") == "ok", res
    assert normalize_linebreaks(doc.getText().getString()) == "seed\nmore"


@native_test
@with_native_doc("writer")
@roundtrip
def test_empty_old_content_is_a_parameter_error_uno(ctx, doc):
    """old_content that normalizes to empty is a parameter error (like old_content=None), not a
    search no-op: status="error" and the search never ran (no replaced_count)."""
    set_body_text(doc, "some content here")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="   ", content="BAR")
    assert res.get("status") == "error", res
    assert res.get("code") == "INVALID_PARAM", res
    assert "empty after normalization" in res.get("message", ""), res
    assert res.get("normalized_old_content") == "", res
    assert "replaced_count" not in res, res
    assert doc.getText().getString() == "some content here"


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_occurrence_selects_exact_match_uno(ctx, doc):
    """occurrence is 0-based and replaces only the requested Writer text match."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    set_body_text(doc, "foo | foo")
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content="foo",
        content="BAR",
        occurrence=0,
    )
    assert res.get("status") == "ok", res
    assert res.get("occurrence") == 0, res
    assert doc.getText().getString() == "BAR | foo"

    set_body_text(doc, "foo | foo")
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content="foo",
        content="BAR",
        occurrence=1,
    )
    assert res.get("status") == "ok", res
    assert res.get("occurrence") == 1, res
    assert doc.getText().getString() == "foo | BAR"


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_occurrence_dry_run_does_not_edit_uno(ctx, doc):
    """dry_run resolves the requested occurrence without mutating the document.

    The second match sits in a table cell, so selected_match.location shows which match was picked.
    """
    set_body_text(doc, "foo in body")
    insert_named_table(doc, "Grid", 1, 1, {"A1": "foo in cell"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = doc.getText().getString()
    cell_before = doc.getTextTables().getByName("Grid").getCellByName("A1").getString()

    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content="foo",
        content="BAR",
        occurrence=1,
        dry_run=True,
    )

    assert res.get("status") == "ok", res
    assert res.get("dry_run") is True, res
    assert res.get("count") == 2, res
    assert res.get("selected_occurrence") == 1, res
    assert res.get("selected_match", {}).get("location") == "table 'Grid' cell A1", res
    assert "matches" not in res, res
    assert res.get("replaceable_count") == 2, res
    assert res.get("replaceable")[0].get("occurrence") == 0, res
    assert res.get("replaceable")[0].get("location") == "body", res
    assert res.get("replaceable")[1].get("occurrence") == 1, res
    assert res.get("not_replaceable") == [], res
    assert doc.getText().getString() == before
    assert doc.getTextTables().getByName("Grid").getCellByName("A1").getString() == cell_before


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_occurrence_out_of_range_uno(ctx, doc):
    """OOR names the valid 0-based range and does not edit."""
    set_body_text(doc, "foo | foo")
    before = doc.getText().getString()
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content="foo",
        content="BAR",
        occurrence=2,
    )
    assert res.get("status") == "error", res
    assert res.get("code") == "OCCURRENCE_OUT_OF_RANGE", res
    assert res.get("details", {}).get("count") == 2, res
    assert "use 0..1" in res.get("message", ""), res
    assert doc.getText().getString() == before


@native_test
@with_native_doc("writer")
@roundtrip
def test_all_matches_caps_at_max_search_replacements_uno(ctx, doc):
    """Verify that all_matches safely truncates replacing past MAX_SEARCH_REPLACEMENTS."""
    from unittest.mock import patch

    # Lower the cap from 200 to 10 so the UNO formatting replacement does not
    # exceed the 30s per-test timeout on slower CI runners (e.g. macOS).
    test_cap = 10
    with patch("plugin.writer.search_options.MAX_SEARCH_REPLACEMENTS", test_cap):
        text_value = "foo bar baz " * (test_cap + 5)
        set_body_text(doc, text_value)

        tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
        res = ApplyDocumentContent().execute(
            tool_ctx, target="search", old_content="foo", content="BAR", all_matches=True
        )
        assert res.get("status") == "ok", res
        assert res.get("replaced_count") == test_cap, res
        assert "safety limit" in res.get("message", ""), res
        assert "not fully updated" in res.get("message", ""), res


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_replace_icu_only_regex_edits_body_uno(ctx, doc):
    set_body_text(doc, "alpha Foo beta")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=r"\p{Lu}\w+",
        content="BAR",
        regex=True,
        case_sensitive=True,
    )
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 1, res
    assert doc.getText().getString() == "alpha BAR beta"


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_replace_python_only_regex_is_invalid_regex_uno(ctx, doc):
    set_body_text(doc, "alpha Foo beta")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content=r"(?P<w>Foo)", content="BAR", regex=True
    )
    assert res.get("status") == "error", res
    assert res.get("code") == "INVALID_REGEX", res
    assert doc.getText().getString() == "alpha Foo beta"


@native_test
@with_native_doc("writer")
@roundtrip
def test_dry_run_icu_only_regex_counts_uno(ctx, doc):
    set_body_text(doc, "alpha Foo beta")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=r"\p{Lu}\w+",
        dry_run=True,
        regex=True,
        case_sensitive=True,
    )
    assert res.get("status") == "ok", res
    assert res.get("count") == 1, res


@native_test
@with_native_doc("writer")
def test_end_display_tex_creates_math_object_uno(ctx, doc):
    set_body_text(doc, "Intro.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    content = r"<p>Q:</p>$$x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}$$"
    res = ApplyDocumentContent().execute(tool_ctx, target="end", content=content)
    assert res.get("status") == "ok", res
    expected_snippet = r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}"
    assert res.get("math_objects") == [
        {"kind": "tex", "display_block": True, "snippet": expected_snippet, "ok": True}
    ], res
    math_objs = _math_objects(doc)
    assert len(math_objs) == 1, doc.getEmbeddedObjects().getElementNames()
    formula = str(math_objs[0].getEmbeddedObject().Formula)
    assert "frac" in formula and "sqrt" in formula, formula
    assert "[Math import failed]" not in doc.getText().getString()
    assert "warnings" not in res


@native_test
@with_native_doc("writer")
@roundtrip
def test_end_invalid_tex_reports_math_import_failed_warning_uno(ctx, doc):
    set_body_text(doc, "Intro.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    content = r"<p>Bad:</p>$$\sqrt{$$"
    res = ApplyDocumentContent().execute(tool_ctx, target="end", content=content)
    assert res.get("status") == "ok", res
    warnings = res.get("warnings", [])
    assert len(warnings) == 1, res
    assert warnings[0].get("code") == "MATH_IMPORT_FAILED", res
    math_objs_res = res.get("math_objects", [])
    assert len(math_objs_res) == 1, res
    assert math_objs_res[0].get("ok") is False, res
    assert math_objs_res[0].get("error") == "NoAvailableTokensError", res
    math_objs = _math_objects(doc)
    assert len(math_objs) == 0, doc.getEmbeddedObjects().getElementNames()
    assert doc.getText().getString().strip().endswith(r"[Math import failed] \sqrt{")


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_document_reports_unapplied_data_lo_para_uno(ctx, doc):
    """font-size is not a paragraph property LibreOffice applies, so full_document warns that it was skipped."""
    set_body_text(doc, "Old body")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, target="full_document", content='<p data-lo-para="font-size:12pt">Hello</p>'
    )
    assert res.get("status") == "ok", res
    assert res.get("paragraph_count") == 1, res
    assert res.get("headings") == [], res
    assert res.get("warnings") == [
        {"code": "PARA_PROPERTY_UNSUPPORTED", "message": "data-lo-para property 'font-size' was not applied"}
    ], res
    assert normalize_linebreaks(doc.getText().getString()).strip() == "Hello"


@native_test
@with_native_doc("writer")
def test_full_document_reports_math_objects_uno(ctx, doc):
    """full_document lists each inline and display formula it turned into a Math object."""
    set_body_text(doc, "Old body")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, target="full_document", content=r"<p>\(a\)</p><p>$$b$$</p>"
    )
    assert res.get("status") == "ok", res
    assert res.get("paragraph_count") == 2, res
    assert res.get("headings") == [], res
    assert res.get("math_objects") == [
        {"kind": "tex", "display_block": False, "snippet": "a", "ok": True},
        {"kind": "tex", "display_block": True, "snippet": "b", "ok": True},
    ], res
    assert "warnings" not in res, res
    assert len(_math_objects(doc)) == 2


@native_test
@with_native_doc("writer")
def test_full_document_failed_math_reports_math_import_failed_warning_uno(ctx, doc):
    """A formula that cannot convert stays as literal text, and full_document warns with its snippet and error."""
    set_body_text(doc, "Old body")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, target="full_document", content=r"<p>\(a\)</p><p>$$\sqrt{$$</p>"
    )
    assert res.get("status") == "ok", res
    assert res.get("paragraph_count") == 2, res
    assert res.get("headings") == [], res
    assert res.get("math_objects") == [
        {"kind": "tex", "display_block": False, "snippet": "a", "ok": True},
        {"kind": "tex", "display_block": True, "snippet": r"\sqrt{", "ok": False, "error": "NoAvailableTokensError"},
    ], res
    warnings = res.get("warnings", [])
    assert len(warnings) == 1, res
    assert warnings[0].get("code") == "MATH_IMPORT_FAILED", res
    assert r"\sqrt{" in warnings[0].get("message", ""), res
    assert "NoAvailableTokensError" in warnings[0].get("message", ""), res
    assert len(_math_objects(doc)) == 1
    assert r"[Math import failed] \sqrt{" in doc.getText().getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_caret_block_snaps_after_paragraph_uno(ctx, doc):
    from plugin.framework.uno_context import enum_has_more

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    text.insertString(cur, "Alpha beta gamma.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Second para.", False)

    vc = doc.getCurrentController().getViewCursor()
    vc.gotoStart(False)
    vc.goRight(6, False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="selection",
        content="<p>Current population is 5.</p>",
    )
    assert res.get("status") == "ok", res
    assert res.get("snapped_to_paragraph") is True, res
    enum = text.createEnumeration()
    paras = []
    while enum_has_more(enum):
        el = enum.nextElement()
        if hasattr(el, "supportsService") and el.supportsService("com.sun.star.text.Paragraph"):
            paras.append(el.getString())
    assert paras == ["Alpha beta gamma.", "Current population is 5.", "Second para."]
