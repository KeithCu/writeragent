from unittest.mock import MagicMock, PropertyMock, patch
import pytest


from plugin.writer.specialized.indexes import (
    IndexesList,
    IndexesCreate,
    IndexesAddMark,
    IndexesDeleteTocEntry,
    IndexesInsertTocEntry,
    IndexesRefreshTocEntry,
    IndexesListCites,
    IndexesListTocEntries,
    _commit_toc_mutation,
    _compose_toc_line,
    _paragraph_element,
    canonicalize_bibliography_field_name,
    collect_bibliography_field_pairs,
    fields_sequence_to_dict,
    index_kind_from_uno,
    is_bibliography_text_field,
    resolve_bibliographic_type,
)
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum


def test_canonicalize_bibliography_field_name():
    assert canonicalize_bibliography_field_name("Identifier") == "Identifier"
    assert canonicalize_bibliography_field_name("IDENTIFIER") == "Identifier"
    assert canonicalize_bibliography_field_name("identifier") == "Identifier"
    # Live LO spelling (authfld.cxx), not English BibliographicType.
    assert canonicalize_bibliography_field_name("BibiliographicType") == "BibiliographicType"
    assert canonicalize_bibliography_field_name("BIBILIOGRAPHIC_TYPE") == "BibiliographicType"
    assert canonicalize_bibliography_field_name("BibliographicType") == "BibiliographicType"
    assert canonicalize_bibliography_field_name("bibliographic_type") == "BibiliographicType"
    assert canonicalize_bibliography_field_name("report_type") == "Report_Type"
    assert canonicalize_bibliography_field_name("REPORT_TYPE") == "Report_Type"
    assert canonicalize_bibliography_field_name("Report_type") == "Report_Type"
    assert canonicalize_bibliography_field_name("BOOK_TITLE") == "Booktitle"
    assert canonicalize_bibliography_field_name("book_title") == "Booktitle"
    assert canonicalize_bibliography_field_name("LOCAL_URL") == "LocalURL"
    assert canonicalize_bibliography_field_name("local_url") == "LocalURL"
    assert canonicalize_bibliography_field_name("CUSTOM1") == "Custom1"
    assert canonicalize_bibliography_field_name("JOURNAL") == "Journal"
    assert canonicalize_bibliography_field_name("HOW_PUBLISHED") == "Howpublished"
    assert canonicalize_bibliography_field_name("zotero_key") is None
    assert canonicalize_bibliography_field_name("citekey") is None


def test_resolve_bibliographic_type():
    assert resolve_bibliographic_type("book") == 1
    assert resolve_bibliographic_type(1) == 1
    assert resolve_bibliographic_type("article") == 0
    assert resolve_bibliographic_type(None) is None
    assert resolve_bibliographic_type("") is None


def test_collect_bibliography_field_pairs_defaults_identifier_from_text():
    pairs = dict(collect_bibliography_field_pairs({
        "text": "Smith2024",
        "author": "Smith, J.",
        "title": "Climate Notes",
        "year": 2024,
        "pages": "12-15",
        "bibliographic_type": "book",
        "zotero_key": "ABCD1234",
    }))
    assert pairs["Identifier"] == "Smith2024"
    assert pairs["Author"] == "Smith, J."
    assert pairs["Title"] == "Climate Notes"
    assert pairs["Year"] == "2024"
    assert pairs["Pages"] == "12-15"
    assert pairs["BibiliographicType"] == 1
    assert "zotero_key" not in pairs


def test_collect_bibliography_field_pairs_identifier_overrides_text():
    pairs = dict(collect_bibliography_field_pairs({
        "text": "ignored",
        "identifier": "Doe2025",
        "fields": {"ISBN": "978-0-00", "Unknown": "x"},
    }))
    assert pairs["Identifier"] == "Doe2025"
    assert pairs["ISBN"] == "978-0-00"
    assert "Unknown" not in pairs


def test_fields_sequence_to_dict_skips_empty():
    class PV:
        def __init__(self, name, value):
            self.Name = name
            self.Value = value

    mapped = fields_sequence_to_dict((
        PV("Identifier", "Smith2024"),
        PV("Author", ""),
        PV("Title", "Climate"),
        PV("BibiliographicType", 1),
    ))
    assert mapped == {"Identifier": "Smith2024", "Title": "Climate", "BibiliographicType": 1}


def test_index_kind_from_uno_prefers_service_name():
    idx = MagicMock()
    idx.getServiceName.return_value = "com.sun.star.text.Bibliography"
    idx.getImplementationName.return_value = "SwXDocumentIndex"
    assert index_kind_from_uno(idx) == "bibliography"


def test_index_kind_from_uno_impl_fallback():
    idx = MagicMock()
    idx.getServiceName.return_value = None
    idx.getImplementationName.return_value = "SwXContentIndex"
    assert index_kind_from_uno(idx) == "toc"

    alpha = MagicMock()
    alpha.getServiceName.return_value = None
    alpha.getImplementationName.return_value = "SwXDocumentIndex"
    assert index_kind_from_uno(alpha) == "alphabetical"


def test_is_bibliography_text_field():
    field = MagicMock()
    field.supportsService.side_effect = lambda name: name.endswith("textfield.Bibliography")
    assert is_bibliography_text_field(field)
    other = MagicMock()
    other.supportsService.return_value = False
    assert not is_bibliography_text_field(other)


def test_indexes_list():
    tool = IndexesList()
    ctx = MagicMock()
    doc = ctx.doc
    indexes_mock = MagicMock()
    doc.getDocumentIndexes.return_value = indexes_mock
    indexes_mock.getCount.return_value = 2

    idx1 = MagicMock()
    idx1.getName.return_value = "Index1"
    idx1.Title = "Title1"
    idx1.getServiceName.return_value = None
    idx1.getImplementationName.return_value = "SwXContentIndex"

    idx2 = MagicMock()
    idx2.getName.return_value = "Index2"
    idx2.Title = "Title2"
    idx2.getServiceName.return_value = None
    idx2.getImplementationName.return_value = "SwXDocumentIndex"

    indexes_mock.getByIndex.side_effect = [idx1, idx2]

    res = tool.execute(ctx)
    assert res["status"] == "ok"
    assert res["count"] == 2
    assert len(res["indexes"]) == 2
    assert res["indexes"][0]["name"] == "Index1"
    assert res["indexes"][0]["title"] == "Title1"
    assert res["indexes"][0]["type"] == "toc"
    assert res["indexes"][1]["name"] == "Index2"
    assert res["indexes"][1]["title"] == "Title2"
    assert res["indexes"][1]["type"] == "alphabetical"


def test_indexes_list_bibliography_via_service_name():
    tool = IndexesList()
    ctx = MagicMock()
    indexes_mock = MagicMock()
    ctx.doc.getDocumentIndexes.return_value = indexes_mock
    indexes_mock.getCount.return_value = 1
    idx = MagicMock()
    idx.getName.return_value = "Bibliography1"
    idx.Title = "References"
    idx.getServiceName.return_value = "com.sun.star.text.Bibliography"
    idx.getImplementationName.return_value = "SwXDocumentIndex"
    indexes_mock.getByIndex.return_value = idx

    res = tool.execute(ctx)
    assert res["indexes"][0]["type"] == "bibliography"


def test_indexes_list_survives_an_unreadable_title():
    tool = IndexesList()
    ctx = MagicMock()
    indexes_mock = MagicMock()
    ctx.doc.getDocumentIndexes.return_value = indexes_mock
    indexes_mock.getCount.return_value = 1
    idx = MagicMock()
    idx.getName.return_value = "Index1"
    type(idx).Title = PropertyMock(side_effect=RuntimeError("dead"))
    idx.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    indexes_mock.getByIndex.return_value = idx

    res = tool.execute(ctx)
    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["indexes"][0]["name"] == "Index1"
    assert res["indexes"][0]["title"] == ""
    assert res["indexes"][0]["type"] == "toc"


def test_indexes_create():
    tool = IndexesCreate()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getPropertyValue.return_value = False
    doc.getRedlines.return_value.getCount.return_value = 0
    doc.getRedlines.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    cursor_mock = MagicMock()
    cursor_mock.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    doc.getText().createTextCursor.return_value = cursor_mock

    index_mock = MagicMock()
    doc.createInstance.return_value = index_mock

    res = tool.execute(ctx, kind="toc", title="My TOC", create_from_outline=True, target="beginning")
    assert res["status"] == "ok"
    assert res["title"] == "My TOC"
    assert "tracked" not in res

    doc.createInstance.assert_called_with("com.sun.star.text.ContentIndex")
    assert index_mock.Title == "My TOC"
    assert index_mock.CreateFromOutline

    text_mock = cursor_mock.getText()
    text_mock.insertTextContent.assert_called_with(cursor_mock, index_mock, False)
    index_mock.update.assert_called()


def test_indexes_create_search_order_recording_vs_untracked():
    tool = IndexesCreate()
    for recording, expected in ((True, ["insert", "delete", "update"]), (False, ["delete", "insert", "update"])):
        ctx = MagicMock()
        doc = ctx.doc
        doc.getPropertyValue.return_value = recording
        doc.getRedlines.return_value.getCount.return_value = 0
        doc.getRedlines.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
        doc.createInstance.return_value = MagicMock()
        calls = []
        cursor = MagicMock()
        cursor.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
        cursor.setString.side_effect = lambda s: calls.append("delete")
        cursor.getText.return_value.insertTextContent.side_effect = lambda *a: calls.append("insert")
        doc.createInstance.return_value.update.side_effect = lambda: calls.append("update")
        with patch("plugin.writer.target_resolver.resolve_target_cursor", return_value=cursor):
            res = tool.execute(ctx, kind="toc", target="search", old_content="MATCH", create_from_outline=True)
        assert res["status"] == "ok"
        assert calls == expected
        if recording:
            assert res["tracked"] is False
            assert "warning" in res


def test_indexes_create_refuses_pending_tracked_change_without_modifying_text():
    tool = IndexesCreate()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getPropertyValue.return_value = True
    doc.createInstance.return_value = MagicMock()
    cursor = MagicMock()
    cursor.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    with patch("plugin.writer.target_resolver.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.specialized.indexes.tracked_change_before_point", return_value=True):
        res = tool.execute(ctx, kind="toc", target="search", old_content="MATCH", create_from_outline=True)
    assert res["status"] == "error"
    assert res["code"] == "INDEX_IN_TRACKED_CHANGE"
    assert "do not accept or reject" in res["message"].lower()
    assert "accept or reject that change first" not in res["message"].lower()
    cursor.setString.assert_not_called()
    cursor.getText.return_value.insertTextContent.assert_not_called()


def test_indexes_create_invalid_kind():
    tool = IndexesCreate()
    ok, message = tool.validate(kind="unknown")
    assert ok is False
    assert message is not None and "kind" in message

def test_indexes_add_mark_invalid_kind():
    tool = IndexesAddMark()
    ok, message = tool.validate(text="term", kind="unknown")
    assert ok is False
    assert message is not None and "kind" in message

def test_indexes_add_mark():
    tool = IndexesAddMark()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getPropertyValue.return_value = False
    cursor_mock = MagicMock()
    cursor_mock.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    doc.getText().createTextCursor.return_value = cursor_mock

    mark_mock = MagicMock()
    doc.createInstance.return_value = mark_mock

    res = tool.execute(ctx, text="Important Term", kind="alphabetical", primary_key="Terms", target="beginning")
    assert res["status"] == "ok"
    assert res["message"] == "Added 'alphabetical' index mark for 'Important Term'"

    doc.createInstance.assert_called_with("com.sun.star.text.DocumentIndexMark")
    mark_mock.setPropertyValue.assert_any_call("AlternativeText", "Important Term")
    mark_mock.setPropertyValue.assert_any_call("PrimaryKey", "Terms")
    mark_mock.setPropertyValue.assert_any_call("SecondaryKey", "")

    text_mock = cursor_mock.getText()
    text_mock.insertTextContent.assert_called_with(cursor_mock, mark_mock, False)


def test_indexes_add_mark_bibliography_sets_fields_before_insert():
    tool = IndexesAddMark()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getPropertyValue.return_value = False
    cursor_mock = MagicMock()
    cursor_mock.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    doc.getText().createTextCursor.return_value = cursor_mock
    field_mock = MagicMock()
    doc.createInstance.return_value = field_mock

    with patch("plugin.writer.specialized.indexes.set_bibliography_field_values") as set_fields:
        res = tool.execute(
            ctx,
            text="Smith2024",
            kind="bibliography",
            author="Smith, J.",
            title="Climate Notes",
            year="2024",
            target="beginning",
            primary_key="ignored-for-cites",
        )
    assert res["status"] == "ok"
    assert res["identifier"] == "Smith2024"
    assert res["kind"] == "bibliography"
    doc.createInstance.assert_called_with("com.sun.star.text.textfield.Bibliography")
    set_fields.assert_called_once()
    pairs = dict(set_fields.call_args[0][1])
    assert pairs["Identifier"] == "Smith2024"
    assert pairs["Author"] == "Smith, J."
    assert "PrimaryKey" not in pairs
    cursor_mock.getText().insertTextContent.assert_called_with(cursor_mock, field_mock, False)
    # Descriptor Fields must be applied before attach/insert.
    assert set_fields.call_args[0][0] is field_mock


def test_indexes_list_cites_filters_bibliography_fields():
    tool = IndexesListCites()
    ctx = MagicMock()
    fields_enum = MagicMock()
    page_field = MagicMock()
    page_field.supportsService.return_value = False
    cite_field = MagicMock()
    cite_field.supportsService.side_effect = lambda name: "Bibliography" in name

    class PV:
        def __init__(self, name, value):
            self.Name = name
            self.Value = value

    cite_field.getPropertyValue.return_value = (
        PV("Identifier", "Smith2024"),
        PV("Author", "Smith, J."),
        PV("Title", "Climate Notes"),
        PV("Year", "2024"),
        PV("BibiliographicType", 1),
    )
    cite_field.getPresentation.return_value = "[Smith2024]"
    fields_enum.hasMoreElements.side_effect = [True, True, False]
    fields_enum.nextElement.side_effect = [page_field, cite_field]
    ctx.doc.getTextFields.return_value.createEnumeration.return_value = fields_enum

    with patch("plugin.writer.search.describe_match_location", return_value="body"):
        res = tool.execute(ctx, include_links=False)
    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["fields_scanned"] == 2
    cite = res["cites"][0]
    assert cite["identifier"] == "Smith2024"
    assert cite["author"] == "Smith, J."
    assert cite["title"] == "Climate Notes"
    assert cite["year"] == "2024"
    assert cite["bibliographic_type"] == 1
    assert cite["location"] == "body"
    assert cite["presentation"] == "[Smith2024]"


def test_list_cites_fields_read_disposal_is_document_disposed():
    tool = IndexesListCites()
    ctx = MagicMock()
    fields_enum = MagicMock()
    cite_field = MagicMock()
    cite_field.supportsService.side_effect = lambda name: "Bibliography" in name
    cite_field.getPropertyValue.side_effect = DisposedException("gone")

    fields_enum.hasMoreElements.side_effect = [True, False]
    fields_enum.nextElement.side_effect = [cite_field]
    ctx.doc.getTextFields.return_value.createEnumeration.return_value = fields_enum

    res = tool.execute_safe(ctx, include_links=False)
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_list_cites_plain_runtime_error_still_degrades():
    tool = IndexesListCites()
    ctx = MagicMock()
    fields_enum = MagicMock()
    cite_field = MagicMock()
    cite_field.supportsService.side_effect = lambda name: "Bibliography" in name
    cite_field.getPropertyValue.side_effect = RuntimeError("transient failure")
    cite_field.getPresentation.return_value = ""

    fields_enum.hasMoreElements.side_effect = [True, False]
    fields_enum.nextElement.side_effect = [cite_field]
    ctx.doc.getTextFields.return_value.createEnumeration.return_value = fields_enum

    with patch("plugin.writer.search.describe_match_location", return_value="unknown"):
        res = tool.execute(ctx, include_links=False)
    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["cites"][0]["fields"] == {}


def test_compose_toc_line_copies_sibling_page_digits():
    line, page, copied = _compose_toc_line("Gamma title", None, "Alpha title\t1")
    assert line == "Gamma title\t1"
    assert page == "1"
    assert copied is True
    line, page, copied = _compose_toc_line("Gamma title", "4", "Alpha title\t1")
    assert line == "Gamma title\t4"
    assert page == "4"
    assert copied is False
    line, page, copied = _compose_toc_line("Gamma title\t9", None, "Alpha title\t1")
    assert line == "Gamma title\t9"
    assert page == "9"
    assert copied is False


class _TocPara:
    def __init__(self, style, text):
        self.style = style
        self.text = text

    def getString(self):
        return self.text

    def getPropertyValue(self, name):
        if name == "ParaStyleName":
            return self.style
        if name == "ParaTabStops":
            return ()
        raise KeyError(name)


def _one_toc_context():
    ctx = MagicMock()
    doc = ctx.doc
    idx = MagicMock()
    idx.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    indexes = MagicMock()
    indexes.getCount.return_value = 1
    indexes.getByIndex.return_value = idx
    doc.getDocumentIndexes.return_value = indexes
    idx.getPropertyValue.side_effect = lambda name: name == "IsProtected"
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    entered = {"depth": 0}

    # While a group is open the stack's top entry is the outermost group; nested groups merge into it.
    def enter(title):
        if entered["depth"] == 0:
            entered["title"] = title
        entered["depth"] += 1

    def leave():
        entered["depth"] -= 1

    mgr.enterUndoContext.side_effect = enter
    mgr.leaveUndoContext.side_effect = leave
    mgr.getAllUndoActionTitles.side_effect = lambda: (entered.get("title"),)
    doc.getUndoManager.return_value = mgr
    return ctx, doc, idx, mgr


def test_delete_toc_entry_rejects_markup_and_missing_toc():
    tool = IndexesDeleteTocEntry()
    ctx, _doc, idx, mgr = _one_toc_context()
    markup = tool.execute(ctx, old_content="<b>Alpha</b>")
    assert markup["status"] == "error"
    assert markup["code"] == "INVALID_PARAM"
    idx.update.assert_not_called()
    mgr.enterUndoContext.assert_not_called()

    empty = MagicMock()
    empty.doc.getDocumentIndexes.return_value.getCount.return_value = 0
    missing = tool.execute(empty, old_content="Alpha")
    assert missing["status"] == "error"
    assert "table of contents" in missing["message"]


def test_delete_toc_entry_bad_occurrence_and_dry_run():
    tool = IndexesDeleteTocEntry()
    ctx, _doc, idx, mgr = _one_toc_context()
    para = _TocPara("Contents 1", "Alpha title\t1")
    with patch("plugin.writer.specialized.indexes.toc_match", return_value=(None, "occurrence is past the last table-of-contents match.")):
        bad = tool.execute(ctx, old_content="Alpha", occurrence=3)
    assert bad["status"] == "error"
    assert bad["code"] == "NOT_FOUND"
    assert "occurrence" in bad["message"]
    idx.update.assert_not_called()

    with patch("plugin.writer.specialized.indexes.toc_match", return_value=(para, None)), \
         patch("plugin.writer.specialized.indexes._paragraph_element", return_value=para):
        preview = tool.execute(ctx, old_content="Alpha title", dry_run=True)
    assert preview["status"] == "ok"
    assert preview["dry_run"] is True
    assert preview["text"] == "Alpha title\t1"
    assert preview["text_after"] == ""
    mgr.enterUndoContext.assert_not_called()
    idx.update.assert_not_called()


def test_delete_toc_entry_rolls_back_when_protection_restore_fails():
    tool = IndexesDeleteTocEntry()
    ctx, doc, idx, mgr = _one_toc_context()

    def set_prop(name, value):
        if name == "IsProtected" and value is True:
            raise RuntimeError("restore failed")

    idx.setPropertyValue.side_effect = set_prop
    para = _TocPara("Contents 1", "Alpha title\t1")
    anchor = MagicMock()
    text = MagicMock()
    anchor.getText.return_value = text
    idx.getAnchor.return_value = anchor
    with patch("plugin.writer.specialized.indexes.toc_match", return_value=(para, None)), \
         patch("plugin.writer.specialized.indexes._paragraph_element", return_value=para), \
         patch("plugin.writer.specialized.indexes._remove_paragraph") as remove:
        res = tool.execute(ctx, old_content="Alpha title")
    assert res["status"] == "error"
    assert "protection" in res["message"]
    remove.assert_called_once()
    mgr.undo.assert_called_once()
    idx.update.assert_not_called()
    doc.getUndoManager.assert_called()


def test_delete_toc_entry_undo_unavailable_does_not_unprotect():
    tool = IndexesDeleteTocEntry()
    ctx, _doc, idx, mgr = _one_toc_context()
    mgr.isLocked.return_value = True
    para = _TocPara("Contents 1", "Alpha title\t1")
    with patch("plugin.writer.specialized.indexes.toc_match", return_value=(para, None)), \
         patch("plugin.writer.specialized.indexes._paragraph_element", return_value=para):
        res = tool.execute(ctx, old_content="Alpha title")
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    idx.setPropertyValue.assert_not_called()
    idx.update.assert_not_called()


def test_insert_toc_entry_param_errors_and_dry_run():
    tool = IndexesInsertTocEntry()
    ctx, doc, idx, mgr = _one_toc_context()
    styles = MagicMock()
    styles.hasByName.return_value = True
    doc.getStyleFamilies.return_value.getByName.return_value = styles
    sibling = _TocPara("Contents 1", "Alpha title\t1")
    markup = tool.execute(ctx, content="<b>Gamma</b>", position="end")
    assert markup["code"] == "INVALID_PARAM"
    both = tool.execute(ctx, content="Gamma\t2", page="3", position="end")
    assert both["status"] == "error"
    assert "not both" in both["message"]
    needs_anchor = tool.execute(ctx, content="Gamma", position="before")
    assert needs_anchor["code"] == "INVALID_PARAM"
    bad_url = tool.execute(ctx, content="Gamma", hyperlink_url="#__RefHeading___Toc1", position="end")
    assert bad_url["code"] == "INVALID_PARAM"
    assert "outline" in bad_url["message"]
    locator = tool.execute(ctx, content="Annex", hyperlink_url="table:Taula69", position="end")
    assert locator["code"] == "INVALID_PARAM"
    assert "table" in locator["message"]
    bad_level = tool.execute(ctx, content="Gamma", level=0, position="end")
    assert bad_level["code"] == "INVALID_PARAM"
    idx.update.assert_not_called()

    with patch("plugin.writer.specialized.indexes._paragraphs_in_anchor", return_value=[sibling]):
        preview = tool.execute(ctx, content="Gamma title", dry_run=True, position="end")
    assert preview["status"] == "ok"
    assert preview["dry_run"] is True
    assert preview["text_after"] == "Gamma title\t1"
    assert preview["page_from_sibling"] is True
    assert preview["position"] == "end"
    assert preview["para_style"] == "Contents 1"
    mgr.enterUndoContext.assert_not_called()

    with patch("plugin.writer.specialized.indexes._paragraphs_in_anchor", return_value=[sibling]):
        leveled = tool.execute(
            ctx, content="Gamma title", page="4", level=2, dry_run=True,
            hyperlink_url="#1.Gamma title|outline", position="end")
        table_link = tool.execute(
            ctx, content="Annex cover", page="9", dry_run=True,
            hyperlink_url="#Taula69|table", position="end")
    assert leveled["status"] == "ok", leveled
    assert leveled["text_after"] == "Gamma title\t4"
    assert leveled["page_from_sibling"] is False
    assert leveled["para_style"] == "Contents 2"
    assert leveled["hyperlink_url"] == "#1.Gamma title|outline"
    assert table_link["status"] == "ok", table_link
    assert table_link["hyperlink_url"] == "#Taula69|table"
    assert table_link["text_after"] == "Annex cover\t9"
    assert table_link["page_from_sibling"] is False
    idx.update.assert_not_called()


class _Point:
    def __init__(self, para):
        self.para = para


class _LinkPortion:
    def __init__(self, url):
        self.url = url

    def getPropertyValue(self, name):
        if name == "HyperLinkURL":
            return self.url
        return ""


class _IndexPara:
    """One paragraph the TOC walk can contain or leave outside the anchor."""

    def __init__(self, text, style, urls, inside):
        self.text = text
        self.style = style
        self.urls = list(urls)
        self.inside = inside
        self._start = _Point(self)
        self._end = _Point(self)

    def getString(self):
        return self.text

    def getStart(self):
        return self._start

    def getEnd(self):
        return self._end

    def getPropertyValue(self, name):
        if name == "ParaStyleName":
            return self.style
        raise KeyError(name)

    def createEnumeration(self):
        return FakeUnoEnum(_LinkPortion(url) for url in self.urls)


class _IndexText:
    def __init__(self, rows):
        self.rows = rows

    def createEnumeration(self):
        return FakeUnoEnum(self.rows)

    def compareRegionStarts(self, _outer_start, inner_start):
        return 0 if inner_start.para.inside else -1

    def compareRegionEnds(self, inner_end, _outer_end):
        return 0 if inner_end.para.inside else -1


def test_paragraph_element_enumerates_hit_not_text():
    text = _IndexText([])
    text.createEnumeration = MagicMock(side_effect=AssertionError("getText().createEnumeration"))

    inside_para = _IndexPara("Heading", "Contents 1", [], True)
    hit_inside = MagicMock()
    hit_inside.createEnumeration.return_value = FakeUnoEnum([inside_para])
    hit_inside.getText.return_value = text
    hit_inside.getStart.return_value = inside_para.getStart()
    hit_inside.getEnd.return_value = inside_para.getEnd()
    assert _paragraph_element(hit_inside) is inside_para

    outside_para = _IndexPara("Outside", "Contents 1", [], False)
    hit_outside = MagicMock()
    hit_outside.createEnumeration.return_value = FakeUnoEnum([outside_para])
    hit_outside.getText.return_value = text
    hit_outside.getStart.return_value = outside_para.getStart()
    hit_outside.getEnd.return_value = outside_para.getEnd()
    assert _paragraph_element(hit_outside) is None


class _IndexAnchor:
    def __init__(self, text):
        self._text = text
        self._start = _Point(None)
        self._end = _Point(None)

    def getText(self):
        return self._text

    def getStart(self):
        return self._start

    def getEnd(self):
        return self._end


def _attach_index_rows(ctx, idx, rows):
    text = _IndexText(rows)
    idx.getAnchor.return_value = _IndexAnchor(text)
    ctx.doc.storeToURL.side_effect = AssertionError("XHTML storeToURL")
    return ctx


def test_list_toc_entries_reads_rows_not_the_full_export():
    """A long linked TOC is listed from index paragraphs, not the XHTML export.

    Row inspection must not call get_content (XHTML Writer filter export);
    a linked TOC is a bad input for that filter. This listing must not export or
    call update().
    """
    tool = IndexesListTocEntries()
    ctx, _doc, idx, _mgr = _one_toc_context()
    rows = [_IndexPara("Contents", "Contents Heading", [], True)]
    count = 800
    for i in range(count):
        level = 3 if i % 5 == 0 else 1
        rows.append(_IndexPara(
            "Section %d\t%d" % (i, i + 1),
            "Contents %d" % level,
            ["#%d.Section %d|outline" % (level, i)],
            True,
        ))
    rows.append(_IndexPara("Body only heading", "Heading 1", ["#body|outline"], False))
    rows.append(_IndexPara(
        "Bookmark row\t9", "Contents 2", ["#__RefHeading___Toc999"], True))
    rows.append(_IndexPara(
        "Linked both\t2",
        "Contents 1",
        ["https://example.invalid/toc", "#1.Linked both|outline"],
        True,
    ))
    _attach_index_rows(ctx, idx, rows)
    idx.update.side_effect = AssertionError("ContentIndex.update")

    with patch("plugin.writer.html_export._export_xhtml", side_effect=AssertionError("xhtml export")) as export_xhtml, \
         patch("plugin.writer.html_export.document_to_content", side_effect=AssertionError("full export")) as export_doc, \
         patch("plugin.writer.get_document_content.GetDocumentContent.execute", side_effect=AssertionError("get_content")) as export_tool:
        listed = tool.execute(ctx, include_links=True)

    assert listed["status"] == "ok", listed
    assert listed["index"] == 0
    assert listed["count"] == count + 2
    assert export_xhtml.call_count == 0
    assert export_doc.call_count == 0
    assert export_tool.call_count == 0
    ctx.doc.storeToURL.assert_not_called()
    first = listed["entries"][0]
    assert first == {
        "text": "Section 0\t1",
        "level": 3,
        "hyperlink_url": "#3.Section 0|outline",
    }
    plain = listed["entries"][1]
    assert plain["text"] == "Section 1\t2"
    assert plain["level"] == 1
    assert plain["hyperlink_url"] == "#1.Section 1|outline"
    texts = [row["text"] for row in listed["entries"]]
    assert "Contents" not in texts
    assert "Body only heading" not in texts
    bookmark = listed["entries"][-2]
    assert bookmark["text"] == "Bookmark row\t9"
    assert bookmark["level"] == 2
    assert bookmark["hyperlink_url"] == "#__RefHeading___Toc999"
    both = listed["entries"][-1]
    assert both["text"] == "Linked both\t2"
    assert both["hyperlink_url"] == "#1.Linked both|outline"
    assert "https://example.invalid/toc" not in both["hyperlink_url"]


def test_list_toc_entries_default_omits_links():
    from types import SimpleNamespace
    from plugin.framework.tool import prepare_tool_call

    tool = IndexesListTocEntries()
    ctx, _doc, idx, _mgr = _one_toc_context()
    rows = [
        _IndexPara("Alpha\t1", "Contents 1", ["#1.Alpha|outline"], True),
        _IndexPara("Beta\t2", "Contents 2", ["#2.Beta|outline"], True),
    ]
    _attach_index_rows(ctx, idx, rows)

    prep = prepare_tool_call(tool, SimpleNamespace(doc_type="writer", caller="test"), "index_list_toc_entries", {})
    assert prep.error is None

    with patch(
        "plugin.writer.specialized.indexes._paragraph_hyperlink",
        side_effect=AssertionError("should not inspect hyperlink"),
    ):
        res = tool.execute(ctx, **prep.kwargs)
    assert res["status"] == "ok"
    assert res["entries"] == [
        {"text": "Alpha\t1", "level": 1},
        {"text": "Beta\t2", "level": 2},
    ]

    res_with_links = tool.execute(ctx, include_links=True)
    assert res_with_links["status"] == "ok"
    assert res_with_links["entries"] == [
        {"text": "Alpha\t1", "level": 1, "hyperlink_url": "#1.Alpha|outline"},
        {"text": "Beta\t2", "level": 2, "hyperlink_url": "#2.Beta|outline"},
    ]


def test_list_toc_entries_rejects_a_missing_or_non_toc_index():
    tool = IndexesListTocEntries()
    empty = MagicMock()
    empty.doc.getDocumentIndexes.return_value.getCount.return_value = 0
    missing = tool.execute(empty, include_links=False)
    assert missing["status"] == "error"
    assert missing["code"] == "INVALID_PARAM"
    assert "table of contents" in missing["message"]

    ctx = MagicMock()
    indexes = MagicMock()
    indexes.getCount.return_value = 2
    toc_a = MagicMock()
    toc_a.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    toc_b = MagicMock()
    toc_b.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    indexes.getByIndex.side_effect = lambda i: (toc_a, toc_b)[i]
    ctx.doc.getDocumentIndexes.return_value = indexes

    needs_index = tool.execute(ctx, include_links=False)
    assert needs_index["status"] == "error"
    assert "exactly one table of contents" in needs_index["message"]
    toc_a.update.assert_not_called()
    toc_b.update.assert_not_called()

    out_of_range = tool.execute(ctx, index=5, include_links=False)
    assert out_of_range["status"] == "error"
    assert "Invalid index 5. The document has 2 document index(s)." in out_of_range["message"]

    alphabetical = MagicMock()
    alphabetical.getServiceName.return_value = "com.sun.star.text.DocumentIndex"
    toc = MagicMock()
    toc.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    toc.getAnchor.side_effect = RuntimeError("disposed anchor")
    indexes.getByIndex.side_effect = lambda i: (alphabetical, toc)[i]

    not_toc = tool.execute(ctx, index=0, include_links=False)
    assert not_toc["status"] == "error"
    assert "not a table of contents" in not_toc["message"]
    alphabetical.update.assert_not_called()

    unreadable = tool.execute_safe(ctx, index=1)
    assert unreadable["status"] == "error"
    assert unreadable["code"] == "TOOL_EXECUTION_ERROR"
    toc.update.assert_not_called()

def test_resolve_bibliographic_type_numeric_range():
    assert resolve_bibliographic_type(17) == 17
    assert resolve_bibliographic_type("21") == 21
    assert resolve_bibliographic_type(0) == 0
    assert resolve_bibliographic_type(21) == 21
    assert resolve_bibliographic_type("-1") is None
    assert resolve_bibliographic_type("22") is None
    assert resolve_bibliographic_type(-1) is None
    assert resolve_bibliographic_type(22) is None
    assert resolve_bibliographic_type(99) is None
    assert resolve_bibliographic_type(True) is None
    assert resolve_bibliographic_type("custom5") == 21
    omitted = dict(collect_bibliography_field_pairs({
        "bibliographic_type": 99,
        "fields": {"BibiliographicType": -1},
    }))
    assert "BibiliographicType" not in omitted
    stored = dict(collect_bibliography_field_pairs({"bibliographic_type": 21}))
    assert stored["BibiliographicType"] == 21

def test_indexes_refresh_toc_entry_collapses_newlines():
    tool = IndexesRefreshTocEntry()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getDocumentIndexes.return_value.getCount.return_value = 1
    idx = MagicMock()
    idx.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    doc.getDocumentIndexes.return_value.getByIndex.return_value = idx

    with patch("plugin.writer.specialized.indexes.toc_match", return_value=(MagicMock(), None)), \
         patch("plugin.writer.specialized.indexes.IndexesRefreshTocEntry._preview", return_value={"status": "ok"}) as mock_preview:
        res = tool.execute(ctx, old_content="term", content="with\nnewlines\r", hyperlink_url="http://\nurl\r", dry_run=True)
        assert res["status"] == "ok"
        _, passed_content, passed_override = mock_preview.call_args.args
        assert "\n" not in passed_content and "\r" not in passed_content
        assert "\n" not in passed_override and "\r" not in passed_override
        assert passed_override == "http://url"


def test_insert_toc_entry_collapses_newlines():
    tool = IndexesInsertTocEntry()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getDocumentIndexes.return_value.getCount.return_value = 1
    idx = MagicMock()
    idx.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    doc.getDocumentIndexes.return_value.getByIndex.return_value = idx

    sibling = MagicMock()
    sibling.getString.return_value = "Title\t3"
    with patch("plugin.writer.specialized.indexes._paragraphs_in_anchor", return_value=[sibling]):
        res = tool.execute(ctx, content="new\nline\r", page="1\n2\r", hyperlink_url="#target\n|outline", dry_run=True, position="end")
        assert res["status"] == "ok"
        assert res.get("text_after") == "new line\t1 2"
        assert res.get("hyperlink_url") == "#target|outline"


def test_insert_toc_entry_accepts_dollar_math_title():
    """TOC entry tools accept plain text containing single-dollar math ($n$)."""
    tool = IndexesInsertTocEntry()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getDocumentIndexes.return_value.getCount.return_value = 1
    idx = MagicMock()
    idx.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    doc.getDocumentIndexes.return_value.getByIndex.return_value = idx

    sibling = MagicMock()
    sibling.getString.return_value = "Title\t3"
    with patch("plugin.writer.specialized.indexes._paragraphs_in_anchor", return_value=[sibling]):
        res = tool.execute(ctx, content="The $n$-body problem", dry_run=True, position="end")
        assert res["status"] == "ok"


def test_insert_toc_entry_position_is_schema_enum():
    tool = IndexesInsertTocEntry()
    ok, message = tool.validate(content="Gamma", position="sideways")
    assert ok is False
    assert message is not None and "position" in message


def test_is_bibliography_text_field_does_not_swallow():
    field = MagicMock()
    field.supportsService.side_effect = RuntimeError("dead")
    with pytest.raises(RuntimeError):
        is_bibliography_text_field(field)


def test_index_kind_from_uno_disposal_propagates_other_errors_fall_through():
    from plugin.framework.errors import DocumentDisposedError

    idx = MagicMock()
    idx.getServiceName.side_effect = RuntimeError("no service")
    idx.getImplementationName.return_value = "SwXContentIndex"
    assert index_kind_from_uno(idx) == "toc"

    dead = MagicMock()
    dead.getServiceName.side_effect = DisposedException("gone")
    with pytest.raises((DisposedException, DocumentDisposedError)):
        index_kind_from_uno(dead)


def test_delete_toc_rollback_failure_keeps_the_cause():
    tool = IndexesDeleteTocEntry()
    ctx, _doc, idx, mgr = _one_toc_context()

    def set_prop(name, value):
        if name == "IsProtected" and value is True:
            raise RuntimeError("restore failed")

    idx.setPropertyValue.side_effect = set_prop
    mgr.undo.side_effect = RuntimeError("undo broke")
    para = _TocPara("Contents 1", "Alpha title\t1")
    anchor = MagicMock()
    anchor.getText.return_value = MagicMock()
    idx.getAnchor.return_value = anchor
    with patch("plugin.writer.specialized.indexes.toc_match", return_value=(para, None)), \
         patch("plugin.writer.specialized.indexes._paragraph_element", return_value=para), \
         patch("plugin.writer.specialized.indexes._remove_paragraph"):
        res = tool.execute(ctx, old_content="Alpha title")
    assert res["status"] == "error"
    assert res["code"] == "ROLLBACK_FAILED"
    assert "undo broke" in res["message"]
    assert "protection" in res["message"]


def test_delete_toc_disposal_is_document_disposed():
    tool = IndexesDeleteTocEntry()
    ctx, _doc, idx, mgr = _one_toc_context()
    para = _TocPara("Contents 1", "Alpha title\t1")
    anchor = MagicMock()
    anchor.getText.return_value = MagicMock()
    idx.getAnchor.return_value = anchor
    with patch("plugin.writer.specialized.indexes.toc_match", return_value=(para, None)), \
         patch("plugin.writer.specialized.indexes._paragraph_element", return_value=para), \
         patch("plugin.writer.specialized.indexes._remove_paragraph", side_effect=DisposedException("gone")):
        res = tool.execute_safe(ctx, old_content="Alpha title")
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"
    mgr.undo.assert_called_once()


def test_list_toc_entries_enumeration_failure_is_not_empty():
    tool = IndexesListTocEntries()
    ctx, _doc, idx, _mgr = _one_toc_context()
    anchor = MagicMock()
    anchor.getText.return_value.createEnumeration.side_effect = DisposedException("gone")
    idx.getAnchor.return_value = anchor
    res = tool.execute_safe(ctx, include_links=False)
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_list_toc_entries_has_more_elements_disposal_is_document_disposed():
    tool = IndexesListTocEntries()
    ctx, _doc, idx, _mgr = _one_toc_context()
    anchor = MagicMock()
    enum = MagicMock()
    enum.hasMoreElements.side_effect = DisposedException("gone")
    anchor.getText.return_value.createEnumeration.return_value = enum
    idx.getAnchor.return_value = anchor
    res = tool.execute_safe(ctx, include_links=False)
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_list_toc_entries_containment_disposal_is_document_disposed():
    class _DisposedIndexText:
        def __init__(self, rows):
            self.rows = rows

        def createEnumeration(self):
            return FakeUnoEnum(self.rows)

        def compareRegionStarts(self, _outer_start, _inner_start):
            raise DisposedException("gone")

        def compareRegionEnds(self, _inner_end, _outer_end):
            return 0

    tool = IndexesListTocEntries()
    ctx, _doc, idx, _mgr = _one_toc_context()
    para = _IndexPara("Alpha", "Contents 1", (), True)
    text = _DisposedIndexText([para])
    anchor = MagicMock()
    anchor.getText.return_value = text
    idx.getAnchor.return_value = anchor
    res = tool.execute_safe(ctx, include_links=False)
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_toc_entry_tools_reject_non_integer_occurrence_index_and_level():
    ctx, _doc, idx, _mgr = _one_toc_context()
    anchor = MagicMock()
    idx.getAnchor.return_value = anchor

    for tool, kwargs in (
        (IndexesDeleteTocEntry(), {"old_content": "Alpha", "occurrence": "bad"}),
        (IndexesDeleteTocEntry(), {"old_content": "Alpha", "occurrence": True}),
        (IndexesDeleteTocEntry(), {"old_content": "Alpha", "index": "0"}),
        (IndexesRefreshTocEntry(), {"old_content": "Alpha", "content": "Beta", "occurrence": "bad"}),
        (IndexesRefreshTocEntry(), {"old_content": "Alpha", "content": "Beta", "occurrence": True}),
        (IndexesRefreshTocEntry(), {"old_content": "Alpha", "content": "Beta", "index": "0"}),
        (IndexesInsertTocEntry(), {"content": "Beta", "position": "before", "old_content": "Alpha", "occurrence": "bad"}),
        (IndexesInsertTocEntry(), {"content": "Beta", "position": "before", "old_content": "Alpha", "occurrence": True}),
        (IndexesInsertTocEntry(), {"content": "Beta", "index": "0", "position": "end"}),
    ):
        res = tool.execute(ctx, **kwargs)
        assert res["status"] == "error"
        assert res["code"] == "INVALID_PARAM"

    from plugin.framework.tool import prepare_tool_call

    ins_tool = IndexesInsertTocEntry()
    for level in ("one", True):
        prep = prepare_tool_call(ins_tool, ctx, "index_insert_toc_entry", {"content": "Beta", "level": level})
        assert prep.error is not None
        assert prep.error["code"] == "VALIDATION_ERROR"


def test_paragraphs_in_anchor_stops_at_the_anchor_end():
    from plugin.writer.specialized.indexes import _paragraphs_in_anchor

    p1 = _IndexPara("Entry 1", "Contents 1", (), True)
    p2 = _IndexPara("Entry 2", "Contents 1", (), True)
    p_past = _IndexPara("Entry 3", "Contents 1", (), False)

    class _SentinelPara:
        def getString(self):
            raise AssertionError("Enumeration did not stop at anchor end")

        def getStart(self):
            return _Point(self)

        def getEnd(self):
            return _Point(self)

    p_sentinel = _SentinelPara()
    anchor_end = _Point(None)

    class _EndBoundText:
        def __init__(self, rows):
            self.rows = rows

        def createEnumeration(self):
            return FakeUnoEnum(self.rows)

        def compareRegionStarts(self, start1, start2):
            # UNO: 1 when start1 is before start2, -1 when after.
            if start2 is anchor_end:
                return -1 if start1.para is p_past else 1
            return 0 if getattr(start2.para, "inside", False) else -1

        def compareRegionEnds(self, inner_end, _outer_end):
            return 0 if getattr(inner_end.para, "inside", False) else -1

    text = _EndBoundText([p1, p2, p_past, p_sentinel])
    anchor = MagicMock()
    anchor.getText.return_value = text
    anchor.getStart.return_value = _Point(None)
    anchor.getEnd.return_value = anchor_end

    rows = _paragraphs_in_anchor(anchor)
    assert rows == [p1, p2]


class _OffsetPoint:
    def __init__(self, offset):
        self.offset = offset


class _OffsetText:
    """compareRegion* with real UNO signs: 1 when the first is before, -1 when after."""

    def __init__(self, rows):
        self.rows = rows

    def createEnumeration(self):
        return FakeUnoEnum(self.rows)

    @staticmethod
    def _cmp(left, right):
        return (left.offset < right.offset) - (left.offset > right.offset)

    def compareRegionStarts(self, left, right):
        return self._cmp(left, right)

    def compareRegionEnds(self, left, right):
        return self._cmp(left, right)


def test_list_toc_entries_skips_a_paragraph_before_the_toc():
    """A paragraph above the TOC must not end the walk (discussion #2259).

    A positive compareRegionStarts(para, anchor end) only means the paragraph
    starts before the anchor end; the walk must keep going.
    """
    rows = []
    for offset, (label, style) in enumerate((
        ("Intro", "Text Body"),
        ("Alpha\t1", "Contents 1"),
        ("Beta\t2", "Contents 2"),
        ("After", "Text Body"),
    )):
        para = _IndexPara(label, style, (), False)
        para._start = _OffsetPoint(offset * 10)
        para._end = _OffsetPoint(offset * 10 + 5)
        rows.append(para)
    anchor = MagicMock()
    anchor.getText.return_value = _OffsetText(rows)
    anchor.getStart.return_value = rows[1].getStart()
    anchor.getEnd.return_value = rows[2].getEnd()
    ctx, _doc, idx, _mgr = _one_toc_context()
    idx.getAnchor.return_value = anchor

    listed = IndexesListTocEntries().execute(ctx, include_links=False)

    assert listed["status"] == "ok", listed
    assert listed["count"] == 2
    assert [row["text"] for row in listed["entries"]] == ["Alpha\t1", "Beta\t2"]
    assert [row["level"] for row in listed["entries"]] == [1, 2]


def test_indexes_add_mark_text_failure_does_not_insert():
    tool = IndexesAddMark()
    ctx = MagicMock()
    cursor = MagicMock()
    cursor.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    ctx.doc.getText.return_value.createTextCursor.return_value = cursor
    mark = MagicMock()
    mark.setPropertyValue.side_effect = RuntimeError("no AlternativeText")
    ctx.doc.createInstance.return_value = mark
    res = tool.execute_safe(ctx, text="Term", kind="alphabetical", target="beginning")
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    cursor.getText.return_value.insertTextContent.assert_not_called()


def _search_create_undo(locked=False, insert_error=None, undo_error=None):
    tool = IndexesCreate()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getPropertyValue.return_value = False
    doc.getRedlines.return_value.getCount.return_value = 0
    doc.getRedlines.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    cursor = MagicMock()
    cursor.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    index = MagicMock()
    doc.createInstance.return_value = index
    mgr = MagicMock()
    mgr.isLocked.return_value = locked
    entered = {}

    def enter(title):
        # While a group is open the stack's top entry is that outermost group; nested groups merge into it.
        entered.setdefault("title", title)

    mgr.enterUndoContext.side_effect = enter
    mgr.getAllUndoActionTitles.side_effect = lambda: (entered.get("title"),)
    if undo_error is not None:
        mgr.undo.side_effect = undo_error
    doc.getUndoManager.return_value = mgr
    if insert_error is not None:
        cursor.getText.return_value.insertTextContent.side_effect = insert_error
    return tool, ctx, cursor, mgr


def test_indexes_create_search_rolls_back_failed_insert():
    tool, ctx, cursor, mgr = _search_create_undo(insert_error=RuntimeError("insert failed"))
    with patch("plugin.writer.target_resolver.resolve_target_cursor", return_value=cursor):
        res = tool.execute(ctx, kind="toc", target="search", old_content="placeholder", create_from_outline=True)
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert "rolled back" in res["message"]
    assert "insert failed" in res["message"]
    cursor.setString.assert_called_once_with("")
    mgr.undo.assert_called_once()


def test_indexes_create_search_locked_undo_does_not_delete():
    tool, ctx, cursor, mgr = _search_create_undo(locked=True)
    with patch("plugin.writer.target_resolver.resolve_target_cursor", return_value=cursor):
        res = tool.execute(ctx, kind="toc", target="search", old_content="placeholder", create_from_outline=True)
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    cursor.setString.assert_not_called()
    mgr.enterUndoContext.assert_not_called()


def test_indexes_create_search_rollback_failure_keeps_the_cause():
    tool, ctx, cursor, _mgr = _search_create_undo(
        insert_error=RuntimeError("insert failed"),
        undo_error=RuntimeError("undo broke"),
    )
    with patch("plugin.writer.target_resolver.resolve_target_cursor", return_value=cursor):
        res = tool.execute(ctx, kind="toc", target="search", old_content="placeholder", create_from_outline=True)
    assert res["status"] == "error"
    assert res["code"] == "ROLLBACK_FAILED"
    assert "undo broke" in res["message"]
    assert "insert failed" in res["message"]


def _direct_session(_doc, _ctx, run):
    """run_in_review_session with review Off and no recording: the edit runs as is."""
    session = MagicMock()
    session.record_mutation.side_effect = lambda fn: fn()
    return run(session), False


@patch("plugin.writer.edit_review.run_in_review_session", side_effect=_direct_session)
def test_commit_toc_mutation_mutate_exception_propagates_even_if_restore_protect_fails(_run_session):
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr

    idx = MagicMock()
    idx.getPropertyValue.return_value = True

    def bad_mutate():
        raise RuntimeError("mutation crash")

    def set_pv(prop, val):
        if prop == "IsProtected" and val is True:
            raise RuntimeError("restore protect crash")

    idx.setPropertyValue.side_effect = set_pv

    res = _commit_toc_mutation(
        doc,
        MagicMock(),
        idx,
        bad_mutate,
        {},
        False,
        failure_message="Edit failed: %s",
        failure_code="CUSTOM_MUTATE_FAIL",
    )
    assert res is not None
    assert res["status"] == "error"
    assert res["code"] == "CUSTOM_MUTATE_FAIL"
    assert "mutation crash" in res["message"]


@patch("plugin.writer.edit_review.run_in_review_session", side_effect=_direct_session)
def test_commit_toc_mutation_restore_protect_failure_returns_error(_run_session):
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr

    idx = MagicMock()
    idx.getPropertyValue.return_value = True

    def good_mutate():
        return None

    def set_pv(prop, val):
        if prop == "IsProtected" and val is True:
            raise RuntimeError("restore protect crash")

    idx.setPropertyValue.side_effect = set_pv

    res = _commit_toc_mutation(
        doc,
        MagicMock(),
        idx,
        good_mutate,
        {},
        False,
        failure_message="Edit failed: %s",
    )
    assert res is not None
    assert res["status"] == "error"
    assert res["message"] == "Edit failed: %s (Could not restore table-of-contents protection.)."


@patch("plugin.writer.edit_review.run_in_review_session", side_effect=_direct_session)
def test_commit_toc_mutation_success(_run_session):
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr

    idx = MagicMock()
    idx.getPropertyValue.return_value = True

    def good_mutate():
        return None

    res = _commit_toc_mutation(
        doc,
        MagicMock(),
        idx,
        good_mutate,
        {},
        False,
        failure_message="Edit failed: %s",
    )
    assert res["status"] == "ok"
    assert res["dry_run"] is False


def test_single_toc_position_single_toc_returns_index():
    tool = IndexesListTocEntries()
    ctx = MagicMock()
    doc = ctx.doc
    indexes = MagicMock()
    indexes.getCount.return_value = 2
    bib = MagicMock()
    bib.getServiceName.return_value = "com.sun.star.text.Bibliography"
    toc = MagicMock()
    toc.getServiceName.return_value = "com.sun.star.text.ContentIndex"
    indexes.getByIndex.side_effect = lambda i: [bib, toc][i]
    doc.getDocumentIndexes.return_value = indexes

    with patch("plugin.writer.specialized.indexes.toc_entry_rows", return_value=[]):
        res = tool.execute(ctx, include_links=False)
    assert res["status"] == "ok"
    assert res["index"] == 1


def test_toc_match_filters_each_pass():
    """toc_match filters each MatchMode pass so a body hit on the exact-case pass
    does not hide a differently-cased entry inside the TOC."""
    from plugin.writer.specialized.indexes import toc_match

    doc = MagicMock()
    anchor = MagicMock()
    anchor.getText.return_value = MagicMock()

    outside = MagicMock()
    inside = MagicMock()

    def fake_iter(
        d, s, mode, deletions, after=None, all_candidates=False, allow_nfd=False, visible_cache=None
    ):
        yield outside if mode.case_sensitive else inside

    with patch("plugin.writer.search.iter_literal_ranges", side_effect=fake_iter), \
         patch("plugin.writer.specialized.indexes._contained", side_effect=lambda t, a, f: f is inside), \
         patch("plugin.writer.specialized.indexes._para_style_name", return_value="Contents 1"):
        hit, err = toc_match(doc, anchor, "board", 0)
        assert err is None
        assert hit is inside


def test_char_props_clones_direct_formatting_and_link_styles():
    """_char_props copies direct character attributes and link styles, omitting inherited ones."""
    from types import SimpleNamespace
    from plugin.writer.specialized.indexes import _char_props

    class _Portion:
        def __init__(self, text, portion_type="Text", direct_props=None, link_style=""):
            self.text = text
            self.portion_type = portion_type
            self.direct_props = direct_props or {}
            self.link_style = link_style

        def getString(self):
            return self.text

        def getPropertyValue(self, name):
            if name == "TextPortionType":
                return self.portion_type
            if name in ("UnvisitedCharStyleName", "VisitedCharStyleName"):
                return self.link_style or None
            if name in self.direct_props:
                return self.direct_props[name]
            return None

        def getPropertyState(self, name):
            if name in self.direct_props:
                return SimpleNamespace(value="DIRECT_VALUE")
            return SimpleNamespace(value="DEFAULT_VALUE")

    class _Para:
        def __init__(self, portions):
            self.portions = portions

        def createEnumeration(self):
            return FakeUnoEnum(self.portions)

    p_redline = _Portion("marker", portion_type="Redline")
    p_text = _Portion(
        "Heading title",
        portion_type="Text",
        direct_props={"CharColor": 0x0000FF},
        link_style="Index Link",
    )
    para = _Para([p_redline, p_text])

    # With link: copies direct CharColor and link styles
    props_with_link = _char_props(para, with_link=True)
    assert props_with_link.get("CharColor") == 0x0000FF
    assert props_with_link.get("UnvisitedCharStyleName") == "Index Link"
    assert props_with_link.get("VisitedCharStyleName") == "Index Link"
    assert "CharWeight" not in props_with_link

    # Without link: drops link styles, keeps direct CharColor
    props_no_link = _char_props(para, with_link=False)
    assert props_no_link.get("CharColor") == 0x0000FF
    assert "UnvisitedCharStyleName" not in props_no_link
    assert "VisitedCharStyleName" not in props_no_link

    # Non-text only paragraph yields empty dict
    assert _char_props(_Para([p_redline]), with_link=True) == {}


@pytest.mark.parametrize("recording", [True, False])
@pytest.mark.parametrize("kind", ["alphabetical", "bibliography"])
def test_indexes_add_mark_flags_tracked_only_when_recorded(recording: bool, kind: str):
    tool = IndexesAddMark()
    ctx = MagicMock()
    cursor = MagicMock()
    cursor.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    with (
        patch("plugin.writer.target_resolver.resolve_target_cursor", return_value=cursor),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=recording),
    ):
        res = tool.execute(ctx, text="Key", kind=kind, target="selection")

    assert res["status"] == "ok"
    if recording:
        assert res["tracked"] is True
        assert res["pending_review"] is True
    else:
        assert "tracked" not in res
        assert "pending_review" not in res


@pytest.mark.parametrize(
    ("target", "recording", "collapsed", "expect_pending"),
    [
        ("search", True, False, True),
        ("search", True, True, False),
        ("search", False, False, False),
        ("beginning", True, True, False),
    ],
)
def test_indexes_create_pending_review_only_for_recorded_search_strike(
    target: str, recording: bool, collapsed: bool, expect_pending: bool
):
    tool = IndexesCreate()
    ctx = MagicMock()
    doc = ctx.doc
    doc.getPropertyValue.return_value = recording
    doc.getRedlines.return_value.getCount.return_value = 0
    doc.getRedlines.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    doc.createInstance.return_value = MagicMock()
    cursor = MagicMock()
    cursor.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    cursor.isCollapsed.return_value = collapsed
    kwargs = {"kind": "toc", "target": target, "create_from_outline": True}
    if target == "search":
        kwargs["old_content"] = "MATCH"
    with patch("plugin.writer.target_resolver.resolve_target_cursor", return_value=cursor):
        res = tool.execute(ctx, **kwargs)

    assert res["status"] == "ok"
    assert ("pending_review" in res) is expect_pending
    if recording:
        assert res["tracked"] is False


def test_toc_row_link_and_look_see_portions_inside_content_control():
    from plugin.writer.specialized.indexes import _char_props, _paragraph_hyperlink
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    inner = MagicMock()
    inner.getPropertyValue.side_effect = lambda name: {
        "TextPortionType": "Text",
        "HyperLinkURL": "#1.Intro|outline",
        "CharWeight": 150.0,
    }.get(name)
    inner.getString.return_value = "Intro"
    inner.getPropertyState.return_value = MagicMock(value="DIRECT_VALUE")
    cc = FakeUnoPortion("ContentControl", inner=[inner])
    para = FakeUnoPara([cc])

    assert _paragraph_hyperlink(para) == "#1.Intro|outline"
    assert _char_props(para, with_link=True).get("CharWeight") == 150.0
