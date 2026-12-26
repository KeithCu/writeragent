"""Native tests for indexes bibliography v1 (cite insert, list, table)."""

from plugin.framework.config import get_config, save
from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer.specialized.indexes import (
    _CLONED_CHAR_PROPS,
    IndexesAddMark,
    IndexesCreate,
    IndexesDeleteTocEntry,
    IndexesInsertTocEntry,
    IndexesList,
    IndexesListCites,
    IndexesListTocEntries,
    IndexesRefreshTocEntry,
    IndexesUpdateAll,
)
from tests.writer.doc_builders import (
    accept_all_changes,
    body_texts,
    find_first,
    list_redline_types,
    list_redlines,
    recording_as,
    reject_all_changes,
    review_mode,
    strike_substring,
)
from com.sun.star.style.NumberingType import ARABIC
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK


@native_test
@with_native_doc("writer")
def test_indexes_cite_insert_list_and_table(ctx, doc):
    """Insert a cite, list it, place the bibliography table, then update."""
    doc.getText().setString("See the climate review. ")
    tctx = native_writer_tool_context(doc, ctx)

    inserted = IndexesAddMark().execute(
        tctx,
        text="Smith2024",
        kind="bibliography",
        author="Smith, J.",
        title="Climate Notes",
        year="2024",
        pages="12-15",
        bibliographic_type="book",
        target="end",
    )
    assert inserted.get("status") == "ok", inserted
    assert inserted.get("identifier") == "Smith2024"
    assert inserted["fields"]["BibiliographicType"] == 1

    listed = IndexesListCites().execute(tctx)
    assert listed.get("status") == "ok", listed
    assert listed.get("count") == 1
    cite = listed["cites"][0]
    assert cite["identifier"] == "Smith2024"
    assert cite["author"] == "Smith, J."
    assert cite["title"] == "Climate Notes"
    assert cite["year"] == "2024"
    assert cite["pages"] == "12-15"
    assert cite["bibliographic_type"] == 1
    assert cite["presentation"] == "[Smith2024]"
    assert cite["location"]

    created = IndexesCreate().execute(
        tctx, kind="bibliography", title="References", target="end", create_from_outline=True
    )
    assert created.get("status") == "ok", created

    indexes = IndexesList().execute(tctx)
    assert indexes.get("status") == "ok", indexes
    kinds = [item["type"] for item in indexes["indexes"]]
    assert "bibliography" in kinds, indexes

    refreshed = IndexesUpdateAll().execute(tctx)
    assert refreshed.get("status") == "ok", refreshed

    body = doc.getText().getString()
    assert "Smith2024" in body
    assert "Climate Notes" in body
    assert "2024" in body


@native_test
@with_native_doc("writer")
def test_indexes_list_bibliography_kind_uses_service_name(ctx, doc):
    """getImplementationName() is SwXDocumentIndex; kind must still be bibliography."""
    tctx = native_writer_tool_context(doc, ctx)
    IndexesCreate().execute(tctx, kind="bibliography", title="Works Cited", target="end", create_from_outline=True)
    listed = IndexesList().execute(tctx)
    assert listed.get("count") >= 1, listed
    bib = next(item for item in listed["indexes"] if item["type"] == "bibliography")
    assert bib["title"] == "Works Cited"


def _add_heading(text, title, first):
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    if not first:
        text.insertControlCharacter(cursor, 0, False)
        cursor.gotoEnd(False)
    text.insertString(cursor, title, False)
    sel = text.createTextCursorByRange(cursor.getEnd())
    if not sel.goLeft(len(title), True):
        raise AssertionError("could not select heading %r" % title)
    sel.setPropertyValue("ParaStyleName", "Heading 1")


def _tab_paragraphs(doc):
    """Paragraphs that contain a tab. Generated TOC entries do; body headings do not."""
    enum = doc.getText().createEnumeration()
    found = []
    while enum_has_more(enum):
        para = enum.nextElement()
        try:
            chunk = para.getString() or ""
        except Exception:
            continue
        if "\t" in chunk:
            found.append(para)
    return found


def _paint_entry(text, para, url, color=None):
    cur = text.createTextCursorByRange(para.getStart())
    cur.gotoRange(para.getEnd(), True)
    if color is not None:
        cur.setPropertyValue("CharColor", color)
    if url:
        cur.setPropertyValue("HyperLinkURL", url)


def _portion_color(doc, needle):
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        para = enum.nextElement()
        try:
            if needle not in (para.getString() or ""):
                continue
            portions = para.createEnumeration()
        except Exception:
            continue
        while enum_has_more(portions):
            portion = portions.nextElement()
            try:
                chunk = portion.getString() or ""
            except Exception:
                chunk = ""
            if needle in chunk or (chunk and chunk in needle):
                try:
                    return portion.getPropertyValue("CharColor")
                except Exception:
                    return None
    return None


@native_test
@with_native_doc("writer")
def test_toc_update_clears_direct_character_color_uno(ctx, doc):
    """index_update_all rebuilds the TOC. A direct color on one entry does not survive.

    A default content index is protected. The one-entry tool has to clear that
    around its edit; this test only records the flag and the update() wipe.
    """
    text = doc.getText()
    text.setString("")
    _add_heading(text, "Alpha title", True)
    tctx = native_writer_tool_context(doc, ctx)
    created = IndexesCreate().execute(tctx, kind="toc", title="Contents", target="beginning", create_from_outline=True)
    assert created.get("status") == "ok", created
    indexes = doc.getDocumentIndexes()
    toc = indexes.getByIndex(0)
    protected = bool(toc.getPropertyValue("IsProtected"))
    assert protected is True, protected
    entries = _tab_paragraphs(doc)
    assert entries, doc.getText().getString()
    toc.IsProtected = False
    _paint_entry(text, entries[0], "", color=0x0000FF)
    assert _portion_color(doc, "Alpha title") == 0x0000FF
    toc.update()
    assert _portion_color(doc, "Alpha title") != 0x0000FF


def _toc_fixture(ctx, doc):
    text = doc.getText()
    text.setString("")
    _add_heading(text, "Alpha title", True)
    _add_heading(text, "Beta title", False)
    tctx = native_writer_tool_context(doc, ctx)
    created = IndexesCreate().execute(tctx, kind="toc", title="Contents", target="beginning", create_from_outline=True)
    assert created.get("status") == "ok", created
    toc = doc.getDocumentIndexes().getByIndex(0)
    entries = _tab_paragraphs(doc)
    assert len(entries) >= 2, [para.getString() for para in entries]
    protected = bool(toc.getPropertyValue("IsProtected"))
    if protected:
        toc.IsProtected = False
    alpha = next(para for para in entries if "Alpha title" in (para.getString() or ""))
    beta = next(para for para in entries if "Beta title" in (para.getString() or ""))
    return text, tctx, toc, protected, alpha, beta


@native_test
@with_native_doc("writer")
def test_refresh_toc_entry_keeps_color_page_and_body_uno(ctx, doc):
    """One TOC title changes. The color, the other entry, the page number, and the body heading stay."""
    text, tctx, toc, protected, alpha, beta = _toc_fixture(ctx, doc)
    outline = "#1.Alpha title|outline"
    bookmark = "#__RefHeading___Toc999"
    _paint_entry(text, alpha, outline, color=0x0000FF)
    _paint_entry(text, beta, bookmark)
    if protected:
        toc.IsProtected = True
    beta_before = beta.getString()
    page = alpha.getString().split("\t", 1)[1]

    preview = IndexesRefreshTocEntry().execute(
        tctx, old_content="Alpha title", content="Alpha renamed", dry_run=True)
    assert preview.get("status") == "ok", preview
    assert preview.get("dry_run") is True, preview
    assert "Alpha title" in preview.get("text", ""), preview
    assert "Alpha renamed" in preview.get("text_after", ""), preview
    assert page.strip() in preview.get("text_after", ""), preview
    assert preview["hyperlinks"][0]["hyperlink_url"] == outline, preview
    assert preview["hyperlinks"][0]["hyperlink_url_after"] == "#1.Alpha renamed|outline", preview
    assert "Alpha renamed" not in doc.getText().getString()

    edited = IndexesRefreshTocEntry().execute(
        tctx, old_content="Alpha title", content="Alpha renamed")
    assert edited.get("status") == "ok", edited
    assert edited["hyperlinks"][0]["hyperlink_url_after"] == "#1.Alpha renamed|outline", edited
    assert "Alpha title" in edited.get("text", ""), edited
    assert "Alpha renamed" in edited.get("text_after", ""), edited
    assert page.strip() in edited.get("text_after", ""), edited
    body = doc.getText().getString()
    assert "Alpha renamed" in body, body
    assert "Alpha title" in body, body
    assert page in body, body
    assert beta.getString() == beta_before, (beta.getString(), beta_before)
    assert _portion_color(doc, "Alpha renamed") == 0x0000FF
    enum = doc.getText().createEnumeration()
    beta_url = ""
    alpha_url = ""
    while enum_has_more(enum):
        para = enum.nextElement()
        try:
            chunk = para.getString() or ""
            portions = para.createEnumeration()
        except Exception:
            continue
        while enum_has_more(portions):
            portion = portions.nextElement()
            try:
                url = portion.getPropertyValue("HyperLinkURL") or ""
            except Exception:
                url = ""
            piece = ""
            try:
                piece = portion.getString() or ""
            except Exception:
                pass
            if "Beta title" in chunk and url:
                beta_url = url
            if "Alpha renamed" in piece and url:
                alpha_url = url
    assert alpha_url == "#1.Alpha renamed|outline", alpha_url
    assert beta_url == bookmark, beta_url
    assert bool(toc.getPropertyValue("IsProtected")) is protected


@native_test
@with_native_doc("writer")
def test_refresh_toc_entry_across_bookmark_keeps_refusal_code_uno(ctx, doc):
    """A point bookmark inside a TOC title blocks a shorten that would delete it.

    The payload keeps OBJECT_IN_REPLACE_RANGE. The entry, the bookmark, and the
    protection flag stay as they were.
    """
    text, tctx, toc, protected, alpha, _beta = _toc_fixture(ctx, doc)
    # The mark sits inside "Alpha title" ("Alpha t|itle"). Shortening the title to
    # "Alpha" would delete it, so the in-place replace refuses.
    cur = text.createTextCursorByRange(alpha.getStart())
    cur.goRight(len("Alpha t"), False)
    mark = doc.createInstance("com.sun.star.text.Bookmark")
    mark.setName("inside_entry")
    text.insertTextContent(cur, mark, False)
    if protected:
        toc.IsProtected = True
    before = alpha.getString()
    res = IndexesRefreshTocEntry().execute(tctx, old_content="Alpha title", content="Alpha")
    assert res.get("code") == "OBJECT_IN_REPLACE_RANGE", res
    assert alpha.getString() == before, alpha.getString()
    assert doc.getBookmarks().hasByName("inside_entry")
    assert bool(toc.getPropertyValue("IsProtected")) is protected


def _paragraph_looks(para):
    """(chunk, HyperLinkURL, CharColor, CharUnderline) for visible portions of *para*."""
    rows = []
    try:
        portions = para.createEnumeration()
    except Exception:
        return rows
    while enum_has_more(portions):
        portion = portions.nextElement()
        try:
            chunk = portion.getString() or ""
        except Exception:
            chunk = ""
        if not chunk:
            continue
        try:
            url = portion.getPropertyValue("HyperLinkURL") or ""
        except Exception:
            url = ""
        try:
            color = portion.getPropertyValue("CharColor")
        except Exception:
            color = None
        try:
            underline = portion.getPropertyValue("CharUnderline")
        except Exception:
            underline = None
        rows.append((chunk, url, color, underline))
    return rows


@native_test
@with_native_doc("writer")
def test_refresh_toc_entry_keeps_black_and_no_underline_uno(ctx, doc):
    """index_refresh_toc_entry must not apply Internet-link chrome to a black TOC line.

    The title is replaced with a longer string so new fragments are created.
    Numbering and the page number were black / not underlined before and stay that way.
    """
    text, tctx, toc, protected, alpha, beta = _toc_fixture(ctx, doc)
    outline = "#1.Alpha title|outline"
    cur = text.createTextCursorByRange(alpha.getStart())
    cur.gotoRange(alpha.getEnd(), True)
    # URL first (Internet-link defaults), then the customized black / no-underline.
    cur.setPropertyValue("HyperLinkURL", outline)
    cur.setPropertyValue("CharColor", 0)
    cur.setPropertyValue("CharUnderline", 0)
    if protected:
        toc.IsProtected = True
    beta_before = beta.getString()
    page = alpha.getString().split("\t", 1)[1]
    before_looks = _paragraph_looks(alpha)
    assert before_looks, before_looks
    assert all(color == 0 and underline == 0 for _chunk, _url, color, underline in before_looks), (
        before_looks)

    renamed = "Alpha renamed much longer"
    edited = IndexesRefreshTocEntry().execute(
        tctx, old_content="Alpha title", content=renamed)
    assert edited.get("status") == "ok", edited
    assert edited["hyperlinks"][0]["hyperlink_url_after"] == "#1." + renamed + "|outline", edited
    assert page.strip() in edited.get("text_after", ""), edited
    body = doc.getText().getString()
    assert renamed in body, body
    assert "Alpha title" in body, body
    assert page in body, body
    assert beta.getString() == beta_before, (beta.getString(), beta_before)

    entries = _tab_paragraphs(doc)
    alpha_after = next(para for para in entries if renamed in (para.getString() or ""))
    looks = _paragraph_looks(alpha_after)
    assert looks, looks
    joined = "".join(chunk for chunk, _url, _color, _underline in looks)
    assert renamed in joined, looks
    assert page.strip() in joined, looks
    title_rows = [
        row for row in looks
        if renamed in row[0] or (row[0] and row[0] in renamed)
    ]
    assert title_rows, looks
    for chunk, url, color, underline in looks:
        assert color == 0, (chunk, color, looks)
        assert underline == 0, (chunk, underline, looks)
    assert any(url == "#1." + renamed + "|outline" for _chunk, url, _color, _underline in title_rows), (
        looks)
    assert bool(toc.getPropertyValue("IsProtected")) is protected


def _select_page_digits(text, para):
    """Cursor over the page number after the last tab. Fill characters are not text."""
    full = para.getString() or ""
    tab_at = full.rfind("\t")
    if tab_at < 0 or tab_at + 1 >= len(full):
        raise AssertionError("TOC entry has no page number: %r" % full)
    page = full[tab_at + 1:]
    cur = text.createTextCursorByRange(para.getStart())
    if not cur.goRight(tab_at + 1, False):
        raise AssertionError("could not reach the page number in %r" % full)
    if not cur.goRight(len(page), True):
        raise AssertionError("could not select the page number %r" % page)
    return cur, page


@native_test
@with_native_doc("writer")
def test_refresh_toc_entry_page_digits_keep_look(ctx, doc):
    """Replacing only the page digits must not paint Internet-link chrome.

    Discussion #1429: the digits are not in the outline URL, so the URL stays.
    A same-length setString still splits that run onto navy and a single
    underline. The title, the neighbor, and the URL stay as they were.
    """
    text, tctx, toc, protected, alpha, beta = _toc_fixture(ctx, doc)
    outline = "#1.Alpha title|outline"
    cur = text.createTextCursorByRange(alpha.getStart())
    cur.gotoRange(alpha.getEnd(), True)
    # URL first (Internet-link defaults), then the customized black / no-underline.
    cur.setPropertyValue("HyperLinkURL", outline)
    cur.setPropertyValue("CharColor", 0)
    cur.setPropertyValue("CharUnderline", 0)
    page_cur, _generated = _select_page_digits(text, alpha)
    # A unique same-length token. The generated page is often "1", which also
    # occurs in the heading number, so the tool match would be ambiguous.
    # setString on that subrange drops the URL and a URL write on the digits
    # alone keeps Internet-link chrome (navy 128, underline 1); CharColor on
    # that same subrange cursor does not undo it. Paint the whole entry again,
    # URL then look, which is the setup that stays black.
    page_cur.setString("278")
    whole = text.createTextCursorByRange(alpha.getStart())
    whole.gotoRange(alpha.getEnd(), True)
    whole.setPropertyValue("HyperLinkURL", outline)
    whole.setPropertyValue("CharColor", 0)
    whole.setPropertyValue("CharUnderline", 0)
    if protected:
        toc.IsProtected = True
    beta_before = beta.getString()
    before_looks = _paragraph_looks(alpha)
    assert before_looks, before_looks
    assert all(color == 0 and underline == 0 for _chunk, _url, color, underline in before_looks), (
        before_looks)
    assert any(
        "278" in chunk and url == outline
        for chunk, url, _color, _underline in before_looks
    ), before_looks

    edited = IndexesRefreshTocEntry().execute(
        tctx, old_content="278", content="247")
    assert edited.get("status") == "ok", edited
    assert edited["hyperlinks"][0]["hyperlink_updated"] is False, edited
    assert edited["hyperlinks"][0]["hyperlink_url"] == outline, edited
    assert edited["hyperlinks"][0]["hyperlink_url_after"] == outline, edited
    body = doc.getText().getString()
    assert "247" in body, body
    assert "278" not in body, body
    assert "Alpha title" in body, body
    assert beta.getString() == beta_before, (beta.getString(), beta_before)

    entries = _tab_paragraphs(doc)
    alpha_after = next(para for para in entries if "Alpha title" in (para.getString() or ""))
    looks = _paragraph_looks(alpha_after)
    assert looks, looks
    joined = "".join(chunk for chunk, _url, _color, _underline in looks)
    assert "247" in joined, looks
    assert "278" not in joined, looks
    for chunk, url, color, underline in looks:
        assert color == 0, (chunk, color, looks)
        assert underline == 0, (chunk, underline, looks)
        if chunk == "247" or "247" in chunk:
            assert url == outline, (chunk, url, looks)
    assert bool(toc.getPropertyValue("IsProtected")) is protected


def _entry_strings(doc):
    return [para.getString() or "" for para in _tab_paragraphs(doc)]


def _tab_positions(para):
    try:
        tabs = list(para.getPropertyValue("ParaTabStops") or ())
    except Exception:
        return []
    return [int(getattr(stop, "Position", -1)) for stop in tabs]


def _set_direct_tabs(para, position):
    """Move the row's existing tab to *position*. Typed []TabStop — a bare tuple is rejected."""
    import uno

    text = para.getText()
    cursor = text.createTextCursorByRange(para.getStart())
    cursor.gotoEndOfParagraph(True)
    existing = list(para.getPropertyValue("ParaTabStops") or ())
    stop = uno.createUnoStruct("com.sun.star.style.TabStop")
    if existing:
        src = existing[0]
        stop.Alignment = src.Alignment
        stop.FillChar = src.FillChar
        stop.DecimalChar = src.DecimalChar
    stop.Position = position
    uno.invoke(
        cursor,
        "setPropertyValue",
        ("ParaTabStops", uno.Any("[]com.sun.star.style.TabStop", (stop,))),
    )


@native_test
@with_native_doc("writer")
def test_delete_toc_entry_removes_one_row_uno(ctx, doc):
    """One obsolete TOC row goes away. The neighbor, its color, and the body heading stay.

    index_update_all would rebuild the row from the heading and wipe the direct
    color. The row staying gone, with the neighbor still green, means update()
    did not run.
    """
    text, tctx, toc, protected, alpha, beta = _toc_fixture(ctx, doc)
    _paint_entry(text, alpha, "#1.Alpha title|outline", color=0x0000FF)
    _paint_entry(text, beta, "#__RefHeading___Toc999", color=0x00FF00)
    if protected:
        toc.IsProtected = True
    beta_before = beta.getString()
    mgr = doc.getUndoManager()
    titles_before = list(mgr.getAllUndoActionTitles())

    preview = IndexesDeleteTocEntry().execute(tctx, old_content="Alpha title", dry_run=True)
    assert preview.get("status") == "ok", preview
    assert preview.get("dry_run") is True, preview
    assert "Alpha title" in preview.get("text", ""), preview
    assert preview.get("text_after") == "", preview
    assert list(mgr.getAllUndoActionTitles()) == titles_before
    assert "Alpha title\t" in doc.getText().getString()

    deleted = IndexesDeleteTocEntry().execute(tctx, old_content="Alpha title")
    assert deleted.get("status") == "ok", deleted
    assert deleted.get("dry_run") is False, deleted
    assert "Alpha title" in deleted.get("text", ""), deleted
    rows = _entry_strings(doc)
    assert not any(row.startswith("Alpha title") for row in rows), rows
    assert any(row.startswith("Beta title") for row in rows), rows
    assert beta.getString() == beta_before, (beta.getString(), beta_before)
    body = doc.getText().getString()
    assert "Alpha title" in body, body
    assert "Beta title" in body, body
    beta_para = next(para for para in _tab_paragraphs(doc) if "Beta title" in (para.getString() or ""))
    looks = _paragraph_looks(beta_para)
    assert looks, looks
    assert all(color == 0x00FF00 for _chunk, _url, color, _underline in looks), looks
    assert any(url == "#__RefHeading___Toc999" for _chunk, url, _color, _underline in looks), looks
    assert bool(toc.getPropertyValue("IsProtected")) is protected

    titles = list(mgr.getAllUndoActionTitles())
    assert titles and str(titles[0]).startswith("WriterAgent edit"), titles
    mgr.undo()
    restored = _entry_strings(doc)
    assert any(row.startswith("Alpha title") for row in restored), restored
    assert any(row.startswith("Beta title") for row in restored), restored
    assert bool(toc.getPropertyValue("IsProtected")) is protected


@native_test
@with_native_doc("writer")
def test_delete_last_toc_entry_and_bad_occurrence_uno(ctx, doc):
    """The last TOC row can be removed, and a past-the-end occurrence does not edit."""
    text = doc.getText()
    text.setString("")
    _add_heading(text, "Alpha title", True)
    _add_heading(text, "Beta title", False)
    tctx = native_writer_tool_context(doc, ctx)
    created = IndexesCreate().execute(tctx, kind="toc", title="Contents", target="end", create_from_outline=True)
    assert created.get("status") == "ok", created
    toc = doc.getDocumentIndexes().getByIndex(0)
    protected = bool(toc.getPropertyValue("IsProtected"))
    rows = _entry_strings(doc)
    assert len(rows) >= 2, rows
    missing = IndexesDeleteTocEntry().execute(tctx, old_content="Alpha title", occurrence=5)
    assert missing.get("status") == "error", missing
    assert "occurrence" in missing.get("message", ""), missing
    assert _entry_strings(doc) == rows

    deleted = IndexesDeleteTocEntry().execute(tctx, old_content="Beta title")
    assert deleted.get("status") == "ok", deleted
    after = _entry_strings(doc)
    assert any(row.startswith("Alpha title") for row in after), after
    assert not any(row.startswith("Beta title") for row in after), after
    body = doc.getText().getString()
    assert "Beta title" in body, body
    assert bool(toc.getPropertyValue("IsProtected")) is protected


@native_test
@with_native_doc("writer")
def test_insert_toc_entry_adds_one_row_uno(ctx, doc):
    """One missing TOC row is inserted. Neighbors, their color, and their text stay.

    The new row clones Contents N, the sibling's character look, and tab stops.
    A direct color that survives means update() did not rebuild the index.
    Gamma is not a heading, so a rebuild would also drop the new row.
    """
    text, tctx, toc, protected, alpha, beta = _toc_fixture(ctx, doc)
    outline = "#1.Alpha title|outline"
    _paint_entry(text, alpha, outline, color=0x0000FF)
    cur = text.createTextCursorByRange(alpha.getStart())
    cur.gotoRange(alpha.getEnd(), True)
    cur.setPropertyValue("CharUnderline", 0)
    _paint_entry(text, beta, "#__RefHeading___Toc999", color=0x00FF00)
    _set_direct_tabs(alpha, 14000)
    if protected:
        toc.IsProtected = True
    alpha_before = alpha.getString()
    beta_before = beta.getString()
    alpha_tabs = _tab_positions(alpha)
    assert 14000 in alpha_tabs, alpha_tabs
    mgr = doc.getUndoManager()
    titles_before = list(mgr.getAllUndoActionTitles())

    preview = IndexesInsertTocEntry().execute(
        tctx, content="Gamma title", position="after", old_content="Alpha title", dry_run=True)
    assert preview.get("status") == "ok", preview
    assert preview.get("dry_run") is True, preview
    assert preview.get("text_after", "").startswith("Gamma title\t"), preview
    assert preview.get("page_from_sibling") is True, preview
    assert preview.get("para_style") == "Contents 1", preview
    assert "Gamma title" not in doc.getText().getString()
    assert list(mgr.getAllUndoActionTitles()) == titles_before

    gamma_url = "#1.Gamma title|outline"
    inserted = IndexesInsertTocEntry().execute(
        tctx,
        content="Gamma title",
        page="4",
        position="after",
        old_content="Alpha title",
        hyperlink_url=gamma_url,
    )
    assert inserted.get("status") == "ok", inserted
    assert inserted.get("dry_run") is False, inserted
    assert inserted.get("text_after", "").startswith("Gamma title\t4"), inserted
    assert inserted.get("page_from_sibling") is False, inserted
    assert inserted.get("para_style") == "Contents 1", inserted
    rows = _entry_strings(doc)
    assert alpha_before in rows, (rows, alpha_before)
    assert beta_before in rows, (rows, beta_before)
    assert rows[0].startswith("Alpha title"), rows
    assert rows[1].startswith("Gamma title"), rows
    assert rows[2].startswith("Beta title"), rows
    gamma = next(para for para in _tab_paragraphs(doc) if "Gamma title" in (para.getString() or ""))
    assert gamma.getPropertyValue("ParaStyleName") == "Contents 1"
    assert 14000 in _tab_positions(gamma), _tab_positions(gamma)
    looks = _paragraph_looks(gamma)
    assert looks, looks
    assert any(url == gamma_url for _chunk, url, _color, _underline in looks), looks
    for chunk, _url, color, underline in looks:
        assert color == 0x0000FF, (chunk, color, looks)
        assert underline == 0, (chunk, underline, looks)
    beta_para = next(para for para in _tab_paragraphs(doc) if "Beta title" in (para.getString() or ""))
    beta_looks = _paragraph_looks(beta_para)
    assert all(color == 0x00FF00 for _chunk, _url, color, _underline in beta_looks), beta_looks
    assert bool(toc.getPropertyValue("IsProtected")) is protected

    mgr.undo()
    undone = _entry_strings(doc)
    assert not any(row.startswith("Gamma title") for row in undone), undone
    assert any(row.startswith("Alpha title") for row in undone), undone
    assert any(row.startswith("Beta title") for row in undone), undone

    before = IndexesInsertTocEntry().execute(
        tctx,
        content="Gamma title",
        page="2",
        position="before",
        old_content="Beta title",
        level=2,
        hyperlink_url=gamma_url,
    )
    assert before.get("status") == "ok", before
    assert before.get("para_style") == "Contents 2", before
    rows = _entry_strings(doc)
    assert [row.split("\t", 1)[0] for row in rows[:3]] == ["Alpha title", "Gamma title", "Beta title"], rows
    assert alpha_before in rows, (rows, alpha_before)
    assert beta_before in rows, (rows, beta_before)
    gamma = next(para for para in _tab_paragraphs(doc) if "Gamma title" in (para.getString() or ""))
    assert gamma.getPropertyValue("ParaStyleName") == "Contents 2"
    assert bool(toc.getPropertyValue("IsProtected")) is protected


@native_test
@with_native_doc("writer")
def test_insert_toc_entry_keeps_inherited_look_uno(ctx, doc):
    """Inserted TOC rows inherit the sibling's link character styles without writing direct formatting."""
    text, tctx, toc, protected, alpha, beta = _toc_fixture(ctx, doc)

    # Phase 1: read link_style from alpha's first non-empty portion, assert non-empty.
    alpha_portions = alpha.createEnumeration()
    first_portion = None
    while enum_has_more(alpha_portions):
        p = alpha_portions.nextElement()
        if str(p.getString() or ""):
            first_portion = p
            break
    assert first_portion is not None
    link_style = str(first_portion.getPropertyValue("UnvisitedCharStyleName") or "")
    assert link_style, "expected non-empty link character style on TOC entry"

    fam = doc.getStyleFamilies().getByName("CharacterStyles")
    style = fam.getByName(link_style)
    style.setPropertyValue("CharColor", 0x0000FF)

    # Setup proof: sibling portion reads 0x0000FF inherited through style (DEFAULT_VALUE).
    assert first_portion.getPropertyValue("CharColor") == 0x0000FF
    assert first_portion.getPropertyState("CharColor").value == "DEFAULT_VALUE"

    if protected:
        toc.IsProtected = True

    gamma_url = "#1.Gamma title|outline"
    inserted = IndexesInsertTocEntry().execute(
        tctx,
        content="Gamma title",
        page="4",
        position="after",
        old_content="Alpha title",
        hyperlink_url=gamma_url,
    )
    assert inserted.get("status") == "ok", inserted
    gamma = next(para for para in _tab_paragraphs(doc) if "Gamma title" in (para.getString() or ""))
    gamma_portions = gamma.createEnumeration()
    checked_gamma = 0
    while enum_has_more(gamma_portions):
        p = gamma_portions.nextElement()
        if not str(p.getString() or ""):
            continue
        for name in _CLONED_CHAR_PROPS:
            st = p.getPropertyState(name)
            assert getattr(st, "value", None) == "DEFAULT_VALUE", (name, getattr(st, "value", None))
        assert p.getPropertyValue("UnvisitedCharStyleName") == link_style
        assert p.getPropertyValue("VisitedCharStyleName") == link_style
        assert p.getPropertyValue("CharColor") == 0x0000FF
        assert p.getPropertyValue("HyperLinkURL") == gamma_url
        checked_gamma += 1
    assert checked_gamma > 0

    # Phase 2: direct preserved
    if protected:
        toc.IsProtected = False
    _paint_entry(text, beta, "#1.Beta title|outline", color=0x00FF00)
    beta_cur = text.createTextCursorByRange(beta.getStart())
    beta_cur.gotoRange(beta.getEnd(), True)
    beta_cur.setPropertyValue("CharUnderline", 0)
    if protected:
        toc.IsProtected = True

    delta_url = "#1.Delta title|outline"
    ins_delta = IndexesInsertTocEntry().execute(
        tctx,
        content="Delta title",
        page="2",
        position="before",
        old_content="Beta title",
        hyperlink_url=delta_url,
    )
    assert ins_delta.get("status") == "ok", ins_delta
    delta = next(para for para in _tab_paragraphs(doc) if "Delta title" in (para.getString() or ""))
    delta_portions = delta.createEnumeration()
    checked_delta = 0
    while enum_has_more(delta_portions):
        p = delta_portions.nextElement()
        if not str(p.getString() or ""):
            continue
        assert p.getPropertyValue("CharColor") == 0x00FF00
        assert p.getPropertyValue("CharUnderline") == 0
        st = p.getPropertyState("CharColor")
        assert getattr(st, "value", None) == "DIRECT_VALUE", getattr(st, "value", None)
        checked_delta += 1
    assert checked_delta > 0
    assert bool(toc.getPropertyValue("IsProtected")) is protected


@native_test
@with_native_doc("writer")
def test_toc_entry_insert_delete_without_a_toc_uno(ctx, doc):
    """No content index: insert and delete report that, and do not create one."""
    text = doc.getText()
    text.setString("Just a paragraph.")
    tctx = native_writer_tool_context(doc, ctx)
    deleted = IndexesDeleteTocEntry().execute(tctx, old_content="paragraph")
    assert deleted.get("status") == "error", deleted
    assert "table of contents" in deleted.get("message", ""), deleted
    inserted = IndexesInsertTocEntry().execute(tctx, content="Ghost", position="end")
    assert inserted.get("status") == "error", inserted
    assert "table of contents" in inserted.get("message", ""), inserted
    assert doc.getDocumentIndexes().getCount() == 0
    assert doc.getText().getString() == "Just a paragraph."


@native_test
@with_native_doc("writer")
def test_list_toc_entries_reads_linked_rows_without_export_uno(ctx, doc):
    """Visible text, level, and hyperlink come from the index, not XHTML export.

    A linked TOC is a bad input for the XHTML Writer filter. Listing must not
    call that export or ContentIndex.update().
    """
    from unittest.mock import patch

    text, tctx, toc, protected, alpha, beta = _toc_fixture(ctx, doc)
    outline = "#1.Alpha title|outline"
    bookmark = "#__RefHeading___Toc999"
    _paint_entry(text, alpha, outline)
    _paint_entry(text, beta, bookmark)
    if protected:
        toc.IsProtected = True
    before = doc.getText().getString()

    def _refuse_export(*_args, **_kwargs):
        raise AssertionError("full document export")

    with patch("plugin.writer.html_export._export_xhtml", side_effect=_refuse_export), \
         patch("plugin.writer.html_export.document_to_content", side_effect=_refuse_export):
        listed = IndexesListTocEntries().execute(tctx, include_links=True)

    assert listed.get("status") == "ok", listed
    assert doc.getText().getString() == before
    assert bool(toc.getPropertyValue("IsProtected")) is protected
    rows = listed["entries"]
    alpha_row = next(row for row in rows if "Alpha title" in row["text"])
    beta_row = next(row for row in rows if "Beta title" in row["text"])
    assert alpha_row["level"] == 1, alpha_row
    assert beta_row["level"] == 1, beta_row
    assert "\t" in alpha_row["text"], alpha_row
    assert alpha_row["hyperlink_url"] == outline, alpha_row
    assert beta_row["hyperlink_url"] == bookmark, beta_row
    assert all(row["text"].strip() != "Contents" for row in rows), rows


@native_test
@with_native_doc("writer")
def test_insert_toc_entry_links_a_text_table_uno(ctx, doc):
    """One TOC row can target a text table (#Name|table) without update().

    Discussion #1426: the annex cover is a TextTable, not an outline heading.
    LibreOffice stores that jump as #Name|table. A direct color that survives
    means update() did not rebuild the index.
    """
    text = doc.getText()
    text.setString("")
    _add_heading(text, "Alpha title", True)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(2, 2)
    text.insertTextContent(text.getEnd(), table, False)
    table.setName("Taula69")
    table.getCellByName("A1").setString("Annex")
    tctx = native_writer_tool_context(doc, ctx)
    created = IndexesCreate().execute(tctx, kind="toc", title="Contents", target="beginning", create_from_outline=True)
    assert created.get("status") == "ok", created
    toc = doc.getDocumentIndexes().getByIndex(0)
    entries = _tab_paragraphs(doc)
    assert len(entries) >= 1, _entry_strings(doc)
    protected = bool(toc.getPropertyValue("IsProtected"))
    if protected:
        toc.IsProtected = False
    alpha = next(para for para in entries if "Alpha title" in (para.getString() or ""))
    _paint_entry(text, alpha, "#1.Alpha title|outline", color=0x0000FF)
    cur = text.createTextCursorByRange(alpha.getStart())
    cur.gotoRange(alpha.getEnd(), True)
    cur.setPropertyValue("CharUnderline", 0)
    if protected:
        toc.IsProtected = True
    alpha_before = alpha.getString()

    table_url = "#Taula69|table"
    inserted = IndexesInsertTocEntry().execute(
        tctx,
        content="Annex cover",
        page="9",
        position="after",
        old_content="Alpha title",
        hyperlink_url=table_url,
    )
    assert inserted.get("status") == "ok", inserted
    assert inserted.get("hyperlink_url") == table_url, inserted
    assert inserted.get("text_after", "").startswith("Annex cover\t9"), inserted
    assert inserted.get("page_from_sibling") is False, inserted
    assert doc.getTextTables().hasByName("Taula69")

    listed = IndexesListTocEntries().execute(tctx, include_links=True)
    assert listed.get("status") == "ok", listed
    annex = next(row for row in listed["entries"] if "Annex cover" in row["text"])
    assert annex["hyperlink_url"] == table_url, annex
    assert annex["text"].startswith("Annex cover\t9"), annex
    alpha_row = next(row for row in listed["entries"] if row["text"] == alpha_before or "Alpha title" in row["text"])
    assert alpha_row["hyperlink_url"] == "#1.Alpha title|outline", alpha_row

    gamma = next(para for para in _tab_paragraphs(doc) if "Annex cover" in (para.getString() or ""))
    looks = _paragraph_looks(gamma)
    assert looks, looks
    assert any(url == table_url for _chunk, url, _color, _underline in looks), looks
    for chunk, _url, color, underline in looks:
        assert color == 0x0000FF, (chunk, color, looks)
        assert underline == 0, (chunk, underline, looks)
    assert bool(toc.getPropertyValue("IsProtected")) is protected


def _add_body_paragraph(text, value):
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    text.insertControlCharacter(cursor, 0, False)
    cursor.gotoEnd(False)
    text.insertString(cursor, value, False)
    cursor.setPropertyValue("ParaStyleName", "Standard")


@native_test
@with_native_doc("writer")
def test_list_toc_entries_with_a_paragraph_before_the_toc_uno(ctx, doc):
    """A paragraph above the TOC must not end the walk (discussion #2259)."""
    text = doc.getText()
    text.setString("Intro paragraph")
    _add_body_paragraph(text, "TOC_PLACEHOLDER")
    _add_heading(text, "Alpha title", False)
    _add_heading(text, "Beta title", False)
    _add_body_paragraph(text, "After paragraph")
    tctx = native_writer_tool_context(doc, ctx)
    created = IndexesCreate().execute(
        tctx, kind="toc", title="Contents", target="search", old_content="TOC_PLACEHOLDER", create_from_outline=True
    )
    assert created.get("status") == "ok", created
    body = text.getString()
    assert body.index("Intro paragraph") < body.index("Contents") < body.index("After paragraph"), body

    listed = IndexesListTocEntries().execute(tctx, include_links=False)

    assert listed.get("status") == "ok", listed
    assert listed["count"] == 2, listed
    texts = [row["text"] for row in listed["entries"]]
    assert "Alpha title" in texts[0] and "Beta title" in texts[1], texts


@native_test
@with_native_doc("writer")
def test_list_toc_entries_links_on_request_uno(ctx, doc):
    """Default TOC listing omits hyperlink_url; include_links=True returns it."""
    text = doc.getText()
    text.setString("")
    _add_heading(text, "Alpha title", True)
    _add_heading(text, "Beta title", False)
    tctx = native_writer_tool_context(doc, ctx)
    created = IndexesCreate().execute(tctx, kind="toc", title="Contents", target="beginning", create_from_outline=True)
    assert created.get("status") == "ok", created

    listed_default = IndexesListTocEntries().execute(tctx, include_links=False)
    assert listed_default.get("status") == "ok", listed_default
    assert listed_default.get("count") == 2
    assert "hyperlink_url" not in listed_default["entries"][0]
    assert "hyperlink_url" not in listed_default["entries"][1]

    listed_links = IndexesListTocEntries().execute(tctx, include_links=True)
    assert listed_links.get("status") == "ok", listed_links
    assert listed_links.get("count") == 2
    assert str(listed_links["entries"][0].get("hyperlink_url", "")).startswith("#")
    assert str(listed_links["entries"][1].get("hyperlink_url", "")).startswith("#")


@native_test
@with_native_doc("writer")
def test_indexes_add_mark_search_keeps_the_matched_text(ctx, doc):
    """index_add_mark on target='search' places mark at start and keeps matched text."""
    doc.getText().setString("alpha TARGET omega")
    tctx = native_writer_tool_context(doc, ctx)
    res = IndexesAddMark().execute(
        tctx,
        text="mark",
        kind="alphabetical",
        target="search",
        old_content="TARGET",
    )
    assert res.get("status") == "ok", res
    assert doc.getText().getString() == "alpha TARGET omega"

    para_enum = doc.getText().createEnumeration()
    assert enum_has_more(para_enum)
    para = para_enum.nextElement()
    portion_enum = para.createEnumeration()
    portions = []
    while enum_has_more(portion_enum):
        p = portion_enum.nextElement()
        portions.append((p.TextPortionType, p.getString()))

    mark_idx = next(i for i, (ptype, _) in enumerate(portions) if ptype == "DocumentIndexMark")
    assert mark_idx + 1 < len(portions)
    assert portions[mark_idx + 1][0] == "Text"
    assert portions[mark_idx + 1][1] == "TARGET omega"


@native_test
@with_native_doc("writer")
def test_indexes_create_end_is_one_undo_step(ctx, doc):
    """index_create at target='end' groups insertion into one undo step."""
    tctx = native_writer_tool_context(doc, ctx)
    um = doc.getUndoManager()
    um.clear()
    res = IndexesCreate().execute(tctx, kind="toc", target="end", create_from_outline=True)
    assert res.get("status") == "ok", res
    assert len(um.getAllUndoActionTitles()) == 1
    assert doc.getDocumentIndexes().getCount() == 1
    um.undo()
    assert doc.getDocumentIndexes().getCount() == 0


@native_test
@with_native_doc("writer")
def test_index_update_all_refuses_with_pending_redline_and_updates_clean_uno(ctx, doc):
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Heading One\n", False)
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    IndexesCreate().execute(tctx, kind="toc", target="end", create_from_outline=True)
    idx = doc.getDocumentIndexes().getByIndex(0)
    idx.update()

    doc.setPropertyValue("RecordChanges", True)
    try:
        anchor = idx.getAnchor()
        del_cur = anchor.getText().createTextCursorByRange(anchor.getStart())
        del_cur.goRight(3, True)
        del_cur.setString("")
        assert doc.getRedlines().getCount() >= 1

        res_on = IndexesUpdateAll().execute(tctx)
        assert res_on["status"] == "error"
        assert res_on["code"] == "INDEX_HAS_TRACKED_CHANGES"
        assert doc.getRedlines().getCount() >= 1

        doc.setPropertyValue("RecordChanges", False)
        res_off = IndexesUpdateAll().execute(tctx)
        assert res_off["status"] == "error"
        assert res_off["code"] == "INDEX_HAS_TRACKED_CHANGES"
        assert doc.getRedlines().getCount() >= 1

        accept_all_changes(doc, ctx)
        assert doc.getRedlines().getCount() == 0
        res_clean = IndexesUpdateAll().execute(tctx)
        assert res_clean["status"] == "ok" and res_clean["count"] == 1
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_refresh_toc_entry_recorded_two_links_reports_no_update_uno(ctx, doc):
    from plugin.writer.record_changes import record_changes

    text, tctx, toc, protected, alpha, _beta = _toc_fixture(ctx, doc)
    # Replace alpha's text with two distinct links: "Alpha " -> #1.Alpha title|outline, "title" -> #9.Other|outline.
    cur = text.createTextCursorByRange(alpha.getStart())
    cur.gotoRange(alpha.getEnd(), True)
    cur.setString("")
    text.insertString(cur, "Alpha ", False)
    left_sel = text.createTextCursorByRange(cur.getEnd())
    left_sel.goLeft(len("Alpha "), True)
    left_sel.setPropertyValue("HyperLinkURL", "#1.Alpha title|outline")
    text.insertString(cur, "title", False)
    right_sel = text.createTextCursorByRange(cur.getEnd())
    right_sel.goLeft(len("title"), True)
    right_sel.setPropertyValue("HyperLinkURL", "#9.Other|outline")
    if protected:
        toc.IsProtected = True

    with record_changes(doc, True):
        res = IndexesRefreshTocEntry().execute(tctx, old_content="Alpha title", content="Q")
    assert res.get("status") == "ok", res
    links = res.get("hyperlinks") or []
    assert len(links) == 2, res
    assert all(entry["hyperlink_updated"] is False for entry in links), links
    portions = alpha.createEnumeration()
    urls = []
    while enum_has_more(portions):
        p = portions.nextElement()
        if str(p.getString() or ""):
            urls.append(str(p.getPropertyValue("HyperLinkURL") or ""))
    assert "#1.Q|outline" not in urls, urls


@native_test
@with_native_doc("writer")
def test_index_create_recorded_search_and_pending_change_guard_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements
    from plugin.tests.testing_utils import TestingFactory

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    text = doc.getText()

    # 1. Recorded search replace: Accept keeps hello / world, Reject restores all text
    text.setString("hello MATCH world")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="MATCH"
        )
        assert res["status"] == "ok", res
        assert res["tracked"] is False and "warning" in res
        assert res["pending_review"] is True
        reject_all_changes(doc, ctx)
        assert "MATCH" in text.getString()
        assert "hello " in text.getString() and " world" in text.getString()
    finally:
        doc.setPropertyValue("RecordChanges", False)

    text.setString("hello MATCH world")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res2 = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="MATCH"
        )
        assert res2["status"] == "ok", res2
        accept_all_changes(doc, ctx)
        body_acc = text.getString()
        assert "MATCH" not in body_acc
        assert "hello " in body_acc and " world" in body_acc
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # 2. Unrecorded ["a", "head MATCH", "b"] gives no extra empty paragraph

    text.setString("")
    cur2 = text.createTextCursor()
    text.insertString(cur2, "a", False)
    text.insertControlCharacter(cur2, PARAGRAPH_BREAK, False)
    text.insertString(cur2, "head MATCH", False)
    text.insertControlCharacter(cur2, PARAGRAPH_BREAK, False)
    text.insertString(cur2, "b", False)
    res3 = IndexesCreate().execute(
        tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="MATCH"
    )
    assert res3["status"] == "ok", res3
    paras = [p.getString() for p in iter_elements(text.createEnumeration()) if hasattr(p, "getString")]
    assert "a" in paras and any(p.startswith("head") for p in paras) and "b" in paras, paras
    assert "" not in paras, paras

    # 3. Pending insertion before the point is refused with text and redline count unchanged
    text.setString("hello world")
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(6, False)
        text.insertString(cur, "INS ", False)
        rl_before = doc.getRedlines().getCount()
        text_before = text.getString()
        refused = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="world"
        )
        assert refused["status"] == "error"
        assert refused["code"] == "INDEX_IN_TRACKED_CHANGE"
        assert doc.getRedlines().getCount() == rl_before
        assert text.getString() == text_before
    finally:
        doc.setPropertyValue("RecordChanges", False)


def _clear_indexes(doc):
    indexes = doc.getDocumentIndexes()
    while indexes.getCount() > 0:
        indexes.getByIndex(0).dispose()


@native_test
@with_native_doc("writer")
def test_index_create_search_in_record_mode_accept_and_reject_uno(ctx, doc):
    from unittest.mock import patch

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"):
        text.setString("hello MATCH world")
        res = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="MATCH"
        )
        assert res["status"] == "ok", res
        assert res["tracked"] is False and "warning" in res
        assert res["pending_review"] is True
        assert doc.getPropertyValue("RecordChanges") is False
        redlines = doc.getRedlines()
        assert redlines.getCount() == 1
        rl = redlines.getByIndex(0)
        assert rl.RedlineType == "Delete"
        assert str(rl.RedlineComment).startswith("wa-review:")
        accept_all_changes(doc, ctx)
        assert body_texts(text) == ["hello ", "TOC", " world"]

        _clear_indexes(doc)
        text.setString("hello MATCH world")
        res2 = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="MATCH"
        )
        assert res2["status"] == "ok", res2
        reject_all_changes(doc, ctx)
        assert body_texts(text) == ["hello ", "TOC", "MATCH world"]

        _clear_indexes(doc)
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "a", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        text.insertString(cur, "MATCH", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        text.insertString(cur, "b", False)
        res3 = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="MATCH"
        )
        assert res3["status"] == "ok", res3
        accept_all_changes(doc, ctx)
        paras3 = body_texts(text)
        assert "a" in paras3 and "b" in paras3 and "TOC" in paras3, paras3
        assert "MATCH" not in text.getString()

        # Refusal with review on and document recording off
        _clear_indexes(doc)
        text.setString("hello world")
        doc.setPropertyValue("RecordChanges", True)
        try:
            cur = text.createTextCursor()
            cur.gotoStart(False)
            cur.goRight(6, False)
            text.insertString(cur, "INS ", False)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        rl_before = doc.getRedlines().getCount()
        text_before = text.getString()
        refused = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="world"
        )
        assert refused["status"] == "error", refused
        assert refused["code"] == "INDEX_IN_TRACKED_CHANGE", refused
        assert text.getString() == text_before
        assert doc.getRedlines().getCount() == rl_before
        assert doc.getPropertyValue("RecordChanges") is False


@native_test
@with_native_doc("writer")
def test_index_add_mark_in_record_mode_accept_and_reject_uno(ctx, doc):
    from unittest.mock import patch
    from plugin.doc.text_helpers import iter_elements

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    cases = [
        ("alphabetical", {"kind": "alphabetical", "text": "Key"}, "DocumentIndexMark", "Key\t1"),
        ("user", {"kind": "user", "text": "Key", "index_name": "MyUserIndex"}, "DocumentIndexMark", None),
        (
            "bibliography",
            {"kind": "bibliography", "text": "Key", "author": "", "title": "", "year": ""},
            "TextField",
            "Key: , , ",
        ),
    ]

    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"):
        for kind, extra, expected_portion, expected_entry in cases:
            text.setString("hello MATCH world")
            res = IndexesAddMark().execute(tctx, target="search", old_content="MATCH", **extra)
            assert res["status"] == "ok", (kind, res)
            assert res["tracked"] is True and res["pending_review"] is True, (kind, res)
            assert doc.getPropertyValue("RecordChanges") is False
            redlines = doc.getRedlines()
            assert redlines.getCount() == 1, (kind, redlines.getCount())
            rl = redlines.getByIndex(0)
            assert rl.RedlineType == "Insert", kind
            assert str(rl.RedlineComment).startswith("wa-review:"), kind

            accept_all_changes(doc, ctx)
            para = text.createEnumeration().nextElement()
            portions = []
            pe = para.createEnumeration()
            while enum_has_more(pe):
                p = pe.nextElement()
                portions.append((p.TextPortionType, p.getString()))
            idx = next(i for i, (ptype, _) in enumerate(portions) if ptype == expected_portion)
            assert idx + 1 < len(portions) and portions[idx + 1][1].startswith("MATCH"), (kind, portions)

            text.setString("hello MATCH world")
            res2 = IndexesAddMark().execute(tctx, target="search", old_content="MATCH", **extra)
            assert res2["status"] == "ok", (kind, res2)
            reject_all_changes(doc, ctx)
            para2 = text.createEnumeration().nextElement()
            ptypes = [p.TextPortionType for p in iter_elements(para2.createEnumeration())]
            assert expected_portion not in ptypes, (kind, ptypes)
            assert text.getString() == "hello MATCH world", kind

            if expected_entry is not None:
                _clear_indexes(doc)
                text.setString("")
                cur = text.createTextCursor()
                text.insertString(cur, "hello MATCH world", False)
                text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                text.insertString(cur, "after", False)
                res3 = IndexesAddMark().execute(tctx, target="search", old_content="MATCH", **extra)
                assert res3["status"] == "ok", (kind, res3)
                created = IndexesCreate().execute(
                    tctx, kind=kind, title="Idx", target="end", create_from_outline=True
                )
                assert created["status"] == "ok", (kind, created)
                assert expected_entry in text.getString(), (kind, text.getString())
                reject_all_changes(doc, ctx)
                upd = IndexesUpdateAll().execute(tctx)
                assert upd["status"] == "ok", (kind, upd)
                assert expected_entry not in text.getString(), (kind, text.getString())
                _clear_indexes(doc)


@native_test
@with_native_doc("writer")
def test_index_create_after_pending_agent_mark_is_refused_uno(ctx, doc):
    from unittest.mock import patch

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"):
        text.setString("hello world")
        mark_res = IndexesAddMark().execute(tctx, text="Key", kind="alphabetical", target="end")
        assert mark_res["status"] == "ok", mark_res
        rl_before = doc.getRedlines().getCount()
        text_before = text.getString()

        refused = IndexesCreate().execute(
            tctx, kind="alphabetical", target="end", create_from_outline=True
        )
        assert refused["status"] == "error", refused
        assert refused["code"] == "INDEX_IN_TRACKED_CHANGE", refused
        assert text.getString() == text_before
        assert doc.getRedlines().getCount() == rl_before

    accept_all_changes(doc, ctx)
    created = IndexesCreate().execute(
        tctx, kind="alphabetical", target="end", create_from_outline=True
    )
    assert created["status"] == "ok", created
    assert doc.getDocumentIndexes().getCount() == 1


@native_test
@with_native_doc("writer")
def test_index_create_search_on_own_pending_insertion_omits_pending_review_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("body text")
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "record"})
        ins_res = ApplyDocumentContent().execute(tctx, target="beginning", content="TOC_HERE ")
        assert ins_res["status"] == "ok", ins_res
        res = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="TOC_HERE"
        )
        assert res["status"] == "ok", res
        assert "pending_review" not in res, res
        assert res["tracked"] is False, res
        types = list_redline_types(doc)
        assert "Delete" not in types, types
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_indexes_refuse_crossing_deletion_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements, visible_range_text
    from plugin.writer.specialized.indexes import IndexesRefreshTocEntry

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("Word OLD here")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(len("Word "), False)
    cur.goRight(len("OLD "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    res_create = IndexesCreate().execute(
        tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="Word here"
    )
    assert res_create["status"] == "error" and res_create["code"] == "MATCH_CROSSES_DELETION", res_create
    assert visible_range_text(doc, text) == "Word here"
    assert doc.getRedlines().getCount() == 1

    # index_create still refuses while recording because striking after insert shifts the deletion boundary.
    doc.setPropertyValue("RecordChanges", True)
    try:
        res_create_rec = IndexesCreate().execute(
            tctx, kind="toc", title="TOC", create_from_outline=True, target="search", old_content="Word here"
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert res_create_rec["status"] == "error" and res_create_rec["code"] == "MATCH_CROSSES_DELETION", res_create_rec
    assert doc.getRedlines().getCount() == 1

    # Also test index_refresh_toc_entry on a TOC entry whose text crosses a deletion.
    text.setString("Heading 1")
    para = next(iter_elements(text.createEnumeration()))
    para.setPropertyValue("ParaStyleName", "Heading 1")
    toc = doc.createInstance("com.sun.star.text.ContentIndex")
    toc.CreateFromOutline = True
    text.insertTextContent(text.getEnd(), toc, False)
    toc.update()

    toc_anchor = toc.getAnchor()
    toc_paras = [p for p in iter_elements(toc_anchor.createEnumeration()) if p.supportsService("com.sun.star.text.Paragraph")]
    entry_para = next(p for p in toc_paras if "Heading 1" in p.getString())
    tcur = text.createTextCursorByRange(entry_para.getStart())
    tcur.goRight(len("Heading "), False)
    tcur.goRight(len("1"), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        tcur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert doc.getRedlines().getCount() == 1
    res_refresh = IndexesRefreshTocEntry().execute(tctx, old_content="Heading \t1", content="New Title")
    assert res_refresh["status"] == "error" and res_refresh["code"] == "MATCH_CROSSES_DELETION", res_refresh
    assert doc.getRedlines().getCount() == 1
    assert visible_range_text(doc, entry_para) == "Heading \t1"

    doc.setPropertyValue("RecordChanges", True)
    try:
        res_refresh_rec = IndexesRefreshTocEntry().execute(tctx, old_content="Heading \t1", content="New Title")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert res_refresh_rec["status"] == "ok", res_refresh_rec
    assert res_refresh_rec.get("text_after") == "New Title", res_refresh_rec
    assert visible_range_text(doc, entry_para) == "New Title"
    reject_all_changes(doc, ctx)
    assert entry_para.getString() == "Heading 1\t1"


@native_test
@with_native_doc("writer")
def test_toc_entry_tools_in_record_mode_are_tracked_and_reject_restores_uno(ctx, doc):
    """In Record mode a TOC entry delete strikes the row and an insert is a tagged insertion; Reject All undoes both."""
    _text, tctx, toc, protected, _alpha, _beta = _toc_fixture(ctx, doc)
    if protected:
        toc.IsProtected = True
    rows_before = _entry_strings(doc)
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        deleted = IndexesDeleteTocEntry().execute(tctx, old_content="Beta title")
        inserted = IndexesInsertTocEntry().execute(tctx, content="Gamma title", position="end")
    finally:
        save({"doc.agent_edit_review_mode": prev})

    for res in (deleted, inserted):
        assert res.get("status") == "ok", res
        assert res.get("tracked") is True, res
        assert res.get("pending_review") is True, res
    assert "marked for deletion" in deleted["message"], deleted
    assert any(row.startswith("Beta title") for row in _entry_strings(doc))
    redlines = list_redlines(doc)
    assert redlines and all(rl["RedlineComment"].startswith("wa-review:") for rl in redlines), redlines
    assert doc.getPropertyValue("RecordChanges") is False

    reject_all_changes(doc, ctx)
    assert _entry_strings(doc) == rows_before


def _headings_doc(ctx, doc, *titles):
    text = doc.getText()
    doc.setPropertyValue("RecordChanges", False)
    text.setString("")
    for i, title in enumerate(titles):
        _add_heading(text, title, i == 0)
    return text, native_writer_tool_context(doc, ctx)


@native_test
@with_native_doc("writer", reuse=False)
def test_list_toc_entries_leaves_out_struck_entry_uno(ctx, doc):
    """A TOC entry struck as a pending deletion is not listed, as the edit tools cannot address it."""
    from plugin.writer.record_changes import record_changes

    _text, tctx = _headings_doc(ctx, doc, "Alpha title", "Beta title", "Gamma title")
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"
    with record_changes(doc, True):
        assert IndexesDeleteTocEntry().execute(tctx, old_content="Beta title")["status"] == "ok"
    assert list_redline_types(doc) == ["Delete"]

    listed = IndexesListTocEntries().execute(tctx, include_links=False)
    assert [row["text"].split("\t")[0] for row in listed["entries"]] == ["Alpha title", "Gamma title"], listed


@native_test
@with_native_doc("writer", reuse=False)
def test_index_built_over_pending_heading_changes_warns_uno(ctx, doc):
    """index_create and index_update_all warn when the headings hold pending tracked changes."""
    text, tctx = _headings_doc(ctx, doc, "Heading A", "Heading B")
    clean = IndexesCreate().execute(tctx, kind="toc", target="end", create_from_outline=True)
    assert clean["status"] == "ok" and "warning" not in clean, clean

    strike_substring(doc, text, "Heading B", ctx=ctx, author="Alice")
    created = IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)
    assert created["status"] == "ok" and created.get("warning"), created
    updated = IndexesUpdateAll().execute(tctx)
    assert updated["status"] == "ok" and updated.get("warning"), updated


@native_test
@with_native_doc("writer", reuse=False)
def test_index_update_all_is_one_undo_step_uno(ctx, doc):
    """One Undo puts back the whole table of contents as it was before index_update_all."""
    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cursor, "Intro para.", False)
    for title in ("Heading A", "Heading B"):
        text.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
        cursor.setPropertyValue("ParaStyleName", "Heading 1")
        text.insertString(cursor, title, False)
        text.insertControlCharacter(cursor, 0, False)
        cursor.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cursor, "Body of %s." % title, False)
    toc = doc.createInstance("com.sun.star.text.ContentIndex")
    toc.CreateFromOutline = True
    intro = text.createTextCursor()
    intro.gotoStart(False)
    intro.gotoEndOfParagraph(False)
    text.insertTextContent(intro, toc, False)
    toc.update()

    def toc_rows() -> list[str]:
        enum = toc.getAnchor().createEnumeration()
        rows = []
        while enum_has_more(enum):
            rows.append(enum.nextElement().getString())
        return rows

    paras = text.createEnumeration()
    while enum_has_more(paras):
        para = paras.nextElement()
        if para.getPropertyValue("ParaStyleName") == "Heading 1" and para.getString() == "Heading B":
            para.setString("Heading Bee")
    before = toc_rows()

    res = IndexesUpdateAll().execute(native_writer_tool_context(doc, ctx))
    assert res.get("status") == "ok", res
    assert any("Heading Bee" in row for row in toc_rows())

    doc.getUndoManager().undo()

    assert toc_rows() == before


@native_test
@with_native_doc("writer", reuse=False)
def test_refresh_toc_entry_refuses_insertion_and_format_change_uno(ctx, doc):
    """index_refresh_toc_entry refuses another author's pending insertion when unrecorded and Format redline when recorded."""
    _text, tctx = _headings_doc(ctx, doc, "Heading A")
    assert IndexesCreate().execute(tctx, kind="toc", target="beginning", create_from_outline=True)["status"] == "ok"
    toc = doc.getDocumentIndexes().getByIndex(0)
    toc.IsProtected = False
    try:
        # (a) Unrecorded refresh over Alice's pending insertion in the TOC entry is refused.
        entry_match = find_first(doc, "Heading A")
        cur = entry_match.getText().createTextCursorByRange(entry_match.getEnd())
        with recording_as(doc, ctx, author="Alice"):
            entry_match.getText().insertString(cur, " ALICE", False)
        with review_mode("off"):
            res_ins = IndexesRefreshTocEntry().execute(tctx, old_content="ALICE", content="BOB")
        assert res_ins.get("status") == "error", res_ins
        assert res_ins.get("code") == "MATCH_IN_PENDING_INSERTION", res_ins
        assert "BOB" not in doc.getText().getString()

        reject_all_changes(doc, ctx)
        toc.update()

        # (b) Recorded refresh over Bob's pending Format redline in the TOC entry is refused.
        with recording_as(doc, ctx, author="Bob"):
            find_first(doc, "Heading A").setPropertyValue("CharWeight", 150.0)
        with review_mode("record"):
            res_fmt = IndexesRefreshTocEntry().execute(tctx, old_content="Heading A", content="Heading B")
        assert res_fmt.get("status") == "error", res_fmt
        assert res_fmt.get("code") == "MATCH_CROSSES_FORMAT_CHANGE", res_fmt
        assert "Heading B" not in doc.getText().getString()

        reject_all_changes(doc, ctx)
        assert find_first(doc, "Heading A").getPropertyValue("CharWeight") == 100.0
    finally:
        toc.IsProtected = True


def _append_caption(doc, sequence: str, label: str) -> None:
    """Append a paragraph captioned "<sequence> N: label" with a number field of that sequence."""
    text = doc.getText()
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), sequence + " ", False)
    field = doc.createInstance("com.sun.star.text.textfield.SetExpression")
    master = doc.getTextFieldMasters().getByName("com.sun.star.text.fieldmaster.SetExpression." + sequence)
    field.attachTextFieldMaster(master)
    field.setPropertyValue("Content", sequence + "+1")
    field.setPropertyValue("NumberingType", ARABIC)
    text.insertTextContent(text.getEnd(), field, False)
    text.insertString(text.getEnd(), ": " + label, False)


def _index_text(doc, position: int) -> str:
    return doc.getDocumentIndexes().getByIndex(position).getAnchor().getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_index_create_empty_reports_how_to_fill_uno(ctx, doc):
    """An empty index says how to fill it, and doing that fills it."""
    tctx = native_writer_tool_context(doc, ctx)
    doc.getText().setString("Plain body paragraph.")

    res_alpha = IndexesCreate().execute(tctx, kind="alphabetical", target="end", create_from_outline=True)
    assert res_alpha["status"] == "ok", res_alpha
    assert res_alpha.get("empty") is True, res_alpha
    assert "empty" in res_alpha["message"].lower()
    assert "index marks" in res_alpha["message"].lower()

    # After adding an alphabetical mark, a new alphabetical index is populated (not empty).
    mark_res = IndexesAddMark().execute(tctx, text="Plain", kind="alphabetical", target="search", old_content="Plain")
    assert mark_res["status"] == "ok", mark_res
    res_full = IndexesCreate().execute(tctx, kind="alphabetical", target="search", old_content="body", create_from_outline=True)
    assert res_full["status"] == "ok", res_full
    assert "empty" not in res_full, res_full


@native_test
@with_native_doc("writer", reuse=False)
def test_index_create_caption_and_object_indexes_collect_their_source_uno(ctx, doc):
    """Following the hint of an empty figure, table or object index fills it."""
    tctx = native_writer_tool_context(doc, ctx)
    doc.getText().setString("Plain body paragraph.")

    def add_sheet() -> None:
        sheet = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
        sheet.CLSID = "47BBB4CB-CE4C-4E80-A591-42D9AE74950F"
        sheet.setName("CostSheet")
        doc.getText().insertTextContent(doc.getText().getEnd(), sheet, False)

    for kind, hint, fill, entry in (
        ("table", "'Table' category", lambda: _append_caption(doc, "Table", "Costs"), "Table 1: Costs"),
        ("illustration", "'Figure' category", lambda: _append_caption(doc, "Figure", "Revenue"), "Figure 1: Revenue"),
        ("object", "embedded objects", add_sheet, "CostSheet"),
    ):
        res = IndexesCreate().execute(tctx, kind=kind, target="beginning", create_from_outline=True)
        assert res.get("empty") is True, res
        assert hint in res["message"], res
        fill()
        assert IndexesUpdateAll().execute(tctx)["status"] == "ok"
        assert entry in _index_text(doc, 0), _index_text(doc, 0)
        doc.getDocumentIndexes().getByIndex(0).dispose()


@native_test
@with_native_doc("writer", reuse=False)
def test_index_create_figures_collects_illustration_captions_uno(ctx, doc):
    """A document that captions its pictures as "Illustration" gets those in its figure index."""
    tctx = native_writer_tool_context(doc, ctx)
    doc.getText().setString("Plain body paragraph.")
    _append_caption(doc, "Illustration", "Revenue")

    res = IndexesCreate().execute(tctx, kind="illustration", target="beginning", create_from_outline=True)

    assert res["status"] == "ok", res
    assert "empty" not in res, res
    assert "Illustration 1: Revenue" in _index_text(doc, 0), _index_text(doc, 0)
