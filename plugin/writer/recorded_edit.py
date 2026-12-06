# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Review-mode readers, recording wrappers, and ``flag_*`` result annotations.

Shared by every edit path so callers can read ``doc.agent_edit_review_mode``,
wrap mutations in ``EditReviewSession`` or grouped undo, and annotate tool
results with tracked/untracked status without duplicating mode checks.
"""

from __future__ import annotations

from typing import Any, Callable, TypeVar

from plugin.doc.compound_undo import commit_or_rollback, next_agent_edit_undo_title
from plugin.doc.undo import commit_or_rollback_mutation
# Module-qualified on purpose: plugin/testing_runner.py replaces config.get_config while native
# suites run (review mode reads "off" unless a test sets it); a from-import would keep the original.
from plugin.framework import config
from plugin.framework.doc_type import is_writer
from plugin.framework.errors import append_warnings
from plugin.framework.i18n import _
from plugin.writer import review_authors
from plugin.writer.edit_review import EditReviewSession
from plugin.writer.record_changes import is_recording_changes, overlaps_foreign_insertion

_AGENT_EDIT_REVIEW_MODES = frozenset({"off", "record", "wait"})


def get_agent_edit_review_mode() -> str:
    """Read ``doc.agent_edit_review_mode`` (off / record / wait); unknown values → off."""
    raw = config.get_config("doc.agent_edit_review_mode")
    if isinstance(raw, str):
        mode = raw.strip().lower()
        if mode in _AGENT_EDIT_REVIEW_MODES:
            return mode
    return "off"


def review_recording_enabled() -> bool:
    """True when agent edits must be recorded as reviewable tracked changes.

    Every agent edit path must use this helper (or ``get_agent_edit_review_mode``) — not the
    raw config key.
    """
    return get_agent_edit_review_mode() in ("record", "wait")


def edit_is_recorded(doc: Any, *, review: bool | None = None) -> bool:
    """True when an agent edit of *doc* made now is recorded as a tracked change.

    *review* is a review-mode decision the caller already took and gives its ``EditReviewSession``;
    ``None`` reads it now. When recording is off, the user's own Track Changes > Record decides.
    """
    return (review_recording_enabled() if review is None else review) or is_recording_changes(doc)


def format_overlaps_foreign_insertion(doc: Any, ctx: Any, ranges: list[Any]) -> bool:
    """True when a character format recorded now on *ranges* covers a pending insertion it cannot fold into.

    LibreOffice folds a format into a pending insertion only when the authors match
    (``IsOwnRedline`` in ``DocumentRedlineManager::PreAppendFormatRedline``), so an insertion by
    anyone else becomes the Format redline and Reject keeps the inserted text. Call inside the
    review session, which has set the author LibreOffice stamps now, and before the write.
    """
    return overlaps_foreign_insertion(doc, ranges, review_authors.office_author(ctx))


def paragraph_redline_author(ctx: Any) -> str:
    """Author for ``ParagraphFormat`` redlines, which makeRedline does not stamp itself.

    They never fold into an insertion (DocumentRedlineManager::AppendRedline has no case for
    them), so unlike a character format, a foreign insertion in the range does not matter.
    """
    return review_authors.INSERT_AUTHOR if review_recording_enabled() else review_authors.office_author(ctx)


def flag_style_unreviewed(result: dict[str, Any], doc: Any | None = None) -> None:
    """Flag style and page-layout mutations for the user when changes are being recorded.

    Callers pass *doc* when the mutation never creates a redline (so the flag also fires
    when the user has Track Changes > Record on while agent review is Off), including
    header/footer writes that enabled the region or changed auto-height. Callers omit
    *doc* when Writer records the change itself while the document is recording
    (character styles). Paragraph ``apply_style`` records its own ``ParagraphFormat``
    redline whenever the document is recording or agent review is on.
    """
    if result.get("status") != "ok":
        return
    if edit_is_recorded(doc) if doc is not None else review_recording_enabled():
        result["style_unreviewed"] = True


def flag_unrejectable_style(result: dict[str, Any], warning: str) -> None:
    """Flag a successful edit whose formatting change can no longer be rejected and add *warning*."""
    if result.get("status") == "ok":
        result["style_unreviewed"] = True
        append_warnings(result, [warning])


def flag_tracked(result: dict[str, Any]) -> None:
    """Report, in place, that Writer recorded this successful mutation as a tracked change the user has not reviewed.

    Callers decide from what was recorded (``record_write``'s recording state for inserts, a verified
    redline or primitive result, or ``EditReviewSession.left_tracked_changes``), never from the review
    mode, which can change between the edit and the result. Call once per result after the message is
    final (the note is appended). In Record/Wait the result also carries review_mode, read here on
    every result because the user can switch it mid-session; the do-not-resolve note is appended in
    every mode, since every caller reports a recorded edit (including Off while the user records).
    """
    result["tracked"] = True
    result["pending_review"] = True
    mode = get_agent_edit_review_mode()
    if mode != "off":
        result["review_mode"] = mode
    note = (
        "Applied as a tracked change pending the user's review — do not accept or reject it"
        " yourself, and you will not be notified whether it is later accepted or rejected."
    )
    msg = result.get("message") or ""
    result["message"] = f"{msg} {note}" if msg else note


def flag_tracked_delete(result: dict[str, Any], what: str) -> None:
    """Report a deletion LibreOffice recorded: the item stays in the document, struck, until the user resolves it.

    *what* names the item with its verb ("footnote at index 0 is", "2 fields are"). Without this
    the result reads as a plain deletion while the read tools still list the item.
    """
    result["message"] = (
        f"{what} marked for deletion as a tracked change; it stays in the document "
        "until the user accepts or rejects it."
    )
    flag_tracked(result)


def flag_untracked(result: dict[str, Any], doc: Any, message: str, *, replaced_pending: bool = False) -> None:
    """Flag a Writer mutation, or the part of one, that was not recorded as a tracked change.

    *replaced_pending* means the text it replaced was struck as a tracked deletion, which keeps
    ``pending_review``, ``tracked: False``, and the warning even if the review mode is off by now;
    it also appends "Do not accept or reject it yourself." because that pending deletion belongs to
    the user's review. A result that ``flag_tracked`` already marked keeps ``tracked: True``, because
    part of the call was recorded; only the warning is added for the part that was not.
    """
    if result.get("status") != "ok" or not is_writer(doc):
        return
    if replaced_pending:
        result["pending_review"] = True
        message = f"{message} {_('Do not accept or reject it yourself.')}".strip()
    elif not edit_is_recorded(doc):
        return
    if result.get("tracked") is not True:
        result["tracked"] = False
    existing = result.get("warning")
    result["warning"] = f"{existing} {message}".strip() if existing else message


def flag_untracked_delete(result: dict[str, Any], doc: Any, what: str) -> None:
    """Flag a Writer deletion that was not recorded as a tracked change."""
    flag_untracked(
        result,
        doc,
        _(
            "LibreOffice cannot record deleting a %s as a tracked change, "
            "so it was deleted directly and cannot be rejected (Ctrl+Z undoes it). Tell the user."
        )
        % what,
    )


def edit_review_wait_seconds() -> int:
    """Max seconds ``apply_content`` may block waiting for review; 0 = don't wait."""
    if get_agent_edit_review_mode() != "wait":
        return 0
    return max(0, int(config.get_config("doc.edit_review_timeout")))


_T = TypeVar("_T")


def run_in_review_session(
    doc: Any, ctx: Any, run: Callable[[EditReviewSession], _T], *, format_ranges: list[Any] | None = None
) -> tuple[_T, bool]:
    """Run *run(session)* in an ``EditReviewSession``; return ``(its value, recording)``.

    *recording* is ``is_recording_changes(doc)`` read inside the session after *run* -- True
    exactly when LibreOffice recorded what the edit inserted. *format_ranges* is passed to
    the session (see ``EditReviewSession``).
    """
    with EditReviewSession(doc, ctx, enabled=review_recording_enabled(), format_ranges=format_ranges) as review:
        return run(review), is_recording_changes(doc)


def commit_recorded_mutation(
    doc: Any,
    ctx: Any,
    undo_title: str,
    mutate: Callable[[], Any],
    what: str,
    rollback_msg: str,
    *,
    code: str = "TOOL_EXECUTION_ERROR",
    **extra_error: Any,
) -> tuple[dict[str, Any] | None, bool]:
    """Run *mutate* recorded in a review session inside an undo transaction.

    The review session wraps the undo transaction so that a rollback drops the session's
    recorded changes (``session=session``) and the edit stays one Ctrl+Z step. Returns
    ``(error, recording)``.
    """
    return run_in_review_session(
        doc,
        ctx,
        lambda session: commit_or_rollback_mutation(
            doc,
            undo_title,
            lambda: session.record_mutation(mutate),
            what,
            rollback_msg,
            code=code,
            session=session,
            **extra_error,
        ),
    )


def record_write(doc: Any, ctx: Any, apply_fn: Callable[[], _T]) -> tuple[_T, bool]:
    """Run one logical Writer edit as one reviewable change; return (apply_fn's value, recording).

    In Record/Wait the review session turns Track Changes on under WriterAgent's author and tags
    what LibreOffice records as one change; in Off the edit applies as is, so the user's own
    recording still records it. *recording* is is_recording_changes(doc) read inside the session
    after the edit, so it is True exactly when LibreOffice recorded what the edit inserted; callers
    pass it to flag_tracked for inserts, while deletes that LibreOffice may perform outright decide
    from their own primitive. On a non-Writer document apply_fn runs directly and *recording* is
    False: Calc's RecordChanges (ScModelObj::setPropertyValue, sc/source/ui/unoobj/docuno.cxx)
    is a different feature the session must not switch on.
    """
    if not is_writer(doc):
        return apply_fn(), False
    return run_in_review_session(doc, ctx, lambda review: review.record_mutation(apply_fn))


def run_in_undo_group(
    doc: Any,
    session: EditReviewSession,
    fn: Callable[[], Any],
    *,
    enter_session: bool = True,
    what: str = "this content edit",
    title: str | None = None,
) -> Any:
    """Run *fn* in one compound undo group and raise on failure; refuses with UNDO_UNAVAILABLE when undo is unavailable.

    *session*'s review records are dropped when the group is rolled back. Without a session, use
    ``UndoStepOrRollback``; when the caller needs to inspect the outcome, call ``commit_or_rollback``.
    When *enter_session* is True, *session* is entered inside ``mutate`` so the undo
    step is outermost and any rollback runs after *session* restores ``RecordChanges``
    and the author. Callers that already hold ``with session:`` pass ``enter_session=False``.
    """
    result_holder: list[Any] = []

    def do_mutate() -> None:
        if enter_session:
            with session:
                result_holder.append(fn())
        else:
            result_holder.append(fn())

    outcome = commit_or_rollback(
        doc,
        next_agent_edit_undo_title() if title is None else title,
        do_mutate,
        what=what,
        session=session,
    )

    outcome.raise_failure()

    return result_holder[0] if result_holder else None
