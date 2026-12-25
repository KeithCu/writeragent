# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Writer comment / annotation tools."""

import logging
from typing import Any, Callable, cast

from plugin.framework.constants import WORKFLOW_TASK_PREFIXES, now_aware
from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE
from plugin.framework.errors import append_warnings, make_tool_error, reraise_if_disposed, uno_read
import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.compound_undo import next_agent_edit_undo_title
from plugin.doc.paragraph_search import paragraph_entries
from plugin.doc.text_helpers import TrackedDeletions, iter_annotations, normalize_linebreaks
from plugin.doc.undo import commit_or_rollback_mutation
from plugin.framework.tool import ToolBase
from plugin.framework.errors import name_miss_details
from plugin.framework.i18n import N_, _
from plugin.framework.uno_context import uno_same
from ..recorded_edit import flag_tracked, flag_tracked_delete, flag_untracked
from ..record_changes import is_recording_changes, overlapping_redline_authors
from ..match_location import LocationLabeler, enclosing_paragraph_text
from ..search_find import occurrence_range_or_error
from ..search_options import LADDER_CASE_SENSITIVE_DESCRIPTION, explicit_case_sensitive
from ..specialized_base import ToolWriterCommentBase, enum_param

log = logging.getLogger("writeragent.writer.comments")

# The comment tools do not run in a review session, so Record/Wait mode does not record them and
# the result warns. A user's own Track Changes > Record still records inserting or deleting a
# comment (not editing or resolving one), and the result then reports it as tracked.
_COMMENT_UNTRACKED_WARNING = N_(
    "This comment change is not a tracked change, so rejecting changes does not undo it "
    "(Ctrl+Z does). Tell the user."
)
_RESOLVED_MARK_UNTRACKED_WARNING = N_(
    "The reply is a tracked change, but the resolved mark is not: it stays after rejecting "
    "changes (Ctrl+Z undoes it). Tell the user."
)
_COMMENT_ON_PENDING_INSERTION_WARNING = N_(
    "The commented text is a pending tracked insertion. If that insertion is rejected while the "
    "comment is kept, the comment stays in the document as a comment on an empty point."
)
# removeTextContent reaches SwTextField::DeleteTextField (sw/source/core/txtnode/atrfld.cxx), whose
# DeleteAndJoin covers only the comment's field character, so the recorded deletion does not hold the
# comment's text range and Reject cannot restore it.
_RECORDED_COMMENT_DELETE_WARNING = N_(
    "Track Changes recorded the deletion. If the user rejects it, the comment comes back without "
    "the text range it was attached to (as a comment on one point)."
)


def _flag_comment_write(result: dict[str, Any], doc: Any, recorded: bool) -> None:
    """Say whether a comment add, reply or delete left a tracked change."""
    if recorded:
        flag_tracked(result)
    else:
        flag_untracked(result, doc, _(_COMMENT_UNTRACKED_WARNING))


def _prop(field: Any, name: str, default: Any = "") -> Any:
    return uno_read(lambda: field.getPropertyValue(name) or default, default)


def _annotation_reader(ctx: Any, fields: Any = None) -> Callable[[Any], dict[str, Any]]:
    doc = ctx.doc
    doc_svc = ctx.services.document
    para_ranges = doc_svc.get_paragraph_ranges(doc)
    text_obj = doc.getText()
    entries = paragraph_entries(para_ranges)
    labeler = LocationLabeler(doc)
    deletions = TrackedDeletions(doc)
    names: list[str] = []
    for field in (fields if fields is not None else iter_annotations(doc)):
        try:
            n = _annotation_name(field)
        except Exception as exc:
            reraise_if_disposed(exc)
            n = ""
        if n:
            names.append(n)

    def reader(field: Any) -> dict[str, Any]:
        return _read_annotation(
            field, para_ranges, text_obj, doc_svc, deletions, doc, entries, labeler, names=names
        )

    return reader


class _ReplyNotRegistered(Exception):
    pass


def _comment_not_found(message: str, *, details: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return make_tool_error(message, code="COMMENT_NOT_FOUND", top_level=extra, **(details or {}))


def _reply_error(message: str, parent_name: str, **extra: Any) -> dict[str, Any]:
    return make_tool_error(message, top_level={"parent_name": parent_name, **extra})


class CommentList(ToolWriterCommentBase):
    """List all comments (annotations) in the document."""

    name: str | None = "comment_list"
    description: str = (
        "List all comments/annotations in the document, including author, content, date, resolved status, "
        "and anchor preview. Use author_filter to see only a specific agent's comments. Returns at most "
        "max_comments rows (default 100); page through the rest with start_index when has_more is true."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "author_filter": {
                "type": "string",
                "description": (
                    "Filter by author name (e.g. 'Claude', 'AI'). Case-insensitive substring match. Omit for all."
                ),
            },
            "start_index": {"type": "integer", "default": 0, "description": "Zero-based row to start this page at."},
            "max_comments": {
                "type": "integer",
                "default": 100,
                "description": "Maximum rows to return. Values below 1 are treated as 1, like tracking_list.",
            },
        },
        "required": [],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        author_filter = kwargs.get("author_filter")
        # prepare_tool_call has already checked that start_index and max_comments are integers.
        start_index = max(0, kwargs["start_index"])
        max_comments = max(1, kwargs["max_comments"])
        doc = ctx.doc
        # One field scan first: a comment-free document should not pay for the paragraph map.
        fields = list(iter_annotations(doc))
        comments = []
        if fields:
            reader = _annotation_reader(ctx, fields)
            for field in fields:
                if author_filter and author_filter.lower() not in _prop(field, "Author").lower():
                    continue

                comments.append(reader(field))

        window = comments[start_index:start_index + max_comments]
        end = start_index + len(window)
        result: dict[str, Any] = {
            "status": "ok",
            "comments": window,
            "count": len(window),
            "has_more": end < len(comments),
        }
        if end < len(comments):
            result["next_index"] = end
        if author_filter:
            result["filtered_by"] = author_filter
        return result


class AddComment(ToolBase):
    """Add a comment anchored to a search string, or reply via parent_name."""

    name: str | None = "comment_add"
    description: str = (
        "Add a comment/annotation. For a new root comment, pass search (and optional occurrence) "
        "so the comment SPANS the matched passage. To reply without resolving, pass parent_name "
        "(the 'name' from a prior comment_add success, or an existing comment's 'name' as listed by the comments domain); search is not required. Replies nest under that immediate "
        "parent (including other replies) and do not mark it resolved — delegate domain='comments' for "
        "reply-and-resolve. Use author to sign the comment."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {
        "content": {"type": "string", "description": "The comment text."},
        "search": {"type": "string", "description": "Anchor a new root comment to text matching this string. Not required when parent_name is set."},
        "case_sensitive": {"type": "boolean", "description": f"For search: {LADDER_CASE_SENSITIVE_DESCRIPTION}"},
        "occurrence": {"type": "integer", "default": 0, "description": "0-based match to comment on when search repeats. Ignored when parent_name is set."},
        "author": {"type": "string", "default": "WriterAgent", "description": "Comment author."},
        "parent_name": {"type": "string", "description": "Reply to this comment. Pass the 'name' from a prior comment_add success, or an existing comment's 'name' as listed by the comments domain. Immediate parent — not coerced to the thread root. When set, search/occurrence are skipped."},
    }, "required": ["content"]}
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        content = kwargs["content"]
        if not content:
            return self._tool_error("Provide content.")

        parent_name = (kwargs.get("parent_name") or "").strip()
        author = kwargs["author"].strip() or "WriterAgent"

        # Reply path: look up the immediate parent by Name and insert at its anchor
        # (same shape as CommentResolve) without setting Resolved. Do not walk to the
        # thread root — nesting under a reply matches LO's Reply button (#636).
        if parent_name:
            # comment_added is top-level, via top_level, so clients branch on one field.
            parent = _annotation_or_error(ctx.doc, parent_name, comment_added=False)
            if isinstance(parent, dict):
                return parent
            undo_title = next_agent_edit_undo_title()
            reply_name = ""

            def mutate_reply() -> dict[str, Any] | None:
                nonlocal reply_name
                try:
                    reply_name = _insert_annotation_reply(ctx.doc, parent, parent_name, content, author)
                except _ReplyNotRegistered as exc:
                    return _reply_error(str(exc), parent_name, comment_added=False)
                return None

            err = commit_or_rollback_mutation(
                ctx.doc,
                undo_title,
                mutate_reply,
                what="this comment reply",
                rollback_msg="Failed to add reply; the change was rolled back",
                parent_name=parent_name,
                comment_added=False,
            )
            if err is not None:
                return err
            reply: dict[str, Any] = {
                "status": "ok",
                "message": "Reply added.",
                "author": author,
                "comment_added": True,
                "name": reply_name,
                "parent_name": parent_name,
            }
            _flag_comment_write(reply, ctx.doc, is_recording_changes(ctx.doc))
            return reply

        search_text = kwargs.get("search")
        if not search_text:
            return self._tool_error("Provide search.")

        doc = ctx.doc
        case_sensitive = explicit_case_sensitive(kwargs.get("case_sensitive"))

        # status="error" (not "not_found"): an anchor miss is a failure, so the chat FSM and
        # MCP host don't treat a no-op as success. anchor_text is returned on success only.
        found, err, mode = occurrence_range_or_error(
            doc, search_text, kwargs["occurrence"], case_sensitive=case_sensitive, subject="search"
        )
        if found is None:
            assert err is not None
            res = err
            res.update({"matched": False, "comment_added": False})
            res.update(mode.result_fields())
            return res

        annotation = doc.createInstance("com.sun.star.text.textfield.Annotation")
        annotation.setPropertyValue("Author", author)
        _set_annotation_paragraphs(annotation, content)
        _set_annotation_date(annotation)
        # Spanning-anchor insert: the cursor covers the match, absorb=True;
        # found.getText() keeps table cells and frames working. A comment that
        # seems missing after insert is usually hidden by View > Comments
        # (ShowAnnotations off), not a failed insert; the field-count check
        # below confirms it.
        anchor_text = TrackedDeletions(doc).text_of(found)
        names_before = _annotation_field_names(doc)
        match_text = found.getText()
        cursor = match_text.createTextCursorByRange(found.getStart())
        cursor.gotoRange(found.getEnd(), True)

        # Spanning insertTextContent records two separate Writer undo steps ("Insert bookmark:
        # __Annotation__..." and "Apply attributes"); wrap it into one step with a plain title.
        undo_title = next_agent_edit_undo_title()
        names_after: list[str] = []

        def mutate_root() -> dict[str, Any] | None:
            nonlocal names_after
            match_text.insertTextContent(cursor, annotation, True)
            names_after = _annotation_field_names(doc)
            if len(names_after) <= len(names_before):
                return self._tool_error(
                    "Comment insert did not register an annotation.",
                    top_level={
                        "matched": True,
                        "comment_added": False,
                        "anchor_text": anchor_text or search_text,
                        **mode.result_fields(),
                    },
                )
            return None

        insert_err = commit_or_rollback_mutation(
            doc,
            undo_title,
            mutate_root,
            what="this comment insert",
            rollback_msg="Failed to add comment; the change was rolled back",
            matched=True,
            comment_added=False,
            anchor_text=anchor_text or search_text,
        )
        if insert_err is not None:
            mode.apply_result_fields(insert_err)
            return insert_err

        prior = {n for n in names_before if n}
        new_name = next((n for n in names_after if n and n not in prior), "")
        result: dict[str, Any] = {
            "status": "ok",
            "message": "Comment added.",
            "author": author,
            "matched": True,
            "comment_added": True,
            "anchor_text": anchor_text or search_text,
            "name": _annotation_name(annotation) or new_name,
        }
        mode.apply_result_fields(result)
        _flag_comment_write(result, doc, is_recording_changes(doc))
        # LibreOffice keeps the annotation when the insertion under it is rejected.
        if overlapping_redline_authors(doc, [found], "Insert"):
            append_warnings(result, [_(_COMMENT_ON_PENDING_INSERTION_WARNING)])
        return result


class CommentDelete(ToolWriterCommentBase):
    """Delete comments by name or author."""

    name: str | None = "comment_delete"
    description: str = "Delete comments by name or author. Use name to delete a specific comment and its replies. Use author to delete ALL comments by that author and their replies (e.g. 'MCP-BATCH', 'MCP-WORKFLOW')."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"name": {"type": "string", "description": "The 'name' field returned by comment_list."}, "author": {"type": "string", "description": ("Delete ALL comments by this author and their replies (e.g. 'MCP-BATCH', 'MCP-WORKFLOW').")}}, "required": []}
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        comment_name = kwargs.get("name")
        author = kwargs.get("author")

        if not comment_name and not author:
            return self._tool_error("Provide name or author.")

        doc = ctx.doc
        ordered = []
        children: dict[str, list[tuple[Any, Any, Any]]] = {}
        for field in iter_annotations(doc):
            name = field.getPropertyValue("Name")
            parent = field.getPropertyValue("ParentName")
            field_author = field.getPropertyValue("Author")
            row = (field, name, field_author)
            ordered.append(row)
            if parent:
                children.setdefault(parent, []).append(row)

        direct_ids: set[int] = set()
        queue: list[str] = []
        seen_names: set[str] = set()

        if comment_name:
            queue.append(comment_name)
            seen_names.add(comment_name)
            for field, name, _author in ordered:
                if name == comment_name:
                    direct_ids.add(id(field))

        if author:
            for field, name, field_author in ordered:
                if field_author == author:
                    direct_ids.add(id(field))
                    if name and name not in seen_names:
                        seen_names.add(name)
                        queue.append(name)

        # removeTextContent removes one field, and ParentName links only to the immediate
        # parent, so walk the descendant chain for both name and author targets.
        selected_ids = set(direct_ids)
        while queue:
            curr_name = queue.pop()
            for child_field, child_name, _author in children.get(curr_name, []):
                selected_ids.add(id(child_field))
                if child_name and child_name not in seen_names:
                    seen_names.add(child_name)
                    queue.append(child_name)

        to_delete = [field for field, _name, _author in ordered if id(field) in selected_ids]

        if not to_delete:
            # A miss must be an ERROR: "ok, deleted: 0" reads as success and the agent then
            # reports a deletion that never happened.
            what = ("comment_name '%s'" % comment_name) if comment_name else ("author '%s'" % author)
            details = None
            if comment_name:
                details = _comment_miss_details(doc, comment_name)
            return _comment_not_found(
                "No comment matched %s. Call comment_list to see the current names and authors." % what,
                details=details,
                deleted=0,
            )

        undo_title = next_agent_edit_undo_title()

        def mutate() -> dict[str, Any] | None:
            for field in to_delete:
                # The body XText does not own an annotation anchored in a cell or frame.
                field.getAnchor().getText().removeTextContent(field)
            return None

        err = commit_or_rollback_mutation(
            doc,
            undo_title,
            mutate,
            what="this comment deletion",
            rollback_msg="Failed to delete comments; the change was rolled back",
            deleted=0,
        )
        if err is not None:
            return err

        other_replies = len(to_delete) - len(direct_ids) if author and not comment_name else 0
        result: dict[str, Any] = {"status": "ok", "deleted": len(to_delete)}
        if other_replies:
            own = len(direct_ids)
            summary = "%d %s and %d %s by someone else" % (
                own,
                "comment" if own == 1 else "comments",
                other_replies,
                "reply" if other_replies == 1 else "replies",
            )
            result["replies_deleted"] = other_replies
            if is_recording_changes(doc):
                flag_tracked_delete(result, "%s are" % summary)
                append_warnings(result, [_(_RECORDED_COMMENT_DELETE_WARNING)])
            else:
                result["message"] = "Deleted %s." % summary
                flag_untracked(result, doc, _(_COMMENT_UNTRACKED_WARNING))
        elif is_recording_changes(doc):
            flag_tracked_delete(result, "%d comment(s) are" % len(to_delete))
            append_warnings(result, [_(_RECORDED_COMMENT_DELETE_WARNING)])
        else:
            flag_untracked(result, doc, _(_COMMENT_UNTRACKED_WARNING))
        return result


class CommentResolve(ToolWriterCommentBase):
    """Resolve a comment with an optional reason."""

    name: str | None = "comment_resolve"
    description: str = "Resolve a comment with an optional reason. Adds a reply with the resolution text, then marks as resolved."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The 'name' field returned by comment_list."},
            "resolution": {"type": "string", "description": "Optional resolution text added as a reply."},
            "author": {"type": "string", "default": "AI", "description": "Author name for the resolution reply."},
        },
        "required": ["name"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        comment_name = kwargs["name"]
        resolution = kwargs.get("resolution", "")
        author = kwargs["author"]

        doc = ctx.doc
        target = _annotation_or_error(doc, comment_name)
        if isinstance(target, dict):
            return target

        undo_title = next_agent_edit_undo_title()
        reply_name = None

        def mutate() -> dict[str, Any] | None:
            nonlocal reply_name
            if resolution:
                try:
                    reply_name = _insert_annotation_reply(doc, target, comment_name, resolution, author)
                except _ReplyNotRegistered as exc:
                    return _reply_error(str(exc), comment_name)

            target.setPropertyValue("Resolved", True)
            return None

        err = commit_or_rollback_mutation(
            doc,
            undo_title,
            mutate,
            what="this comment resolve",
            rollback_msg="Failed to resolve comment; the change was rolled back",
        )
        if err is not None:
            return err

        result: dict[str, Any] = {"status": "ok", "comment_name": comment_name, "resolved": True}
        if reply_name:
            result["reply_name"] = reply_name
        # The reply is recorded while the user records; the Resolved mark never is.
        if reply_name and is_recording_changes(doc):
            flag_tracked(result)
            flag_untracked(result, doc, _(_RESOLVED_MARK_UNTRACKED_WARNING))
        else:
            flag_untracked(result, doc, _(_COMMENT_UNTRACKED_WARNING))
        return result


class CommentEdit(ToolWriterCommentBase):
    """Edit an existing comment's text without changing metadata."""

    name: str | None = "comment_edit"
    description: str = "Change the content text of an existing comment by name. Does not change author, date, or resolved status."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The 'name' field returned by comment_list."},
            "content": {"type": "string", "description": "New comment text."},
        },
        "required": ["name", "content"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        comment_name = kwargs["name"]
        content = kwargs["content"]
        if not content:
            return self._tool_error("Provide content.")

        doc = ctx.doc
        target = _annotation_or_error(doc, comment_name)
        if isinstance(target, dict):
            return target

        undo_title = next_agent_edit_undo_title()

        def mutate() -> dict[str, Any] | None:
            _update_annotation_content(doc, target, content)
            return None

        err = commit_or_rollback_mutation(
            doc,
            undo_title,
            mutate,
            what="this comment edit",
            rollback_msg="Failed to edit comment; the change was rolled back",
        )
        if err is not None:
            return err

        result: dict[str, Any] = {"status": "ok", "comment_name": comment_name, "content": content}
        flag_untracked(result, doc, _(_COMMENT_UNTRACKED_WARNING))
        return result


_ANNOTATION_PROPERTIES = (
    ("Author", "author"),
    ("Content", "content"),
    ("Name", "name"),
    ("ParentName", "parent_name"),
    ("Resolved", "resolved"),
)


def _parse_workflow_content(content: str) -> list[tuple[str | None, str]]:
    """Parse workflow lines into (key, value) pairs, with key=None for bare lines."""
    items: list[tuple[str | None, str]] = []
    for line in content.splitlines():
        if ":" in line:
            key, _sep, value = line.partition(":")
            items.append((key.strip(), value.strip()))
        else:
            stripped = line.strip()
            if stripped:
                items.append((None, stripped))
    return items


class CommentScanTasks(ToolWriterCommentBase):
    name: str | None = "comment_scan_tasks"
    description: str = f"Find workflow tasks in comments ({', '.join(WORKFLOW_TASK_PREFIXES)} prefixes)."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "unresolved_only": {"type": "boolean", "default": True, "description": "Only unresolved tasks."},
            "prefix_filter": enum_param(list(WORKFLOW_TASK_PREFIXES), "Filter by task prefix."),
        },
        "required": [],
    }
    is_mutation: bool | None = False

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        unresolved_only = kwargs["unresolved_only"]
        prefix_filter = kwargs.get("prefix_filter")
        doc = ctx.doc
        fields = list(iter_annotations(doc))
        if not fields:
            return {"status": "ok", "tasks": [], "count": 0}
        reader = _annotation_reader(ctx, fields)
        tasks = []
        for field in fields:
            content = _prop(field, "Content")
            matched_prefix = next((p for p in WORKFLOW_TASK_PREFIXES if content.startswith(p)), None)
            if matched_prefix is None:
                continue
            if prefix_filter and matched_prefix != prefix_filter:
                continue
            if unresolved_only and _prop(field, "Resolved", False):
                continue
            entry = reader(field)
            entry["prefix"] = matched_prefix
            tasks.append(entry)
        return {"status": "ok", "tasks": tasks, "count": len(tasks)}


_WORKFLOW_AUTHOR = "MCP-WORKFLOW"


def _workflow_field(doc: Any) -> Any | None:
    for field in iter_annotations(doc):
        if _prop(field, "Author") == _WORKFLOW_AUTHOR:
            return field
    return None


class CommentWorkflowGet(ToolWriterCommentBase):
    name: str | None = "comment_get_workflow"
    description: str = "Read the MCP-WORKFLOW dashboard comment (key: value lines)."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        field = _workflow_field(ctx.doc)
        if field is not None:
            content = _prop(field, "Content")
            workflow = {k: v for k, v in _parse_workflow_content(content) if k is not None}
            return {"status": "ok", "workflow": workflow}
        return {"status": "ok", "workflow": None}


class CommentWorkflowSet(ToolWriterCommentBase):
    name: str | None = "comment_set_workflow"
    description: str = "Write the MCP-WORKFLOW dashboard comment (key: value lines)."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "Workflow status as key: value lines."},
        },
        "required": ["content"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        content = kwargs["content"]
        doc = ctx.doc
        existing = _workflow_field(doc)
        if existing is not None:
            undo_title = next_agent_edit_undo_title()

            def mutate() -> dict[str, Any] | None:
                _update_annotation_content(doc, existing, content)
                return None

            err = commit_or_rollback_mutation(
                doc,
                undo_title,
                mutate,
                what="this workflow update",
                rollback_msg="Failed to update the workflow dashboard; the change was rolled back",
            )
            if err is not None:
                return err
        else:
            annotation = doc.createInstance("com.sun.star.text.textfield.Annotation")
            annotation.setPropertyValue("Author", _WORKFLOW_AUTHOR)
            _set_annotation_paragraphs(annotation, content)
            _ensure_annotation_name(annotation, _annotation_field_names(doc))
            _set_annotation_date(annotation)
            doc_text = doc.getText()
            cursor = doc_text.createTextCursor()
            cursor.gotoStart(False)
            doc_text.insertTextContent(cursor, annotation, False)
        return {"status": "ok", "message": "Workflow status updated."}


class CommentCheckStop(ToolWriterCommentBase):
    name: str | None = "comment_check_stop"
    description: str = "Detect STOP/CANCEL comments or a dashboard value exactly equal to stop or pause in the MCP-WORKFLOW dashboard."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}
    is_mutation: bool | None = False

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        stop_signals = []
        workflow_stop = False
        for field in iter_annotations(doc):
            content = _prop(field, "Content")
            author = _prop(field, "Author")
            resolved = field.getPropertyValue("Resolved")
            if author == _WORKFLOW_AUTHOR and content:
                for _key, val in _parse_workflow_content(content):
                    if val.lower() in ("stop", "pause"):
                        workflow_stop = True
                        break
            if not resolved and content:
                upper = content.strip().upper()
                if upper.startswith("STOP") or upper.startswith("CANCEL"):
                    stop_signals.append({"author": author, "content": content[:100]})
        should_stop = bool(stop_signals) or workflow_stop
        return {"status": "ok", "should_stop": should_stop, "workflow_stop": workflow_stop, "stop_signals": stop_signals, "count": len(stop_signals)}


def _annotation_or_error(doc: Any, comment_name: str, **top_level: Any) -> Any:
    """The Annotation field whose Name is comment_name, or the COMMENT_NOT_FOUND error dict
    ("Comment '%s' not found. Call comment_list to see the current names.") with
    details.hint / details.similar from _comment_miss_details. top_level fields
    (comment_added=False on the reply path) sit beside code and message."""
    if not comment_name:
        return _comment_not_found(
            "Comment name cannot be empty. Call comment_list to see the current names.",
            details=_comment_miss_details(doc, comment_name),
            **top_level,
        )
    for field in iter_annotations(doc):
        if field.getPropertyValue("Name") == comment_name:
            return field
    return _comment_not_found(
        "Comment '%s' not found. Call comment_list to see the current names." % comment_name,
        details=_comment_miss_details(doc, comment_name),
        **top_level,
    )


def _annotation_name(field: Any) -> str:
    """LibreOffice-assigned Name (empty when Writer left it unset)."""
    return field.getPropertyValue("Name") or ""


def _annotation_field_names(doc: Any) -> list[str]:
    """Name of each Annotation on *doc* (empty string when Name is unset)."""
    return [_annotation_name(field) for field in iter_annotations(doc)]


def _reply_para_id(doc: Any, parent_name: str) -> str:
    """The ParaIdParent that *parent_name*'s replies carry, or "" when none carries one.

    It equals the parent's m_nParaId, which UNO cannot read: getPropertyValue("ParaId")
    returns m_nPostItId (SwPostItField::QueryValue, FIELD_PROP_PAR6, sw/source/core/fields/docufld.cxx).
    An unset id reads as "0". An empty *parent_name* returns "" because it would match every
    top-level comment and any orphaned reply.
    """
    if not parent_name:
        return ""
    for field in iter_annotations(doc):
        if field.getPropertyValue("ParentName") == parent_name:
            para_id = field.getPropertyValue("ParaIdParent")
            if para_id != "0":
                return para_id
    return ""


def _comment_miss_details(doc: Any, wanted: str) -> dict[str, Any]:
    """Miss payload for a comment name lookup (uses the same name list as comment_list)."""
    names = [n for n in _annotation_field_names(doc) if n]
    return name_miss_details(wanted, names, "comment_list")


def _ensure_annotation_name(field: Any, names: list[str]) -> str:
    """Return *field*'s Name, assigning a unique one if Writer left it empty.

    *names* is the current annotation-name list from _annotation_field_names.
    """
    name = _annotation_name(field)
    if name:
        return name
    existing = {n for n in names if n}
    stamp = int(now_aware().timestamp())
    n = len(existing) + 1
    candidate = "__Annotation__%d_%d" % (n, stamp)
    while candidate in existing:
        n += 1
        candidate = "__Annotation__%d_%d" % (n, stamp)
    field.setPropertyValue("Name", candidate)
    return _annotation_name(field) or candidate


def _set_annotation_date(annotation: Any) -> None:
    """Set DateTimeValue (and Date) to now for a new annotation."""
    now = now_aware()
    dt = cast("Any", uno.createUnoStruct("com.sun.star.util.DateTime"))
    dt.Year = now.year
    dt.Month = now.month
    dt.Day = now.day
    dt.Hours = now.hour
    dt.Minutes = now.minute
    dt.Seconds = now.second
    annotation.setPropertyValue("DateTimeValue", dt)

    d = cast("Any", uno.createUnoStruct("com.sun.star.util.Date"))
    d.Year = now.year
    d.Month = now.month
    d.Day = now.day
    annotation.setPropertyValue("Date", d)


def _set_annotation_paragraphs(annotation: Any, content: str) -> None:
    """Populate *annotation*'s ``TextRange`` as paragraphs so ``.docx`` export keeps line breaks.

    ``SwXTextField::attach`` (``sw/source/core/unocore/unofield.cxx``) copies the
    pre-insert ``TextRange`` outliner into both ``mpText`` and ``Content``, whereas
    setting ``Content`` alone leaves ``mpText`` null and collapses line breaks on
    ``.docx`` save (``DocxAttributeOutput::WritePostitFields``).
    """
    text_range = annotation.getPropertyValue("TextRange")
    cursor = text_range.createTextCursor()
    lines = normalize_linebreaks(content).split("\n")
    for idx, line in enumerate(lines):
        if idx > 0:
            text_range.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        if line:
            text_range.insertString(cursor, line, False)


def _update_annotation_content(doc: Any, target: Any, content: str) -> None:
    """Update *target*'s text, swapping the field only when Track Changes is off.

    While recording, ``removeTextContent`` marks the old field as a tracked
    deletion and inserts a second annotation with the same ``Name``, so fall back
    to ``Content`` (line breaks fold on ``.docx`` save for edits while recording).
    When Track Changes is off, the replacement keeps the field's thread IDs so its
    replies stay threaded on ``.docx`` save.
    """
    if is_recording_changes(doc):
        target.setPropertyValue("Content", content)
        return
    replacement = doc.createInstance("com.sun.star.text.textfield.Annotation")
    # .docx export threads a reply under this comment when the reply's ParaIdParent matches
    # this comment's m_nParaId, or when the reply's parent PostItId matches its m_nPostItId
    # (DocxAttributeOutput::WritePostitFields), so the replacement keeps both IDs.
    # "ParaId" sets m_nParaId on a descriptor (SwXTextField::attach) but m_nPostItId on an
    # inserted field (SwPostItField::PutValue), hence one write before insert and one after.
    for prop in ("Author", "Initials", "Name", "ParentName", "ParaIdParent", "Resolved", "DateTimeValue"):
        val = target.getPropertyValue(prop)
        if val is not None and val != "":
            replacement.setPropertyValue(prop, val)
    reply_para_id = _reply_para_id(doc, target.getPropertyValue("Name"))
    if reply_para_id:
        replacement.setPropertyValue("ParaId", reply_para_id)
    post_it_id = target.getPropertyValue("ParaId")
    _set_annotation_paragraphs(replacement, content)
    anchor = target.getAnchor()
    host = anchor.getText()
    cursor = host.createTextCursorByRange(anchor.getStart())
    cursor.gotoRange(anchor.getEnd(), True)
    # A point comment's anchor spans only its field character, which removeTextContent
    # deletes (collapsing cursor); a range comment's anchor keeps its span (absorb=True).
    host.removeTextContent(target)
    host.insertTextContent(cursor, replacement, not cursor.isCollapsed())
    replacement.setPropertyValue("ParaId", post_it_id)


def _insert_annotation_reply(
    doc: Any, parent: Any, parent_name: str, content: str, author: str
) -> str:
    """Insert a threaded reply at the parent's anchor. Returns reply name or raises _ReplyNotRegistered."""
    reply = doc.createInstance("com.sun.star.text.textfield.Annotation")
    reply.setPropertyValue("ParentName", parent_name)
    # .docx export threads a reply only by ID, never by ParentName
    # (DocxAttributeOutput::WritePostitFields). UNO cannot set the reply's parent PostItId, so
    # the reply points ParaIdParent at the ID the parent's other replies already use. A parent
    # with no such reply stays unthreaded in .docx.
    reply_para_id = _reply_para_id(doc, parent_name)
    if reply_para_id:
        reply.setPropertyValue("ParaIdParent", reply_para_id)
    _set_annotation_paragraphs(reply, content)
    reply.setPropertyValue("Author", author)
    # Point-insert replies (ParentName set) do not get an auto Name from Writer;
    # the pre-insert instance and the document enumeration both stay empty.
    # Setting Name before insert sticks (LO probe: listed ParentName + Name).
    names_before = _annotation_field_names(doc)
    assigned_name = _ensure_annotation_name(reply, names_before)
    _set_annotation_date(reply)
    # The body XText does not own an annotation anchored in a cell or frame.
    anchor = parent.getAnchor()
    host = anchor.getText()
    cursor = host.createTextCursorByRange(anchor.getStart())
    host.insertTextContent(cursor, reply, False)
    names_after = _annotation_field_names(doc)
    if len(names_after) <= len(names_before):
        raise _ReplyNotRegistered("Reply insert did not register an annotation.")
    return _annotation_name(reply) or assigned_name


def _read_annotation(
    field: Any,
    para_ranges: Any,
    text_obj: Any,
    doc_svc: Any,
    deletions: TrackedDeletions,
    doc: Any,
    entries: Any,
    labeler: Any,
    *,
    names: list[str] | None = None,
) -> dict[str, Any]:
    """Extract annotation properties into a plain dict."""
    entry: dict[str, Any] = {}
    props_read = 0
    last_exc: Exception | None = None
    for prop, key in _ANNOTATION_PROPERTIES:
        try:
            val = field.getPropertyValue(prop)
            if key in ("author", "content") and val is None:
                val = ""
            entry[key] = val
            props_read += 1
        except Exception as exc:
            reraise_if_disposed(exc)
            last_exc = exc

    # Point comments (inserted at a collapsed cursor without an annotation mark) have Name '';
    # assign a unique Name so comment_edit/comment_resolve/comment_delete can address them.
    # SwXTextField::setPropertyValue appends SwUndoFieldFromAPI and calls SetModified()
    # (unofield.cxx:2165-2220, DocumentFieldsManager.cxx:483-497), so lock UndoManager and
    # restore isModified to keep list reads undo-free and non-dirtying.
    if names is not None and "name" in entry and not entry["name"]:
        undo_mgr = uno_read(lambda: doc.getUndoManager(), None)
        was_modified = uno_read(lambda: bool(doc.isModified()), True)
        if undo_mgr is not None:
            undo_mgr.lock()
        try:
            assigned = _ensure_annotation_name(field, names)
            entry["name"] = assigned
            if assigned not in names:
                names.append(assigned)
        except Exception as exc:
            reraise_if_disposed(exc)
        finally:
            if undo_mgr is not None:
                undo_mgr.unlock()
            if not was_modified:
                try:
                    doc.setModified(False)
                except Exception as exc:
                    reraise_if_disposed(exc)

    try:
        dt = field.getPropertyValue("DateTimeValue")
        if dt is not None:
            entry["date"] = "%04d-%02d-%02d %02d:%02d" % (dt.Year, dt.Month, dt.Day, dt.Hours, dt.Minutes)
            props_read += 1
        else:
            entry["date"] = ""
    except Exception as exc:
        reraise_if_disposed(exc)
        last_exc = exc

    if props_read == 0:
        assert last_exc is not None
        err_msg = str(last_exc)
        log.warning("Failed to read annotation: %s", err_msg)
        return {"error": err_msg, "stale": True}

    # getAnchor().getString() is often empty (the anchor reads as a point even for
    # spanning comments), so fall back to the enclosing paragraph text and say so via
    # anchor_is_paragraph_context.
    try:
        anchor = field.getAnchor()
        preview = ""
        if anchor is not None:
            entry["location"] = labeler.describe(anchor)
            try:
                anchor_text = anchor.getText()
            except Exception:
                anchor_text = None
            if anchor_text is not None and uno_same(anchor_text, text_obj):
                placed = doc_svc.find_paragraph_for_range(anchor, para_ranges, text_obj, entries=entries)
                if placed is not None:
                    entry["paragraph_index"] = placed

            try:
                preview = deletions.text_of(anchor)[:80]
            except Exception:
                preview = ""
            if not preview:
                ptxt = enclosing_paragraph_text(anchor, deletions).strip()
                if ptxt:
                    preview = ptxt[:120]
                    entry["anchor_is_paragraph_context"] = True
        else:
            entry["location"] = "body"
        entry["anchor_preview"] = preview
    except Exception as exc:
        reraise_if_disposed(exc)

    return entry
