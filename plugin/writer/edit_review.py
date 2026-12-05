# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Edit review session: agent edits land as reviewable tracked changes, and the agent
learns the per-change outcome.

The session, streamed sessions and surgical helpers stay in one module because they share
the redline helpers and many call sites import from here (compound undo is in
plugin.doc.compound_undo).

One module owns the whole review story (recording state, author scoping, change tagging,
anchoring, outcome detection, wait-for-review), so entry points don't sprinkle
``RecordChanges`` / author toggles around::

    with EditReviewSession(doc, ctx, enabled=flag) as session:
        session.record_mutation(apply_fn)      # one call per logical change
    outcomes = session.wait_for_review(timeout=600)   # polls on the caller's thread

How a change is tracked end to end:

* ``record_mutation`` snapshots the document's redline identifiers, runs the edit, and tags
  every NEW redline's ``RedlineComment`` with a per-change token (``wa-review:<session>:<n>``).
  ``<n>`` is the per-attempt counter, not ``len(self.changes)``.
  Completion is a reliable empty intersection of those comments with tokens on registered
  ``ChangeRecord``s — NOT "zero redlines in the document", and NOT "every
  ``wa-review:<session>:`` comment is gone". A tag left behind when the change was not
  registered (tagging failed, or the missing-anchor clear left the token) must not keep
  ``wait_for_review`` blocked. An incomplete scan still fail-closes. The user's own
  pre-existing redlines never block or confuse it.
* Each change is anchored by a text cursor spanning its redline span (for a change across
  several texts such as table cells, the first text that changes), so it survives positions
  shifting as other changes are resolved. Cursors follow edits and never enter undo history,
  so nothing is removed after review. Text typed directly after a pending change joins it.
* Outcome detection must survive the redline disappearing on BOTH accept and reject, and the
  user editing the text during review. At record time we derive, from the tracked state, the
  paragraph text as it would read after an accept (skip tracked deletions) and after a reject
  (skip tracked insertions). At review end the anchored paragraph is compared against both:
  equal to the accept form -> ``accepted``; the reject form -> ``rejected``; anything else ->
  ``modified`` (the agent must not assume either text survived).

The session is inert when ``enabled`` is False (edits apply directly, ``wait_for_review``
returns an empty complete result), and degrades to inert if tracking cannot be enabled.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import itertools
import logging
import re
import time
import uuid
from typing import Any, Callable, ClassVar, NamedTuple, TypeVar

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.undo import commit_or_rollback_mutation
from plugin.doc.compound_undo import (
    AGENT_EDIT_UNDO_TITLE,
    UndoLock,
    UndoStepOrRollback,
    WriterCompoundUndo,
    commit_or_rollback,
)
from plugin.doc.text_helpers import (
    FAILED,
    TrackedDeletions,
    go_right,
    is_text_table,
    iter_elements,
    iter_portions,
    redline_endpoints,
    starts_at_or_after,
)
# Module-qualified on purpose: plugin/testing_runner.py replaces config.get_config while native
# suites run (review mode reads "off" unless a test sets it); a from-import would keep the original.
from plugin.framework import config
from plugin.framework.doc_type import is_writer
from plugin.framework.errors import (
    DocumentDisposedError,
    WriterAgentException,
    append_warnings,
    document_is_disposed,
    reraise_if_disposed,
    uno_read,
)
from plugin.framework.send_cancellation import SendCancellation, is_cancelled
from plugin.framework.i18n import N_, _
from plugin.framework.tool_schema import lone_surrogate_error
from plugin.framework.uno_context import get_ctx
from plugin.writer import html_import_styles
from plugin.writer import review_authors
from plugin.writer import review_scan as _review_scan
from plugin.writer.heading_links import headings_if_touched, retarget_renamed_links
from plugin.writer.search import project_lenient_replacement
from plugin.writer.html_import import (
    char_before_range,
    normalize_replaced_nbsp,
    replace_preserving_format,
    whole_replace_keeps_formatting,
)
from plugin.writer.record_changes import (
    INSERT_DELETE_REDLINES,
    is_recording_changes,
    overlaps_foreign_insertion,
    record_changes,
    redline_kinds_covering,
    redline_spans,
)
from plugin.writer.review_view_attachment import refresh_review_toolbar
from plugin.writer.word_diff_split import SplitResult, SubEdit, split_change

log = logging.getLogger(__name__)

_PREVIEW_MAX_CHARS = 300
# Frame portions read "", so without a mark an object-only change reads the same accepted
# and rejected; _preview strips it because it is not document text.
_OBJECT_MARK = "\ufffc"


def _preview(text: str) -> str:
    """Bound a preview string (a full-document replace would otherwise ship megabytes)."""
    text = text.replace(_OBJECT_MARK, "")
    if len(text) <= _PREVIEW_MAX_CHARS:
        return text
    return text[: _PREVIEW_MAX_CHARS - 1] + "…"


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


def changes_protected(doc: Any) -> bool:
    """True when *doc*'s tracked changes are password-protected (Edit > Track Changes > Protect).

    LibreOffice then disables every Accept and Reject command: the single-change ones in
    ``SwView::GetState`` (``sw/source/uibase/uiview/viewstat.cxx``) and Accept All / Reject All
    in ``SwDocShell::GetState`` (``sw/source/uibase/app/docsh.cxx``), both through
    ``SwDocShell::HasChangeRecordProtection``. Nobody can resolve a pending agent change until
    the protection is removed.
    """
    return len(doc.getPropertyValue("RedlineProtectionKey")) > 0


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


def _tag_new_redlines(redlines: list[Any], token: str) -> tuple[bool, int]:
    """Stamp *token* (RedlineComment) on every redline -- ALL-OR-NOTHING. Returns
    ``(success, orphans_remaining)`` as TWO separate values so success can never be confused with a
    count (with a single int, "n tagged ok" and "n orphans after a failure" are the same value
    when n == len):

      * ``(True, 0)``  -> every redline tagged (success);
      * ``(False, 0)`` -> a failure that was FULLY reverted (NO redline left carrying the token);
      * ``(False, n)`` -> a failure where ``n`` redlines still carry the token and could not be
        cleared. Only reachable if setPropertyValue fails on a redline we just set (a broken UNO
        state) -- the tag genuinely cannot be removed via the API then.

    Any path through the ``except`` is a FAILURE (``success=False``), even if every redline happened
    to end up tagged -- the caller must not register a change reached through the error path. On
    failure the revert sweep includes the redline whose set JUST raised (setPropertyValue can mutate
    the comment and THEN throw, so it may carry the token though it never entered ``applied``);
    after attempting to clear each it READS the comment back and counts only those that
    still carry the token (or can't be read) as orphans."""
    applied: list[Any] = []
    for rl in redlines:
        try:
            rl.setPropertyValue("RedlineComment", token)
            applied.append(rl)
        except Exception:
            log.warning("EditReviewSession: tagging a redline failed; reverting the partial tag set",
                        exc_info=True)
            orphans = 0
            for done in applied + [rl]:  # include the just-failed redline -- its set may have mutated
                try:
                    done.setPropertyValue("RedlineComment", "")
                except Exception:
                    log.warning("EditReviewSession: reverting a redline tag failed", exc_info=True)
                try:
                    if str(done.getPropertyValue("RedlineComment")) == token:
                        orphans += 1  # still carries our token -> a real orphan we could not remove
                except Exception:
                    orphans += 1  # can't confirm it's clean -> count conservatively (fail closed)
            return False, orphans  # FAILURE -- orphans>0 means tag(s) remain we could not remove
    return True, 0


def _tag_new_change(
    doc: Any,
    before: set[Any],
    before_ok: bool,
    mint_token: Callable[[], str],
    who: str,
) -> tuple[str, list[Any]] | None:
    """Find newly produced redlines and stamp them with a minted agent token.

    Fails closed (returns None) on four rungs:
    - pre-edit snapshot unreliable: a partial snapshot could stamp a user redline,
      which Accept/Reject All would later resolve;
    - post-edit scan incomplete: could register only one mark of a Delete/Insert pair,
      leaving a half-tagged change;
    - no new redlines found: nothing to tag;
    - tagging failure: partial tag set is reverted; if any orphan tags remain, surfaces
      them loudly.
    An untagged edit reads as the user's own and is never resolved in bulk.
    The token is minted via *mint_token* only once there is something to tag, so
    no change index is burned on untagged edits or early aborts.
    """
    if not before_ok:
        log.warning(
            "%s: pre-edit redline snapshot unreliable; leaving this edit untagged "
            "(not a reviewable agent change) to avoid mis-tagging user redlines",
            who,
        )
        return None
    new_redlines, after_ok = _review_scan.new_redlines_since(doc, before)
    if not after_ok:
        log.warning(
            "%s: post-edit redline scan incomplete; leaving this edit untagged "
            "to avoid registering a half-tagged change",
            who,
        )
        return None
    if not new_redlines:
        return None
    token = mint_token()
    success, orphans = _tag_new_redlines(new_redlines, token)
    if not success:
        if orphans:
            log.warning(
                "%s: tagging failed and %d orphan tag(s) could not be reverted; "
                "leaving this edit unregistered",
                who,
                orphans,
            )
        else:
            log.warning(
                "%s: tagging failed and was reverted; leaving this edit untagged "
                "(not a reviewable agent change)",
                who,
            )
        return None
    return token, new_redlines


def tag_agent_redlines(
    doc: Any,
    before_ids: set[Any],
    before_reliable: bool = False,
    token: str | None = None,
) -> str | None:
    """Stamp a ``wa-review:<session>:<n>`` token on every redline created since
    *before_ids*, marking them as ONE agent change so the inline review UI recognizes them.

    When *token* is given, that token is stamped instead of minting a fresh one so
    separate writes in one streamed edit share a single change token.

    Refuses (returns None) when *before_reliable* is False: a partial BEFORE snapshot could
    misclassify a pre-existing USER redline as new and stamp it as an agent change, after which
    Accept/Reject All would resolve the user's own change. The edit still stands;
    its redlines just stay untagged -> treated as the user's -> never auto-resolved. *before_reliable*
    defaults to False (fail closed): a caller must explicitly assert a verified-complete snapshot
    (the boolean returned by ``snapshot_redline_ids``) to enable tagging."""
    mint_token = (
        (lambda: token)
        if token is not None
        else (lambda: _review_scan.make_agent_token(uuid.uuid4().hex[:8], 0))
    )
    tagged = _tag_new_change(
        doc,
        before_ids,
        before_reliable,
        mint_token,
        "tag_agent_redlines",
    )
    if tagged is None:
        return None
    # Full success. Streamed edit paths tag their redlines here instead of via record_mutation, so
    # this is where they must reveal the review fast-travel toolbar -- otherwise it never appears
    # for those edits. Best-effort/silent; runs on the edit's (main) thread.
    # See docs/writer/reviewable-agent-edits.md ("Inline review UI").
    refresh_review_toolbar(doc)
    return tagged[0]


def _string_skipping_redline(text_range: Any, skip_type: str) -> str:
    """Text of *text_range* as Writer leaves it after removing every *skip_type* redline.

    ``skip_type="Delete"`` gives Accept All; ``skip_type="Insert"`` gives Reject All.
    A paragraph break inside a removed run goes with it, because Writer removes the run
    with ``DeleteAndJoin`` (``lcl_AcceptRedline`` / ``lcl_RejectRedline``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``). ``Frame`` portions read as
    ``_OBJECT_MARK`` so object-only changes are distinguishable. Content controls and
    metadata are flattened via ``iter_portions``.

    Separate from ``text_helpers.get_string_without_tracked_deletions``, which keeps a
    wholly struck paragraph's slot as an empty line for offsets and is Delete-only. If the
    walk cannot start, returns the raw string; if it fails part way, returns the text
    read so far.
    """
    # The raw string is the fail-closed result when the walk cannot start.
    # A closed document must not come back as "".
    para_enum = uno_read(lambda: text_range.createEnumeration(), FAILED)
    if para_enum is FAILED:
        return text_range.getString()

    parts: list[str] = []

    def walk() -> None:
        skipping = False
        joined = True
        for para in iter_elements(para_enum):
            try:
                portion_enum = para.createEnumeration()
            except Exception as exc:
                reraise_if_disposed(exc)
                continue
            lead = "" if joined else "\n"
            chunks: list[str] = []
            try:
                for portion, portion_type in iter_portions(portion_enum):
                    if portion_type is None:
                        if chunks:
                            parts.append(lead + "".join(chunks))
                        return
                    if portion_type == "Redline":
                        if str(portion.getPropertyValue("RedlineType")) == skip_type:
                            skipping = bool(portion.getPropertyValue("IsStart"))
                        continue
                    if skipping:
                        continue
                    chunk = portion.getString() or (_OBJECT_MARK if portion_type == "Frame" else "")
                    if chunk:
                        chunks.append(chunk)
            except Exception as exc:
                reraise_if_disposed(exc)
                if chunks:
                    parts.append(lead + "".join(chunks))
                return
            parts.append(lead + "".join(chunks))
            joined = skipping

    uno_read(walk, None)
    return "".join(parts)


def _force_show_changes(doc: Any, who: str) -> None:
    try:
        doc.setPropertyValue("ShowChanges", True)
    except Exception:
        log.debug("%s: could not force ShowChanges", who, exc_info=True)


def _pending_without_token(records: list[ChangeRecord], spans: list[tuple[Any, Any]]) -> set[str]:
    """Tokens of *records* still pending although their token is on no redline.

    Undo then Redo brings an agent change back without its token, and editing the change
    comment (Edit > Track Changes > Manage) replaces the token; the change is still pending
    either way. *spans* are the agent-authored Insert and Delete redlines with no ``wa-review``
    token; one that touches a record's anchor keeps that record pending. Touching is enough
    because Redo puts the text back next to the anchor cursor rather than inside it. A part of
    the same edit that was never tagged (a deletion stacked on another author's insertion) also
    keeps it pending until the user resolves that part in Edit > Track Changes > Manage.
    """
    pending: set[str] = set()
    if not spans:
        return pending
    for record in records:
        # A cursor whose table cell or frame was deleted cannot be read; that change is not pending.
        text = uno_read(record.anchor.getText, None)
        if text is None:
            continue
        if any(starts_at_or_after(text, record.anchor.getEnd(), start)
               and starts_at_or_after(text, end, record.anchor.getStart())
               for start, end in spans):
            pending.add(record.token)
    return pending


@dataclass(frozen=True)
class ChangeRecord:
    """One reviewable change: its token, anchor, and the two expected end states."""

    token: str
    # Live UNO cursor; exclude from repr/compare/hash so off-main-thread logging or == never calls UNO.
    anchor: Any = field(compare=False, repr=False)
    accepted_text: str
    rejected_text: str
    original_preview: str
    proposed_preview: str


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


class EditReviewSession:
    """Record agent edits as tagged tracked changes and report per-change outcomes."""

    doc: Any
    ctx: Any
    enabled: bool
    session_id: str
    _active: bool
    _was_recording: bool
    _track_inert_snapshot: bool
    _format_ranges: list[Any] | None

    def __init__(
        self,
        doc: Any,
        ctx: Any,
        enabled: bool,
        *,
        track_inert_snapshot: bool = False,
        format_ranges: list[Any] | None = None,
    ) -> None:
        self.doc = doc
        self.ctx = ctx
        self.enabled = enabled
        self._track_inert_snapshot = track_inert_snapshot
        self._format_ranges = format_ranges
        self.session_id = uuid.uuid4().hex[:8]
        self.changes: list[ChangeRecord] = []
        self._next_change: int = 0
        self._active = False
        self._was_recording = False
        self._record_cm: Any = None
        self._prior_author: tuple[str, str, str] | None = None
        self._first_snapshot: tuple[set[Any], bool] | None = None

    # -- context manager --------------------------------------------------------------------

    def __enter__(self) -> "EditReviewSession":
        if not self.enabled:
            return self
        self._record_cm = record_changes(self.doc, True)
        self._was_recording = self._record_cm.__enter__()
        if not is_recording_changes(self.doc):
            # Cannot track: degrade to a direct (unreviewed) edit rather than failing.
            log.warning("EditReviewSession: could not enable RecordChanges; edits will be unreviewed")
            self._record_cm.__exit__(None, None, None)
            self._record_cm = None
            return self
        self._active = True
        # A character format over another author's pending insertion keeps the office author:
        # LibreOffice folds a format into an insertion only when both have the same author
        # (IsOwnRedline in DocumentRedlineManager::PreAppendFormatRedline), so the user's own
        # insertion stays rejectable as one change.
        if self._format_ranges is None or not overlaps_foreign_insertion(
            self.doc, self._format_ranges, review_authors.INSERT_AUTHOR
        ):
            self._prior_author = review_authors.begin(self.ctx)
        # Make the markup visible so the user actually sees what to review.
        _force_show_changes(self.doc, "EditReviewSession")
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if not self._active:
            return
        review_authors.end(self.ctx, self._prior_author)
        self._prior_author = None
        if self._record_cm is not None:
            self._record_cm.__exit__(exc_type, exc, tb)
            self._record_cm = None
        # The anchors stay on the change records: outcomes are read after this block.

    # -- recording ---------------------------------------------------------------------------

    def _redline_idents(self) -> tuple[set[Any], bool]:
        """``(current redline keys, reliable)`` -- see ``snapshot_redline_ids``. reliable=False
        means the snapshot is incomplete and must NOT back a new-vs-pre-existing tagging decision."""
        return _review_scan.snapshot_redline_ids(self.doc)

    def record_mutation(self, apply_fn: Callable[[], Any],
                        original_preview: str = "", proposed_preview: str = "") -> Any:
        """Run one logical edit and register it as a reviewable change.

        Call once per logical change (per replaced match, per inserted block) so each gets
        its own accept/reject outcome. Returns ``apply_fn``'s return value.

        The edit is one undo step in every review mode, so one Ctrl+Z removes it whether or
        not a session is active. When ``apply_fn`` raises, ``UndoStepOrRollback`` undoes the
        step while it is still the newest one, or raises ``RollbackFailedError`` if it could
        not be undone. Otherwise a helper's own rollback nested inside this group could not
        run, because ``XUndoManager.undo`` refuses while a context is open
        (``UndoManagerHelper_Impl::impl_doUndoRedo``, framework/source/fwe/helper/undomanagerhelper.cxx).
        Inside a caller's undo group the step joins that group and the caller's rollback applies.
        A rollback inside ``apply_fn`` must therefore raise: an error dict returned after a
        partial write leaves that write in the document. When undo is locked or the group
        cannot be entered, raises ``ToolExecutionError`` with ``UNDO_UNAVAILABLE`` before
        *apply_fn* runs, so the edit never lands without an undo step.
        """
        with UndoStepOrRollback(self.doc, AGENT_EDIT_UNDO_TITLE, what="this edit"):
            if not self._active:
                # The user's own Track Changes recording still makes redlines; note them so
                # left_tracked_changes can report the edit whatever the review mode.
                if (
                    self._track_inert_snapshot
                    and self._first_snapshot is None
                    and is_recording_changes(self.doc)
                ):
                    self._first_snapshot = self._redline_idents()
                return apply_fn()
            return self._record_tagged(apply_fn, original_preview, proposed_preview)

    def _record_tagged(self, apply_fn: Callable[[], Any], original_preview: str, proposed_preview: str) -> Any:
        """Run *apply_fn* in an active session, then tag and anchor what it recorded.

        Runs inside the undo group ``record_mutation`` opened, so anything the tagging pass
        records joins the edit's one step. ``_tag_new_change`` writes ``RedlineComment``, which adds
        no undo action of its own, so Undo then Redo brings the redline back untagged.
        """
        # Every edit rescans all redlines instead of tracking deltas, because only a complete
        # scan can fail closed; batches are capped at doc.agent_edit_max_surgical_runs.
        before, before_ok = self._redline_idents()
        if self._first_snapshot is None:
            self._first_snapshot = (before, before_ok)
        result = apply_fn()

        # A failed tag or a failed missing-anchor clear can leave
        # wa-review:<session>:<n> on a redline without appending a ChangeRecord.
        # len(self.changes) would mint that same n again, so the leftover becomes
        # the next registered token and wait_for_review stays blocked after the
        # user resolves the new change.
        n = self._next_change
        def mint() -> str:
            self._next_change = n + 1
            return _review_scan.make_agent_token(self.session_id, n)

        tagged = _tag_new_change(self.doc, before, before_ok, mint, "EditReviewSession")
        if tagged is None:
            return result
        token, new_redlines = tagged

        # Bounding span across the new redlines -> anchor cursor + expected end states.
        # Built with cursor.gotoRange(range, expand=True): XTextRangeCompare is unreliable on
        # redline ranges (a tracked DELETE's text sits outside the normal flow), so comparing
        # starts/ends can collapse the span for replace changes.
        groups: list[list[Any]] = []
        at_table = False
        for rl in new_redlines:
            try:
                ends = redline_endpoints(rl)
            except Exception:
                log.debug("EditReviewSession: redline span unreadable", exc_info=True)
                continue
            for end in ends:
                # An end that sits on a table or section is an SwXTextTable/SwXTextSection, not a text range.
                host = uno_read(lambda: end.getText(), None)
                if host is None:
                    at_table = True
                    continue
                for text_group in groups:
                    if text_group[0].getText() == host:
                        text_group.append(end)
                        break
                else:
                    groups.append([end])
        anchor: Any = None
        accepted_text = rejected_text = ""
        accepted_all: list[str] = []
        rejected_all: list[str] = []
        if groups:
            try:
                anchor_span = None
                for text_group in groups:
                    span = text_group[0].getText().createTextCursorByRange(text_group[0])
                    for point in text_group[1:]:
                        span.gotoRange(point, True)  # expand=True grows the span in either direction
                    # Scope the captured states AND the anchor cursor to the CHANGE's own redline
                    # span, not the whole paragraph -- so when several changes share a paragraph each
                    # one's outcome/final_text reflects only itself, and a change deep in a long
                    # paragraph is never truncated out of the preview.
                    acc = _string_skipping_redline(span, "Delete")
                    rej = _string_skipping_redline(span, "Insert")
                    accepted_all.append(acc)
                    rejected_all.append(rej)
                    # The anchored text omits the table, so a table-only insert reads the same
                    # after Accept and Reject and must stay untagged; with several texts, only
                    # one that changes can tell Accept from Reject.
                    if anchor_span is None and (acc != rej or (len(groups) == 1 and not at_table)):
                        anchor_span, accepted_text, rejected_text = span, acc, rej
                anchor = anchor_span
            except Exception:
                anchor = None
                log.debug("EditReviewSession: anchoring failed for change %d", n, exc_info=True)

        # No anchor → do not register. ChangeRecord with anchor=None makes _outcome guess
        # rejected/modified (current is None). That is a lie to the model. Same as failed tagging:
        # the edit already applied; it stays untagged. Do not "fix" this by appending and
        # special-casing _outcome — missing anchor is not the same as a cursor that later became
        # unusable (pure-insert reject).
        # A failed clear can leave wa-review:<session>:<n> on the redline. The leftover stays
        # unregistered, its index is not issued again, and _pending_tokens ignores tokens that
        # are not on a ChangeRecord, so wait_for_review still finishes once every registered
        # change is resolved. Keep this untag attempt: when it succeeds the redline comment
        # is cleared.
        if anchor is None:
            log.warning(
                "EditReviewSession: no review anchor for change %d; leaving this edit untagged "
                "(not a reviewable agent change)",
                n,
            )
            # Keep bookkeeping writes off the undo stack so Ctrl+Z reverts the visible edit, not our bookkeeping.
            with UndoLock(self.doc):
                _tag_new_redlines(new_redlines, "")
            return result

        self.changes.append(ChangeRecord(
            token, anchor, accepted_text, rejected_text,
            original_preview or "\n".join(rejected_all),
            proposed_preview or "\n".join(accepted_all)))
        # A new pending change exists -> reveal the review fast-travel toolbar. Runs on the main
        # thread (the edit does), so the LayoutManager call is safe; best-effort/silent.
        # See docs/writer/reviewable-agent-edits.md ("Inline review UI").
        refresh_review_toolbar(self.doc)
        return result

    def tag_side_effects(self, apply_fn: Callable[[], Any]) -> Any:
        """Run *apply_fn* and stamp any new redlines with one agent token, without a ChangeRecord.

        Used for secondary changes (such as retargeted outline hyperlinks) whose accepted
        and rejected text are identical, so ``wait_for_review`` neither waits for them nor
        reports them in ``review.changes``.
        """
        if not self._active:
            if not is_recording_changes(self.doc):
                return apply_fn()
            # LibreOffice merges same-author redlines across a paragraph mark (IsPrevPos in
            # DocumentRedlineManager.cxx and SwRedlineData::CanCombine in docredln.cxx), so Reject
            # would join the paragraphs; switch author to WriterAgent for these side-effect redlines.
            prior = review_authors.begin(self.ctx)
            try:
                return apply_fn()
            finally:
                review_authors.end(self.ctx, prior)
        before, reliable = self._redline_idents()
        result = apply_fn()
        tag_agent_redlines(self.doc, before, before_reliable=reliable)
        return result

    def left_tracked_changes(self) -> bool:
        """Return True when this session's edits left a new redline in any mode.

        Covers Record/Wait (registered changes, untagged stacked deletes, or tagging
        failures) as well as Off when the user has Track Changes recording on. Returns
        False when the document was not recording at the first mutation, when nothing
        changed, or when text merged into an already-pending insertion. Main thread only.
        """
        if self.changes:
            return True
        if self._first_snapshot is None:
            return False
        before, before_ok = self._first_snapshot
        after, after_ok = self._redline_idents()
        return not (before_ok and after_ok) or bool(after - before)

    def accepted_paragraph_formats(self) -> bool:
        """Return True when a ``ParagraphFormat`` redline pending before this session's first edit is gone.

        LibreOffice accepts a paragraph's tracked paragraph formatting before every recorded insert
        or delete in it (tdf#119019: ``DocumentContentOperationsManager::InsertString`` and
        ``DeleteAndJoinWithRedlineImpl`` call ``AcceptRedlineParagraphFormatting``,
        ``sw/source/core/doc/DocumentContentOperationsManager.cxx``), so after the edit Reject All
        keeps that style change. Redlines are counted per type, author, date and comment, because
        one style change over several paragraphs (or a Word ``w:pPrChange`` per paragraph, dated to
        the second) gives every paragraph's redline the same four values; an accepted one lowers the
        count. False when either scan is incomplete or the document was not recording at the first
        mutation. Main thread only.
        """
        if self._first_snapshot is None:
            return False
        before, before_ok = self._first_snapshot
        after, after_ok = self._redline_idents()

        def signatures(keys: set[Any]) -> Counter[Any]:
            return Counter(key[1:] for key in keys if key[1] == "ParagraphFormat")

        return before_ok and after_ok and bool(signatures(before) - signatures(after))

    # -- review ------------------------------------------------------------------------------

    def _pending_tokens(self) -> tuple[set[str], bool] | None:
        """``(registered tokens that still have an unresolved redline, reliable)``, or ``None`` if closed.

        ``getRedlines()`` on a closed Writer model dereferences a null doc shell
        (``SwXTextDocument::getSwRedlines``, ``sw/source/uibase/uno/unotxdoc.cxx``). The
        liveness probe and the scan therefore share one main-thread call; this is the
        dispose check that ``execute_safe`` skips for async tools.

        The scan still collects every ``RedlineComment`` that starts with this session's
        prefix. The returned set is the intersection with tokens on ``ChangeRecord``s.

        A failed tag, or a missing-anchor clear that left orphans, does
        not register a change, but the redline can still carry
        ``wa-review:<session>:<n>``. ``wait_for_review`` must not loop
        until every such comment is gone. An unregistered leftover blocks
        only if a later ``ChangeRecord`` is given the same token, which
        the counter prevents.

        An unregistered token must not block completion. A registered
        token that is still on a redline still waits. ``reliable`` stays
        False when the scan is incomplete (enum/count error, a
        count/enumeration mismatch, or an unreadable comment). An empty
        intersection from a partial scan is not completion — the caller
        fail-closes and keeps waiting, because the unseen tail might
        still hold a registered change.
        """
        if document_is_disposed(self.doc):
            return None
        prefix = _review_scan.session_token_prefix(self.session_id)
        registered = {record.token for record in self.changes}
        seen: set[str] = set()
        untagged_spans: list[tuple[Any, Any]] = []

        def on_item(rl: Any) -> bool:
            try:
                comment = str(rl.getPropertyValue("RedlineComment"))
            except Exception:
                return False
            if comment.startswith(prefix):
                seen.add(comment)
            elif (not _review_scan.is_agent_token(comment)
                  and rl.getPropertyValue("RedlineAuthor") in review_authors.AGENT_AUTHORS
                  # Only Insert/Delete redlines stand in for a change whose token is gone; an untagged
                  # agent Format or ParagraphFormat redline (one stacked on another author's change, or
                  # one Redo brought back) does not.
                  and rl.getPropertyValue("RedlineType") in INSERT_DELETE_REDLINES):
                untagged_spans.append(redline_endpoints(rl))
            return True

        reliable = _review_scan.scan_redlines(self.doc, on_item)[0]
        pending = seen & registered
        pending |= _pending_without_token([r for r in self.changes if r.token not in pending], untagged_spans)
        if not reliable:
            log.debug("EditReviewSession: pending check enumeration incomplete")
        return pending, reliable

    def _change_text_at_anchor(self, record: ChangeRecord) -> str | None:
        """Current text of the CHANGE's own region (its anchor cursor span), or None when the
        cursor is unusable, for example when its table cell or frame was deleted. Scoped to the
        change, not the whole paragraph, so a neighbouring change sharing the paragraph never
        contaminates this one's reported text."""
        try:
            # Skip tracked DELETIONS so the text reads as the region WOULD after accepting, instead
            # of gluing struck text to the insertion (e.g. "quickfast"). _outcome is unaffected: a
            # RESOLVED change has no redlines left, so this equals the raw string there; for a
            # pending change _outcome short-circuits to "pending" before comparing text.
            return _string_skipping_redline(record.anchor, "Delete")
        except Exception:
            log.debug("EditReviewSession: anchor read failed for %s", record.token, exc_info=True)
            return None

    def _outcome(self, record: ChangeRecord, pending_tokens: set[str], pending_reliable: bool) -> str:
        if record.token in pending_tokens or not pending_reliable:
            # The pending scan was incomplete, so "not in pending_tokens" does NOT prove this change
            # is resolved -- it might be unresolved but unseen. Report "pending" rather than guess an
            # accepted/rejected/modified outcome from the anchor text.
            return "pending"
        current = self._change_text_at_anchor(record)
        if current is None:
            # The anchor cursor is unusable (its text was deleted): a rejected pure insertion
            # can take its whole span with it; an accepted pure deletion does the same; anything
            # else means the user reworked/removed the area.
            if record.rejected_text == "":
                return "rejected"
            if record.accepted_text == "":
                return "accepted"
            return "modified"
        if current == record.accepted_text:
            return "accepted"
        if current == record.rejected_text:
            return "rejected"
        # The anchored region can gain or lose an edge paragraph break when the paragraph mark itself was part of the change.
        accepted = record.accepted_text.strip("\n")
        rejected = record.rejected_text.strip("\n")
        if accepted != rejected:
            if current.strip("\n") == accepted:
                return "accepted"
            if current.strip("\n") == rejected:
                return "rejected"
        return "modified"

    def discard_changes_since(self, count: int) -> None:
        """Trim the records of a rolled-back batch after index *count*."""
        if count < 0 or count >= len(self.changes):
            return
        del self.changes[count:]

    def _review_payload(self, complete: bool, timed_out: bool) -> dict[str, Any]:
        # Derive BOTH the header and the per-change outcomes from THIS one scan so they can never
        # disagree. Carry reliability into _outcome (an unreliable scan -> "pending", not a guessed
        # outcome), AND only report complete when this same scan is reliable and shows nothing pending
        # (never upgrade a False). Otherwise a transient unreliable/non-empty re-scan here could pair
        # complete=True with all-"pending" outcomes -- an internally contradictory report.
        scan = self._pending_tokens()
        # A closed document reports every change as pending without touching the model.
        pending, pending_ok = scan if scan is not None else (set(), False)
        complete = complete and pending_ok and not pending
        return {
            "complete": complete,
            "timed_out": timed_out,
            "changes": [
                {
                    "id": record.token,
                    # Three-state outcome (accepted/rejected/modified, or pending on timeout/unverified):
                    # a boolean can't express "the user edited this area during review".
                    "outcome": self._outcome(record, pending, pending_ok),
                    "original_preview": _preview(record.original_preview),
                    "proposed_preview": _preview(record.proposed_preview),
                    # The region's text as it reads NOW (after the user's accept/reject/edit), so the
                    # agent knows what actually resulted -- not just what it proposed. "" if the
                    # anchor paragraph is gone (e.g. a rejected pure insertion removed it).
                    # The anchor is read again here instead of reusing _outcome's read: this runs
                    # once per change after review and keeps _outcome self-contained.
                    "final_text": _preview(self._change_text_at_anchor(record) or "") if scan is not None else "",
                }
                for record in self.changes
            ],
        }

    def wait_for_review(self, timeout: float, poll: float = 0.3,
                        uno_runner: Callable[[Callable[[], Any]], Any] | None = None, *,
                        cancel: SendCancellation | None = None,
                        still_reviewing: Callable[[], bool] | None = None) -> dict[str, Any]:
        """Block (on the caller's thread) until every change is resolved, then report outcomes.

        Returns ``{"complete", "timed_out", "changes": [{"id", "outcome", ...}]}``. On timeout
        the still-open entries report ``"pending"`` and ``complete`` is False -- the agent must
        not assume the text's state. *cancel* and *still_reviewing* let the caller abort early
        (e.g. Stop or the review feature toggled off mid-wait); that also returns ``complete=False``.
        A document whose tracked changes are protected returns at once the same way, with
        ``changes_protected: True``.

        Thread placement: poll from a background/HTTP thread so the main thread stays free for
        the user's accept/reject clicks. UNO is not thread-safe, so callers off the main thread
        pass ``uno_runner`` (e.g. ``main.call``) and every document read in
        the loop is marshalled through it; the sleep itself stays on the calling thread.
        """
        run = uno_runner if uno_runner is not None else (lambda fn: fn())
        if not self._active or not self.changes:
            return {"complete": True, "timed_out": False, "changes": []}
        deadline = time.monotonic() + max(0.0, timeout)
        timed_out = False
        while True:
            scan = run(self._pending_tokens)
            if scan is None:
                # A closed document, not a timeout. An unreliable scan (..., False) is a live
                # document whose enumeration is incomplete; keep waiting on it, and never merge it with None.
                return run(lambda: self._review_payload(complete=False, timed_out=False))
            pending, reliable = scan
            # Done ONLY on a reliable empty intersection of scanned tags with registered
            # change tokens. An orphan tag (not on a ChangeRecord) does not count. An
            # unreliable scan keeps waiting — never complete off a partial read that might
            # have missed an unresolved registered change (fail closed).
            if reliable and not pending:
                break
            if run(lambda: not document_is_disposed(self.doc) and changes_protected(self.doc)):
                # Nobody can accept or reject while the changes are protected, so waiting would
                # only run out the timeout. A document closed since the scan is left to the next
                # poll, because reading a property of a closed model throws DisposedException.
                payload = run(lambda: self._review_payload(complete=False, timed_out=False))
                payload["changes_protected"] = True
                return payload
            # Only explicit False ends the wait (review mode off); other falsy returns keep waiting.
            if is_cancelled(cancel) or (still_reviewing is not None and still_reviewing() is False):
                return run(lambda: self._review_payload(complete=False, timed_out=False))
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(poll)
        return run(lambda: self._review_payload(complete=not timed_out, timed_out=timed_out))


# ---------------------------------------------------------------------------
# Surgical Diff, Atomic Redline Undo Sessions, & Post-Edit Context Echo
# ---------------------------------------------------------------------------


class _BlockChange(NamedTuple):
    start: int  # code-point offsets into found.getString()
    end: int
    kind: str  # RedlineType
    author: str


def _block_redline_spans(
    found: Any, *, bookmark_offsets: set[int] | None = None
) -> list[_BlockChange] | None:
    """Return pending redline spans in *found* as code-point offsets into ``found.getString()``, or None if unsafe.

    Offsets are code points, as ``goRight`` and ``split_change`` count them. A field, footnote,
    comment, frame or ruby portion makes ``getString()`` diverge from cursor stops, so None sends
    the caller to the whole-block replace. Redline portions are zero-length marks; the text they
    bracket comes as ``Text`` portions. When *bookmark_offsets* is a set (untracked replaces),
    zero-length ``Bookmark`` portions are skipped and their code-point offsets are recorded in
    *bookmark_offsets* so bookmarked paragraphs stay on the surgical path without changing
    recorded-mode behavior (where *bookmark_offsets* is ``None`` and bookmarks fall through to
    ``_whole()``). ``SwXTextCursor::createEnumeration`` (``unoobj.cxx``) and
    ``lcl_ExportRedline`` (``unoportenum.cxx:1149``) clip redline portions to *found*: a change
    starting before *found* runs from 0 and one ending after *found* runs to the end; a change
    covering all of *found* leaves no portion and is not listed (callers' write guards decide
    that case beforehand).
    """
    try:
        paras = found.createEnumeration()
        seen = 0
        offset = 0
        spans: list[_BlockChange] = []
        open_redlines: list[tuple[int, str, str]] = []
        for para in iter_elements(paras):
            seen += 1
            if seen > 1 or not para.supportsService("com.sun.star.text.Paragraph"):
                return None  # multi-paragraph or a table/other node
            portions = para.createEnumeration()
            for portion in iter_elements(portions):
                ptype = str(portion.TextPortionType)
                if ptype in ("Text", "SoftPageBreak"):
                    offset += len(portion.getString())
                elif ptype == "Bookmark" and bookmark_offsets is not None:
                    bm_name = uno_read(lambda: str(portion.getPropertyValue("Bookmark").getName() or ""), "")
                    if not bm_name.startswith("_mcp_") and bm_name != "_GoBack":
                        bookmark_offsets.add(offset)
                elif ptype == "Redline":
                    kind = str(portion.RedlineType)
                    author = str(portion.RedlineAuthor)
                    if bool(portion.IsStart):
                        open_redlines.append((offset, kind, author))
                    else:
                        start = 0
                        for idx in range(len(open_redlines) - 1, -1, -1):
                            if open_redlines[idx][1] == kind and open_redlines[idx][2] == author:
                                start = open_redlines.pop(idx)[0]
                                break
                        spans.append(_BlockChange(start, offset, kind, author))
                else:
                    return None  # field / footnote / ruby / bookmark (when tracked) -> offsets diverge
        if seen != 1:
            return None
        for start, kind, author in open_redlines:
            spans.append(_BlockChange(start, offset, kind, author))
        return spans
    except Exception:
        log.debug("edit_review: _block_redline_spans check failed; treating as unsafe", exc_info=True)
        return None


def _delete_spans(spans: list[_BlockChange]) -> list[tuple[int, int]]:
    return sorted((s.start, s.end) for s in spans if s.kind == "Delete" and s.end > s.start)


def _strip_delete_spans(raw: str, deletes: list[tuple[int, int]]) -> str:
    if not deletes:
        return raw
    parts: list[str] = []
    pos = 0
    for s, e in deletes:
        if s > pos:
            parts.append(raw[pos:s])
        if e > pos:
            pos = e
    parts.append(raw[pos:])
    return "".join(parts)


def _visible_sub_edits(
    raw: str, new_text: str, spans: list[_BlockChange], threshold: float
) -> SplitResult:
    """Diff *new_text* against the visible text (pending Delete spans removed) and map offsets to *raw*.

    For a non-empty sub-edit, ``old_start`` maps after a struck run at the same visible offset
    and ``old_end`` maps before one, so a sub-edit abutting a pending deletion selects only its
    live text while a sub-edit spanning across a deletion still includes it and is refused. A pure
    insertion at the seam maps before the struck run so the new text goes before the deletion and
    ``SwTextNode::Update`` moves its Start forward, keeping the insertion outside the range.
    """
    deletes = _delete_spans(spans)
    if not deletes:
        return split_change(raw, new_text, threshold)
    visible = _strip_delete_spans(raw, deletes)
    result = split_change(visible, new_text, threshold)

    def to_raw(v: int, *, after: bool) -> int:
        r = v
        for s, e in deletes:
            if (s <= r) if after else (s < r):
                r += e - s
            else:
                break
        return r

    mapped: list[SubEdit] = []
    for se in result.sub_edits:
        if se.old_end > se.old_start:
            raw_start = to_raw(se.old_start, after=True)
            raw_end = to_raw(se.old_end, after=False)
        else:
            raw_start = raw_end = to_raw(se.old_start, after=False)
        mapped.append(SubEdit(raw_start, raw_end, se.old_text, se.new_text))

    return SplitResult(result.mode, result.fraction_changed, mapped)


def _touches_pending_change(se: SubEdit, spans: list[_BlockChange]) -> bool:
    """True when *se* shares a char with a foreign change or contains any struck text.

    Abutting a foreign change is allowed because LibreOffice keeps a different author's adjacent
    redline separate when recording (``IsOwnRedline && CanCombine``). With Track Changes off,
    LibreOffice keeps an untracked adjacent edit out of the redline (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx`` ~1478, and ``SplitRedline``,
    ``sw/source/core/doc/DocumentContentOperationsManager.cxx``:1577), so the foreign change
    survives instead of being dissolved by a whole-block rewrite. Struck text inside a sub-edit
    is refused because the visible diff never saw it, so the raw slice would not equal
    ``old_text`` and Reject could fragment the deletion.
    """
    for span in spans:
        if span.start < se.old_end and se.old_start < span.end:
            if span.author not in review_authors.AGENT_AUTHORS or span.kind == "Delete":
                return True
    return False


_SURGICAL_UNDO_TITLE = "WriterAgent surgical edit"
_surgical_batch_counter = itertools.count(1)


def next_surgical_undo_title() -> str:
    """A process-unique grouped-undo title for one surgical batch (base + a monotonic counter)."""
    return "%s#%d" % (_SURGICAL_UNDO_TITLE, next(_surgical_batch_counter))


def next_agent_edit_undo_title() -> str:
    """A process-unique grouped-undo title for one HTML/import edit (shares the monotonic counter)."""
    return "%s#%d" % (AGENT_EDIT_UNDO_TITLE, next(_surgical_batch_counter))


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


def record_html_atomically(
    session: EditReviewSession,
    doc: Any,
    mutate: Callable[[], Any],
    *,
    clear_first: Callable[[], None] | None = None,
    **record_kwargs: Any,
) -> Any:
    """Record an HTML/import mutation that DELETES before it inserts.

    When *clear_first* is provided, it runs in the same undo group before
    ``session.record_mutation`` (outside the recorded change).
    """
    def do_mutate() -> Any:
        if clear_first is not None:
            clear_first()
        return session.record_mutation(mutate, **record_kwargs)

    return run_in_undo_group(doc, session, do_mutate, enter_session=False)


# --- post-edit echo (edited_context) ---------------------------------------
_EDITED_CONTEXT_MAX_CHARS = 700


def collapsed_anchor(text_range: Any) -> Any | None:
    """A collapsed model cursor at *text_range*'s start."""
    return uno_read(lambda: text_range.getText().createTextCursorByRange(text_range.getStart()), None)


def paragraph_window_text(doc: Any, anchor: Any | None, max_chars: int = _EDITED_CONTEXT_MAX_CHARS) -> str | None:
    """Plain text of the paragraph around *anchor* plus one neighbor each side, read AFTER the edit.

    Pending tracked deletions are left out, so the window reads as it will after Accept
    (``_string_skipping_redline``); otherwise struck text is glued to the new text ("Third3rd")
    and the model takes it for live text. A window with no deletion is the raw ``getString()``,
    because the portion walk renders an object portion as ``_OBJECT_MARK`` and reads fields
    portion by portion; without the ``overlaps`` test the echo would change for every document,
    Track Changes off included.
    """
    if anchor is None:
        return None
    deletions = TrackedDeletions(doc)

    def window() -> str:
        text = anchor.getText()
        start = text.createTextCursorByRange(anchor.getStart())
        start.gotoStartOfParagraph(False)
        start.gotoPreviousParagraph(False)   # False at the first paragraph -> stays put
        start.gotoStartOfParagraph(False)
        end = text.createTextCursorByRange(anchor.getEnd())
        end.gotoEndOfParagraph(False)
        end.gotoNextParagraph(False)         # False at the last paragraph -> stays put
        end.gotoEndOfParagraph(False)
        span = text.createTextCursorByRange(start.getStart())
        span.gotoRange(end.getEnd(), True)
        return _string_skipping_redline(span, "Delete") if deletions.overlaps(span) else span.getString()

    s = uno_read(window, None)
    if not s or not s.strip():
        return None
    if len(s) > max_chars:
        head = int(max_chars * 0.6)
        tail = max_chars - head - 7
        s = s[:head] + " [...] " + s[-tail:]
    return s


def attach_edited_context(result: Any, doc: Any, anchor: Any | None) -> dict[str, Any]:
    """Add edited_context (the touched paragraph(s) as they now read) to a successful result."""
    snippet = paragraph_window_text(doc, anchor)
    if snippet:
        result["edited_context"] = snippet
    return result


def _trim_bookmark_sub_edit(se: SubEdit, bm_offsets: set[int], old_len: int) -> tuple[SubEdit, bool]:
    """Return ``(effective_sub_edit, needs_whole)`` for an unrecorded sub-edit near a bookmark.

    Called only when ``bm_offsets`` is populated (unrecorded edits in ``record_preserve_replace``;
    recorded edits keep ``bm_offsets=None`` so tracked deletes never lose bookmarks).
    Whitespace-split tokens absorb trailing punctuation (``"Goods"`` -> ``"Goods,"``), so an
    append-shaped sub-edit ending at an interior bookmark offset is trimmed to its pure
    insertion. Punctuation or whitespace at an interior bookmark offset stays surgical because
    bare ``insertString`` leaves mark ends outside in ``SwTextNode::Update``; insertions at
    the replaced range's edges and alphanumeric continuations route to ``_whole()`` so
    ``_replace_untracked`` can expand. Deletions touching a bookmark offset under Writer's
    half-open rule (``old_start <= off < old_end``, plus ``off == old_end == old_len`` for
    paragraph end) and replacements strictly spanning a bookmark offset also route to
    ``_whole()`` because an unrecorded delete over a point mark or whole range mark removes it
    in ``isDeleteMark`` (``sw/source/core/doc/docbm.cxx:975-1029``), so ``_replace_untracked``
    must inspect and refuse when needed.
    """
    if se.old_start == se.old_end:
        if se.old_start not in bm_offsets:
            return se, False
        interior_punct = 0 < se.old_start < old_len and bool(se.new_text) and not se.new_text[0].isalnum()
        return se, not interior_punct
    if not se.new_text and any(
        se.old_start <= off < se.old_end or off == se.old_end == old_len for off in bm_offsets
    ):
        return se, True
    if any(se.old_start < off < se.old_end for off in bm_offsets):
        return se, True
    if se.old_end in bm_offsets and se.old_end < old_len and se.new_text.startswith(se.old_text):
        suffix = se.new_text[len(se.old_text) :]
        if suffix and not suffix[0].isalnum():
            return SubEdit(se.old_end, se.old_end, "", suffix), False
        return se, True
    return se, False


def record_preserve_replace(
    session: EditReviewSession,
    doc: Any,
    found: Any,
    new_text: str,
    review: bool,
    *,
    old_text: str | None = None,
) -> html_import_styles.FormattingOutcome:
    """Replace *found* with *new_text* while preserving formatting, splitting into surgical
    per-word sub-edits in every mode (untracked, user recording, Record/Wait).

    When *old_text* is given (literal search replaces), only the model's ``old_text -> new_text``
    diff is projected onto the matched visible document text so lenient matches (curly quotes,
    dashes, case, tabs, NBSP/exotic spaces, space runs, soft hyphens) leave untouched characters
    in their document form.

    The diff runs on the block as the model saw it (pending deletions omitted) and maps
    sub-edit offsets back to the live paragraph. A block with another author's pending change
    stays surgical unless a sub-edit shares a character with that change or contains
    struck text; otherwise, and for multi-paragraph or non-text blocks, the whole block is
    replaced at once. Returns one of ``html_import_styles.FORMATTING_*``: ``kept``,
    ``flattened`` (recorded whole-block replace over several runs), ``remapped`` (untracked
    whole-block replace over several runs), or ``unchanged`` (visible text already identical).

    Raises ``ToolExecutionError`` with ``UNDO_UNAVAILABLE`` when undo is unavailable instead
    of falling back to an ungrouped whole-block op (callers already hold an outer undo group).
    """
    split_author = review and review_authors.split_author_colors()
    # Keep Bookmark portions transparent only when untracked so Track Changes on keeps its
    # existing whole-block recorded path while untracked bookmarked edits stay surgical.
    bm_offsets: set[int] | None = None if is_recording_changes(doc) else set()
    spans = _block_redline_spans(found, bookmark_offsets=bm_offsets)
    old_vis = found.getString()
    if "\xa0" in new_text:
        new_text = normalize_replaced_nbsp(old_vis, new_text, prev_char=char_before_range(found))
    if old_text:
        visible_doc = _strip_delete_spans(old_vis, _delete_spans(spans or []))
        new_text = project_lenient_replacement(visible_doc, old_text, new_text)

    def _whole() -> html_import_styles.FormattingOutcome:
        if whole_replace_keeps_formatting(found):
            outcome_fmt = html_import_styles.FORMATTING_KEPT
        elif is_recording_changes(doc):
            outcome_fmt = html_import_styles.FORMATTING_FLATTENED
        else:
            outcome_fmt = html_import_styles.FORMATTING_REMAPPED
        if split_author:
            wrote = run_in_undo_group(
                doc, session,
                lambda: session.record_mutation(
                    lambda: replace_preserving_format(
                        doc, found, new_text,
                        in_undo_context=True, split_author=split_author),
                    original_preview=_preview(old_vis), proposed_preview=_preview(new_text)),
                enter_session=False,
                title=next_surgical_undo_title(),
            )
        else:
            wrote = session.record_mutation(
                lambda: replace_preserving_format(
                    doc, found, new_text,
                    in_undo_context=False, split_author=split_author),
                original_preview=_preview(old_vis), proposed_preview=_preview(new_text))
        if wrote is False:
            return html_import_styles.FORMATTING_UNCHANGED
        return outcome_fmt

    result = _visible_sub_edits(
        old_vis, new_text, spans or [], config.get_config("doc.agent_edit_diff_threshold")
    )
    if result.is_surgical and not result.sub_edits:
        return html_import_styles.FORMATTING_UNCHANGED

    # Unrecorded only (bm_offsets is None while recording, so recorded edits stay surgical):
    # keep interior punctuation inserts surgical and route replaced-range edge, alphanumeric,
    # or bookmark-deleting/crossing edits to _whole(); see _trim_bookmark_sub_edit.
    sub_edits = result.sub_edits
    needs_whole_for_bm = False
    if bm_offsets is not None:
        trimmed_edits: list[SubEdit] = []
        for se in sub_edits:
            trimmed_se, needs_whole = _trim_bookmark_sub_edit(se, bm_offsets, len(old_vis))
            if needs_whole:
                needs_whole_for_bm = True
                break
            trimmed_edits.append(trimmed_se)
        sub_edits = trimmed_edits

    if (
        spans is None
        or not result.is_surgical
        or len(result.sub_edits) > config.get_config("doc.agent_edit_max_surgical_runs")
        or any(_touches_pending_change(se, spans) for se in result.sub_edits)
        or needs_whole_for_bm
    ):
        return _whole()

    text = found.getText()
    anchor = found.getStart()

    def _select_verified(se: Any) -> Any | None:
        sub = text.createTextCursorByRange(anchor)
        if se.old_start and not go_right(sub, se.old_start, False):
            return None
        if se.old_end > se.old_start and not go_right(sub, se.old_end - se.old_start, True):
            return None
        if sub.getString() != se.old_text:
            return None
        return sub

    for se in sub_edits:
        if _select_verified(se) is None:
            # split_change offsets count code points, as goRight does (breakiterator_unicode.cxx
            # nextCharacters). A mismatch (field, hidden text) falls back to a whole-block replace.
            log.debug("edit_review: surgical pre-flight offset mismatch; falling back to whole-block")
            return _whole()

    def do_surgical() -> None:
        for se in sorted(sub_edits, key=lambda e: e.old_start, reverse=True):
            def apply_se(se: Any = se) -> None:
                sub = _select_verified(se)
                if sub is None:
                    raise RuntimeError(
                        "surgical sub-edit offset drifted at apply time; aborting to avoid corruption")
                replace_preserving_format(doc, sub, se.new_text,
                                          in_undo_context=True,
                                          split_author=split_author)

            session.record_mutation(
                apply_se,
                original_preview=_preview(se.old_text),
                proposed_preview=_preview(se.new_text))

    run_in_undo_group(
        doc, session, do_surgical, enter_session=False, title=next_surgical_undo_title(),
    )
    return html_import_styles.FORMATTING_KEPT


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
    except Exception:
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
    except Exception:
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
