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
"""Refusals and messages for replacing text inside pending tracked changes."""

from __future__ import annotations

from typing import Any, final

from plugin.doc.text_helpers import TrackedDeletions
from plugin.framework.errors import ToolExecutionError, make_tool_error
from plugin.writer import review_authors
from plugin.writer.record_changes import redline_authors_per_range


CROSSES_DELETION_MESSAGE = (
    "The matched text overlaps a pending tracked deletion, so it was not changed. Do not accept or "
    "reject that deletion; use a shorter piece of text on one side of it."
)
SELECTION_CROSSES_DELETION_MESSAGE = (
    "The selected text overlaps a pending tracked deletion, so it was not changed. Do not accept or "
    "reject that deletion; to change the selection, use target='search' on the text on one side of it."
)
_RECORDED_CROSSES_DELETION_ADVICE = (
    " With Track Changes on, this edit is recorded beside the deletion, so ask the user to turn "
    "Track Changes on if the whole passage must change."
)
UNRECORDED_CROSSES_DELETION_MESSAGE = CROSSES_DELETION_MESSAGE + _RECORDED_CROSSES_DELETION_ADVICE
_SELECTION_UNRECORDED_CROSSES_DELETION_MESSAGE = (
    SELECTION_CROSSES_DELETION_MESSAGE + _RECORDED_CROSSES_DELETION_ADVICE
)


def append_skipped_crossing_note(res: dict[str, Any], count: int) -> None:
    """Append the skipped-crossing-match count to an ``all_matches`` success result."""
    if count:
        res["message"] = (
            res["message"].rstrip()
            + f" {count} more match(es) run across a pending tracked deletion and were not changed."
        )


_UNRECORDED_IN_INSERTION_BODY = (
    " is part of another author's pending tracked insertion and Track Changes is off, "
    "so replacing it would change that insertion without a trace (rejecting it would no longer remove "
    "the new text); nothing was changed. Do not accept or reject that insertion; "
)
UNRECORDED_IN_INSERTION_MESSAGE = (
    "The matched text"
    + _UNRECORDED_IN_INSERTION_BODY
    + "use text outside it, or ask the user to turn Track Changes on so the edit is recorded beside it."
)
_SELECTION_UNRECORDED_IN_INSERTION_MESSAGE = (
    "The selected text"
    + _UNRECORDED_IN_INSERTION_BODY
    + "to change the selection, use target='search' on text outside it, "
    "or ask the user to turn Track Changes on so the edit is recorded beside it."
)
# Both dicts are keyed by the same codes from unrecorded_replace_refusals.
UNRECORDED_REFUSAL_MESSAGES: dict[str, str] = {
    "MATCH_CROSSES_DELETION": UNRECORDED_CROSSES_DELETION_MESSAGE,
    "MATCH_IN_PENDING_INSERTION": UNRECORDED_IN_INSERTION_MESSAGE,
}
_SELECTION_UNRECORDED_REFUSAL_MESSAGES: dict[str, str] = {
    "MATCH_CROSSES_DELETION": _SELECTION_UNRECORDED_CROSSES_DELETION_MESSAGE,
    "MATCH_IN_PENDING_INSERTION": _SELECTION_UNRECORDED_IN_INSERTION_MESSAGE,
}
FOREIGN_FORMAT_CHANGE_MESSAGE = (
    "The text to be replaced carries another author's pending tracked formatting change, so nothing "
    "was changed: replacing it would remove that tracked change, and its formatting could no longer "
    "be rejected. Do not accept or reject that change; edit text outside it, or ask the user to "
    "review it first."
)
OWN_FORMAT_CHANGE_WARNING = (
    "The replaced text carried the agent's own pending tracked formatting change, which LibreOffice "
    "drops when that text is replaced, so rejecting the changes keeps that formatting. Tell the user."
)


def unrecorded_replace_refusals(doc: Any, deletions: TrackedDeletions, ranges: list[Any]) -> list[str | None]:
    """Per range, the error code that refuses replacing it with Track Changes off, or None.

    Deletion overlap is checked first. Otherwise a range overlapping a pending Insert not authored
    by WriterAgent is refused: with Track Changes off, ``DocumentContentOperationsManager::InsertString``
    (``sw/source/core/doc/DocumentContentOperationsManager.cxx``, ``SplitRedline(aPam)``) splits new
    text out of an existing redline and the replace deletes the inserted text outright, so Reject All
    would keep the new text. WriterAgent's own pending insertions stay editable. Pending Format
    redlines are checked separately by ``format_change_check`` for both recorded and unrecorded edits.
    """
    if not ranges:
        return []
    codes: list[str | None] = [
        "MATCH_CROSSES_DELETION" if deletions.overlaps(r) else None for r in ranges
    ]
    remaining = [idx for idx, code in enumerate(codes) if code is None]
    if remaining:
        per_range = redline_authors_per_range(doc, [ranges[idx] for idx in remaining], "Insert")
        for idx, authors in zip(remaining, per_range):
            if authors - {review_authors.INSERT_AUTHOR}:
                codes[idx] = "MATCH_IN_PENDING_INSERTION"
    return codes


def format_change_check(
    doc: Any, ranges: list[Any], *, skip_crossing: bool = False
) -> tuple[list[Any], dict[str, Any] | None, bool]:
    """``(ranges to edit, MATCH_CROSSES_FORMAT_CHANGE error or None, own)`` for a replace of *ranges*.

    Single owner of the pending Format-redline guard for both recorded and unrecorded replaces:
    search matches, anchor ranges, non-collapsed selections, the ranges ``table_set_cell`` and
    ``footnote_edit`` write (through ``FormatChangeGuard``), TOC refreshes, targeted insert
    replaces, and ``full_document``.
    While recording, a tracked deletion over a pending Format redline deletes or trims it
    (``DocumentRedlineManager::PreAppendDeleteRedline``, ``case RedlineType::Format``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``), and inserting inside the match splits it.
    With Track Changes off, ``DocumentContentOperationsManager::InsertString`` calls
    ``SplitRedline(aPam)`` (``sw/source/core/doc/DocumentContentOperationsManager.cxx:2989``) and
    ``DeleteRangeImplImpl`` calls ``DeleteRedline(rPam, true, RedlineType::Any)``
    (``DocumentContentOperationsManager.cxx:4664``), dropping the redline outright so Reject All
    can no longer undo that formatting. A range that overlaps another author's Format redline is
    left out when *skip_crossing* (all_matches) and refuses the edit otherwise; *own* is True when
    a kept range overlaps only the agent's own Format redlines.
    """
    if not ranges:
        return ranges, None, False
    per_range = redline_authors_per_range(doc, ranges, "Format")
    authors = set().union(*per_range)
    if not authors - review_authors.AGENT_AUTHORS:
        return ranges, None, bool(authors)
    kept: list[tuple[Any, set[str]]] = []
    if skip_crossing:
        kept = [(r, found) for r, found in zip(ranges, per_range) if not found - review_authors.AGENT_AUTHORS]
    if not kept:
        refusal = make_tool_error(
            FOREIGN_FORMAT_CHANGE_MESSAGE, code="MATCH_CROSSES_FORMAT_CHANGE", top_level={"replaced_count": 0}
        )
        return [], refusal, False
    return [r for r, _found in kept], None, any(found for _r, found in kept)


@final
class FormatChangeGuard:
    """``before_write`` check for ``record_preserve_replace`` and the other writes of a cell or note edit.

    Checks only the ranges about to be written, so another author's formatting change elsewhere in
    the cell or note does not block the edit. Raises the ``MATCH_CROSSES_FORMAT_CHANGE`` refusal
    from ``format_change_check``; ``own`` becomes True once a checked range overlapped the agent's
    own Format redline.
    """

    def __init__(self, doc: Any) -> None:
        self.doc = doc
        self.own = False

    def __call__(self, ranges: list[Any]) -> None:
        _kept, refusal, own = format_change_check(self.doc, ranges)
        if refusal is not None:
            raise ToolExecutionError(refusal["message"], code=refusal["code"])
        self.own = self.own or own


def replace_refusal(
    doc: Any, found: Any, *, recorded: bool, selection: bool = False
) -> tuple[dict[str, Any] | None, bool]:
    """``(refusal or None, own_format)`` for replacing one range.

    Unrecorded edits check ``unrecorded_replace_refusals`` (pending deletions and other authors'
    insertions) first; every replace, recorded or unrecorded, then runs ``format_change_check``.
    """
    if not recorded:
        code = unrecorded_replace_refusals(doc, TrackedDeletions(doc), [found])[0]
        if code is not None:
            msg = (
                _SELECTION_UNRECORDED_REFUSAL_MESSAGES[code]
                if selection
                else UNRECORDED_REFUSAL_MESSAGES[code]
            )
            return make_tool_error(msg, code=code), False
    _kept, refusal, own = format_change_check(doc, [found])
    return refusal, own
