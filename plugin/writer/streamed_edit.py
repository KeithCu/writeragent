# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Streamed Writer selection edits (Edit Selection and Extend Selection).

``WriterStreamedRewriteSession`` replaces the selection and ``WriterStreamedAppendSession`` appends
after it, each as one undo step that is recorded once when Track Changes or agent review is on.
``refuse_streamed_selection`` stops both before any write when the selection touches a tracked
change or a table. The rewrite prompt and scaffolding strip are shared with Calc and Draw.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Callable, ClassVar

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.compound_undo import WriterCompoundUndo
from plugin.doc.text_helpers import FAILED, is_text_table, iter_elements
from plugin.framework.errors import (
    DocumentDisposedError,
    WriterAgentException,
    document_is_disposed,
    reraise_if_disposed,
    uno_read,
)
from plugin.framework.i18n import N_, _
from plugin.framework.tool_schema import lone_surrogate_error
from plugin.framework.uno_context import get_ctx
from plugin.writer import review_scan as _review_scan
from plugin.writer.edit_review import EditReviewSession, edit_is_recorded, tag_agent_redlines
from plugin.writer.heading_links import headings_if_touched, retarget_renamed_links
from plugin.writer.record_changes import (
    is_recording_changes,
    record_changes,
    redline_kinds_covering,
    redline_spans,
)

log = logging.getLogger(__name__)


def build_writer_rewrite_prompt(original_text: str, instructions: str) -> str:
    """Return a direct rewrite prompt for Writer selection edits."""
    return f"Rewrite the following text according to the instructions below. Output only the rewritten text with no labels, headings, or explanations.\n\nInstructions: {instructions}\n\nText to rewrite:\n{original_text}"


_SCAFFOLD_LINE_PREFIXES = (
    "ORIGINAL VERSION:",
    "EDITED VERSION:",
    "Below is an edited version",
    "Ci-dessous se trouve une version",
    "Sous ce texte se trouve une version",
)


def strip_echoed_edit_scaffolding(text: str) -> str:
    """Remove completion-style markers some models echo into the edited text."""
    if not text:
        return text
    lines = text.split("\n")
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped in ("END OF DOCUMENT", "END OF DOCUMENT."):
            continue
        if any(stripped.startswith(prefix) for prefix in _SCAFFOLD_LINE_PREFIXES):
            continue
        kept.append(line)
    # Do not strip the whole result: a whitespace-only rewrite is valid edited text.
    result = "\n".join(kept)
    for trailer in ("END OF DOCUMENT.", "END OF DOCUMENT"):
        if result.endswith(trailer):
            result = result[: -len(trailer)].rstrip()
    return result


def _replace_range_with_paragraph_text(text_range: Any, text: str, *, collapse_blank_paragraph_lines: bool = False) -> None:
    """Write *text* into *text_range*, mapping each ``\\n`` to a real paragraph break.

    ``setString`` on a multi-paragraph range turns ``\\n`` into line breaks inside one
    paragraph; slash whole-document proofread needs separate paragraphs preserved.
    """
    text_obj = text_range.getText()
    cursor = text_obj.createTextCursorByRange(text_range)
    cursor.setString("")
    if not text:
        return
    if collapse_blank_paragraph_lines:
        # The model often returns "\\n\\n" between paragraphs; split("\\n") would
        # turn each blank line into an extra empty paragraph, so newline runs collapse first.
        parts = re.split(r"\n+", text.strip("\n"))
    else:
        parts = text.split("\n")
    cursor.setString(parts[0])
    for part in parts[1:]:
        cursor.gotoEnd(False)
        text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.setString(part)


# Shown by the Extend/Edit Selection message box.
TRACKED_SELECTION_MESSAGE = N_(
    "This selection contains tracked changes. Accept or reject them first. "
    "The selection was not modified."
)
TABLE_SELECTION_MESSAGE = N_(
    "This selection includes a table. Edit Selection and Extend Selection work on text only: "
    "select text outside the table or inside one cell. The selection was not modified."
)
WHOLE_DOCUMENT_TABLE_MESSAGE = N_(
    "This document contains a table. Whole-document rewrite works on text documents without tables."
)


class StreamedSelectionRefused(Exception):
    """Base for streamed-selection refusal; ``str(exc)`` is the user-facing ``N_`` message."""


class TrackedChangesInSelection(StreamedSelectionRefused):
    """The selection contains, touches, or lies inside a tracked change.

    Replacing the range would drop another author's pending Format or ParagraphFormat
    change, and an untracked write accepts or flattens an Insert or Delete.
    """

    def __init__(self) -> None:
        super().__init__(TRACKED_SELECTION_MESSAGE)


class TableInSelection(StreamedSelectionRefused):
    """The selection includes a text table.

    Replacing the range deletes the table, and Reject cannot bring it back.
    """

    def __init__(self) -> None:
        super().__init__(TABLE_SELECTION_MESSAGE)


def _portion_type(node: Any) -> str | None:
    # .TextPortionType is the same getPropertyValue. A missing property
    # means this node is a container. A closed document is not.
    portion_type = uno_read(lambda: node.getPropertyValue("TextPortionType"), None)
    if portion_type is None:
        return None
    return str(portion_type)


def _open_enum(owner: Any) -> Any:
    """Return the enumeration, ``None`` when *owner* has none, or ``FAILED``.

    A text table has none (``SwXTextTable`` is not an ``XEnumerationAccess``,
    ``sw/inc/unotbl.hxx``), so its cells are not walked here.
    A method that exists and throws is a walk we could not finish.
    """
    create = getattr(owner, "createEnumeration", None)
    if not callable(create):
        return None
    return uno_read(create, FAILED)


def _is_blocking_redline(node: Any, kinds: frozenset[str] | None = None) -> bool:
    """True for a redline portion matching *kinds* (any redline when *kinds* is None).

    An unreadable ``RedlineType`` on a confirmed redline portion fails closed
    because a write could resolve it.
    """
    if _portion_type(node) != "Redline":
        return False
    if kinds is None:
        return True
    kind = uno_read(lambda: str(node.getPropertyValue("RedlineType")), FAILED)
    if kind is FAILED:
        return True
    return kind in kinds


def range_has_redline(
    doc: Any,
    text_range: Any,
    kinds: frozenset[str] | None = None,
) -> bool:
    """True when *text_range* contains, touches, or (if non-collapsed) lies inside a redline of *kinds*.

    When *kinds* is None, any ``RedlineType`` matches. A failed enumeration
    returns True so callers fail closed rather than touching an unchecked range.
    """
    # A collapsed caret selects nothing, and redline_kinds_covering is edge-inclusive,
    # so checking it on a caret at either edge would refuse before "Select text first".
    cmp_val = uno_read(
        lambda: text_range.getText().compareRegionStarts(text_range.getStart(), text_range.getEnd()),
        None,
    )
    if cmp_val != 0:
        covering = redline_kinds_covering(redline_spans(doc), text_range)
        if covering and (kinds is None or bool(kinds & covering)):
            return True
    top = _open_enum(text_range)
    if top is None:
        return False
    if top is FAILED:
        log.warning(
            "range_has_redline: could not enumerate the selection; "
            "refusing so an unseen redline cannot be modified")
        return True
    try:
        for node in iter_elements(top):
            if _is_blocking_redline(node, kinds):
                return True
            # A portion (text, redline mark, …) does not contain nested redlines.
            # Only descend into paragraphs / other containers.
            if _portion_type(node) is not None:
                continue
            sub = _open_enum(node)
            if sub is FAILED:
                log.warning(
                    "range_has_redline: could not enumerate a selection "
                    "child; refusing so an unseen redline cannot be modified")
                return True
            if sub is None:
                continue
            for sub_elem in iter_elements(sub):
                if _is_blocking_redline(sub_elem, kinds):
                    return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning(
            "range_has_redline: portion walk failed; refusing so "
            "a redline the walk did not finish cannot be modified",
            exc_info=True)
        return True
    return False


def range_contains_table(text_range: Any) -> bool:
    """True when *text_range*'s top-level enumeration holds a ``TextTable`` (or fails)."""
    top = _open_enum(text_range)
    if top is None:
        return False
    if top is FAILED:
        log.warning(
            "range_contains_table: could not enumerate the selection; "
            "refusing because table presence cannot be verified")
        return True
    try:
        return any(is_text_table(node) for node in iter_elements(top))
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning(
            "range_contains_table: enumeration failed; "
            "refusing because table presence cannot be verified",
            exc_info=True)
        return True


def refuse_streamed_selection(doc: Any, text_range: Any) -> None:
    """Raise before any streamed-edit write when the range touches any redline or a table.

    Replacing the range would drop another author's pending Format/ParagraphFormat
    change, accept or flatten an Insert/Delete on an untracked write, or delete a
    table that Reject cannot bring back.

    Both streamed session constructors call this before opening the undo context
    and before any write (the slash whole-body target calls it too).
    """
    if range_has_redline(doc, text_range):
        log.warning(
            "streamed selection edit refused: selection contains a tracked change; "
            "no write was performed")
        raise TrackedChangesInSelection()
    if range_contains_table(text_range):
        log.warning(
            "streamed selection edit refused: selection includes a table; "
            "no write was performed")
        raise TableInSelection()


def _reject_lone_surrogate(text: str) -> None:
    """Reject unpaired UTF-16 surrogates before any UNO text write can reach PyUNO."""
    err = lone_surrogate_error(text, subject="Streamed edit output")
    if err is not None:
        raise WriterAgentException(err, code="VALIDATION_ERROR")


def _stream_write_warning(exc: Exception | None) -> str | None:
    if exc is None:
        return None
    return _("Failed to write streamed text to the document: {0}").format(exc)


def _write_stream_chunk(session: Any, text: str, label: str) -> None:
    if document_is_disposed(session.doc):
        # The chunk is dropped, because a write into a closed document's range aborts LibreOffice.
        return
    try:
        recording = is_recording_changes(session.doc)
        if recording and not session._preview_recorded:
            # Replacing an untracked preview while Record is on would strike it as a user
            # deletion that outlives the stream; drop it untracked before the recorded write.
            with record_changes(session.doc, False):
                session._preview.setString("")
        session._preview.setString(text)
        session._preview_recorded = recording
    except Exception as exc:
        session.last_write_error = exc
        log.warning("%s: chunk apply failed", label, exc_info=True)


class _WriterStreamedSessionBase:
    """Base class for streamed Writer edits.

    Recorded runs strike the selection first (for rewrites) and stream the preview
    at a collapsed cursor in front of it (or after the selection for appends).
    Untracked runs clear and stream in place. Recording is never switched off
    across the whole stream, so user typing during the stream stays recorded.
    """

    _UNDO_CONTEXT_TITLE: ClassVar[str] = ""

    doc: Any
    text_range: Any
    original_text: str
    track_reviewable: bool
    recorded: bool
    last_write_error: Exception | None
    _headings: list[tuple[int, str]] | None
    _compound_undo: WriterCompoundUndo
    _preview: Any
    _preview_recorded: bool
    _token: str | None

    def __init__(self, doc: Any, text_range: Any, original_text: str, track_reviewable: bool = False) -> None:
        refuse_streamed_selection(doc, text_range)
        self.doc = doc
        self.text_range = text_range
        self.original_text = original_text
        self.track_reviewable = track_reviewable
        self.recorded = edit_is_recorded(doc, review=track_reviewable)
        self.last_write_error = None
        self._token = _review_scan.make_agent_token(uuid.uuid4().hex[:8], 0) if track_reviewable else None
        self._headings = headings_if_touched(doc, [text_range])
        self._compound_undo = WriterCompoundUndo(doc, _(self._UNDO_CONTEXT_TITLE))
        try:
            self._preview = self._open_preview()
        except Exception:
            self._compound_undo.close()
            raise
        self._preview_recorded = is_recording_changes(doc)

    def _open_preview(self) -> Any:
        raise NotImplementedError

    def _record(self, write: Callable[[], None]) -> None:
        if self.track_reviewable:
            with EditReviewSession(self.doc, get_ctx(), enabled=True):
                before_ids: set[Any] | None = None
                before_ids_ok = False
                try:
                    before_ids, before_ids_ok = _review_scan.snapshot_redline_ids(self.doc)
                except Exception:
                    log.debug("streamed edit: review tagging setup failed", exc_info=True)
                write()
                if before_ids is not None and self._token is not None:
                    try:
                        # Tag redlines so the inline review UI treats the streamed edit as one agent change.
                        # If the second-half tag call (at finish) returns None or raises, the start Delete
                        # keeps self._token while the final Insert stays untagged: the untagged Insert is
                        # still authored WriterAgent, so author-based guards treat it as the agent's, but
                        # the toolbar lists only the tagged Delete.
                        self._token = tag_agent_redlines(
                            self.doc,
                            before_ids,
                            before_reliable=before_ids_ok,
                            token=self._token,
                        )
                    except Exception:
                        log.debug("streamed edit: redline tagging failed", exc_info=True)
        else:
            with record_changes(self.doc, True):
                write()

    def _retarget_links(self) -> str | None:
        """Point links at headings this edit renamed. Returns a warning for links left stale."""
        if not self._headings:
            return None
        try:
            with record_changes(self.doc, self.recorded), \
                 EditReviewSession(self.doc, get_ctx(), enabled=self.track_reviewable) as session:
                detail = ", ".join(retarget_renamed_links(session, self.doc, self._headings)[1])
        except Exception as exc:
            reraise_if_disposed(exc)
            log.exception("streamed edit: heading link update failed")
            detail = str(exc)
        return _("Links to a renamed or deleted heading could not all be updated: {0}").format(detail) if detail else None

    def _finish(
        self,
        label: str,
        write_final: Callable[[], None],
        fallback_text: str,
        fallback_desc: str,
        fallback_err_msg: str,
        success_msg: str,
    ) -> str | None:
        """Replace the streamed preview with the final write (recorded once when ``self.recorded``)."""
        try:
            if document_is_disposed(self.doc):
                # A closed document must not reach getRedlines or setString.
                raise DocumentDisposedError("Document closed during streamed edit")
            try:
                # Remove the preview untracked (it may be the user's own recorded Insert)
                # so that only the final write is recorded as one Insert.
                with record_changes(self.doc, False):
                    self._preview.setString("")
                if self.recorded:
                    self._record(write_final)
                else:
                    with record_changes(self.doc, False):
                        write_final()
                return self._retarget_links()
            except Exception as exc:
                # A closed document is not "the text was kept".
                reraise_if_disposed(exc)
                log.exception("Failed to finalize %s", label)

                try:
                    with record_changes(self.doc, False):
                        self._preview.setString(fallback_text)
                except Exception as e:
                    reraise_if_disposed(e)
                    log.warning("%s: fallback setString failed", label, exc_info=True)
                    return fallback_err_msg.format(f"{fallback_desc}: {e}")
                return success_msg
        finally:
            self._compound_undo.close()


class WriterStreamedRewriteSession(_WriterStreamedSessionBase):
    """Manage a streamed Writer edit that replaces the selection.

    Refuses with :class:`StreamedSelectionRefused` before any write when the range
    contains, touches, or lies inside a tracked change, or includes a table.
    ``finish()`` with empty or scaffold-only ``generated_text`` leaves the
    document unchanged and records nothing. Characters the model actually sent,
    including whitespace, still apply as a rewrite. The undo context spans the
    whole stream, so user edits made while streaming join the agent's undo step
    (known limitation, see :class:`WriterCompoundUndo`).
    """

    _UNDO_CONTEXT_TITLE: ClassVar[str] = N_("WriterAgent: Edit selection")

    generated_text: str
    preserve_paragraph_breaks: bool

    def __init__(
        self,
        doc: Any,
        text_range: Any,
        original_text: str,
        track_reviewable: bool = False,
        *,
        preserve_paragraph_breaks: bool = False,
    ) -> None:
        self.generated_text = ""
        self.preserve_paragraph_breaks = preserve_paragraph_breaks
        super().__init__(doc, text_range, original_text, track_reviewable=track_reviewable)

    def _open_preview(self) -> Any:
        text = self.text_range.getText()
        if self.recorded:
            # SwContentIndexReg::Update (sw/source/core/bastyp/index.cxx:231-275) moves
            # collapsed cursors at the boundary; placing preview at getStart() keeps it
            # in front of the struck original deletion.
            preview = text.createTextCursorByRange(self.text_range.getStart())
            self._record(lambda: self.text_range.setString(""))
        else:
            preview = text.createTextCursorByRange(self.text_range)
            preview.setString("")
        return preview

    def append_chunk(self, chunk: str) -> None:
        """Append streamed text to the visible preview and shadow buffer."""
        if not chunk:
            return
        _reject_lone_surrogate(chunk)
        self.generated_text += chunk
        if self.preserve_paragraph_breaks:
            return
        cleaned = strip_echoed_edit_scaffolding(self.generated_text)
        _write_stream_chunk(self, cleaned, "streamed rewrite")

    def finish(self) -> str | None:
        """Finalize the rewrite. Returns a warning message on degraded success."""
        try:
            final_text = strip_echoed_edit_scaffolding(self.generated_text)
            if not final_text:
                self.abort_and_restore()
                return _stream_write_warning(self.last_write_error)

            def _write_final() -> None:
                if self.preserve_paragraph_breaks:
                    # _replace_range_with_paragraph_text writes via its own internal cursor,
                    # leaving _preview collapsed at the end; a rare partial failure there would
                    # append fallback_text after the partial paragraphs.
                    _replace_range_with_paragraph_text(
                        self._preview,
                        final_text,
                        collapse_blank_paragraph_lines=True,
                    )
                else:
                    self._preview.setString(final_text)

            return self._finish(
                label="streamed rewrite",
                write_final=_write_final,
                fallback_text=final_text,
                fallback_desc="restore generated text failed",
                fallback_err_msg=_("Failed to finalize the tracked edit and preserve the generated text: {0}"),
                success_msg=_(
                    "Failed to collapse the streamed edit into a single tracked change. "
                    "The generated text was kept, but it may still appear as multiple tracked changes."
                ),
            )
        finally:
            self._compound_undo.close()

    def abort_and_restore(self) -> None:
        """Restore the original text after an error (or clear preview if undo is unavailable in a recorded run)."""
        restored_via_undo = False
        if self._compound_undo.close():
            restored_via_undo = self._compound_undo.rollback_if_top()
        if not restored_via_undo:
            log.warning(
                "streamed rewrite: compound undo never opened or undo failed; %s",
                "clearing preview untracked" if self.recorded else "restoring original text via setString",
            )
            try:
                with record_changes(self.doc, False):
                    self._preview.setString("" if self.recorded else self.original_text)
            except Exception:
                log.exception("streamed rewrite: fallback setString failed")


class WriterStreamedAppendSession(_WriterStreamedSessionBase):
    """Manage a streamed Writer APPEND (extend-selection) that records one tracked insertion.

    Unlike :class:`WriterStreamedRewriteSession` (which replaces the range), extend-selection
    never writes the selection in any mode and streams the continuation at a collapsed
    cursor after it. In recorded runs ``finish()`` removes the untracked preview and
    inserts the continuation once as a tracked insertion. The undo context spans the whole
    stream, so user edits made while streaming join the agent's undo step (known limitation,
    see :class:`WriterCompoundUndo`).

    Refuses with :class:`StreamedSelectionRefused` before opening the undo context and
    before any write when the range contains, touches, or lies inside a tracked change,
    or includes a table.
    """

    _UNDO_CONTEXT_TITLE: ClassVar[str] = N_("WriterAgent: Extend selection")

    appended_text: str

    def __init__(self, doc: Any, text_range: Any, original_text: str, track_reviewable: bool = False) -> None:
        self.appended_text = ""
        super().__init__(doc, text_range, original_text, track_reviewable=track_reviewable)

    def _open_preview(self) -> Any:
        return self.text_range.getText().createTextCursorByRange(self.text_range.getEnd())

    def append_chunk(self, chunk: str) -> None:
        """Append streamed text at the cursor after the selection."""
        if not chunk:
            return
        _reject_lone_surrogate(chunk)
        self.appended_text += chunk
        _write_stream_chunk(self, self.appended_text, "streamed append")

    def finish(self) -> str | None:
        """Finalize the appended continuation. Returns a warning on degraded success."""
        try:
            if not self.appended_text:
                return _stream_write_warning(self.last_write_error)

            return self._finish(
                label="streamed append",
                write_final=lambda: self._preview.setString(self.appended_text),
                fallback_text=self.appended_text,
                fallback_desc="restore continuation failed",
                fallback_err_msg=_("Failed to collapse the streamed continuation into a single tracked change: {0}"),
                success_msg=_(
                    "Failed to collapse the streamed continuation into a single tracked change. "
                    "The text was kept, but may not be reviewable."
                ),
            )
        finally:
            self._compound_undo.close()

    def abort_and_restore(self) -> None:
        """After a streaming error, keep the partial continuation as one tracked insertion when recording or review is on."""
        warning = self.finish()
        if warning:
            log.warning("streamed append abort_and_restore: %s", warning)
