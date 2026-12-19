from typing import Any

import uno

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.search import SearchInDocument
from plugin.writer.search_options import DEFAULT_SEARCH_RESULTS
from tests.writer.doc_builders import (
    accept_all_changes,
    body_elements,
    body_shape,
    body_texts,
    build_chain_deletion_doc,
    insert_named_table,
    list_redlines,
    reject_all_changes,
    strike_substring,
)
from com.sun.star.awt import Point, Size
from com.sun.star.text.ControlCharacter import LINE_BREAK, PARAGRAPH_BREAK


def _populate_search_doc(doc):
    text = doc.getText()
    cursor = text.createTextCursor()

    # 0: Heading
    text.insertString(cursor, "Introduction to testing", False)
    cursor.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertControlCharacter(cursor, 0, False)

    # 1: Paragraph
    text.insertString(cursor, "This is the first paragraph. We will find this needle in a haystack.", False)
    cursor.setPropertyValue("ParaStyleName", "Standard")
    text.insertControlCharacter(cursor, 0, False)

    # 2: Paragraph
    text.insertString(cursor, "Another paragraph. Needles are sharp. We also have some testing data here.", False)
    text.insertControlCharacter(cursor, 0, False)


class MockContext:
    def __init__(self, doc, ctx):
        self.doc = doc
        self.ctx = ctx
        self.services = MockServices(doc)


class MockServices:
    def __init__(self, doc):
        from plugin.doc.document_helpers import DocumentService
        from plugin.framework.event_bus import EventBus
        self.events = EventBus()
        self.document = DocumentService()


def _run_search(ctx, **kwargs):
    defaults = {"max_results": DEFAULT_SEARCH_RESULTS, "regex": False, "return_offsets": False}
    defaults.update(kwargs)
    return SearchInDocument().execute(ctx, **defaults)


@native_test
@with_native_doc("writer")
def test_search_in_document_basic(ctx, doc):
    _populate_search_doc(doc)
    mock_ctx = MockContext(doc, ctx)

    # Simple search
    res = _run_search(mock_ctx, pattern="needle")
    assert res["status"] == "ok"
    assert res["count"] == 2
    assert len(res["matches"]) == 2

    match1 = res["matches"][0]
    assert match1["text"] == "needle"
    assert match1["location"] == "body"
    assert "needle" in match1["context"].lower()

    match2 = res["matches"][1]
    assert match2["text"] == "Needle"
    assert match2["location"] == "body"
    assert "Needle" in match2["context"]


@native_test
@with_native_doc("writer")
def test_search_in_document_case_sensitive(ctx, doc):
    _populate_search_doc(doc)
    mock_ctx = MockContext(doc, ctx)

    res = _run_search(mock_ctx, pattern="Needle", case_sensitive=True)
    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["matches"][0]["location"] == "body"
    assert res["matches"][0]["text"] == "Needle"


@native_test
@with_native_doc("writer")
def test_search_in_document_regex(ctx, doc):
    _populate_search_doc(doc)
    mock_ctx = MockContext(doc, ctx)

    res = _run_search(mock_ctx, pattern=r"Needles? are \w+", regex=True)
    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["matches"][0]["text"] == "Needles are sharp"

    # A pattern ICU compiles but that matches nothing is a clean miss, not INVALID_REGEX.
    miss = _run_search(mock_ctx, pattern=r"nunca_existe_\d+", regex=True)
    assert miss["status"] == "ok", miss
    assert miss["count"] == 0
    assert miss["matches"] == []


@native_test
@with_native_doc("writer")
def test_find_first_range_chains_across_paragraphs(ctx, doc):
    from plugin.writer.search_find import find_first_range
    text = doc.getText()
    cursor = text.createTextCursor()

    # Setup document with surrounding text
    cursor.setString("Prefix text Line 1 match")
    cursor.gotoEnd(False)
    text.insertControlCharacter(cursor, 0, False)
    cursor.gotoEnd(False)

    cursor.setString("Line 2 match More text")
    cursor.gotoEnd(False)

    search_string = "Line 1 match\nLine 2 match"
    rng = find_first_range(doc, search_string)

    assert rng is not None
    # getString() joins paragraphs with the platform newline: "\r\n" on Windows.
    matched_text = rng.getString().replace("\r\n", "\n")

    assert matched_text == search_string, "Matched text included extra paragraph content!"


@native_test
@with_native_doc("writer")
def test_search_in_document_zero_width_regex_finds_nothing_uno(ctx, doc):
    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.setString("Hello")
    mock_ctx = MockContext(doc, ctx)

    # In this LibreOffice environment, ICU findFirst for "^" returns None (0 hits)
    # rather than an empty TextRange hit. The zero-width contract is verified in
    # unit tests (test_search_in_document_zero_width_sets_truncated).
    sd = doc.createSearchDescriptor()
    sd.SearchString = "^"
    sd.SearchRegularExpression = True
    found = doc.findFirst(sd)
    assert found is None

    res = _run_search(mock_ctx, pattern="^", regex=True)
    assert res["status"] == "ok"
    assert res["count"] == 0
    assert res["matches"] == []


@native_test
@with_native_doc("writer")
def test_search_in_document_icu_only_regex_uno(ctx, doc):
    _populate_search_doc(doc)
    mock_ctx = MockContext(doc, ctx)
    res = _run_search(mock_ctx, pattern=r"\p{Lu}\w+", regex=True)
    assert res["status"] == "ok"
    assert res["count"] >= 2
    assert res["matches"][0]["text"].startswith("Introduction")


@native_test
@with_native_doc("writer")
def test_search_in_document_python_only_regex_is_invalid_regex_uno(ctx, doc):
    _populate_search_doc(doc)
    mock_ctx = MockContext(doc, ctx)
    res = _run_search(mock_ctx, pattern=r"(?P<w>Needles)", regex=True)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_REGEX"
    assert "(?<name>...)" in res["message"]
    assert res.get("count", res.get("details", {}).get("count")) == 0


@native_test
@with_native_doc("writer")
def test_search_in_document_plain_bad_regex_is_invalid_regex_uno(ctx, doc):
    _populate_search_doc(doc)
    mock_ctx = MockContext(doc, ctx)
    res = _run_search(mock_ctx, pattern="([a-", regex=True)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_REGEX"


@native_test
@with_native_doc("writer")
def test_search_miss_names_closest_header_text_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.search_miss import get_search_miss_haystack
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.getText().setString("Body paragraph one.")
    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    standard.getPropertyValue("HeaderText").setString("Acme Corp Quarterly Report")

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="Acme Corp Quartrely Report",
        content="X",
    )
    assert res.get("status") == "error", res
    msg = str(res.get("message", ""))
    assert "differs at character 15: r vs e" in msg, msg
    assert "Acme Corp Quarte…" in msg, msg
    assert get_search_miss_haystack(doc).count("Acme Corp Quarterly Report") == 1


@native_test
@with_native_doc("writer")
def test_replace_all_defined_term_exact_case_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.getText().setString("The Seller and the seller.")
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="Seller",
        content="Vendor",
        all_matches=True,
    )
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 1
    assert res.get("matched_case_sensitive") is True
    assert doc.getText().getString() == "The Vendor and the seller."


@native_test
@with_native_doc("writer")
def test_replace_all_en_dash_keeps_hyphens_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.getText().setString("e-mail 2020\u20132021")
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="\u2013",
        content=" to ",
        all_matches=True,
    )
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 1
    assert res.get("matched_folded") is False
    assert doc.getText().getString() == "e-mail 2020 to 2021"


@native_test
@with_native_doc("writer")
def test_two_paragraph_needle_prefers_chain_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.getText().setString("Intro: Revenue Growth was strong.\rRevenue\rGrowth")
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="Revenue\nGrowth",
        content="Summary",
    )
    assert res.get("status") == "ok", res
    body = doc.getText().getString().replace("\r\n", "\n").replace("\r", "\n")
    assert body.startswith("Intro: Revenue Growth was strong.")
    assert "Summary" in body


@native_test
@with_native_doc("writer")
def test_explicit_case_sensitive_chains_paragraphs_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.getText().setString("Intro: Revenue Growth was strong.\rRevenue\rGrowth")
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    hit = tool.execute(
        tctx,
        target="search",
        old_content="Revenue\nGrowth",
        content="Summary",
        case_sensitive=True,
        dry_run=True,
    )
    assert hit.get("status") == "ok", hit
    assert hit.get("replaceable_count") == 1

    miss = tool.execute(
        tctx,
        target="search",
        old_content="Revenue\ngrowth",
        content="Summary",
        case_sensitive=True,
        dry_run=True,
    )
    assert miss.get("status") == "ok", miss
    assert miss.get("replaceable_count") == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_search_miss_names_closest_text_box_text_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.search_miss import get_search_miss_haystack

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Body paragraph.", False)

    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shape.setName("HintBox")
    shape.setSize(Size(4000, 2000))
    shape.setPosition(Point(1000, 1000))
    text.insertTextContent(cur, shape, False)
    shape.setPropertyValue("TextBox", True)
    box_phrase = "atchar box unique text"
    shape.setString(box_phrase)

    hay = get_search_miss_haystack(doc)
    assert hay.count(box_phrase) == 1, hay

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="atchar box unique texe",
        content="updated",
    )
    assert res.get("status") == "error", res
    msg = res.get("message", "")
    assert "closest match" in msg, res
    assert "atchar box" in msg, res


@native_test
@with_native_doc("writer")
def test_search_skips_tracked_deleted_text_and_table_cell_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context, strike_across_paragraphs, strike_across_table

    text = doc.getText()
    strike_across_paragraphs(doc, text)

    tctx = native_writer_tool_context(doc, ctx)
    assert _run_search(tctx, pattern="gone")["count"] == 0
    tail_res = _run_search(tctx, pattern="Tail")
    assert tail_res["count"] == 1
    assert "gone" not in tail_res["matches"][0]["context"]

    # Table struck by a body redline: hit in its cell is skipped.
    strike_across_table(doc, text)
    assert _run_search(tctx, pattern="CellGone")["count"] == 0
    assert _run_search(tctx, pattern="Before")["count"] == 1


@native_test
@with_native_doc("writer")
def test_apply_content_multi_paragraph_does_not_match_across_table_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Alpha", False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(text.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("Cell1")
    cur.gotoEnd(False)
    text.insertString(cur, "Beta", False)

    tctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="Alpha\nBeta", content="Alpha\nGamma"
    )
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_NOT_FOUND"
    assert doc.getTextTables().getCount() == 1
    assert tbl.getCellByName("A1").getString() == "Cell1"
    from plugin.doc.text_helpers import iter_elements

    paras = [
        el.getString()
        for el in iter_elements(text.createEnumeration())
        if el.supportsService("com.sun.star.text.Paragraph")
    ]
    assert paras == ["Alpha", "Beta"]


@native_test
@with_native_doc("writer")
def test_apply_content_multi_paragraph_inside_one_cell_matches_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    text = doc.getText()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(text.getEnd(), tbl, False)
    cell = tbl.getCellByName("A1")
    c_cur = cell.createTextCursor()
    cell.insertString(c_cur, "One", False)
    cell.insertControlCharacter(c_cur, 0, False)
    cell.insertString(c_cur, "Two", False)

    tctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="One\nTwo", content="One\nThree"
    )
    assert res["status"] == "ok", res
    assert "Three" in cell.getString()


@native_test
@with_native_doc("writer")
def test_chain_range_ignores_struck_text_uno(ctx, doc):
    from plugin.doc.text_helpers import normalize_linebreaks, visible_range_text
    from plugin.writer.search_find import find_first_range

    text = doc.getText()
    build_chain_deletion_doc(doc, text)
    needle = "Line 1\nLine 2 match"
    rng = find_first_range(doc, needle)
    assert rng is not None
    assert normalize_linebreaks(rng.getString()) == "Line 1\nLine OLD 2 match"
    assert visible_range_text(doc, rng) == needle


@native_test
@with_native_doc("writer")
def test_chain_replace_keeps_text_after_struck_run_uno(ctx, doc):
    from plugin.doc.text_helpers import normalize_linebreaks, read_visible_body
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    text = doc.getText()
    build_chain_deletion_doc(doc, text)
    raw_before = normalize_linebreaks(text.getString())
    tctx = native_writer_tool_context(doc, ctx)

    refused = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Line 1\nLine 2 match",
        content="<p>Line 9</p><p>Line 8 match</p>",
    )
    assert refused.get("status") == "error" and refused.get("code") == "MATCH_CROSSES_DELETION", refused
    assert normalize_linebreaks(text.getString()) == raw_before
    assert doc.getRedlines().getCount() == 2

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Line 1\nLine 2 match",
            content="<p>Line 9</p><p>Line 8 match</p>",
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert res.get("status") == "ok", res
    body = read_visible_body(doc)[0]
    assert "atch More" not in body.split("\n")
    assert "Line 9" in body
    assert "Line 8 match" in body
    assert " More" in body
    assert body.startswith("Keep ")

    first_para = doc.getText().createEnumeration().nextElement()
    assert "GONE" in first_para.getString()

    reject_all_changes(doc, ctx)
    assert normalize_linebreaks(text.getString()) == "Keep GONE Line 1\nLine OLD 2 match More"


@native_test
@with_native_doc("writer")
def test_chain_range_with_field_uno(ctx, doc):
    from plugin.doc.text_helpers import normalize_linebreaks
    from plugin.writer.search_find import find_first_range

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "One", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "page ", False)
    field = doc.createInstance("com.sun.star.text.TextField.Author")
    field.setPropertyValue("IsFixed", True)
    field.setPropertyValue("Content", "Ann Lee")
    text.insertTextContent(cur, field, False)
    text.insertString(cur, " of text", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Next para", False)

    author = field.getPresentation(False)
    assert author == "Ann Lee"
    rng = find_first_range(doc, f"One\npage {author} of")
    assert rng is not None
    assert normalize_linebreaks(rng.getString()) == f"One\npage {author} of"


@native_test
@with_native_doc("writer")
def test_chain_range_in_table_cell_ignores_struck_text_uno(ctx, doc):
    from plugin.doc.text_helpers import normalize_linebreaks, visible_range_text
    from plugin.writer.search_find import find_first_range

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    doc.getText().insertTextContent(doc.getText().getEnd(), tbl, False)
    cell = tbl.getCellByName("A1")
    build_chain_deletion_doc(doc, cell)

    needle = "Line 1\nLine 2 match"
    rng = find_first_range(doc, needle)
    assert rng is not None
    assert normalize_linebreaks(rng.getString()) == "Line 1\nLine OLD 2 match"
    assert visible_range_text(doc, rng) == needle


@native_test
@with_native_doc("writer")
def test_search_miss_haystack_hides_struck_body_and_frame_text_uno(ctx, doc):
    from plugin.writer.search_miss import get_search_miss_haystack

    text = doc.getText()
    text.setString("BodyLive StruckBody")

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("TestFrame")
    frame.setPropertyValue("Width", 2000)
    frame.setPropertyValue("Height", 1000)
    text.insertTextContent(text.getStart(), frame, False)
    frame.getText().setString("FrameLive StruckFrame")

    doc.setPropertyValue("RecordChanges", True)
    try:
        body_cur = text.createTextCursor()
        body_cur.gotoEnd(False)
        body_cur.goLeft(len("StruckBody"), True)
        body_cur.setString("")

        frame_cur = frame.getText().createTextCursor()
        frame_cur.gotoEnd(False)
        frame_cur.goLeft(len("StruckFrame"), True)
        frame_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    hay = get_search_miss_haystack(doc)
    assert "BodyLive" in hay
    assert "FrameLive" in hay
    assert "StruckBody" not in hay
    assert "StruckFrame" not in hay


@native_test
@with_native_doc("writer")
def test_search_match_text_hides_struck_text_uno(ctx, doc):
    text = doc.getText()
    text.setString("Word OLD here")
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("Word "), False)
        cur.goRight(len("OLD "), True)
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    mock_ctx = MockContext(doc, ctx)

    res = _run_search(mock_ctx, pattern="D here", case_sensitive=True)
    assert res["status"] == "ok", res
    assert res["count"] == 1
    assert res["matches"][0]["text"] == "here"

    # Case-insensitive "D here" hits both the crossing "d here" in "Word here" and the native "D here" (shown as "here").
    default_res = _run_search(mock_ctx, pattern="D here")
    assert default_res["status"] == "ok", default_res
    assert default_res["count"] == 2, default_res
    assert [m["text"] for m in default_res["matches"]] == ["d here", "here"]

    crossing = _run_search(mock_ctx, pattern="Word here")
    assert crossing["status"] == "ok", crossing
    assert crossing["count"] == 1
    assert crossing["matches"][0]["text"] == "Word here"
    assert crossing["matches"][0]["context"] == "Word here"
    assert "note" not in crossing

    crossing_offsets = _run_search(mock_ctx, pattern="Word here", return_offsets=True)
    assert crossing_offsets["status"] == "ok", crossing_offsets
    assert crossing_offsets["ranges"] == [{"start": 0, "end": 9, "text": "Word here"}]
    assert "note" not in crossing_offsets

    miss = _run_search(mock_ctx, pattern="missing phrase")
    assert miss["status"] == "ok", miss
    assert miss["count"] == 0
    assert "note" in miss

    miss_offsets = _run_search(mock_ctx, pattern="missing phrase", return_offsets=True)
    assert miss_offsets["status"] == "ok", miss_offsets
    assert miss_offsets["ranges"] == []
    assert "note" in miss_offsets


@native_test
@with_native_doc("writer")
def test_struck_hit_is_skipped_by_descriptor_hits_text_ranges_and_search_uno(ctx, doc):
    """A hit wholly inside a tracked deletion is dropped by every search layer; the live one stays."""
    from plugin.doc.text_helpers import TrackedDeletions
    from plugin.writer.search_find import _iter_descriptor_hits, find_text_ranges

    text = doc.getText()
    text.setString("Struck needle. Live needle.")
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("Struck needle. "), True)
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert doc.getRedlines().getCount() == 1

    sd = doc.createSearchDescriptor()
    sd.SearchString = "needle"
    hits = list(_iter_descriptor_hits(doc, sd, TrackedDeletions(doc)))
    assert len(hits) == 1
    live_start = text.createTextCursor()
    live_start.gotoStart(False)
    live_start.goRight(len("Struck needle. Live "), False)
    assert text.compareRegionStarts(hits[0].getStart(), live_start) == 0

    assert find_text_ranges(doc, "needle") == [{"start": 5, "end": 11, "text": "needle"}]

    res = _run_search(MockContext(doc, ctx), pattern="needle")
    assert res["status"] == "ok", res
    assert res["count"] == 1
    assert res["matches"][0]["text"] == "needle"
    assert res["matches"][0]["context"] == "Live needle."


@native_test
@with_native_doc("writer")
def test_search_skips_hit_struck_by_two_deletions_uno(ctx, doc):
    from plugin.doc.text_helpers import visible_range_text
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.search_find import find_all_ranges
    from plugin.writer.selection import SetSelection

    text = doc.getText()
    text.setString("aa OLDOLD bb OLDOLD")
    doc.setPropertyValue("RecordChanges", True)
    try:
        c1 = text.createTextCursor()
        c1.gotoStart(False)
        c1.goRight(len("aa "), False)
        c1.goRight(len("OLD"), True)
        c1.setString("")
        doc.getRedlines().getByIndex(0).setPropertyValue("RedlineComment", "first")

        c2 = text.createTextCursor()
        c2.gotoStart(False)
        c2.goRight(len("aa OLD"), False)
        c2.goRight(len("OLD"), True)
        c2.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert doc.getRedlines().getCount() == 2

    mock_ctx = MockContext(doc, ctx)
    res = _run_search(mock_ctx, pattern="OLDOLD")
    assert res["status"] == "ok", res
    assert res["count"] == 1
    live_ranges = find_all_ranges(doc, "OLDOLD")
    assert len(live_ranges) == 1

    sel_res = SetSelection().execute(native_writer_tool_context(doc, ctx), search_text="OLDOLD", occurrence=0)
    assert sel_res["status"] == "ok", sel_res
    selected = doc.getCurrentController().getSelection().getByIndex(0)
    assert visible_range_text(doc, selected) == "OLDOLD"
    assert doc.getText().compareRegionStarts(selected.getStart(), live_ranges[0].getStart()) == 0


@native_test
@with_native_doc("writer")
def test_search_reports_metadata_field_hit_uno(ctx, doc):
    text = doc.getText()
    text.setString("struck xx inner yy")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(len("struck xx "), False)
    cur.goRight(len("inner"), True)
    meta = doc.createInstance("com.sun.star.text.textfield.MetadataField")
    text.insertTextContent(cur, meta, True)

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur = text.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.goRight(len("struck "), True)
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    res = _run_search(MockContext(doc, ctx), pattern="inner")
    assert res["status"] == "ok", res
    assert res["count"] == 1
    assert res["matches"][0]["text"] == "inner"


@native_test
@with_native_doc("writer")
def test_find_text_ranges_metadata_and_input_field_limit_uno(ctx, doc):
    from plugin.writer.search_find import find_text_ranges

    text = doc.getText()
    text.setString("xx CTRL yy")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(3, False)
    cur.goRight(4, True)
    meta = doc.createInstance("com.sun.star.text.textfield.MetadataField")
    text.insertTextContent(cur, meta, True)

    assert find_text_ranges(doc, "CTRL") == [{"start": 3, "end": 7, "text": "CTRL"}]

    # Input field "yy" before body "yy": both the Input-field hit and the body hit are measured.
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "aa ", False)
    inp = doc.createInstance("com.sun.star.text.TextField.Input")
    inp.setPropertyValue("Content", "yy")
    text.insertTextContent(cur, inp, False)
    text.insertString(cur, " yy", False)

    got1 = find_text_ranges(doc, "yy", limit=1)
    assert got1 == [{"start": 3, "end": 5, "text": "yy"}], got1
    assert find_text_ranges(doc, "yy") == [
        {"start": 3, "end": 5, "text": "yy"},
        {"start": 6, "end": 8, "text": "yy"},
    ]

    # Substring match inside an Input field nested in a ContentControl.
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "xx ", False)
    cc_start = cur.getStart()
    inp2 = doc.createInstance("com.sun.star.text.TextField.Input")
    inp2.setPropertyValue("Content", "hello world")
    text.insertTextContent(cur, inp2, False)
    cc_cur = text.createTextCursorByRange(cc_start)
    cc_cur.gotoRange(cur.getEnd(), True)
    cc = doc.createInstance("com.sun.star.text.ContentControl")
    text.insertTextContent(cc_cur, cc, True)
    cur.gotoEnd(False)
    text.insertString(cur, " zz", False)

    assert find_text_ranges(doc, "world") == [{"start": 9, "end": 14, "text": "world"}]


@native_test
@with_native_doc("writer", reuse=False)
def test_search_crossing_deletion_containers_and_order_uno(ctx, doc):
    import uno

    text = doc.getText()
    text.setString("Word here\r😀 Word OLD1 here")

    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(text.getEnd(), table, False)
    cell_text = table.getCellByName("A1").getText()
    cell_text.setString("Word OLD2 here")

    after_cur = text.createTextCursor()
    after_cur.gotoEnd(False)
    text.insertString(after_cur, "\rWord here", False)

    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    std_page = page_styles.getByName("Standard")
    std_page.setPropertyValue("HeaderIsOn", True)
    header_text = std_page.getPropertyValue("HeaderText")
    header_text.setString("Word OLD3 here")

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setSize(uno.createUnoStruct("com.sun.star.awt.Size"))
    text.insertTextContent(text.getStart(), frame, False)
    frame_text = frame.getText()
    frame_text.setString("Word OLD4 here")

    strike_substring(doc, text, "OLD1 ")
    strike_substring(doc, cell_text, "OLD2 ")
    strike_substring(doc, header_text, "OLD3 ")
    strike_substring(doc, frame_text, "OLD4 ")

    res = _run_search(MockContext(doc, ctx), pattern="Word here")
    assert res["status"] == "ok", res
    assert res["count"] == 6, res
    assert [m["text"] for m in res["matches"]] == ["Word here"] * 6
    locs = [m["location"] for m in res["matches"]]
    # Body and table cells come in document order before header/frame hits.
    assert locs[:4] == ["body", "body", "table 'Table1' cell A1", "body"], locs
    assert set(locs[4:]) == {"header (page style 'Standard')", "text box 'Frame1'"}, locs


@native_test
@with_native_doc("writer")
def test_search_crossing_adjacent_deletions_and_open_para_uno(ctx, doc):
    text = doc.getText()
    text.setString("Alpha ONE TWO Beta")
    strike_substring(doc, text, "ONE ", ctx=ctx, author="Alice")
    strike_substring(doc, text, "TWO ", ctx=ctx, author="Bob")
    authors = [r["RedlineAuthor"] for r in list_redlines(doc)]
    assert len(authors) == 2
    assert len(set(authors)) == 2

    mock_ctx = MockContext(doc, ctx)
    r1 = _run_search(mock_ctx, pattern="Alpha Beta")
    assert r1["status"] == "ok" and r1["count"] == 1, r1
    assert r1["matches"][0]["text"] == "Alpha Beta"

    # Paragraph starting inside a deletion from the previous paragraph also finds its own crossing hit.
    text.setString("First GONE\rgone Lead MID Tail")
    strike_substring(doc, text, "GONE\ngone ")
    strike_substring(doc, text, "MID ")
    assert doc.getRedlines().getCount() == 2
    r3 = _run_search(mock_ctx, pattern="Lead Tail")
    assert r3["status"] == "ok" and r3["count"] == 1, r3
    assert r3["matches"][0]["text"] == "Lead Tail"


@native_test
@with_native_doc("writer")
def test_search_crossing_skips_fields_and_finds_chained_and_anchor_uno(ctx, doc):
    from plugin.doc.text_helpers import visible_range_text
    from plugin.writer.search_find import (
        find_all_ranges,
        find_anchor_span,
    )

    text = doc.getText()
    cur = text.createTextCursor()
    inp = doc.createInstance("com.sun.star.text.TextField.Input")
    inp.setPropertyValue("Content", "Lee")
    text.insertTextContent(cur, inp, False)
    text.insertString(cur, " OLD the fee", False)
    strike_substring(doc, text, "OLD ")

    mock_ctx = MockContext(doc, ctx)
    miss = _run_search(mock_ctx, pattern="Lee the fee")
    assert miss["status"] == "ok" and miss["count"] == 0, miss

    hit = _run_search(mock_ctx, pattern="the fee")
    assert hit["status"] == "ok" and hit["count"] == 1, hit
    assert hit["matches"][0]["text"] == "the fee", hit

    # Footnote anchor is also non-Text (U+007F), so a needle cannot cross it.
    text.setString("")
    cur = text.createTextCursor()
    fn = doc.createInstance("com.sun.star.text.Footnote")
    fn.setLabel("1")
    text.insertTextContent(cur, fn, False)
    fn.getText().setString("note")
    text.insertString(cur, " OLD the fee", False)
    strike_substring(doc, text, "OLD ")
    assert _run_search(mock_ctx, pattern="1 the fee")["count"] == 0
    fn_hit = _run_search(mock_ctx, pattern="the fee")
    assert fn_hit["count"] == 1, fn_hit
    assert fn_hit["matches"][0]["text"] == "the fee", fn_hit

    # Two-paragraph needle with a deletion in both paragraphs, plus find_anchor_span crossing end anchor.
    text.setString("Start ONE here\rEnd TWO here and End here")
    strike_substring(doc, text, "ONE ")
    strike_substring(doc, text, "TWO ")
    chain_hits = find_all_ranges(doc, "Start here\nEnd here")
    assert len(chain_hits) == 1
    assert visible_range_text(doc, chain_hits[0]) == "Start here\nEnd here"

    found, miss_kind, _mode = find_anchor_span(doc, "Start here", "End here")
    assert miss_kind is None and found is not None
    assert visible_range_text(doc, found) == "Start here\nEnd here"


def _struck_frame_doc(doc, ctx):
    """Body paragraph plus text frame 'Fr1' holding 'Frame keeps FRAMEDEL word.' with 'FRAMEDEL ' struck."""
    from tests.writer.doc_builders import reset_body

    reset_body(doc, ctx, "Body paragraph.")
    text = doc.getText()
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    text.insertTextContent(text.getEnd(), frame, False)
    frame.setName("Fr1")
    frame.getText().setString("Frame keeps FRAMEDEL word.")
    strike_substring(doc, frame.getText(), "FRAMEDEL ", ctx=ctx, author="Alice")
    return frame


@native_test
@with_native_doc("writer", reuse=False)
def test_search_text_frame_hides_struck_text_and_counts_once_uno(ctx, doc):
    """A text frame is searched once, through the text model, and its struck text is not a hit."""
    from plugin.tests.testing_utils import native_writer_tool_context

    _struck_frame_doc(doc, ctx)
    tctx = native_writer_tool_context(doc, ctx)
    assert _run_search(tctx, pattern="FRAMEDEL")["count"] == 0
    res = _run_search(tctx, pattern="keeps")
    assert [(m["location"], m["context"]) for m in res["matches"]] == [("text box 'Fr1'", "Frame keeps word.")], res


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_and_endnote_hits_and_changes_are_labelled_uno(ctx, doc):
    """search and tracking_list name the footnote or endnote, not the body."""
    from plugin.tests.testing_utils import TestingFactory, native_writer_tool_context
    from tests.writer.doc_builders import reset_body

    reset_body(doc, ctx, "Body text here.")
    text = doc.getText()
    for service, body in (("Footnote", "Foot keeps word."), ("Endnote", "End keeps zebra word.")):
        note = doc.createInstance("com.sun.star.text." + service)
        text.insertTextContent(text.getEnd(), note, False)
        note.setString(body)
    strike_substring(doc, doc.getEndnotes().getByIndex(0), "zebra ", ctx=ctx, author="Alice")

    tctx = native_writer_tool_context(doc, ctx)
    assert [m["location"] for m in _run_search(tctx, pattern="keeps")["matches"]] == ["footnote 1", "endnote i"]
    listed = TestingFactory.execute_tool(doc, ctx, "tracking_list", {}, doc_type="writer")
    assert [c["location"] for c in listed["changes"]] == ["endnote i"], listed


@native_test
@with_native_doc("writer", reuse=False)
def test_search_labels_table_of_contents_rows_as_index_uno(ctx, doc):
    """search names a TOC row's index, so the model can tell it from the occurrences apply_content counts."""
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.specialized.indexes import IndexesCreate
    from tests.writer.doc_builders import body_paragraphs, reset_body

    reset_body(doc, ctx, "Definitions", "Body text.")
    body_paragraphs(doc.getText())[0].setPropertyValue("ParaStyleName", "Heading 1")
    tctx = native_writer_tool_context(doc, ctx)
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"
    toc_name = doc.getDocumentIndexes().getByIndex(0).getName()
    labels = [m["location"] for m in _run_search(tctx, pattern="Definitions")["matches"]]
    assert labels == ["index '%s'" % toc_name, "body"], labels


def _insert_paragraphs(doc, paragraphs):
    """Write *paragraphs* into the body; a tuple element joins its lines with soft LINE_BREAKs."""
    text = doc.getText()
    cursor = text.createTextCursor()
    for p_idx, para in enumerate(paragraphs):
        if p_idx:
            text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        lines = para if isinstance(para, tuple) else (para,)
        for l_idx, line in enumerate(lines):
            if l_idx:
                text.insertControlCharacter(cursor, LINE_BREAK, False)
            text.insertString(cursor, line, False)


@native_test
@with_native_doc("writer")
def test_occurrence_counts_soft_break_and_paragraph_matches_in_document_order_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    _insert_paragraphs(doc, ["By: A", "Name: A", ("By: A", "Name: A"), "By: A", "Name: A"])
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    preview = tool.execute(
        tctx,
        target="search",
        old_content="By: A\nName: A",
        content="Signed",
        dry_run=True,
    )
    assert preview.get("status") == "ok", preview
    assert preview.get("replaceable_count") == 3, preview

    first = tool.execute(
        tctx,
        target="search",
        old_content="By: A\nName: A",
        content="Signed",
    )
    assert first.get("status") == "ok", first
    assert body_texts(doc.getText()) == ["Signed", "By: A\nName: A", "By: A", "Name: A"]

    second = tool.execute(
        tctx,
        target="search",
        old_content="By: A\nName: A",
        content="Last",
        occurrence=1,
    )
    assert second.get("status") == "ok", second
    assert body_texts(doc.getText()) == ["Signed", "By: A\nName: A", "Last"]


@native_test
@with_native_doc("writer")
def test_end_anchor_takes_nearest_soft_break_or_paragraph_match_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    _insert_paragraphs(doc, ["Start here.", "By: A", "Name: A", "Middle.", ("By: A", "Name: A")])
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        start_anchor="Start here.",
        end_anchor="By: A\nName: A",
        content="Done",
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["Done", "Middle.", "By: A\nName: A"]


@native_test
@with_native_doc("writer")
def test_repeated_chain_anchor_counts_one_match_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    _insert_paragraphs(doc, ["foo foo", "bar"])
    preview = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="foo\nbar",
        content="baz",
        dry_run=True,
    )
    assert preview.get("status") == "ok", preview
    assert preview.get("replaceable_count") == 1, preview


@native_test
@with_native_doc("writer")
def test_overlapping_soft_break_and_chain_matches_keep_leftmost_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    _insert_paragraphs(doc, [("A", "A"), "A"])
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    preview = tool.execute(
        tctx,
        target="search",
        old_content="A\nA",
        content="X",
        dry_run=True,
    )
    assert preview.get("status") == "ok", preview
    assert preview.get("replaceable_count") == 1, preview

    res = tool.execute(
        tctx,
        target="search",
        old_content="A\nA",
        content="X",
        all_matches=True,
    )
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 1, res
    assert body_texts(doc.getText()) == ["X", "A"]


@native_test
@with_native_doc("writer")
def test_overlapping_chain_matches_keep_leftmost_uno(ctx, doc):
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    _insert_paragraphs(doc, ["A", "A", "A"])
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="A\nA",
        content="X",
        all_matches=True,
    )
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 1, res
    assert body_texts(doc.getText()) == ["X", "A"]


@native_test
@with_native_doc("writer", reuse=False)
def test_search_miss_names_footnote_or_field_inside_match_uno(ctx, doc):
    """OLD_CONTENT_NOT_FOUND names a footnote or field sitting inside the unmatched needle."""
    text = doc.getText()
    text.setString("Alpha beta")
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    ftn = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(cur, ftn, False)
    ftn.setString("Note body.")
    text.insertString(cur, " gamma delta. Page ", False)
    pn = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    pn.setPropertyValue("SubType", uno.Enum("com.sun.star.text.PageNumberType", "CURRENT"))
    text.insertTextContent(cur, pn, False)
    text.insertString(cur, " of the deal.", False)
    doc.getTextFields().refresh()

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    for needle in ("beta gamma", "beta1 gamma"):
        res = tool.execute(tctx, target="search", old_content=needle, content="replaced")
        assert res.get("code") == "OLD_CONTENT_NOT_FOUND", (needle, res)
        msg = res.get("message", "")
        assert "footnote" in msg and "'1'" in msg, (needle, msg)

    res_field = tool.execute(tctx, target="search", old_content="Page of the", content="replaced")
    assert res_field.get("code") == "OLD_CONTENT_NOT_FOUND", res_field
    assert "field" in res_field.get("message", ""), res_field

    res_absent = tool.execute(tctx, target="search", old_content="zzz qqq", content="replaced")
    assert res_absent.get("code") == "OLD_CONTENT_NOT_FOUND", res_absent
    absent_msg = res_absent.get("message", "")
    assert "footnote" not in absent_msg and "field" not in absent_msg, absent_msg


@native_test
@with_native_doc("writer", reuse=False)
def test_search_and_replace_across_deleted_paragraph_break_uno(ctx, doc):
    """Literal search finds text merged across a deleted break; replace refuses untracked and edits recorded."""
    from plugin.doc.text_helpers import normalize_linebreaks
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    _insert_paragraphs(doc, ["The Seller shall deliver.", "The Buyer pay the fee."])
    enum = text.createEnumeration()
    p0 = enum.nextElement()
    p1 = enum.nextElement()
    del_cur = text.createTextCursorByRange(p0.getStart())
    del_cur.goRight(len("The Seller shall"), False)
    end_cur = text.createTextCursorByRange(p1.getStart())
    end_cur.goRight(len("The Buyer"), False)
    del_cur.gotoRange(end_cur, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tctx = native_writer_tool_context(doc, ctx)
    content_res = GetDocumentContent().execute(tctx, scope="full")
    assert content_res.get("status") == "ok", content_res
    assert "The Seller shall pay the fee." in (content_res.get("content") or ""), content_res

    found_res = _run_search(tctx, pattern="Seller shall pay")
    assert found_res.get("count") == 1, found_res
    assert found_res["matches"][0]["text"] == "Seller shall pay", found_res
    assert found_res["matches"][0]["context"] == "The Seller shall pay the fee.", found_res

    raw_before = normalize_linebreaks(text.getString())
    refused = ApplyDocumentContent().execute(
        tctx, target="search", old_content="Seller shall pay", content="Seller must pay"
    )
    assert refused.get("status") == "error" and refused.get("code") == "MATCH_CROSSES_DELETION", refused
    assert normalize_linebreaks(text.getString()) == raw_before
    assert doc.getRedlines().getCount() == 1

    doc.setPropertyValue("RecordChanges", True)
    try:
        edited = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Seller shall pay", content="Seller must pay"
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert edited.get("status") == "ok", edited
    accept_all_changes(doc, ctx)
    assert body_texts(text) == ["The Seller must pay the fee."], body_texts(text)


_TABLE_SPAN_ORIGINAL = [
    ("Standard", "The Seller shall deliver."),
    ("TABLE", ""),
    ("Standard", "The Buyer pay the fee."),
]


def _strike_across_table(doc: Any, text: Any) -> None:
    """Build ``The Seller shall deliver.`` / a 1x2 table (``cellA``, ``cellB``) / ``The Buyer pay the fee.`` in *text* (the body or a cell).

    Then record one tracked deletion from after ``The Seller shall`` through ``The Buyer``, table included.
    """
    cur = text.createTextCursor()
    text.insertString(cur, "The Seller shall deliver.", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    insert_named_table(doc, "SpanTable", 1, 2, {"A1": "cellA", "B1": "cellB"}, at=cur)
    cur.gotoEnd(False)
    text.insertString(cur, "The Buyer pay the fee.", False)
    assert [t for _style, t in body_shape(text)] == [t for _style, t in _TABLE_SPAN_ORIGINAL], body_shape(text)

    els = body_elements(text)
    start = text.createTextCursorByRange(els[0].getStart())
    start.goRight(len("The Seller shall"), False)
    end = text.createTextCursorByRange(els[-1].getStart())
    end.goRight(len("The Buyer"), False)
    start.gotoRange(end, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        start.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert doc.getRedlines().getCount() == 1


def _replace_across_table(tctx):
    return ApplyDocumentContent().execute(
        tctx, target="search", old_content="Seller shall pay", content="Seller must pay"
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_search_and_replace_across_deleted_table_accept_uno(ctx, doc):
    text = doc.getText()
    _strike_across_table(doc, text)
    tctx = native_writer_tool_context(doc, ctx)

    found = _run_search(tctx, pattern="Seller shall pay")
    assert found.get("count") == 1, found
    assert found["matches"][0]["text"] == "Seller shall pay", found
    assert found["matches"][0]["context"] == "The Seller shall pay the fee.", found
    assert _run_search(tctx, pattern="cellA").get("count") == 0

    shape_before = body_shape(text)
    refused = _replace_across_table(tctx)
    assert refused.get("status") == "error" and refused.get("code") == "MATCH_CROSSES_DELETION", refused
    assert body_shape(text) == shape_before
    assert doc.getRedlines().getCount() == 1

    doc.setPropertyValue("RecordChanges", True)
    try:
        edited = _replace_across_table(tctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert edited.get("status") == "ok", edited
    accept_all_changes(doc, ctx)
    assert body_shape(text) == [("Standard", "The Seller must pay the fee.")], body_shape(text)
    assert doc.getTextTables().getCount() == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_search_replace_across_deleted_table_reject_restores_table_uno(ctx, doc):
    _strike_across_table(doc, doc.getText())
    tctx = native_writer_tool_context(doc, ctx)

    doc.setPropertyValue("RecordChanges", True)
    try:
        edited = _replace_across_table(tctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert edited.get("status") == "ok", edited
    reject_all_changes(doc, ctx)
    assert body_shape(doc.getText()) == _TABLE_SPAN_ORIGINAL, body_shape(doc.getText())
    tables = doc.getTextTables()
    assert tables.getCount() == 1
    table = tables.getByIndex(0)
    assert [table.getCellByName(name).getString() for name in ("A1", "B1")] == ["cellA", "cellB"]


@native_test
@with_native_doc("writer", reuse=False)
def test_search_across_deleted_nested_table_in_cell_uno(ctx, doc):
    """A tracked deletion inside a cell that spans a table nested in that cell reads as one merged paragraph.

    The cell span enumerates with ``CursorType::SelectionInTable`` (``SwXTextCursor::createEnumeration``,
    unoobj.cxx), and ``SwXParagraphEnumerationImpl::NextElement_Impl`` (unoobj2.cxx) returns the nested
    table through ``lcl_FindTopLevelTable``, so ``_split_paragraphs`` skips it. A replace across it is
    refused untracked (struck text) and recorded (nested host), and Accept All matches what search shows.
    """
    cell = insert_named_table(doc, "Outer", 1, 1).getCellByName("A1")
    _strike_across_table(doc, cell)
    tctx = native_writer_tool_context(doc, ctx)

    found = _run_search(tctx, pattern="Seller shall pay")
    assert found.get("count") == 1, found
    assert found["matches"][0]["text"] == "Seller shall pay", found
    assert found["matches"][0]["context"] == "The Seller shall pay the fee.", found
    assert _run_search(tctx, pattern="cellA").get("count") == 0

    shape_before = body_shape(cell)
    refused = _replace_across_table(tctx)
    assert refused.get("status") == "error" and refused.get("code") == "MATCH_CROSSES_DELETION", refused
    assert body_shape(cell) == shape_before
    assert doc.getRedlines().getCount() == 1

    doc.setPropertyValue("RecordChanges", True)
    try:
        recorded = _replace_across_table(tctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert recorded.get("status") == "error" and recorded.get("code") == "NESTED_TABLE_IN_CELL", recorded
    assert body_shape(cell) == shape_before
    assert doc.getRedlines().getCount() == 1

    accept_all_changes(doc, ctx)
    assert [t for _s, t in body_shape(cell)] == ["The Seller shall pay the fee."]
    assert doc.getTextTables().getElementNames() == ("Outer",)


@native_test
@with_native_doc("writer", reuse=False)
def test_search_edit_args_toc_repeated_table_header_case_comment_shape_and_regex_uno(ctx, doc):
    """search edit_args targets the exact apply_content occurrence across TOC, body, table, header and case variants."""
    from plugin.writer.specialized.indexes import IndexesCreate
    from tests.writer.doc_builders import body_paragraphs, reset_body

    reset_body(
        doc,
        ctx,
        "Overview",
        "First Overview in body and lowercase overview here.",
        "Second Overview in body.",
    )
    body_paragraphs(doc.getText())[0].setPropertyValue("ParaStyleName", "Heading 1")

    tctx = native_writer_tool_context(doc, ctx)
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"

    text = doc.getText()
    insert_named_table(doc, "DataTbl", 1, 2, {"A1": "Table Overview", "B1": "Table overview"}, at=text.getEnd())

    std_page = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    std_page.setPropertyValue("HeaderIsOn", True)
    std_page.getPropertyValue("HeaderText").setString("Header Overview")

    # Floating drawing shape (paragraph-anchored, not a TextFrame/TextBox and not AS_CHARACTER)
    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shape.setName("CalloutShape")
    shape.setSize(Size(3000, 1500))
    shape.setPosition(Point(1000, 1000))
    shape.setPropertyValue("AnchorType", uno.Enum("com.sun.star.text.TextContentAnchorType", "AT_PARAGRAPH"))
    text.insertTextContent(text.getEnd(), shape, False)
    shape.setString("Shape Overview")

    # Comment / annotation
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.Author = "Reviewer"
    ann.Content = "Comment Overview"
    text.insertTextContent(text.getEnd(), ann, False)

    res = _run_search(tctx, pattern="overview")
    assert res["status"] == "ok", res
    matches = res["matches"]

    # Index row: edit_args is None, edit_via explains updating the heading + index.
    toc_matches = [m for m in matches if m["location"].startswith("index '")]
    assert len(toc_matches) == 1, matches
    assert toc_matches[0]["edit_args"] is None
    assert "heading" in toc_matches[0]["edit_via"] and "index" in toc_matches[0]["edit_via"]

    # Shape and comment: edit_args is None with edit_via.
    shape_matches = [m for m in matches if m["location"] == "shape 'CalloutShape'"]
    assert len(shape_matches) == 1, matches
    assert shape_matches[0]["edit_args"] is None
    assert shape_matches[0]["edit_via"] == "shape"

    comment_matches = [m for m in matches if m["location"] == "comment by 'Reviewer'"]
    assert len(comment_matches) == 1, matches
    assert comment_matches[0]["edit_args"] is None
    assert comment_matches[0]["edit_via"] == "comment"

    # Replaceable matches: heading, two body repeats, lowercase body, two table cells, and header.
    replaceable_matches = [m for m in matches if m["edit_args"] is not None]
    assert len(replaceable_matches) == 7, matches
    assert any(m["location"] == "table 'DataTbl' cell A1" for m in replaceable_matches)
    assert any(m["location"] == "table 'DataTbl' cell B1" for m in replaceable_matches)
    assert any(m["location"] == "header (page style 'Standard')" for m in replaceable_matches)

    # First body heading "Overview" is occurrence 0 (the TOC row is NOT counted).
    upper_replaceable = [m for m in replaceable_matches if m["text"] == "Overview"]
    lower_replaceable = [m for m in replaceable_matches if m["text"] == "overview"]
    assert [m["edit_args"]["occurrence"] for m in upper_replaceable] == [0, 1, 2, 3, 4]
    assert [m["edit_args"]["occurrence"] for m in lower_replaceable] == [0, 1]

    # Every edit_args passes straight into apply_content(..., dry_run=True) and lands on the exact hit.
    apply_tool = ApplyDocumentContent()
    for match in replaceable_matches:
        assert "edit_via" not in match
        dry = apply_tool.execute(tctx, target="search", content="REPLACED", dry_run=True, **match["edit_args"])
        assert dry["status"] == "ok", (match, dry)
        assert dry["selected_occurrence"] == match["edit_args"]["occurrence"], (match, dry)
        assert dry["selected_match"]["location"] == match["location"], (match, dry)
        assert dry["selected_match"]["text"] == match["text"], (match, dry)

    # Regex search sets edit_args to None on every match.
    regex_res = _run_search(tctx, pattern=r"Over\w+", regex=True)
    assert regex_res["status"] == "ok", regex_res
    assert regex_res["count"] >= 5
    assert all(m["edit_args"] is None for m in regex_res["matches"])
