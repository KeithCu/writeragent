# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native LibreOffice tests for specialized comment tools."""

import os
import tempfile
import zipfile

import uno

from plugin.doc.text_helpers import iter_annotations
from plugin.framework.uno_context import create_property_value
from plugin.framework.config import get_config, save
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from tests.writer.doc_builders import find_first, recording_as, reloaded_as, reloaded_as_docx, reset_body, set_body_text
from plugin.writer.specialized.comments import (
    AddComment,
    CommentCheckStop,
    CommentDelete,
    CommentEdit,
    CommentList,
    CommentResolve,
    CommentWorkflowSet,
)


_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_W14 = 'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"'
_W15 = 'xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml"'
_MC = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" mc:Ignorable="w14 w15"'
_XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_REL_BASE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_CT_BASE = "application/vnd.openxmlformats-officedocument.wordprocessingml"


def _write_word_thread_docx(path):
    """Write a Word-shaped .docx: parent Alice with replies Bob1 and Bob2 (w15:paraIdParent)."""
    content_types = (
        _XML_HEAD
        + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="%s.document.main+xml"/>'
        '<Override PartName="/word/comments.xml" ContentType="%s.comments+xml"/>'
        '<Override PartName="/word/commentsExtended.xml" ContentType="%s.commentsExtended+xml"/>'
        "</Types>" % (_CT_BASE, _CT_BASE, _CT_BASE)
    )
    root_rels = (
        _XML_HEAD
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="%s/officeDocument" Target="word/document.xml"/>'
        "</Relationships>" % _REL_BASE
    )
    doc_rels = (
        _XML_HEAD
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="%s/comments" Target="comments.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.microsoft.com/office/2011/relationships/commentsExtended" '
        'Target="commentsExtended.xml"/>'
        "</Relationships>" % _REL_BASE
    )
    ids = (0, 1, 2)
    starts = "".join('<w:commentRangeStart w:id="%d"/>' % i for i in ids)
    ends = "".join(
        '<w:commentRangeEnd w:id="%d"/><w:r><w:commentReference w:id="%d"/></w:r>' % (i, i) for i in ids
    )
    document = (
        _XML_HEAD
        + '<w:document %s><w:body><w:p>%s<w:r><w:t>Clause one text.</w:t></w:r>%s</w:p></w:body></w:document>'
        % (_W, starts, ends)
    )
    authors = ("Alice", "Bob1", "Bob2")
    comments = _XML_HEAD + "<w:comments %s %s %s>" % (_W, _W14, _MC)
    for i in ids:
        comments += (
            '<w:comment w:id="%d" w:author="%s" w:date="2026-01-0%dT10:00:00Z" w:initials="X">'
            '<w:p w14:paraId="0000000%d" w14:textId="7777777%d"><w:r><w:annotationRef/></w:r>'
            "<w:r><w:t>Text %s</w:t></w:r></w:p></w:comment>"
            % (i, authors[i], i + 1, i + 1, i, authors[i])
        )
    comments += "</w:comments>"
    extended = (
        _XML_HEAD
        + "<w15:commentsEx %s %s %s>" % (_W15, _W14, _MC)
        + '<w15:commentEx w15:paraId="00000001" w15:done="0"/>'
        '<w15:commentEx w15:paraId="00000002" w15:paraIdParent="00000001" w15:done="0"/>'
        '<w15:commentEx w15:paraId="00000003" w15:paraIdParent="00000001" w15:done="0"/>'
        "</w15:commentsEx>"
    )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("word/_rels/document.xml.rels", doc_rels)
        z.writestr("word/document.xml", document)
        z.writestr("word/comments.xml", comments)
        z.writestr("word/commentsExtended.xml", extended)


def _load_hidden(ctx, path):
    desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    return desktop.loadComponentFromURL(
        uno.systemPathToFileUrl(path), "_blank", 0, (create_property_value("Hidden", True),)
    )


def _comments_by_author(tool_ctx):
    listed = CommentList().execute(tool_ctx, start_index=0, max_comments=50)
    assert listed.get("status") == "ok", listed
    return {c["author"]: c for c in listed["comments"]}


@native_test
def test_comment_edit_and_reply_keep_word_thread_in_docx_uno(ctx):
    """Editing a Word-origin parent and a reply, and adding a reply, keep the thread in a saved .docx."""
    with tempfile.TemporaryDirectory() as tmpdir:
        src = os.path.join(tmpdir, "word.docx")
        _write_word_thread_docx(src)
        doc = _load_hidden(ctx, src)
        try:
            tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
            names = {a: c["name"] for a, c in _comments_by_author(tool_ctx).items()}
            added = AddComment().execute(tool_ctx, content="AI reply", parent_name=names["Alice"], author="AI")
            assert added.get("status") == "ok", added
            edited_reply = CommentEdit().execute(tool_ctx, name=names["Bob1"], content="Edited reply")
            assert edited_reply.get("status") == "ok", edited_reply
            edited_parent = CommentEdit().execute(tool_ctx, name=names["Alice"], content="Edited parent")
            assert edited_parent.get("status") == "ok", edited_parent
            saved = reloaded_as_docx(ctx, doc)
            with saved as reloaded:
                with zipfile.ZipFile(saved.path) as z:
                    assert "word/commentsExtended.xml" in z.namelist()
                by_author = _comments_by_author(TestingFactory.create_context(doc=reloaded, ctx=ctx, env="native"))
                parent_name = by_author["Alice"]["name"]
                for author in ("Bob1", "Bob2", "AI"):
                    assert by_author[author]["parent_name"] == parent_name, (author, by_author)
                assert by_author["Alice"]["content"] == "Edited parent"
                assert by_author["Bob1"]["content"] == "Edited reply"
        finally:
            TestingFactory.close_doc(doc)


@native_test
@with_native_doc("writer")
def test_comment_edit_keeps_odt_thread_in_docx_uno(ctx, doc):
    """A thread made in LibreOffice and reloaded from ODT stays threaded after its parent is edited."""
    set_body_text(doc, "Clause one text.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    parent = AddComment().execute(tool_ctx, content="Parent", search="Clause one", author="Alice", occurrence=0)
    assert parent.get("status") == "ok", parent
    reply = AddComment().execute(tool_ctx, content="Reply", parent_name=parent["name"], author="Bob")
    assert reply.get("status") == "ok", reply
    with reloaded_as(ctx, doc, ".odt", "writer8") as odt:
        odt_ctx = TestingFactory.create_context(doc=odt, ctx=ctx, env="native")
        alice = _comments_by_author(odt_ctx)["Alice"]["name"]
        edited = CommentEdit().execute(odt_ctx, name=alice, content="Edited parent")
        assert edited.get("status") == "ok", edited
        with reloaded_as_docx(ctx, odt) as reloaded:
            by_author = _comments_by_author(TestingFactory.create_context(doc=reloaded, ctx=ctx, env="native"))
            assert by_author["Bob"]["parent_name"] == by_author["Alice"]["name"], by_author


@native_test
@with_native_doc("writer")
def test_comment_location_and_paragraph_index_uno(ctx, doc):
    """Footer comment has footer location and no paragraph_index; body comment has paragraph_index."""
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    cur.gotoStart(False)
    text.insertString(cur, "First paragraph in body text.", False)
    text.insertControlCharacter(cur, 0, False)  # PARAGRAPH_BREAK
    text.insertString(cur, "Second paragraph in body.", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    # Add a body comment via AddComment
    body_res = AddComment().execute(tool_ctx, content="Body comment", search="Second paragraph", author="WriterAgent", occurrence=0)
    assert body_res.get("status") == "ok", body_res

    # Enable footer and insert an annotation into the footer
    styles = doc.getStyleFamilies().getByName("PageStyles")
    style_name = "Standard" if styles.hasByName("Standard") else styles.getElementNames()[0]
    style = styles.getByName(style_name)
    style.setPropertyValue("FooterIsOn", True)
    footer_text = style.getPropertyValue("FooterText")
    footer_cur = footer_text.createTextCursor()
    footer_cur.setString("Footer text content")

    footer_annotation = doc.createInstance("com.sun.star.text.textfield.Annotation")
    footer_annotation.setPropertyValue("Author", "Tester")
    footer_annotation.setPropertyValue("Content", "Footer comment note")
    footer_text.insertTextContent(footer_cur, footer_annotation, False)

    listed = CommentList().execute(tool_ctx, start_index=0, max_comments=100)
    assert listed.get("status") == "ok", listed
    comments = listed.get("comments", [])

    body_entry = next((c for c in comments if c.get("content") == "Body comment"), None)
    assert body_entry is not None, "Body comment not found in comment_list"
    assert body_entry.get("location") == "body"
    assert "paragraph_index" in body_entry
    assert body_entry["paragraph_index"] == 1

    footer_entry = next((c for c in comments if c.get("content") == "Footer comment note"), None)
    assert footer_entry is not None, "Footer comment not found in comment_list"
    assert "footer" in footer_entry.get("location", "").lower()
    assert "paragraph_index" not in footer_entry


@native_test
@with_native_doc("writer")
def test_comment_resolve_reply_appears_with_name_uno(ctx, doc):
    """CommentResolve reply appears in comment_list with a non-empty name."""
    set_body_text(doc, "Some reviewable sentence here.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    add_res = AddComment().execute(tool_ctx, content="Needs fix", search="reviewable", author="WriterAgent", occurrence=0)
    assert add_res.get("status") == "ok", add_res
    parent_name = add_res["name"]
    assert parent_name, "Parent comment should have a name"

    resolve_res = CommentResolve().execute(
        tool_ctx, name=parent_name, resolution="Issue resolved cleanly", author="Resolver"
    )
    assert resolve_res.get("status") == "ok", resolve_res

    listed = CommentList().execute(tool_ctx, start_index=0, max_comments=100)
    assert listed.get("status") == "ok", listed
    comments = listed.get("comments", [])

    reply_entry = next((c for c in comments if c.get("content") == "Issue resolved cleanly"), None)
    assert reply_entry is not None, "Resolution reply not found in comment_list"
    assert reply_entry.get("parent_name") == parent_name
    assert reply_entry.get("name"), "Resolution reply must have a non-empty name"


@native_test
@with_native_doc("writer")
def test_add_comment_search_hits_nbsp_uno(ctx, doc):
    """comment_add search with normal space matches document text with NBSP."""
    set_body_text(doc, "Prefix text\u00a0with\u00a0nbsp and suffix.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    res = AddComment().execute(tool_ctx, content="Note on nbsp phrase", search="text with nbsp", author="WriterAgent", occurrence=0)
    assert res.get("status") == "ok", res
    assert res.get("matched") is True
    assert res.get("comment_added") is True
    assert "text\u00a0with\u00a0nbsp" in res.get("anchor_text", "")


@native_test
@with_native_doc("writer")
def test_comment_edit_preserves_metadata_uno(ctx, doc):
    set_body_text(doc, "Sentence for comment edit probe.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    add_res = AddComment().execute(tool_ctx, content="Original note", search="Sentence", author="WriterAgent", occurrence=0)
    assert add_res.get("status") == "ok", add_res
    name = add_res["name"]
    assert name

    before = CommentList().execute(tool_ctx, start_index=0, max_comments=100)
    entry = next(c for c in before["comments"] if c.get("name") == name)
    author = entry.get("author")
    date_before = entry.get("date")
    assert entry.get("resolved") is False

    edit_res = CommentEdit().execute(tool_ctx, name=name, content="Edited note")
    assert edit_res.get("status") == "ok", edit_res

    after = CommentList().execute(tool_ctx, start_index=0, max_comments=100)
    updated = next(c for c in after["comments"] if c.get("name") == name)
    assert updated.get("content") == "Edited note"
    assert updated.get("author") == author
    assert updated.get("resolved") is False
    assert updated.get("date") == date_before


@native_test
@with_native_doc("writer")
def test_comment_reads_hide_tracked_deletion_uno(ctx, doc):
    set_body_text(doc, "Body velha nova text")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(len("Body "), False)
    cur.goRight(len("velha "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    added = AddComment().execute(tool_ctx, content="Note", search="Body nova", author="WriterAgent", occurrence=0)
    assert added.get("status") == "ok", added
    assert added.get("anchor_text") == "Body nova"

    listed = CommentList().execute(tool_ctx, start_index=0, max_comments=10)
    assert listed.get("status") == "ok", listed
    assert listed["comments"][0]["anchor_preview"] == "Body nova"


@native_test
@with_native_doc("writer", reuse=False)
def test_comment_on_pending_insertion_warns_uno(ctx, doc):
    """A comment on another author's pending insertion stays behind as a point comment when that
    insertion is rejected, so the result warns."""
    reset_body(doc, ctx, "Alpha one.")
    with recording_as(doc, ctx, "Alice"):
        found = find_first(doc, "one")
        found.getText().insertString(found.getEnd(), " ALICE-NEW", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = AddComment().execute(tool_ctx, content="A remark", search="ALICE-NEW", author="WriterAgent", occurrence=0)
    assert res.get("status") == "ok", res
    assert res.get("warnings"), res
    plain = AddComment().execute(tool_ctx, content="Another", search="Alpha", author="WriterAgent", occurrence=0)
    assert plain.get("status") == "ok", plain
    assert "warnings" not in plain, plain


@native_test
@with_native_doc("writer", reuse=False)
def test_comment_delete_while_recording_warns_uno(ctx, doc):
    """A recorded comment deletion comes back on Reject without its text range, so the result warns."""
    reset_body(doc, ctx, "Alpha one.", "Beta two.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    added = AddComment().execute(tool_ctx, content="Bob says", search="two", author="Bob", occurrence=0)
    assert added.get("status") == "ok", added
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = CommentDelete().execute(tool_ctx, name=added["name"])
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert res.get("status") == "ok", res
    assert res.get("warnings"), res


@native_test
@with_native_doc("writer")
def test_comment_tools_say_whether_the_change_is_tracked_uno(ctx, doc):
    """Record mode: a comment is added directly and the result says so. User recording: a delete is struck, not gone."""
    set_body_text(doc, "Alpha beta gamma.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        added = AddComment().execute(tool_ctx, content="Check this", search="beta", author="WriterAgent", occurrence=0)
    finally:
        save({"doc.agent_edit_review_mode": prev})
    assert added["status"] == "ok", added
    assert added.get("tracked") is False and added.get("warning"), added

    doc.setPropertyValue("RecordChanges", True)
    try:
        deleted = CommentDelete().execute(tool_ctx, name=added["name"])
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert deleted["status"] == "ok", deleted
    assert deleted.get("tracked") is True and deleted.get("pending_review") is True, deleted
    assert "marked for deletion" in deleted["message"], deleted
    assert added["name"] in [field.getPropertyValue("Name") for field in iter_annotations(doc)]


@native_test
@with_native_doc("writer", reuse=False)
def test_comment_list_assigns_unique_names_and_empty_name_refuses_uno(ctx, doc):
    """Point comments without a selection get unique names from comment_list, and empty name is refused."""
    reset_body(doc, ctx, "Alpha paragraph.", "Beta paragraph.")
    text = doc.getText()
    for content, at_end in (("First point", False), ("Second point", True)):
        ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
        ann.setPropertyValue("Author", "Alice")
        ann.setPropertyValue("Content", content)
        cur = text.createTextCursor()
        cur.gotoEnd(False) if at_end else cur.gotoStart(False)
        text.insertTextContent(cur, ann, False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.setModified(False)
    doc.getUndoManager().clear()
    listed = CommentList().execute(tool_ctx, start_index=0, max_comments=10)
    assert listed["status"] == "ok", listed
    assert doc.isModified() is False
    assert tuple(doc.getUndoManager().getAllUndoActionTitles() or ()) == ()
    names = [c["name"] for c in listed["comments"]]
    assert len(names) == 2
    assert all(names) and len(set(names)) == 2, names

    bad = CommentEdit().execute(tool_ctx, name="", content="Wrong edit")
    assert bad["status"] == "error", bad
    assert bad["code"] == "COMMENT_NOT_FOUND", bad

    edited = CommentEdit().execute(tool_ctx, name=names[1], content="Edited second")
    assert edited["status"] == "ok", edited
    after = CommentList().execute(tool_ctx, start_index=0, max_comments=10)
    by_name = {c["name"]: c["content"] for c in after["comments"]}
    assert by_name[names[0]] == "First point"
    assert by_name[names[1]] == "Edited second"


@native_test
@with_native_doc("writer")
def test_comment_multiline_survives_docx_roundtrip_uno(ctx, doc):
    """Two-line comments written via TextRange paragraphs keep two paragraphs across .docx save."""

    set_body_text(doc, "Alpha clause and Beta clause.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    added = AddComment().execute(
        tool_ctx, content="Line one\nLine two", search="Alpha clause", author="Alice", occurrence=0
    )
    assert added.get("status") == "ok", added

    reply = AddComment().execute(
        tool_ctx, content="Reply one\nReply two", parent_name=added["name"], author="Bob"
    )
    assert reply.get("status") == "ok", reply

    second = AddComment().execute(
        tool_ctx, content="Single line", search="Beta clause", author="Carol", occurrence=0
    )
    assert second.get("status") == "ok", second

    with reloaded_as_docx(ctx, doc) as loaded:
        loaded_ctx = TestingFactory.create_context(doc=loaded, ctx=ctx, env="native")
        listed = CommentList().execute(loaded_ctx, start_index=0, max_comments=10)
        assert listed.get("status") == "ok", listed
        loaded_by_author = {
            c["author"]: c["name"] for c in listed["comments"]
        }
        assert {
            f.getPropertyValue("Author"): f.getPropertyValue("Content")
            for f in iter_annotations(loaded)
        } == {"Alice": "Line one\nLine two", "Bob": "Reply one\nReply two", "Carol": "Single line"}
        parent_name = loaded_by_author["Alice"]
        reply_name = loaded_by_author["Bob"]
        second_name = loaded_by_author["Carol"]

        edited_parent = CommentEdit().execute(
            loaded_ctx, name=parent_name, content="Parent one\nParent two"
        )
        assert edited_parent.get("status") == "ok", edited_parent
        edited_reply = CommentEdit().execute(
            loaded_ctx, name=reply_name, content="Reply edited one\nReply edited two"
        )
        assert edited_reply.get("status") == "ok", edited_reply
        edited = CommentEdit().execute(
            loaded_ctx, name=second_name, content="Edited one\nEdited two"
        )
        assert edited.get("status") == "ok", edited

        with reloaded_as_docx(ctx, loaded) as reloaded:
            by_author = {
                field.getPropertyValue("Author"): field
                for field in iter_annotations(reloaded)
            }
            assert {k: v.getPropertyValue("Content") for k, v in by_author.items()} == {
                "Alice": "Parent one\nParent two",
                "Bob": "Reply edited one\nReply edited two",
                "Carol": "Edited one\nEdited two",
            }
            # .docx export links replies only by ID (DocxAttributeOutput::WritePostitFields);
            # a reply to a comment with no ID-linked sibling reloads unthreaded.


@native_test
@with_native_doc("writer")
def test_comment_edit_while_recording_keeps_single_comment_and_untracked_uno(ctx, doc):
    """Editing a comment while RecordChanges is on updates it in place without a duplicate."""
    set_body_text(doc, "Clause under review.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    added = AddComment().execute(
        tool_ctx, content="Initial note", search="Clause", author="Alice", occurrence=0
    )
    assert added.get("status") == "ok", added

    doc.setPropertyValue("RecordChanges", True)
    try:
        edited = CommentEdit().execute(tool_ctx, name=added["name"], content="Updated note")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert edited.get("status") == "ok", edited
    assert edited.get("tracked") is False, edited

    listed = CommentList().execute(tool_ctx, start_index=0, max_comments=100)
    matches = [c for c in listed["comments"] if c.get("name") == added["name"]]
    assert len(matches) == 1, matches
    assert matches[0]["content"] == "Updated note"


@native_test
@with_native_doc("writer")
def test_comment_workflow_update_is_single_undo_step_uno(ctx, doc):
    """Updating the workflow dashboard wraps remove+insert in one undo step."""
    set_body_text(doc, "Workflow body.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    first = CommentWorkflowSet().execute(tool_ctx, content="status: pause\nstep: 1")
    assert first.get("status") == "ok", first
    second = CommentWorkflowSet().execute(tool_ctx, content="status: running\nstep: 2")
    assert second.get("status") == "ok", second

    doc.getUndoManager().undo()

    workflow_fields = [
        f for f in iter_annotations(doc) if f.getPropertyValue("Author") == "MCP-WORKFLOW"
    ]
    assert len(workflow_fields) == 1, workflow_fields
    assert workflow_fields[0].getPropertyValue("Content") == "status: pause\nstep: 1"
    assert CommentCheckStop().execute(tool_ctx)["should_stop"] is True


@native_test
@with_native_doc("writer")
def test_comment_workflow_create_multiline_survives_docx_roundtrip_uno(ctx, doc):
    """Workflow dashboard created via TextRange paragraphs keeps line breaks across .docx save."""
    set_body_text(doc, "Workflow body.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    created = CommentWorkflowSet().execute(tool_ctx, content="status: pause\nstep: 1")
    assert created.get("status") == "ok", created

    with reloaded_as_docx(ctx, doc) as reloaded:
        reloaded_ctx = TestingFactory.create_context(doc=reloaded, ctx=ctx, env="native")
        assert CommentCheckStop().execute(reloaded_ctx)["should_stop"] is True


@native_test
@with_native_doc("writer")
def test_comment_delete_by_author_cascades_replies_and_counts_uno(ctx, doc):
    """Deleting by author removes other authors' replies to those comments and reports both counts."""
    set_body_text(doc, "First clause. Second clause.")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    ann = AddComment().execute(tool_ctx, content="Ann root", search="First clause", author="Ann", occurrence=0)
    assert ann["status"] == "ok", ann
    bob = AddComment().execute(tool_ctx, content="Bob reply", parent_name=ann["name"], author="Bob")
    assert bob["status"] == "ok", bob
    carol = AddComment().execute(tool_ctx, content="Carol standalone", search="Second clause", author="Carol", occurrence=0)
    assert carol["status"] == "ok", carol

    deleted = CommentDelete().execute(tool_ctx, author="Ann")
    assert deleted["status"] == "ok", deleted
    assert deleted["deleted"] == 2, deleted
    assert deleted["replies_deleted"] == 1, deleted
    assert "1 comment and 1 reply by someone else" in deleted["message"], deleted

    remaining = CommentList().execute(tool_ctx, start_index=0, max_comments=50)["comments"]
    assert [c["author"] for c in remaining] == ["Carol"], remaining


@native_test
@with_native_doc("writer")
def test_add_comment_is_one_undo_step_with_plain_title_uno(ctx, doc):
    """comment_add wraps spanning insert (and reply) into one undo step with a plain title."""
    set_body_text(doc, "alpha beta gamma")
    um = doc.getUndoManager()
    um.clear()
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    added = AddComment().execute(tool_ctx, search="gamma", content="c", author="WriterAgent", occurrence=0)
    assert added.get("status") == "ok", added
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, f"expected 1 undo step for comment_add, got {titles!r}"
    assert "__Annotation__" not in titles[0], titles
    assert titles[0].startswith("WriterAgent edit"), titles

    um.undo()
    assert list(iter_annotations(doc)) == []
    assert doc.getText().getString() == "alpha beta gamma"

    # Re-add root and check reply is also one plain undo step.
    root = AddComment().execute(tool_ctx, search="gamma", content="root", author="WriterAgent", occurrence=0)
    assert root.get("status") == "ok", root
    um.clear()
    reply = AddComment().execute(tool_ctx, parent_name=root["name"], content="reply", author="WriterAgent")
    assert reply.get("status") == "ok", reply
    reply_titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(reply_titles) == 1, f"expected 1 undo step for reply, got {reply_titles!r}"
    assert "__Annotation__" not in reply_titles[0], reply_titles
    um.undo()
    assert len(list(iter_annotations(doc))) == 1
