# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Edit review session: agent edits land as reviewable tracked changes, and the agent
learns the per-change outcome.

Streamed Edit/Extend Selection sessions and their selection refusal are in
``plugin.writer.streamed_edit``, the surgical replace and edited-context echo in
``plugin.writer.surgical_replace``, the review-mode readers and recording helpers
(``record_write``, ``flag_tracked``, ``run_in_undo_group``) in
``plugin.writer.recorded_edit``, and compound undo in ``plugin.doc.compound_undo``.

``EditReviewSession`` owns the session story (author scoping, change tagging,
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
import logging
import time
import uuid
from typing import Any, Callable

from plugin.doc.compound_undo import (
    AGENT_EDIT_UNDO_TITLE,
    UndoLock,
    UndoStepOrRollback,
)
from plugin.doc.text_helpers import (
    FAILED,
    iter_elements,
    iter_portions,
    redline_endpoints,
    starts_at_or_after,
)
from plugin.framework.errors import (
    document_is_disposed,
    reraise_if_disposed,
    uno_read,
)
from plugin.framework.send_cancellation import SendCancellation, is_cancelled
from plugin.writer import review_authors
from plugin.writer import review_scan as _review_scan
from plugin.writer.record_changes import (
    INSERT_DELETE_REDLINES,
    is_recording_changes,
    overlaps_foreign_insertion,
    record_changes,
)
from plugin.writer.review_view_attachment import refresh_review_toolbar

log = logging.getLogger(__name__)

_PREVIEW_MAX_CHARS = 300
# Frame portions read "", so without a mark an object-only change reads the same accepted
# and rejected; bounded_preview strips it because it is not document text.
_OBJECT_MARK = "\ufffc"


def bounded_preview(text: str) -> str:
    """Bound a preview string (a full-document replace would otherwise ship megabytes)."""
    text = text.replace(_OBJECT_MARK, "")
    if len(text) <= _PREVIEW_MAX_CHARS:
        return text
    return text[: _PREVIEW_MAX_CHARS - 1] + "…"


def changes_protected(doc: Any) -> bool:
    """True when *doc*'s tracked changes are password-protected (Edit > Track Changes > Protect).

    LibreOffice then disables every Accept and Reject command: the single-change ones in
    ``SwView::GetState`` (``sw/source/uibase/uiview/viewstat.cxx``) and Accept All / Reject All
    in ``SwDocShell::GetState`` (``sw/source/uibase/app/docsh.cxx``), both through
    ``SwDocShell::HasChangeRecordProtection``. Nobody can resolve a pending agent change until
    the protection is removed.
    """
    return len(doc.getPropertyValue("RedlineProtectionKey")) > 0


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


def string_skipping_redline(text_range: Any, skip_type: str) -> str:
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
        try:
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
        # Python does not call __exit__ when __enter__ raises, so restore RecordChanges and author here.
        except BaseException as exc:
            self._active = False
            self._exit_context(type(exc), exc, exc.__traceback__)
            raise

    def _exit_context(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        review_authors.end(self.ctx, self._prior_author)
        self._prior_author = None
        if self._record_cm is not None:
            self._record_cm.__exit__(exc_type, exc, tb)
            self._record_cm = None

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if not self._active:
            return
        self._exit_context(exc_type, exc, tb)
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
                    acc = string_skipping_redline(span, "Delete")
                    rej = string_skipping_redline(span, "Insert")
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
            return string_skipping_redline(record.anchor, "Delete")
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
                    "original_preview": bounded_preview(record.original_preview),
                    "proposed_preview": bounded_preview(record.proposed_preview),
                    # The region's text as it reads NOW (after the user's accept/reject/edit), so the
                    # agent knows what actually resulted -- not just what it proposed. "" if the
                    # anchor paragraph is gone (e.g. a rejected pure insertion removed it).
                    # The anchor is read again here instead of reusing _outcome's read: this runs
                    # once per change after review and keeps _outcome self-contained.
                    "final_text": bounded_preview(self._change_text_at_anchor(record) or "") if scan is not None else "",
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
