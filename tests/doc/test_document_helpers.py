"""resolve_locator must not turn an unresolved writer locator into paragraph 0."""

from unittest.mock import MagicMock, patch

import pytest

import plugin.app as app
from plugin.doc.document_helpers import (
    DocumentService,
    _inject_markers,
    get_document_context_for_chat,
    resolve_locator,
)
from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
from plugin.tests.testing_utils import DisposedException, ElementStub, FakeUnoEnum, WriterDocStub


def _outline_doc():
    return WriterDocStub(
        [
            ElementStub("Preamble"),
            ElementStub("Alpha", outline_level=1),
            ElementStub("body"),
            ElementStub("Beta", outline_level=1),
        ]
    )


class _Bookmarks:
    def __init__(self, names, anchors=None):
        self._names = list(names)
        self._anchors = anchors or {}

    def hasByName(self, name):
        return name in self._names

    def getByName(self, name):
        bookmark = MagicMock()
        bookmark.getAnchor.return_value = self._anchors[name]
        return bookmark

    def getElementNames(self):
        return list(self._names)


class _BookmarkDoc(WriterDocStub):
    def __init__(self, elements, bookmarks):
        super().__init__(elements)
        self._bookmarks = bookmarks

    def getBookmarks(self):
        return self._bookmarks


class _PageDoc(WriterDocStub):
    def __init__(self):
        super().__init__([ElementStub("a"), ElementStub("b"), ElementStub("c")])
        self.locked = 0
        self.unlocked = 0
        self.vc = MagicMock()

    def getText(self):
        text = super().getText()
        # In live Writer, XText inherits from XTextRange and provides getStart().
        text.getStart = lambda: self.elements[0] if self.elements else MagicMock()
        return text

    def getCurrentController(self):
        controller = MagicMock()
        controller.getViewCursor.return_value = self.vc
        return controller

    def lockControllers(self):
        self.locked += 1

    def unlockControllers(self):
        self.unlocked += 1


def test_paragraph_and_heading_ordinals_still_resolve():
    doc = _outline_doc()
    assert resolve_locator(doc, "paragraph:3")["para_index"] == 3
    assert resolve_locator(doc, "heading:1")["para_index"] == 1
    assert resolve_locator(doc, "heading:2")["para_index"] == 3
    with pytest.raises(ToolExecutionError, match=r"Heading index 9 out of range \(1\.\.2\) in 'heading:9'"):
        resolve_locator(doc, "heading:9")
    with pytest.raises(ToolExecutionError, match=r"Heading index 9 out of range \(1\.\.0\) in 'heading:1.9'"):
        resolve_locator(doc, "heading:1.9")


def test_heading_text_resolves_past_paragraph_zero():
    doc = _outline_doc()
    hit = resolve_locator(doc, "heading_text:Beta")
    assert hit["para_index"] == 3
    assert DocumentService().resolve_locator(doc, "heading_text:Alpha")["para_index"] == 1


def test_missing_heading_text_is_an_error():
    doc = _outline_doc()
    with pytest.raises(ToolExecutionError, match="No heading matching 'Missing'"):
        resolve_locator(doc, "heading_text:Missing")


def test_missing_bookmark_uses_writer_resolver_hint():
    bookmarks = _Bookmarks(["_mcp_live"])
    doc = _BookmarkDoc([ElementStub("Alpha", outline_level=1)], bookmarks)
    with pytest.raises(ToolExecutionError, match="Bookmark '_mcp_gone' not found") as raised:
        resolve_locator(doc, "bookmark:_mcp_gone")
    message = str(raised.value)
    assert "heading_text:" in message
    assert "_mcp_live" in message


def test_live_bookmark_still_resolves(monkeypatch):
    anchor = object()
    bookmarks = _Bookmarks(["here"], {"here": anchor})
    doc = _BookmarkDoc([ElementStub("Alpha", outline_level=1)], bookmarks)
    seen = {}

    def fake_find(found_anchor, _ranges, _text=None, entries=None):
        seen["anchor"] = found_anchor
        return 2

    monkeypatch.setattr("plugin.doc.document_helpers._paragraph_index_for_anchor", fake_find)
    assert resolve_locator(doc, "bookmark:here")["para_index"] == 2
    assert seen["anchor"] is anchor


def test_section_locator_dispatches_to_writer_resolver(monkeypatch):
    anchor = object()
    section = MagicMock()
    section.getAnchor.return_value = anchor
    sections = MagicMock()
    sections.hasByName.side_effect = lambda name: name == "Notes"
    sections.getByName.return_value = section
    doc = WriterDocStub([ElementStub("a"), ElementStub("b")])
    doc.getTextSections = lambda: sections
    seen = {}

    def fake_find(found_anchor, _ranges, _text=None, entries=None):
        seen["anchor"] = found_anchor
        return 4

    monkeypatch.setattr("plugin.doc.document_helpers._paragraph_index_for_anchor", fake_find)
    hit = resolve_locator(doc, "section:Notes")
    assert hit["para_index"] == 4
    assert hit["section_name"] == "Notes"
    assert seen["anchor"] is anchor

    sections.hasByName.side_effect = lambda _name: False
    with pytest.raises(ToolExecutionError, match="Section 'Gone' not found"):
        resolve_locator(doc, "section:Gone")


def test_page_locator_dispatches_and_bad_page_errors(monkeypatch):
    monkeypatch.setattr(
        "plugin.doc.document_helpers._paragraph_index_for_anchor",
        lambda *_args, **_kwargs: 6,
    )
    doc = _PageDoc()
    doc.vc.getPage.return_value = 4
    hit = resolve_locator(doc, "page:3")
    assert hit["para_index"] == 6
    doc.vc.jumpToPage.assert_called_once_with(4)
    assert doc.locked == 1
    assert doc.unlocked == 1

    with pytest.raises(ToolExecutionError, match="page:abc"):
        resolve_locator(doc, "page:abc")

    doc.vc.getPage.return_value = 2
    with pytest.raises(ToolExecutionError, match="document has 2 page"):
        resolve_locator(doc, "page:3")


def test_page_locator_when_clone_fails_skips_body_move(monkeypatch):
    monkeypatch.setattr(
        "plugin.doc.document_helpers._paragraph_index_for_anchor",
        lambda *_args, **_kwargs: 6,
    )
    doc = _PageDoc()
    doc.vc.getPage.return_value = 4
    # When clone fails (e.g. view cursor in an exotic context that cannot clone),
    # with_view_cursor_left_body_locked intentionally skips moving the view cursor
    # to body start and does not lock controllers, but still executes the page jump.
    doc.vc.getText.side_effect = RuntimeError("cannot clone")
    hit = resolve_locator(doc, "page:3")
    assert hit["para_index"] == 6
    doc.vc.jumpToPage.assert_called_once_with(4)
    assert doc.locked == 0
    assert doc.unlocked == 0


def test_unstructured_and_unknown_locators_error():
    doc = _outline_doc()
    with pytest.raises(ToolExecutionError, match="Cannot resolve locator 'Beta'"):
        resolve_locator(doc, "Beta")
    with pytest.raises(ToolExecutionError, match="Unknown Writer locator type: 'nope'"):
        resolve_locator(doc, "nope:1")
    with pytest.raises(ToolExecutionError, match="heading:nope"):
        resolve_locator(doc, "heading:nope")
    with pytest.raises(ToolExecutionError, match="paragraph:abc"):
        resolve_locator(doc, "paragraph:abc")


def test_registered_writer_tree_is_the_resolver(monkeypatch):
    calls = {}

    class _Tree:
        def resolve_writer_locator(self, _doc, loc_type, loc_value):
            calls["args"] = (loc_type, loc_value)
            return {"para_index": 9, "section_name": loc_value}

    services = MagicMock()
    services.get.return_value = _Tree()
    prev_services = app._services
    app._services = services
    try:
        hit = resolve_locator(WriterDocStub([ElementStub("a")]), "section:Body")
        assert hit["para_index"] == 9
        assert calls["args"] == ("section", "Body")
        services.get.assert_called_with("writer_tree")
    finally:
        app._services = prev_services


class _PosPara:
    def __init__(self, text, start, end):
        self.text = text
        self.start = start
        self.end = end

    def getString(self):
        return self.text

    def supportsService(self, service):
        return service == "com.sun.star.text.Paragraph"

    def getStart(self):
        return self.start

    def getEnd(self):
        return self.end


class _PosText:
    def __init__(self, paras):
        self.paras = paras

    def createEnumeration(self):
        return FakeUnoEnum(self.paras)

    def compareRegionStarts(self, left, right):
        if left < right:
            return 1
        if left > right:
            return -1
        return 0


class _PosAnchor:
    def __init__(self, pos):
        self.pos = pos

    def getStart(self):
        return self.pos

    def getEnd(self):
        return self.pos

    def getString(self):
        return ""


class _PosDoc:
    def __init__(self, paras, name, pos):
        self._paras = paras
        self._text = _PosText(paras)
        self._name = name
        self._anchor = _PosAnchor(pos)

    def getText(self):
        return self._text

    def getBookmarks(self):
        return self

    def hasByName(self, name):
        return name == self._name

    def getByName(self, name):
        bookmark = MagicMock()
        bookmark.getAnchor.return_value = self._anchor
        return bookmark

    def getElementNames(self):
        return [self._name]


def test_live_bookmark_uses_the_tree_resolver(monkeypatch):
    """A bookmark that still exists must not skip TreeService.

    The old short-circuit called find_paragraph_for_range itself and returned
    its fallback 0. This document's anchor would be that 0 if the short-circuit
    still ran.
    """
    calls = {}

    class _Tree:
        def resolve_writer_locator(self, _doc, loc_type, loc_value):
            calls["args"] = (loc_type, loc_value)
            return {"para_index": 4}

    services = MagicMock()
    services.get.return_value = _Tree()
    prev_services = app._services
    app._services = services
    try:
        bookmarks = _Bookmarks(["here"], {"here": object()})
        doc = _BookmarkDoc([ElementStub("Alpha", outline_level=1)], bookmarks)
        hit = resolve_locator(doc, "bookmark:here")
        assert hit["para_index"] == 4
        assert calls["args"] == ("bookmark", "here")
    finally:
        app._services = prev_services


def test_bookmark_on_first_paragraph_still_resolves():
    paras = [_PosPara("Alpha", 0, 10), _PosPara("Beta", 10, 20)]
    assert resolve_locator(_PosDoc(paras, "here", 0), "bookmark:here")["para_index"] == 0
    assert resolve_locator(_PosDoc(paras, "here", 15), "bookmark:here")["para_index"] == 1


def test_bookmark_past_the_end_is_not_paragraph_zero():
    paras = [_PosPara("Alpha", 0, 10), _PosPara("Beta", 10, 20)]
    with pytest.raises(ToolExecutionError, match="Bookmark 'here' anchor is not in the document"):
        resolve_locator(_PosDoc(paras, "here", 500), "bookmark:here")


def test_stale_bookmark_anchor_is_not_paragraph_zero():
    class _Broken:
        def getStart(self):
            raise RuntimeError("stale anchor")

        def getString(self):
            return ""

    class _Marks:
        def hasByName(self, name):
            return name == "_mcp_stale"

        def getByName(self, _name):
            bookmark = MagicMock()
            bookmark.getAnchor.return_value = _Broken()
            return bookmark

        def getElementNames(self):
            return ["_mcp_stale"]

    doc = _BookmarkDoc(
        [ElementStub("Alpha", outline_level=1), ElementStub("Beta", outline_level=1)],
        _Marks(),
    )
    with pytest.raises(ToolExecutionError, match="Bookmark '_mcp_stale' anchor is not in the document"):
        resolve_locator(doc, "bookmark:_mcp_stale")


@patch.object(DocumentService, 'find_paragraph_element')
def test_get_page_for_paragraph_uses_find_element(mock_find):
    """Verify get_page_for_paragraph looks up the enumeration element instead of gotoNextParagraph."""

    mock_doc = MagicMock()
    mock_text = MagicMock()
    mock_doc.getText.return_value = mock_text

    mock_controller = MagicMock()
    mock_doc.getCurrentController.return_value = mock_controller

    mock_vc = MagicMock()
    mock_controller.getViewCursor.return_value = mock_vc
    mock_vc.getPage.return_value = 5

    mock_element = MagicMock()
    mock_anchor = MagicMock()
    mock_element.getAnchor.return_value = mock_anchor

    ds = DocumentService()
    # Mock find_paragraph_element to return our specific element
    mock_find.return_value = mock_element

    page = ds.get_page_for_paragraph(mock_doc, 42)

    assert page == 5
    mock_vc.gotoRange.assert_any_call(mock_anchor, False)


@patch.object(DocumentService, 'find_paragraph_element')
def test_get_page_for_paragraph_handles_zero_page(mock_find):
    """Verify get_page_for_paragraph temporarily unlocks if getPage() returns 0 (table stall)."""

    mock_doc = MagicMock()
    mock_text = MagicMock()
    mock_doc.getText.return_value = mock_text

    mock_controller = MagicMock()
    mock_doc.getCurrentController.return_value = mock_controller

    mock_vc = MagicMock()
    mock_controller.getViewCursor.return_value = mock_vc

    # First getPage returns 0, second returns 6
    mock_vc.getPage.side_effect = [0, 6]

    mock_saved_cursor = MagicMock()
    mock_text.createTextCursorByRange.return_value = mock_saved_cursor

    mock_element = MagicMock()
    mock_anchor = MagicMock()
    mock_element.getAnchor.return_value = mock_anchor

    ds = DocumentService()
    mock_find.return_value = mock_element

    page = ds.get_page_for_paragraph(mock_doc, 10)

    assert page == 6
    assert mock_vc.getPage.call_count == 2
    # Lock -> Unlock (temp) -> Lock (temp) -> Unlock (restore)
    assert mock_doc.lockControllers.call_count == 2
    assert mock_doc.unlockControllers.call_count == 2


@patch.object(DocumentService, 'find_paragraph_element')
def test_get_page_for_paragraph_missing_element_raises(mock_find):
    """Verify get_page_for_paragraph raises ToolExecutionError when paragraph not found."""

    mock_doc = MagicMock()
    mock_find.return_value = None

    ds = DocumentService()
    with pytest.raises(ToolExecutionError, match="Paragraph index 999 not found"):
        ds.get_page_for_paragraph(mock_doc, 999)


@patch.object(DocumentService, 'find_paragraph_element')
def test_get_page_for_paragraph_handles_nested_xtext_cursor(mock_find):
    """Verify get_page_for_paragraph succeeds when body createTextCursorByRange would fail."""

    mock_doc = MagicMock()
    mock_body = MagicMock()
    # Body XText raises RuntimeException on nested cell range (#1422)
    mock_body.createTextCursorByRange.side_effect = RuntimeError(
        "End of content node doesn't have the proper start node"
    )
    mock_doc.getText.return_value = mock_body

    mock_controller = MagicMock()
    mock_doc.getCurrentController.return_value = mock_controller

    mock_cell_text = MagicMock()
    mock_cell_cursor = MagicMock()
    mock_cell_text.createTextCursorByRange.return_value = mock_cell_cursor

    mock_vc = MagicMock()
    mock_vc.getText.return_value = mock_cell_text
    mock_vc.getPage.return_value = 247
    mock_controller.getViewCursor.return_value = mock_vc

    mock_element = MagicMock()
    mock_anchor = MagicMock()
    mock_element.getAnchor.return_value = mock_anchor
    mock_find.return_value = mock_element

    ds = DocumentService()
    page = ds.get_page_for_paragraph(mock_doc, 45)

    assert page == 247
    # Body text was never asked to clone the nested range
    mock_body.createTextCursorByRange.assert_not_called()
    # vc.getText() cloned the range
    mock_cell_text.createTextCursorByRange.assert_called_once_with(mock_vc)


@patch.object(DocumentService, 'find_paragraph_element')
def test_get_page_for_paragraph_persistent_zero_raises(mock_find):
    """Verify get_page_for_paragraph raises ToolExecutionError if getPage remains 0 after retry."""

    mock_doc = MagicMock()
    mock_controller = MagicMock()
    mock_doc.getCurrentController.return_value = mock_controller
    mock_vc = MagicMock()
    mock_vc.getPage.return_value = 0
    mock_controller.getViewCursor.return_value = mock_vc

    mock_element = MagicMock()
    mock_element.getAnchor.return_value = MagicMock()
    mock_find.return_value = mock_element

    ds = DocumentService()
    with pytest.raises(ToolExecutionError, match="getPage returned 0"):
        ds.get_page_for_paragraph(mock_doc, 5)


def test_get_page_count_handles_nested_xtext_cursor():
    """Verify get_page_count succeeds even if body createTextCursorByRange would raise."""

    mock_doc = MagicMock()
    mock_body = MagicMock()
    mock_body.createTextCursorByRange.side_effect = RuntimeError(
        "End of content node doesn't have the proper start node"
    )
    mock_doc.getText.return_value = mock_body

    mock_controller = MagicMock()
    mock_doc.getCurrentController.return_value = mock_controller

    mock_cell_text = MagicMock()
    mock_vc = MagicMock()
    mock_vc.getText.return_value = mock_cell_text
    mock_vc.getPage.return_value = 274
    mock_controller.getViewCursor.return_value = mock_vc

    ds = DocumentService()
    count = ds.get_page_count(mock_doc)

    assert count == 274
    mock_body.createTextCursorByRange.assert_not_called()


def test_get_page_count_without_view_cursor_uses_statistics():
    """Verify get_page_count falls back to DocumentStatistics when controller lacks getViewCursor."""
    from types import SimpleNamespace

    mock_doc = MagicMock()
    mock_doc.getCurrentController.return_value = SimpleNamespace()  # no getViewCursor
    mock_doc.isModified.return_value = False
    mock_doc.WordCount = 42
    mock_doc.getDocumentProperties.return_value = SimpleNamespace(
        DocumentStatistics=[
            SimpleNamespace(Name="WordCount", Value=42),
            SimpleNamespace(Name="PageCount", Value=3),
        ]
    )

    assert DocumentService().get_page_count(mock_doc) == 3
    assert [c.args for c in mock_doc.setModified.call_args_list] == [(True,), (False,)]

def test_get_document_context_for_chat_writer_disposed():
    model = MagicMock()
    model.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"

    with patch("plugin.doc.text_helpers.read_visible_body", side_effect=DocumentDisposedError("stale")):
        with pytest.raises(DocumentDisposedError):
            get_document_context_for_chat(model, 1000, ctx=MagicMock())


def test_get_document_context_for_chat_writer_raw_disposed_propagates_without_fallback():
    model = MagicMock()
    model.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"

    with (
        patch("plugin.doc.text_helpers.read_visible_body", side_effect=DisposedException("stale")),
        patch("plugin.doc.text_helpers.get_selection_text") as fallback,
    ):
        with pytest.raises(DisposedException):
            get_document_context_for_chat(model, 1000, ctx=MagicMock())
    fallback.assert_not_called()


def test_get_document_context_for_chat_calc_raw_disposed_propagates_without_fallback():
    model = MagicMock()
    model.supportsService.side_effect = lambda s: s == "com.sun.star.sheet.SpreadsheetDocument"

    with (
        patch("plugin.calc.analyzer.get_calc_context_for_chat", side_effect=DisposedException("stale")),
        patch("plugin.doc.text_helpers.get_selection_text") as fallback,
    ):
        with pytest.raises(DisposedException):
            get_document_context_for_chat(model, 1000, ctx=MagicMock())
    fallback.assert_not_called()


def test_get_document_context_for_chat_fallback_raw_disposed_returns_unavailable():
    model = MagicMock()
    model.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"

    with (
        patch("plugin.doc.text_helpers.read_visible_body", side_effect=RuntimeError("boom")),
        patch("plugin.doc.text_helpers.get_selection_text", side_effect=DisposedException("stale")),
    ):
        assert get_document_context_for_chat(model, 1000, ctx=MagicMock()) == "[Document content unavailable]"


def test_get_document_context_for_chat_fallback_other_error_propagates():
    model = MagicMock()
    model.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"

    with (
        patch("plugin.doc.text_helpers.read_visible_body", side_effect=RuntimeError("boom")),
        patch("plugin.doc.text_helpers.get_selection_text", side_effect=ValueError("bad")),
    ):
        with pytest.raises(ValueError, match="bad"):
            get_document_context_for_chat(model, 1000, ctx=MagicMock())


@pytest.mark.parametrize(
    "value, value_2, expected",
    [
        pytest.param(2, 5, "[START]\nab[SELECTION_START]cde[SELECTION_END]fghij\n[END]", id="test_inject_markers_into_excerpt_selection_inside"),
        pytest.param(20, 25, "[START]\nabcdefghij\n[END]", id="test_inject_markers_no_overlap"),
        pytest.param(2, None, "[START]\nab[SELECTION_START]cdefghij\n[END]", id="test_inject_markers_open_end"),
        pytest.param(None, 5, "[START]\nabcde[SELECTION_END]fghij\n[END]", id="test_inject_markers_open_start"),
    ],
)
def test_inject_markers_into_excerpt_selection_inside(value, value_2, expected):
    excerpt = "abcdefghij"
    out = _inject_markers(excerpt, 0, value, value_2, "[START]\n", "\n[END]")
    assert out == expected


def test_inject_markers_struck_paragraphs():
    # Single struck slot
    assert _inject_markers("aa\n\nbb", 0, None, None, "", "", struck=[3]) == "aa\n[tracked deletion]\nbb"
    # Run of consecutive struck slots collapsed to N paragraphs
    assert _inject_markers("aa\n\n\n\nbb", 0, None, None, "", "", struck=[3, 4, 5]) == (
        "aa\n[tracked deletion, 3 paragraphs]\n\n\nbb"
    )
    # Combined with selection
    assert _inject_markers("aa\n\nbb", 0, 4, 6, "", "", struck=[3]) == (
        "aa\n[tracked deletion]\n[SELECTION_START]bb[SELECTION_END]"
    )


@pytest.mark.parametrize(
    "excerpt, excerpt_start, sel_start, sel_end, expected",
    [
        pytest.param("abc", 5, 5, 5, "[SELECTION_START][SELECTION_END]abc", id="caret_at_start"),
        pytest.param("abc", 5, 8, 8, "abc[SELECTION_START][SELECTION_END]", id="caret_at_end"),
        pytest.param("abc", 5, 4, 4, "abc", id="caret_before"),
        pytest.param("abc", 5, 9, 9, "abc", id="caret_after"),
        pytest.param("abc", 5, 2, 5, "abc", id="range_touching_start"),
        pytest.param("abc", 5, 8, 9, "abc", id="range_touching_end"),
        pytest.param("", 0, 0, 0, "[SELECTION_START][SELECTION_END]", id="empty_caret_at_0"),
        pytest.param("", 0, None, None, "", id="empty_no_selection"),
    ],
)
def test_inject_markers_caret_edges(excerpt, excerpt_start, sel_start, sel_end, expected):
    assert _inject_markers(excerpt, excerpt_start, sel_start, sel_end, "", "") == expected


@patch("plugin.doc.text_helpers.read_visible_body")
@patch("plugin.framework.doc_type.get_document_type")
def test_get_document_context_struck_in_omitted_middle_hidden(mock_doc_type, mock_read_body):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    body = "H" * 100 + "\n\n" + "M" * 200 + "\n\n" + "T" * 100
    mock_read_body.return_value = (body, [], [101, 200])

    ctx = get_document_context_for_chat(MagicMock(), max_context=120, include_end=True, include_selection=False)

    assert f"Document length: {len(body)} characters." in ctx
    assert "[tracked deletion]" not in ctx


@patch("plugin.doc.text_helpers.read_visible_body")
@patch("plugin.framework.doc_type.get_document_type")
def test_selection_across_omitted_middle_has_one_marker_pair(mock_doc_type, mock_read_body):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    body = "A" * 9000
    pos_start, pos_end = MagicMock(), MagicMock()
    mock_read_body.return_value = (body, [3500, 5200], [])

    with patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), pos_start, pos_end)):
        out = get_document_context_for_chat(MagicMock(), max_context=8000, include_end=True, include_selection=True)

    assert out.count("[SELECTION_START]") == 1
    assert out.count("[SELECTION_END]") == 1
    start_idx = out.index("[SELECTION_START]")
    omit_idx = out.index("middle of document omitted")
    end_idx = out.index("[SELECTION_END]")
    assert start_idx < omit_idx < end_idx


@patch("plugin.doc.text_helpers.read_visible_body")
@patch("plugin.framework.doc_type.get_document_type")
def test_selection_ending_in_omitted_middle_keeps_pair_in_head(mock_doc_type, mock_read_body):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    body = "A" * 9000
    pos_start, pos_end = MagicMock(), MagicMock()
    mock_read_body.return_value = (body, [3500, 4500], [])

    with patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), pos_start, pos_end)):
        out = get_document_context_for_chat(MagicMock(), max_context=8000, include_end=True, include_selection=True)

    assert out.count("[SELECTION_START]") == 1
    assert out.count("[SELECTION_END]") == 1
    assert out.index("[SELECTION_START]") < out.index("[SELECTION_END]") < out.index("middle of document omitted")


@patch("plugin.doc.text_helpers.read_visible_body")
@patch("plugin.framework.doc_type.get_document_type")
def test_get_document_context_long_doc_is_head_and_tail(mock_doc_type, mock_read_body):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    head = "H" * 4000
    middle = "M" * 12000
    tail = "T" * 4000
    mock_read_body.return_value = (head + middle + tail, [], [])

    ctx = get_document_context_for_chat(MagicMock(), max_context=8000, include_end=True, include_selection=False)

    assert head in ctx
    assert tail in ctx
    assert "M" * 10 not in ctx
    assert "middle of document omitted" in ctx


@patch("plugin.doc.text_helpers.read_visible_body", return_value=("short doc text", [], []))
@patch("plugin.framework.doc_type.get_document_type")
def test_get_document_context_short_doc_single_slice(mock_doc_type, mock_read_body):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    model = MagicMock()

    ctx = get_document_context_for_chat(model, max_context=8000, include_end=True, include_selection=False)

    assert "short doc text" in ctx
    assert "middle of document omitted" not in ctx


@patch("plugin.doc.text_helpers.read_visible_body", return_value=("abcdefgh", [], []))
@patch("plugin.framework.doc_type.get_document_type")
def test_get_document_context_fitting_doc_is_one_slice(mock_doc_type, mock_read_body):
    """A document longer than half the budget but still within it is one slice.

    The old half-budget split overlapped the head and tail and repeated the middle.
    """
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    model = MagicMock()

    ctx = get_document_context_for_chat(model, max_context=10, include_end=True, include_selection=False)

    assert "abcdefgh" in ctx
    assert ctx.count("def") == 1
    assert "middle of document omitted" not in ctx


@patch("plugin.doc.text_helpers.read_visible_body", return_value=("0123456789", [], []))
@patch("plugin.framework.doc_type.get_document_type")
def test_get_document_context_exact_budget_is_one_slice(mock_doc_type, mock_read_body):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    model = MagicMock()

    ctx = get_document_context_for_chat(model, max_context=10, include_end=True, include_selection=False)

    assert "middle of document omitted" not in ctx
    assert "0123456789" in ctx


@patch("plugin.doc.text_helpers.read_visible_body", return_value=("0123456789abcdef", [], []))
@patch("plugin.framework.doc_type.get_document_type")
def test_get_document_context_splits_only_past_budget(mock_doc_type, mock_read_body):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    model = MagicMock()

    ctx = get_document_context_for_chat(model, max_context=10, include_end=True, include_selection=False)

    assert "01234" in ctx
    assert "bcdef" in ctx
    assert "56789a" not in ctx
    assert "middle of document omitted" in ctx


@patch("plugin.draw.bridge.get_draw_context_for_chat", return_value="impress summary")
@patch("plugin.framework.doc_type.get_document_type")
def test_get_document_context_draw_uses_bridge(mock_doc_type, mock_draw):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.IMPRESS
    model = MagicMock()
    ctx = MagicMock()
    assert get_document_context_for_chat(model, max_context=8000, ctx=ctx) == "impress summary"


@patch("plugin.doc.text_helpers.read_visible_body", return_value=("x" * 2439, [], []))
@patch("plugin.framework.doc_type.get_document_type")
def test_get_document_context_shows_the_visible_length(mock_doc_type, mock_read_body):
    from plugin.framework.doc_type import DocumentType

    mock_doc_type.return_value = DocumentType.WRITER
    model = MagicMock()
    ctx = get_document_context_for_chat(model, max_context=8000, include_end=True, include_selection=False)
    assert "Document length: 2439 characters." in ctx


def test_get_document_context_for_chat_selection_markers_use_visible_offsets():
    from plugin.framework.doc_type import DocumentType

    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "start", "end")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=("Hello World", [6, 11], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        out = get_document_context_for_chat(MagicMock(), max_context=8000, include_selection=True)

    assert "Hello [SELECTION_START]World[SELECTION_END]" in out


def test_get_document_context_for_chat_selection_in_tail_none_and_capped():
    from plugin.framework.doc_type import DocumentType

    long_body = "A" * 5000 + "B" * 4000 + "C" * 980 + "TARGET" + "D" * 14
    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "s", "e")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=(long_body, [9980, 9986], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        tail_out = get_document_context_for_chat(MagicMock(), max_context=2000, include_end=True, include_selection=True)
    assert "[SELECTION_START]TARGET[SELECTION_END]" in tail_out

    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "s", "e")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=("Hello World", [None, None], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        none_out = get_document_context_for_chat(MagicMock(), max_context=8000, include_selection=True)
    assert "[SELECTION_START]" not in none_out
    assert "[SELECTION_END]" not in none_out

    span_body = "x" * 2500
    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "s", "e")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=(span_body, [10, 2400], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        capped_out = get_document_context_for_chat(MagicMock(), max_context=8000, include_selection=True)
    assert "[SELECTION_START]" + ("x" * 2000) + "[SELECTION_END]" in capped_out


def test_get_document_context_for_chat_truncated_selection_markers():
    from plugin.framework.doc_type import DocumentType

    body = "0123456789abcdef"
    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "s", "e")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=(body, [12, 15], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        past_out = get_document_context_for_chat(MagicMock(), max_context=10, include_end=False, include_selection=True)
    assert "[SELECTION_START]" not in past_out
    assert "[SELECTION_END]" not in past_out
    assert "[... document truncated ...]" in past_out

    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "s", "e")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=(body, [7, 15], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        across_out = get_document_context_for_chat(MagicMock(), max_context=10, include_end=False, include_selection=True)
    assert "[DOCUMENT START]\n0123456[SELECTION_START]789[SELECTION_END]\n\n[... document truncated ...]" in across_out


def test_get_document_context_for_chat_caret_edges():
    from plugin.framework.doc_type import DocumentType

    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "s", "e")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=("Hello", [0, 0], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        start_out = get_document_context_for_chat(MagicMock(), max_context=8000, include_selection=True)
    assert "[DOCUMENT START]\n[SELECTION_START][SELECTION_END]Hello" in start_out

    long_body = "A" * 1500 + "B" * 1500
    total = len(long_body)
    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "s", "e")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=(long_body, [total, total], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        tail_caret = get_document_context_for_chat(MagicMock(), max_context=100, include_end=True, include_selection=True)
    assert tail_caret.count("[SELECTION_START]") == 1
    assert tail_caret.count("[SELECTION_END]") == 1
    assert "B" * 50 + "[SELECTION_START][SELECTION_END]" in tail_caret

    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), "s", "e")),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=(long_body, [0, 0], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        head_caret = get_document_context_for_chat(MagicMock(), max_context=100, include_end=True, include_selection=True)
    assert head_caret.count("[SELECTION_START]") == 1
    assert head_caret.count("[SELECTION_END]") == 1
    assert "[DOCUMENT START]\n[SELECTION_START][SELECTION_END]" + "A" * 50 in head_caret


def test_document_context_end_document_markers():
    from plugin.framework.client.shim_helpers import snapshot_text
    from plugin.framework.doc_type import DocumentType

    model = MagicMock()
    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=("short body", [], [])),
    ):
        ctx_fitting = get_document_context_for_chat(model, max_context=8000, include_end=True, include_selection=False)

    assert ctx_fitting.count("[END DOCUMENT]") == 0
    assert snapshot_text(ctx_fitting).count("[END DOCUMENT]") == 1

    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=("x" * 20000, [], [])),
    ):
        ctx_head_tail = get_document_context_for_chat(model, max_context=8000, include_end=True, include_selection=False)

    assert ctx_head_tail.count("[END DOCUMENT]") == 0
    assert ctx_head_tail.count("[DOCUMENT END]") == 1
    assert snapshot_text(ctx_head_tail).count("[END DOCUMENT]") == 1


def test_document_context_uses_given_selection():
    from plugin.framework.doc_type import DocumentType

    model = MagicMock()
    sentinel = MagicMock()
    pos_start = MagicMock()
    pos_end = MagicMock()
    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.get_writer_selection_positions", return_value=(MagicMock(), pos_start, pos_end)) as mock_pos,
        patch("plugin.doc.text_helpers.read_visible_body", return_value=("hello world", [0, 5], [])) as mock_read,
        patch("plugin.doc.document_helpers._inject_markers", return_value="marked"),
    ):
        get_document_context_for_chat(model, max_context=8000, include_end=False, include_selection=True, selection=sentinel)

    assert mock_pos.call_args.kwargs["selection"] is sentinel
    assert mock_read.call_args[0][1] == (pos_start, pos_end)


def _fake_writer_shape(
    shape_type: str,
    *,
    name: str,
    services: set[str] | None = None,
    clsid: str | None = None,
    anchor_type: str = "AS_CHARACTER",
    anchor_page: int = 0,
    anchor_paragraph: str = "",
):
    shape = MagicMock()
    shape.getShapeType.return_value = shape_type
    shape.Name = name
    shape.supportsService.side_effect = lambda svc: svc in (services or set())
    if clsid is not None:
        shape.CLSID = clsid
    else:
        del shape.CLSID
    shape.getPosition.side_effect = AttributeError("no pos")
    shape.getSize.side_effect = AttributeError("no size")
    del shape.getString

    anchor_enum = MagicMock()
    anchor_enum.value = anchor_type

    def get_prop(prop: str):
        if prop == "AnchorType":
            return anchor_enum
        if prop == "AnchorPageNo":
            return anchor_page
        raise KeyError(prop)

    shape.getPropertyValue.side_effect = get_prop
    if anchor_paragraph:
        cur = MagicMock()
        cur.getString.return_value = anchor_paragraph
        anchor = MagicMock()
        anchor.getText.return_value.createTextCursorByRange.return_value = cur
        shape.getAnchor.return_value = anchor
    else:
        shape.getAnchor.side_effect = AttributeError("no anchor")
    return shape


def _fake_draw_page(shapes):
    page = MagicMock()
    page.getCount.return_value = len(shapes)
    page.getByIndex.side_effect = lambda i: shapes[i]
    return page


def _writer_ctx_with_page(page=None, *, draw_page_error=None):
    from plugin.framework.doc_type import DocumentType

    model = MagicMock()
    if draw_page_error is not None:
        model.getDrawPage.side_effect = draw_page_error
    else:
        model.getDrawPage.return_value = page

    with (
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.doc.text_helpers.read_visible_body", return_value=("Intro paragraph here.", [], [])),
        patch("plugin.doc.document_helpers._writer_has_math_ole", return_value=False),
    ):
        return get_document_context_for_chat(model, max_context=8000, include_end=True, include_selection=False)


def test_writer_context_lists_embedded_object_names():
    chart = _fake_writer_shape(
        "FrameShape",
        name="Chart_0",
        services={"com.sun.star.text.TextEmbeddedObject"},
        clsid="12DCAE26-281F-416F-a234-c3086127382e",
        anchor_paragraph="Intro paragraph here.",
    )
    image = _fake_writer_shape(
        "FrameShape",
        name="Image1",
        services={"com.sun.star.text.TextGraphicObject"},
    )
    out = _writer_ctx_with_page(_fake_draw_page([chart, image]))
    lines = out.splitlines()
    assert any("Chart_0" in line and "Chart" in line for line in lines)
    assert any("Image1" in line and "Image" in line for line in lines)


def test_writer_context_without_objects_matches_text_only():
    empty_out = _writer_ctx_with_page(_fake_draw_page([]))
    with patch("plugin.doc.document_helpers._writer_objects_section", return_value=""):
        text_only_out = _writer_ctx_with_page(_fake_draw_page([]))
    assert empty_out == text_only_out


def test_writer_context_caps_object_list():
    shapes = [
        _fake_writer_shape(
            "FrameShape",
            name=f"Image{i}",
            services={"com.sun.star.text.TextGraphicObject"},
        )
        for i in range(25)
    ]
    out = _writer_ctx_with_page(_fake_draw_page(shapes))
    obj_lines = [line for line in out.splitlines() if line.startswith("- [")]
    assert len(obj_lines) == 20
    assert "[19]" in out
    assert "[20]" not in out


def test_writer_context_object_list_failure_keeps_text():
    out = _writer_ctx_with_page(draw_page_error=RuntimeError("draw page broken"))
    assert "Intro paragraph here." in out


def test_writer_anchor_note_reports_at_page_number():
    from plugin.doc.document_helpers import _writer_anchor_note

    shape = _fake_writer_shape(
        "com.sun.star.drawing.RectangleShape",
        name="Shape1",
        anchor_type="AT_PAGE",
        anchor_page=3,
    )
    assert "page 2" in _writer_anchor_note(shape, MagicMock())


def test_watch_open_doc_types_reports_now_and_after_document_events(monkeypatch):
    from types import SimpleNamespace

    import plugin.doc.document_helpers as document_helpers

    ctx = MagicMock()
    broadcaster = MagicMock()
    ctx.getServiceManager.return_value.createInstanceWithContext.return_value = broadcaster
    monkeypatch.setattr(document_helpers, "get_ctx", lambda: ctx)
    monkeypatch.setattr(document_helpers, "_OPEN_DOC_TYPES_LISTENER", None)

    open_types: dict[str, object] = {"calc": object()}
    monkeypatch.setattr(document_helpers.DocumentService, "open_documents_by_type", lambda _self: dict(open_types))

    seen: list[frozenset[str]] = []
    svc = document_helpers.DocumentService()
    svc.watch_open_doc_types(seen.append)
    assert seen == [frozenset({"calc"})]

    broadcaster.addDocumentEventListener.assert_called_once()
    listener = broadcaster.addDocumentEventListener.call_args.args[0]

    open_types["writer"] = object()
    listener.documentEventOccured(SimpleNamespace(EventName="OnLoad", ViewController=object(), Source=None))
    assert seen[-1] == frozenset({"calc", "writer"})

    del open_types["writer"]
    listener.documentEventOccured(SimpleNamespace(EventName="OnUnload", ViewController=None, Source=None))
    assert seen[-1] == frozenset({"calc"})

    svc.watch_open_doc_types(seen.append)
    broadcaster.addDocumentEventListener.assert_called_once()


def test_open_documents_skips_registered_scratch_and_keeps_user_hidden(monkeypatch):
    import plugin.doc.document_helpers as document_helpers
    import plugin.framework.scratch_writer as scratch_writer

    monkeypatch.setattr(scratch_writer, "_scratch_uids", set())
    monkeypatch.setattr(scratch_writer, "_scratch_loads", 0)
    monkeypatch.setattr(scratch_writer, "_after_loads", [])

    def _office_doc(uid: str):
        d = MagicMock()
        d.supportsService.side_effect = lambda svc: svc == "com.sun.star.document.OfficeDocument"
        d.getRuntimeUID.return_value = uid
        return d

    user_hidden = _office_doc("10")
    scratch_doc = _office_doc("11")
    desktop = MagicMock()
    desktop.loadComponentFromURL.return_value = scratch_doc
    scratch_writer.load_scratch_document(desktop, "private:factory/sdraw")

    desktop.getComponents.return_value.createEnumeration.return_value = FakeUnoEnum([user_hidden, scratch_doc])
    monkeypatch.setattr(document_helpers, "get_desktop", lambda: desktop)

    docs = document_helpers.DocumentService().open_documents()
    assert docs == [user_hidden]


def test_watch_open_doc_types_ignores_scratch_load_and_reports_user_load(monkeypatch):
    from types import SimpleNamespace

    import plugin.doc.document_helpers as document_helpers
    import plugin.framework.scratch_writer as scratch_writer

    monkeypatch.setattr(scratch_writer, "_scratch_uids", set())
    monkeypatch.setattr(scratch_writer, "_scratch_loads", 0)
    monkeypatch.setattr(scratch_writer, "_after_loads", [])

    ctx = MagicMock()
    broadcaster = MagicMock()
    ctx.getServiceManager.return_value.createInstanceWithContext.return_value = broadcaster
    monkeypatch.setattr(document_helpers, "get_ctx", lambda: ctx)
    monkeypatch.setattr(document_helpers, "_OPEN_DOC_TYPES_LISTENER", None)

    def _doc(uid: str, service: str):
        d = MagicMock()
        d.getRuntimeUID.return_value = uid
        d.supportsService.side_effect = lambda s: s in ("com.sun.star.document.OfficeDocument", service)
        return d

    calc_doc = _doc("1", "com.sun.star.sheet.SpreadsheetDocument")
    scratch_draw = _doc("2", "com.sun.star.drawing.DrawingDocument")
    user_writer = _doc("3", "com.sun.star.text.TextDocument")
    desktop_docs = [calc_doc]

    desktop = MagicMock()
    desktop.getComponents.side_effect = lambda: SimpleNamespace(createEnumeration=lambda: FakeUnoEnum(desktop_docs))
    monkeypatch.setattr(document_helpers, "get_desktop", lambda: desktop)

    seen: list[frozenset[str]] = []
    svc = document_helpers.DocumentService()
    svc.watch_open_doc_types(seen.append)
    assert seen == [frozenset({"calc"})]

    listener = broadcaster.addDocumentEventListener.call_args.args[0]

    def _scratch_load(*_args):
        desktop_docs.append(scratch_draw)
        listener.documentEventOccured(SimpleNamespace(EventName="OnViewCreated", ViewController=object(), Source=scratch_draw))
        listener.documentEventOccured(SimpleNamespace(EventName="OnViewCreated", ViewController=object(), Source=scratch_draw))
        return scratch_draw

    desktop.loadComponentFromURL.side_effect = _scratch_load
    scratch_writer.load_scratch_document(desktop, "private:factory/sdraw")
    assert seen == [frozenset({"calc"}), frozenset({"calc"})]

    desktop_docs.append(user_writer)
    listener.documentEventOccured(SimpleNamespace(EventName="OnViewCreated", ViewController=object(), Source=user_writer))
    assert seen[-1] == frozenset({"calc", "writer"})


def test_print_preview_controller_without_view_cursor(monkeypatch):
    from types import SimpleNamespace

    from plugin.framework.errors import UnoObjectError

    model = SimpleNamespace(getCurrentController=lambda: SimpleNamespace())
    ds = DocumentService()
    monkeypatch.setattr(ds, "find_paragraph_element", lambda _model, _idx: SimpleNamespace(getAnchor=lambda: object()))

    assert ds.get_page_count(model) == 0
    with pytest.raises(UnoObjectError, match="Get view cursor failed"):
        ds.get_page_for_paragraph(model, 0)
