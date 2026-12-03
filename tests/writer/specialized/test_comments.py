# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Comment helper tests (list/read paths). No LibreOffice required."""
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, call, patch
import pytest
from plugin.framework.errors import DocumentDisposedError
from plugin.writer.specialized.comments import CommentList
from plugin.tests.testing_utils import FakeUnoEnum


def test_read_annotation_falls_back_to_paragraph_context():
    from plugin.doc.text_helpers import TrackedDeletions
    from plugin.writer.specialized.comments import _read_annotation

    anchor = MagicMock()
    anchor.getString.return_value = ""
    field = MagicMock()
    field.getAnchor.return_value = anchor
    field.getPropertyValue.side_effect = lambda p: {
        "Author": "Rev",
        "Content": "note",
        "DateTimeValue": SimpleNamespace(Year=2026, Month=1, Day=2, Hours=3, Minutes=4),
    }.get(p, "")
    doc_svc = MagicMock()
    doc_svc.find_paragraph_for_range.return_value = 7
    labeler = MagicMock()
    labeler.describe.return_value = "body"
    with patch("plugin.writer.specialized.comments.enclosing_paragraph_text", return_value="  the clause the comment covers  "):
        entry = _read_annotation(field, [], MagicMock(), doc_svc, TrackedDeletions(MagicMock()), MagicMock(), [], labeler)
    assert entry["anchor_preview"] == "the clause the comment covers"
    assert entry["anchor_is_paragraph_context"] is True


def test_form_tools_declare_form_doc_services_union():
    from plugin.framework.doc_type import DOCUMENT_SERVICES
    from plugin.writer.specialized import forms

    form_union = list(DOCUMENT_SERVICES)
    for tool_cls in (
        forms.FormListControls,
        forms.FormCreateControl,
        forms.FormCreate,
        forms.FormGenerate,
        forms.FormEditControl,
        forms.FormDeleteControl,
    ):
        tool = tool_cls()
        assert tool.uno_services == form_union, f"{tool.name} uno_services should be form union"


def test_workflow_task_prefixes_shared():
    from plugin.framework.constants import WORKFLOW_TASK_PREFIXES
    from plugin.writer.specialized.comments import CommentScanTasks
    from plugin.scripting import writeragent_api

    assert writeragent_api.WORKFLOW_TASK_PREFIXES is WORKFLOW_TASK_PREFIXES

    # Schema consistency
    enum_values = CommentScanTasks.parameters["properties"]["prefix_filter"]["enum"]
    assert enum_values == list(WORKFLOW_TASK_PREFIXES)


def test_comment_scan_tasks_with_prefixes():
    from plugin.writer.specialized.comments import CommentScanTasks

    def make_field(content: str, resolved: bool = False):
        f = MagicMock()
        f.supportsService.return_value = True
        f.getPropertyValue.side_effect = lambda prop: {
            "Content": content,
            "Resolved": resolved,
            "Author": "Reviewer",
            "DateTimeValue": SimpleNamespace(Year=2026, Month=1, Day=2, Hours=3, Minutes=4),
        }.get(prop, "")
        anchor = MagicMock()
        anchor.getString.return_value = "Selected text"
        f.getAnchor.return_value = anchor
        return f

    f1 = make_field("TODO-AI: refactor this method", resolved=False)
    f2 = make_field("FIX: bug here", resolved=True)
    f3 = make_field("NOTE: general comment", resolved=False)
    f4 = make_field("Arbitrary comment", resolved=False)

    doc = MagicMock()
    fields = MagicMock()
    fields.createEnumeration.side_effect = lambda: FakeUnoEnum([f1, f2, f3, f4])
    doc.getTextFields.return_value = fields
    doc.getText.return_value = MagicMock()

    ctx = MagicMock()
    ctx.doc = doc
    ctx.services.document.get_paragraph_ranges.return_value = []
    ctx.services.document.find_paragraph_for_range.return_value = None

    # Unresolved only (default)
    res = CommentScanTasks().execute(ctx, unresolved_only=True)
    assert res["status"] == "ok"
    assert res["count"] == 2
    assert [t["prefix"] for t in res["tasks"]] == ["TODO-AI", "NOTE"]

    # Filter by specific prefix
    fields.createEnumeration.side_effect = lambda: FakeUnoEnum([f1, f2, f3, f4])
    res_filtered = CommentScanTasks().execute(ctx, prefix_filter="NOTE", unresolved_only=True)
    assert res_filtered["status"] == "ok"
    assert res_filtered["count"] == 1
    assert res_filtered["tasks"][0]["prefix"] == "NOTE"


def test_add_comment_reply_requires_content():
    from plugin.writer.specialized.comments import AddComment

    ctx = MagicMock()
    with pytest.raises(KeyError):
        AddComment().execute(ctx, parent_name="some-parent")
    res = AddComment().execute(ctx, parent_name="some-parent", content="")
    assert res["status"] == "error"
    assert "content" in res["message"].lower()
    ctx.doc.getTextFields.assert_not_called()


def test_add_comment_reply_unknown_parent():
    from plugin.writer.specialized.comments import AddComment

    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([])
    res = AddComment().execute(MagicMock(doc=doc), content="a reply", parent_name="no-such-comment", author="WriterAgent")
    assert res["status"] == "error"
    assert res.get("comment_added") is False
    assert "no-such-comment" in res["message"]


def test_add_comment_reply_via_parent_name_skips_search():
    """parent_name is the reply path: no text search, ParentName = immediate parent, not Resolved."""
    from plugin.writer.specialized.comments import AddComment

    parent = MagicMock()
    parent.supportsService.return_value = True
    # B is itself a reply to A — we must parent the new comment to B, not walk to A.
    parent.getPropertyValue.side_effect = lambda p: {
        "Name": "B",
        "ParentName": "A",
        "Resolved": False,
    }.get(p, "")

    reply = MagicMock()
    reply.supportsService.return_value = True
    reply_text = MagicMock()
    reply.getPropertyValue.side_effect = lambda p: {
        "Name": "C",
        "ParentName": "B",
        "TextRange": reply_text,
    }.get(p, "")

    doc = MagicMock()
    doc.createInstance.return_value = reply
    calls = {"n": 0}

    def _enum():
        calls["n"] += 1
        if calls["n"] <= 2:
            return FakeUnoEnum([parent])
        return FakeUnoEnum([parent, reply])

    doc.getTextFields.return_value.createEnumeration.side_effect = _enum
    doc_text = MagicMock()
    doc.getText.return_value = doc_text
    host = MagicMock()
    parent.getAnchor.return_value.getText.return_value = host

    with patch("plugin.writer.specialized.comments._set_annotation_date"):
        res = AddComment().execute(
            MagicMock(doc=doc),
            content="approved",
            parent_name="B",
            search="should-be-ignored",
            author="WriterAgent",
        )
    assert res["status"] == "ok", res
    assert res["name"] == "C"
    assert res["parent_name"] == "B"
    assert res["comment_added"] is True
    doc.findFirst.assert_not_called()
    reply.setPropertyValue.assert_any_call("ParentName", "B")
    assert not any(c[0][0] == "Resolved" for c in reply.setPropertyValue.call_args_list)
    parent.setPropertyValue.assert_not_called()
    host.insertTextContent.assert_called_once()
    _cursor, _field, absorb = host.insertTextContent.call_args[0]
    assert absorb is False
    doc_text.insertTextContent.assert_not_called()


def test_ensure_annotation_name_assigns_when_empty():
    from plugin.writer.specialized.comments import _ensure_annotation_name

    field = MagicMock()
    field.getPropertyValue.return_value = ""
    name = _ensure_annotation_name(field, ["__Annotation__1_1"])
    assert name.startswith("__Annotation__")
    assert name != "__Annotation__1_1"
    field.setPropertyValue.assert_called_once_with("Name", name)

# ---- D4: comment_add span / occurrence / author -----------------------------


def _fields_that_grow():
    """getTextFields mock: empty on first enumeration, one Annotation after insert."""
    calls = {"n": 0}
    field = MagicMock()
    field.supportsService.return_value = True
    fields = MagicMock()

    def _enum():
        calls["n"] += 1
        return FakeUnoEnum([] if calls["n"] == 1 else [field])

    fields.createEnumeration.side_effect = _enum
    return fields


def test_add_comment_occurrence_author_and_span():
    from plugin.writer.specialized.comments import AddComment

    doc = MagicMock()
    first, second = MagicMock(), MagicMock()
    second.getString.return_value = "second hit"
    second.getText.return_value = mtext = MagicMock()
    cursor = MagicMock()
    mtext.createTextCursorByRange.return_value = cursor
    doc.findFirst.return_value = first
    doc.findNext.return_value = second
    doc.getTextFields.return_value = _fields_that_grow()
    ctx = SimpleNamespace(doc=doc)
    with patch("plugin.writer.specialized.comments._set_annotation_date"):
        res = AddComment().execute(ctx, content="note", search="hit", occurrence=1, author="Rev")
    assert res["status"] == "ok" and res["author"] == "Rev" and res["anchor_text"] == "second hit"
    # Assert spanning-anchor insert: cursor covers found, absorb=True.
    mtext.createTextCursorByRange.assert_called_once_with(second.getStart.return_value)
    cursor.gotoRange.assert_called_once_with(second.getEnd.return_value, True)
    mtext.insertTextContent.assert_called_once_with(cursor, doc.createInstance.return_value, True)


def test_add_comment_errors_when_annotation_does_not_register():
    from plugin.writer.specialized.comments import AddComment

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = "hit"
    found.getText.return_value = MagicMock()
    doc.findFirst.return_value = found
    empty = MagicMock()
    empty.createEnumeration.side_effect = lambda: FakeUnoEnum([])
    doc.getTextFields.return_value = empty
    res = AddComment().execute(SimpleNamespace(doc=doc), content="note", search="hit", author="WriterAgent", occurrence=0)
    assert res["status"] == "error" and res["comment_added"] is False and res["matched"] is True
    assert res["code"] == "TOOL_EXECUTION_ERROR"


def test_add_comment_not_found_at_occurrence():
    from plugin.writer.specialized.comments import AddComment

    doc = MagicMock()
    doc.findFirst.return_value = MagicMock()
    doc.findNext.return_value = None
    res = AddComment().execute(SimpleNamespace(doc=doc), content="n", search="x", occurrence=3, author="WriterAgent")
    assert res["status"] == "error" and res["comment_added"] is False


# ---- 4) delete_comment miss is an error ---------------------------------------

def test_delete_comment_not_found_is_error():
    from plugin.writer.specialized.comments import CommentDelete

    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    ctx = MagicMock()
    ctx.doc = doc
    res = CommentDelete().execute(ctx, name="nope")
    assert res["status"] == "error" and res["code"] == "COMMENT_NOT_FOUND"
    assert res["deleted"] == 0
    assert "comment_list" in res["message"]


def _make_comment_field(name: str, parent: str = "", author: str = "", host: Any = None):
    field = MagicMock()
    field.supportsService.return_value = True
    field.getPropertyValue.side_effect = lambda prop: {
        "Name": name,
        "ParentName": parent,
        "Author": author,
    }.get(prop, "")
    if host is not None:
        field.getAnchor.return_value.getText.return_value = host
    return field


def _setup_mock_undo_manager(doc: Any) -> MagicMock:
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    entered: dict[str, str] = {}
    mgr.enterUndoContext.side_effect = lambda t: entered.__setitem__("title", t)
    mgr.getAllUndoActionTitles.side_effect = lambda: (entered.get("title"),) if "title" in entered else ()
    doc.getUndoManager.return_value = mgr
    return mgr


@pytest.mark.parametrize(
    "specs, kwargs, removed_indices",
    [
        pytest.param(
            [("A", "", "AuthorA"), ("B", "A", "AuthorB"), ("C", "B", "AuthorC"), ("D", "", "AuthorD")],
            {"name": "A"},
            [0, 1, 2],
            id="by_name_removes_thread_chain",
        ),
        pytest.param(
            [("A", "", "AuthorA"), ("B", "A", "AuthorB"), ("C", "B", "AuthorC"), ("D", "", "AuthorD")],
            {"name": "B"},
            [1, 2],
            id="by_name_removes_subthread_only",
        ),
        pytest.param(
            [("A", "", "AuthorA"), ("", "A", "AuthorBlank"), ("E", "", "AuthorE")],
            {"name": "A"},
            [0, 1],
            id="blank_name_reply_removed_and_other_root_stays",
        ),
        pytest.param(
            [("Root", "", "Z"), ("Reply", "Root", "Other")],
            {"author": "Z"},
            [0],
            id="by_author_removes_matching_author_only",
        ),
        pytest.param(
            [("A", "", "Other"), ("B", "A", "Z"), ("OtherZ", "", "Z"), ("D", "", "Other")],
            {"name": "A", "author": "Z"},
            [0, 1, 2],
            id="name_and_author_union_each_field_once",
        ),
    ],
)
def test_delete_comment_thread_selection(
    specs: list[tuple[str, str, str]],
    kwargs: dict[str, str],
    removed_indices: list[int],
) -> None:
    from plugin.writer.specialized.comments import CommentDelete

    doc = MagicMock()
    doc.getPropertyValue.return_value = False  # RecordChanges off: a plain delete
    _setup_mock_undo_manager(doc)
    text_obj = MagicMock()
    doc.getText.return_value = text_obj
    host = MagicMock()
    fields = [_make_comment_field(name, parent, author, host=host) for name, parent, author in specs]
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum(fields)
    ctx = MagicMock(doc=doc)

    res = CommentDelete().execute(ctx, **kwargs)
    assert res == {"status": "ok", "deleted": len(removed_indices)}
    assert host.removeTextContent.call_args_list == [call(fields[idx]) for idx in removed_indices]
    text_obj.removeTextContent.assert_not_called()


def test_comment_resolve_miss_returns_error():
    from plugin.writer.specialized.comments import CommentResolve

    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.return_value = FakeUnoEnum([])
    ctx = MagicMock(doc=doc)

    res = CommentResolve().execute(ctx, name="missing", author="AI")
    assert res["status"] == "error"
    assert res["code"] == "COMMENT_NOT_FOUND"


def test_comment_resolve_reply_insert_uses_anchor_host():
    from plugin.writer.specialized.comments import CommentResolve

    doc = MagicMock()
    _setup_mock_undo_manager(doc)
    body_text = MagicMock(name="body_text")
    doc.getText.return_value = body_text

    inserted = [False]
    host = MagicMock(name="cell_host")
    host.insertTextContent.side_effect = lambda *a, **k: inserted.__setitem__(0, True)

    field = _make_comment_field("target", host=host)
    reply_field = MagicMock(name="reply_field")
    reply_field.supportsService.return_value = True
    reply_text = MagicMock()
    reply_field.getPropertyValue.side_effect = lambda p: reply_text if p == "TextRange" else "ReplyName"
    doc.createInstance.return_value = reply_field

    doc.getTextFields.return_value.createEnumeration.side_effect = (
        lambda: FakeUnoEnum([field, reply_field]) if inserted[0] else FakeUnoEnum([field])
    )

    ctx = MagicMock(doc=doc)
    with patch("plugin.writer.specialized.comments._set_annotation_date"):
        res = CommentResolve().execute(ctx, name="target", resolution="Fixed", author="AI")
    assert res["status"] == "ok"
    assert res.get("reply_name") == "ReplyName"
    host.insertTextContent.assert_called_once()
    body_text.insertTextContent.assert_not_called()


def test_comment_resolve_assigns_non_empty_name():
    from plugin.writer.specialized.comments import CommentResolve

    doc = MagicMock()
    _setup_mock_undo_manager(doc)
    inserted = [False]
    host = MagicMock()
    host.insertTextContent.side_effect = lambda *a, **k: inserted.__setitem__(0, True)

    field = _make_comment_field("target", host=host)
    reply_field = MagicMock(name="reply_field")
    reply_field.supportsService.return_value = True
    assigned = {}

    reply_text = MagicMock()

    def get_prop(p):
        if p == "Name":
            return assigned.get("Name", "")
        if p == "TextRange":
            return reply_text
        return ""

    def set_prop(p, v):
        assigned[p] = v

    reply_field.getPropertyValue.side_effect = get_prop
    reply_field.setPropertyValue.side_effect = set_prop
    doc.createInstance.return_value = reply_field

    doc.getTextFields.return_value.createEnumeration.side_effect = (
        lambda: FakeUnoEnum([field, reply_field]) if inserted[0] else FakeUnoEnum([field])
    )
    ctx = MagicMock(doc=doc)

    with patch("plugin.writer.specialized.comments._set_annotation_date"):
        res = CommentResolve().execute(ctx, name="target", resolution="Done", author="AI")
    assert res["status"] == "ok"
    assert "Name" in assigned
    assert assigned["Name"].startswith("__Annotation__")
    assert res.get("reply_name") == assigned["Name"]


def test_add_comment_search_uses_find_occurrence_range():
    from plugin.writer.search import MatchMode
    from plugin.writer.specialized.comments import AddComment

    doc = MagicMock()
    ctx = SimpleNamespace(doc=doc)
    match_range = MagicMock()
    match_range.getString.return_value = "found text"
    mtext = MagicMock()
    match_range.getText.return_value = mtext
    doc.getTextFields.return_value = _fields_that_grow()

    with patch("plugin.writer.search.find_occurrence_range", return_value=(match_range, MatchMode(True, False))) as mock_find, \
         patch("plugin.writer.search.find_all_ranges") as mock_find_all, \
         patch("plugin.writer.specialized.comments._set_annotation_date"):
        res = AddComment().execute(ctx, content="test note", search="find me", occurrence=1, author="WriterAgent")

    assert res["status"] == "ok"
    mock_find.assert_called_once_with(doc, "find me", occurrence=1, case_sensitive=None)
    mock_find_all.assert_not_called()


def test_add_comment_case_sensitive_distinguishes_cased_occurrences():
    """Two occurrences differing only by case: omitted case_sensitive tries exact first,
    while case_sensitive=False hits the case-insensitive occurrence."""
    from plugin.writer.search import MatchMode
    from plugin.writer.specialized.comments import AddComment

    doc = MagicMock()
    ctx = SimpleNamespace(doc=doc)

    range_insensitive = MagicMock()
    range_insensitive.getString.return_value = "The board approved"
    range_insensitive.getText.return_value = MagicMock()

    range_exact = MagicMock()
    range_exact.getString.return_value = "the board approved"
    range_exact.getText.return_value = MagicMock()

    def fake_find(d, text, *, occurrence=0, case_sensitive=None):
        if case_sensitive is False:
            return range_insensitive, MatchMode(False, False)
        return (range_exact, MatchMode(True, False)) if text == "the board approved" else (None, MatchMode(False, False))

    with patch("plugin.writer.search.find_occurrence_range", side_effect=fake_find), \
         patch("plugin.writer.specialized.comments._set_annotation_date"):
        doc.getTextFields.return_value = _fields_that_grow()
        res_default = AddComment().execute(ctx, content="note", search="the board approved", author="WriterAgent", occurrence=0)
        assert res_default["status"] == "ok"
        assert res_default["anchor_text"] == "the board approved"

        doc.getTextFields.return_value = _fields_that_grow()
        res_insensitive = AddComment().execute(ctx, content="note", search="the board approved", case_sensitive=False, author="WriterAgent", occurrence=0)
        assert res_insensitive["status"] == "ok"
        assert res_insensitive["anchor_text"] == "The board approved"


def test_add_comment_search_index_error_and_none_return_not_found():
    from plugin.writer.search import MatchMode, OccurrenceOutOfRange
    from plugin.writer.specialized.comments import AddComment

    doc = MagicMock()
    doc.getDrawPage.return_value = None
    ctx = SimpleNamespace(doc=doc)

    with patch("plugin.writer.search.find_occurrence_range", side_effect=OccurrenceOutOfRange("out of range", MatchMode(False, False))):
        res_idx = AddComment().execute(ctx, content="note", search="hit", occurrence=3, author="WriterAgent")
    assert res_idx["status"] == "error"
    assert res_idx["code"] == "OCCURRENCE_OUT_OF_RANGE"
    assert res_idx["message"] == "out of range"
    assert res_idx["matched"] is False
    assert res_idx["comment_added"] is False

    with patch("plugin.writer.search.find_occurrence_range", return_value=(None, MatchMode(False, False))):
        res_none = AddComment().execute(ctx, content="note", search="missing", occurrence=0, author="WriterAgent")
    assert res_none["status"] == "error"
    assert res_none["code"] == "OLD_CONTENT_NOT_FOUND"
    assert res_none["message"].startswith("search not found in document")
    assert res_none["matched"] is False
    assert res_none["comment_added"] is False


def test_comment_resolve_failed_reply_insert_does_not_set_resolved():
    from plugin.writer.specialized.comments import CommentResolve

    doc = MagicMock()
    _setup_mock_undo_manager(doc)
    field = _make_comment_field("target", host=MagicMock())
    doc.createInstance.return_value = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field])
    ctx = MagicMock(doc=doc)

    with patch("plugin.writer.specialized.comments._set_annotation_date"):
        res = CommentResolve().execute(ctx, name="target", resolution="Failed to register", author="AI")
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert "did not register an annotation" in res["message"]
    for call_item in field.setPropertyValue.call_args_list:
        assert call_item[0][0] != "Resolved"


def test_comments_none_author_and_content_do_not_raise():
    from plugin.writer.specialized.comments import CommentList, CommentScanTasks, CommentCheckStop

    field = MagicMock()
    field.supportsService.return_value = True
    field.getPropertyValue.side_effect = lambda p: {
        "Author": None,
        "Content": None,
        "Name": "c1",
        "ParentName": None,
        "Resolved": False,
        "DateTimeValue": SimpleNamespace(Year=2026, Month=1, Day=2, Hours=3, Minutes=4),
    }.get(p, None)
    anchor = MagicMock()
    anchor.getString.return_value = ""
    anchor.getText.return_value = MagicMock()
    field.getAnchor.return_value = anchor

    doc = MagicMock()
    doc.getText.return_value = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field])
    doc_svc = MagicMock()
    doc_svc.get_paragraph_ranges.return_value = []
    ctx = MagicMock(doc=doc)
    ctx.services.document = doc_svc

    # 1. CommentList with author filter
    list_res = CommentList().execute(ctx, author_filter="test", start_index=0, max_comments=100)
    assert list_res["status"] == "ok"
    assert list_res["comments"] == []

    # 2. _comment_scan_tasks
    scan_res = CommentScanTasks().execute(ctx, unresolved_only=True)
    assert scan_res["status"] == "ok"
    assert scan_res["count"] == 0

    # 3. _comment_check_stop
    stop_res = CommentCheckStop().execute(ctx)
    assert stop_res["status"] == "ok"
    assert stop_res["should_stop"] is False


def test_comment_list_disposal_is_document_disposed():
    tool = CommentList()
    ctx = MagicMock()
    ctx.doc.getTextFields.side_effect = DocumentDisposedError("gone")
    res = tool.execute_safe(ctx, start_index=0, max_comments=100)
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_comment_check_stop_whole_value():
    from plugin.writer.specialized.comments import CommentCheckStop

    def make_field(author: str, content: str, resolved: bool = False):
        f = MagicMock()
        f.supportsService.return_value = True
        f.getPropertyValue.side_effect = lambda prop: {
            "Content": content,
            "Resolved": resolved,
            "Author": author,
        }.get(prop, "")
        return f

    # 1. Nonstop and Stop logging do not trip stop
    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([
        make_field("MCP-WORKFLOW", "Status: nonstop\nTask: Stop logging"),
    ])
    ctx = MagicMock(doc=doc)
    res = CommentCheckStop().execute(ctx)
    assert res["should_stop"] is False
    assert res["workflow_stop"] is False

    # 2. Status: pause trips stop
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([
        make_field("MCP-WORKFLOW", "Status: pause"),
    ])
    res = CommentCheckStop().execute(ctx)
    assert res["should_stop"] is True
    assert res["workflow_stop"] is True

    # 3. Bare stop line trips stop
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([
        make_field("MCP-WORKFLOW", "step: 1\nstop"),
    ])
    res = CommentCheckStop().execute(ctx)
    assert res["should_stop"] is True
    assert res["workflow_stop"] is True

    # 4. Unresolved STOP now comment sets stop_signals
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([
        make_field("Reviewer", "STOP now please", resolved=False),
    ])
    res = CommentCheckStop().execute(ctx)
    assert res["should_stop"] is True
    assert res["workflow_stop"] is False
    assert len(res["stop_signals"]) == 1
    assert res["stop_signals"][0]["author"] == "Reviewer"


def test_read_annotation_unconfirmed_zero_omits_paragraph_index():
    from plugin.writer.specialized.comments import _read_annotation

    anchor = MagicMock()
    anchor.getString.return_value = "hello"
    text_obj = MagicMock()
    anchor.getText.return_value = text_obj
    field = MagicMock()
    field.getAnchor.return_value = anchor
    field.getPropertyValue.side_effect = lambda p: {
        "Author": "User",
        "Content": "Comment",
        "DateTimeValue": SimpleNamespace(Year=2026, Month=1, Day=2, Hours=3, Minutes=4),
    }.get(p, "")
    doc_svc = MagicMock()
    doc_svc.find_paragraph_for_range.return_value = None

    labeler = MagicMock()
    labeler.describe.return_value = "body"
    with patch("plugin.writer.specialized.comments.uno_same", return_value=True):
        entry = _read_annotation(field, [], text_obj, doc_svc, MagicMock(), MagicMock(), [], labeler)

    assert "paragraph_index" not in entry


def test_comment_list_isolates_bad_comment():
    field_good = MagicMock()
    field_good.supportsService.return_value = True
    field_good.getPropertyValue.side_effect = lambda p: {
        "Author": "Alice",
        "Content": "Looks good",
        "Name": "c1",
        "DateTimeValue": SimpleNamespace(Year=2026, Month=1, Day=2, Hours=3, Minutes=4),
    }.get(p, "")
    anchor_good = MagicMock()
    anchor_good.getString.return_value = "good"
    field_good.getAnchor.return_value = anchor_good

    field_bad = MagicMock()
    field_bad.supportsService.return_value = True
    field_bad.getPropertyValue.side_effect = RuntimeError("corrupted comment")

    doc = MagicMock()
    doc.getText.return_value = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field_bad, field_good])
    doc_svc = MagicMock()
    doc_svc.get_paragraph_ranges.return_value = []
    ctx = MagicMock(doc=doc)
    ctx.services.document = doc_svc

    res = CommentList().execute(ctx, start_index=0, max_comments=100)
    assert res["status"] == "ok"
    assert res["count"] == 2
    assert res["comments"][0]["stale"] is True
    assert "corrupted comment" in res["comments"][0]["error"]
    assert res["comments"][1]["author"] == "Alice"


def test_comment_list_propagates_real_disposal_from_item():
    field_bad = MagicMock()
    field_bad.supportsService.return_value = True
    field_bad.getPropertyValue.side_effect = DocumentDisposedError("doc closed")

    doc = MagicMock()
    doc.getText.return_value = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field_bad])
    doc_svc = MagicMock()
    doc_svc.get_paragraph_ranges.return_value = []
    ctx = MagicMock(doc=doc)
    ctx.services.document = doc_svc

    res = CommentList().execute_safe(ctx, start_index=0, max_comments=100)
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_comment_list_per_property_try_keeps_good_properties():
    field = MagicMock()
    field.supportsService.return_value = True

    def get_prop(p):
        if p == "Content":
            raise RuntimeError("content failed")
        if p == "Author":
            return "Alice"
        if p == "DateTimeValue":
            return None
        return ""

    field.getPropertyValue.side_effect = get_prop
    doc = MagicMock()
    doc.getText.return_value = MagicMock()

    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field])
    doc_svc = MagicMock()
    doc_svc.get_paragraph_ranges.return_value = []
    ctx = MagicMock(doc=doc)
    ctx.services.document = doc_svc

    res = CommentList().execute(ctx, start_index=0, max_comments=100)
    assert res["status"] == "ok"
    assert len(res["comments"]) == 1
    assert res["comments"][0]["author"] == "Alice"
    assert "stale" not in res["comments"][0]


def test_read_annotation_disposal_propagates():
    from plugin.writer.specialized.comments import _read_annotation

    field = MagicMock()
    field.getPropertyValue.side_effect = DocumentDisposedError("doc closed")
    with pytest.raises(DocumentDisposedError):
        _read_annotation(field, [], MagicMock(), MagicMock(), MagicMock(), MagicMock(), [], MagicMock())


def test_add_comment_empty_content_errors_without_search(monkeypatch):
    from plugin.writer.specialized.comments import AddComment

    searched = False

    def fake_find(*_args, **_kwargs):
        nonlocal searched
        searched = True
        return []

    monkeypatch.setattr("plugin.writer.search.find_all_ranges", fake_find)
    ctx = MagicMock()
    tool = AddComment()
    res = tool.execute(ctx, content="", search="hello")
    assert res["status"] == "error"
    assert "Provide content" in res["message"]
    assert not searched


def test_reply_and_resolve_call_shared_helper(monkeypatch):
    from plugin.writer.specialized import comments

    helper_calls = []

    def fake_insert_reply(doc, parent, parent_name, content, author):
        helper_calls.append((parent_name, content, author))
        if content == "fail":
            raise comments._ReplyNotRegistered("insert error")
        return "new_reply_name"

    monkeypatch.setattr(comments, "_insert_annotation_reply", fake_insert_reply)

    # 1. AddComment reply path
    target = MagicMock()
    monkeypatch.setattr(comments, "iter_annotations", lambda doc: [target])
    target.getPropertyValue.side_effect = lambda p: "c1" if p == "Name" else None
    ctx = MagicMock()
    _setup_mock_undo_manager(ctx.doc)
    add_res = comments.AddComment().execute(ctx, content="my reply", parent_name="c1", author="Author1")
    assert add_res["status"] == "ok"
    assert add_res["comment_added"] is True
    assert add_res["name"] == "new_reply_name"
    assert helper_calls[-1] == ("c1", "my reply", "Author1")

    add_fail = comments.AddComment().execute(ctx, content="fail", parent_name="c1", author="Author1")
    assert add_fail["status"] == "error"
    assert add_fail["code"] == "TOOL_EXECUTION_ERROR"
    assert add_fail["parent_name"] == "c1"
    assert add_fail["comment_added"] is False

    # 2. CommentResolve failure does not set Resolved
    target.reset_mock()
    monkeypatch.setattr(comments, "iter_annotations", lambda doc: [target])
    target.getPropertyValue.side_effect = lambda p: "c1" if p == "Name" else None
    resolve_fail = comments.CommentResolve().execute(ctx, name="c1", resolution="fail", author="AI")
    assert resolve_fail["status"] == "error"
    assert "comment_added" not in resolve_fail
    target.setPropertyValue.assert_not_called()

    # 3. CommentResolve success sets Resolved
    target.reset_mock()
    monkeypatch.setattr(comments, "iter_annotations", lambda doc: [target])
    target.getPropertyValue.side_effect = lambda p: "c1" if p == "Name" else None
    resolve_ok = comments.CommentResolve().execute(ctx, name="c1", resolution="resolved it", author="AI")
    assert resolve_ok["status"] == "ok"
    assert resolve_ok["resolved"] is True
    assert resolve_ok["reply_name"] == "new_reply_name"
    assert "comment_added" not in resolve_ok
    target.setPropertyValue.assert_called_once_with("Resolved", True)


def test_comment_delete_second_removal_raises_rolls_back():
    from plugin.writer.specialized.comments import CommentDelete

    doc = MagicMock()
    mgr = _setup_mock_undo_manager(doc)
    host = MagicMock()
    field_a = _make_comment_field("A", "", "AuthorA", host=host)
    field_b = _make_comment_field("B", "A", "AuthorB", host=host)

    def remove_side_effect(field):
        if field == field_b:
            raise RuntimeError("remove failed")

    host.removeTextContent.side_effect = remove_side_effect

    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field_a, field_b])
    ctx = MagicMock(doc=doc)

    res = CommentDelete().execute(ctx, name="A")
    assert res["status"] == "error"
    assert res["deleted"] == 0
    assert "rolled back" in res["message"]
    mgr.undo.assert_called_once()


def test_comment_delete_locked_undo_manager():
    from plugin.writer.specialized.comments import CommentDelete

    doc = MagicMock()
    mgr = _setup_mock_undo_manager(doc)
    mgr.isLocked.return_value = True
    host = MagicMock()
    field_a = _make_comment_field("A", "", "AuthorA", host=host)
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field_a])
    ctx = MagicMock(doc=doc)

    res = CommentDelete().execute(ctx, name="A")
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    host.removeTextContent.assert_not_called()


def test_comment_resolve_locked_undo_manager():
    from plugin.writer.specialized.comments import CommentResolve

    doc = MagicMock()
    mgr = _setup_mock_undo_manager(doc)
    mgr.isLocked.return_value = True
    field = _make_comment_field("target")
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field])
    ctx = MagicMock(doc=doc)

    res = CommentResolve().execute(ctx, name="target", author="AI")
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    field.setPropertyValue.assert_not_called()


def test_comment_list_author_filter_skips_location_helper_on_mismatch():
    doc = MagicMock()
    field_match = MagicMock()
    field_match.supportsService.return_value = True
    field_match.getPropertyValue.side_effect = lambda p: "Alice" if p == "Author" else ""

    field_mismatch = MagicMock()
    field_mismatch.supportsService.return_value = True
    field_mismatch.getPropertyValue.side_effect = lambda p: "Bob" if p == "Author" else ""

    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field_mismatch, field_match])

    doc_svc = MagicMock()
    doc_svc.get_paragraph_ranges.return_value = []
    ctx = MagicMock(doc=doc)
    ctx.services.document = doc_svc

    with patch("plugin.writer.specialized.comments._read_annotation", return_value={"author": "Alice"}) as mock_read:
        res = CommentList().execute(ctx, author_filter="Alice", start_index=0, max_comments=100)

    assert res["count"] == 1
    assert mock_read.call_count == 1
    assert mock_read.call_args[0][0] == field_match


def test_comment_scan_tasks_reraises_disposal():
    from plugin.writer.specialized.comments import CommentScanTasks

    doc = MagicMock()
    field = MagicMock()
    field.supportsService.return_value = True
    field.getPropertyValue.side_effect = DocumentDisposedError("disposed on Content")
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field])

    doc_svc = MagicMock()
    doc_svc.get_paragraph_ranges.return_value = []
    ctx = MagicMock(doc=doc)
    ctx.services.document = doc_svc

    with pytest.raises(DocumentDisposedError):
        CommentScanTasks().execute(ctx, unresolved_only=True)

    # Disposed on Resolved property
    field2 = MagicMock()
    field2.supportsService.return_value = True

    def get_prop(p):
        if p == "Content":
            return "TODO-AI: fix this"
        if p == "Resolved":
            raise DocumentDisposedError("disposed on Resolved")
        return ""

    field2.getPropertyValue.side_effect = get_prop
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field2])

    with pytest.raises(DocumentDisposedError):
        CommentScanTasks().execute(ctx, unresolved_only=True)


def test_comment_list_without_annotations_skips_paragraph_scan():
    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([])
    ctx = MagicMock(doc=doc)
    res = CommentList().execute(ctx, author_filter="Rev", start_index=0, max_comments=100)
    assert res == {
        "status": "ok",
        "comments": [],
        "count": 0,
        "has_more": False,
        "filtered_by": "Rev",
    }
    ctx.services.document.get_paragraph_ranges.assert_not_called()


def test_comment_scan_tasks_without_annotations_skips_paragraph_scan():
    from plugin.writer.specialized.comments import CommentScanTasks

    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([])
    ctx = MagicMock(doc=doc)
    assert CommentScanTasks().execute(ctx, unresolved_only=True) == {"status": "ok", "tasks": [], "count": 0}
    ctx.services.document.get_paragraph_ranges.assert_not_called()


def test_add_comment_reads_document_assigned_name():
    from plugin.writer.specialized.comments import AddComment

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = "hit"
    found.getText.return_value = MagicMock()
    doc.findFirst.return_value = found
    listed = MagicMock()
    listed.supportsService.return_value = True
    listed.getPropertyValue.side_effect = lambda p: "LO_NAME" if p == "Name" else ""
    calls = {"n": 0}

    def _enum():
        calls["n"] += 1
        return FakeUnoEnum([] if calls["n"] == 1 else [listed])

    doc.getTextFields.return_value.createEnumeration.side_effect = _enum
    annotation = doc.createInstance.return_value
    annotation_text = MagicMock()
    annotation.getPropertyValue.side_effect = lambda p: annotation_text if p == "TextRange" else ""
    with patch("plugin.writer.specialized.comments._set_annotation_date"):
        res = AddComment().execute(SimpleNamespace(doc=doc), content="note", search="hit", author="WriterAgent", occurrence=0)
    assert res["status"] == "ok", res
    assert res["name"] == "LO_NAME"


def test_add_comment_reply_reads_assigned_name():
    from plugin.writer.specialized.comments import AddComment

    parent = MagicMock()
    parent.supportsService.return_value = True
    parent.getPropertyValue.side_effect = lambda p: {"Name": "P"}.get(p, "")
    parent.getAnchor.return_value.getText.return_value = MagicMock()
    reply = MagicMock()
    reply.supportsService.return_value = True
    reply_text = MagicMock()
    reply.getPropertyValue.side_effect = lambda p: {"Name": "R", "TextRange": reply_text}.get(p, "")
    doc = MagicMock()
    doc.createInstance.return_value = reply
    calls = {"n": 0}

    def _enum():
        calls["n"] += 1
        return FakeUnoEnum([parent]) if calls["n"] <= 2 else FakeUnoEnum([parent, reply])

    doc.getTextFields.return_value.createEnumeration.side_effect = _enum
    with patch("plugin.writer.specialized.comments._set_annotation_date"):
        res = AddComment().execute(MagicMock(doc=doc), content="r", parent_name="P", author="WriterAgent")
    assert res["status"] == "ok", res
    assert res["name"] == "R"


def test_comment_list_paging_and_author_filter_order():
    from plugin.writer.specialized import comments as comments_mod

    fields = [
        _make_comment_field("n0", author="Bot"),
        _make_comment_field("n1", author="Other"),
        _make_comment_field("n2", author="Other"),
    ]
    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum(fields)
    ctx = MagicMock(doc=doc)

    def _reader(field: Any) -> dict[str, Any]:
        return {
            "name": field.getPropertyValue("Name"),
            "author": field.getPropertyValue("Author"),
        }

    with patch.object(comments_mod, "_annotation_reader", lambda _ctx, *_args: _reader):
        page1 = CommentList().execute(ctx, start_index=0, max_comments=2)
        assert page1["count"] == 2
        assert page1["has_more"] is True
        assert page1["next_index"] == 2

        page2 = CommentList().execute(ctx, start_index=2, max_comments=2)
        assert page2["count"] == 1
        assert page2["has_more"] is False
        assert "next_index" not in page2

        filtered = CommentList().execute(ctx, author_filter="Bot", start_index=0, max_comments=1)
        assert filtered["count"] == 1
        assert filtered["comments"][0]["author"] == "Bot"
        assert filtered["has_more"] is False

        clamped = CommentList().execute(ctx, start_index=-5, max_comments=0)
        assert clamped["count"] == 1

        clamped_neg = CommentList().execute(ctx, start_index=0, max_comments=-5)
        assert clamped_neg["count"] == 1


def test_comment_edit_replaces_annotation_with_textrange_paragraphs():
    from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
    from plugin.writer.specialized.comments import CommentEdit

    host = MagicMock()
    dt = SimpleNamespace(Year=2026, Month=3, Day=4, Hours=5, Minutes=6)
    field = MagicMock()
    field.supportsService.return_value = True
    field.getAnchor.return_value.getText.return_value = host
    field.getPropertyValue.side_effect = lambda prop: {
        "Name": "C1",
        "ParentName": "P0",
        "ParaIdParent": "1A",
        "Author": "A",
        "Resolved": True,
        "DateTimeValue": dt,
    }.get(prop, "")

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    _setup_mock_undo_manager(doc)
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field])
    ctx = MagicMock(doc=doc)

    res = CommentEdit().execute(ctx, name="C1", content="Line 1\nLine 2")
    assert res["status"] == "ok"
    replacement = doc.createInstance.return_value
    replacement.setPropertyValue.assert_any_call("Author", "A")
    replacement.setPropertyValue.assert_any_call("Name", "C1")
    replacement.setPropertyValue.assert_any_call("ParentName", "P0")
    replacement.setPropertyValue.assert_any_call("ParaIdParent", "1A")
    replacement.setPropertyValue.assert_any_call("Resolved", True)
    replacement.setPropertyValue.assert_any_call("DateTimeValue", dt)
    text_range = replacement.getPropertyValue.return_value
    cursor = text_range.createTextCursor.return_value
    text_range.insertString.assert_any_call(cursor, "Line 1", False)
    text_range.insertControlCharacter.assert_called_once_with(cursor, PARAGRAPH_BREAK, False)
    text_range.insertString.assert_any_call(cursor, "Line 2", False)
    host.removeTextContent.assert_called_once_with(field)
    host.insertTextContent.assert_called_once()


def test_comment_edit_sets_content_directly_while_recording():
    from plugin.writer.specialized.comments import CommentEdit

    field = _make_comment_field("C1", author="A")
    doc = MagicMock()
    doc.getPropertyValue.return_value = True
    _setup_mock_undo_manager(doc)
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field])
    ctx = MagicMock(doc=doc)

    res = CommentEdit().execute(ctx, name="C1", content="Line 1\nLine 2")
    assert res["status"] == "ok"
    field.setPropertyValue.assert_called_once_with("Content", "Line 1\nLine 2")
    doc.createInstance.assert_not_called()


def test_comment_edit_miss_and_empty_content():
    from plugin.writer.specialized.comments import CommentEdit

    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([])
    ctx = MagicMock(doc=doc)

    miss = CommentEdit().execute(ctx, name="missing", content="x")
    assert miss["code"] == "COMMENT_NOT_FOUND"

    empty = CommentEdit().execute(ctx, name="C1", content="")
    assert empty["status"] == "error"


def test_comment_edit_locked_undo_manager():
    from plugin.writer.specialized.comments import CommentEdit

    doc = MagicMock()
    mgr = _setup_mock_undo_manager(doc)
    mgr.isLocked.return_value = True
    field = _make_comment_field("target")
    doc.getTextFields.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([field])
    ctx = MagicMock(doc=doc)

    res = CommentEdit().execute(ctx, name="target", content="new")
    assert res["code"] == "UNDO_UNAVAILABLE"
    field.setPropertyValue.assert_not_called()


def test_comment_list_start_index_type_stops_at_validator():
    from plugin.framework.tool import prepare_tool_call

    ctx = MagicMock()
    ctx.doc_type = "writer"
    for bad_args in ({"start_index": "abc"}, {"max_comments": "nope"}):
        prep = prepare_tool_call(CommentList(), ctx, "comment_list", bad_args)
        assert prep.error is not None
        assert prep.error["code"] == "VALIDATION_ERROR"
