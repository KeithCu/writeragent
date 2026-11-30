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
"""Writer and Calc track-changes tools.

Provides the complete suite of specialized track changes tools:
tracking_start, tracking_stop, tracking_list,
tracking_manage (accept/reject one or all), and tracking_show.
"""

from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
import logging
from typing import TYPE_CHECKING, Any

from plugin.calc.base import ToolCalcSpecialTracking
from plugin.doc.text_helpers import KeepViewSelection, iter_elements_limited, redline_endpoints
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE, TEXT_DOCUMENT_SERVICE, is_writer
from plugin.framework.errors import uno_read
from plugin.framework.uno_context import execute_dispatch, uno_same
from plugin.writer.edit_review import get_agent_edit_review_mode
from plugin.writer.inline_review import agent_self_resolution_block_reason
from plugin.writer.range_copy import tracked_row_of
from plugin.writer.review_authors import AGENT_AUTHORS
from plugin.writer.review_scan import RedlinesShown, redline_identity_key, redline_is_agent_change
from plugin.writer.search import LocationLabeler
from .specialized_base import ToolWriterTrackingBase, enum_param

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

log = logging.getLogger("writeragent.writer")

_TRACK_CHANGES_UNO_SERVICES = [TEXT_DOCUMENT_SERVICE, CALC_DOCUMENT_SERVICE]


def _enumerate_redlines(redlines: Any) -> tuple[list[Any], int]:
    # Cap at getCount() and return (objs, total) so callers can detect truncation.
    total = int(redlines.getCount())
    objs = list(iter_elements_limited(redlines.createEnumeration(), total))
    return objs, total


def _identity_keys(objs: list[Any]) -> list[tuple[Any, ...]] | None:
    keys: list[tuple[Any, ...]] = []
    for r in objs:
        try:
            k = redline_identity_key(r)
            hash(k)
            keys.append(k)
        except Exception:
            return None
    return keys


def _overlap_bounds_error(which: str, err: Exception) -> str:
    return (
        "Failed to read bounds of %s during overlap check. "
        "Please resolve tracked changes manually in LibreOffice. Error: %s"
        % (which, err)
    )


def _overlap_refusal(index: int, target_index: int, objs: list[Any], start: Any, end: Any) -> str | None:
    # *index* is the caller's listed index from tracking_list; *target_index* is the position
    # in *objs* (which may be in shown-deletions order). Compare against *target_index* and
    # report *index* to the caller.
    # compareRegionStarts requires both ranges in the same XText; redlines in another text
    # (table, footnote, header) are skipped instead of aborting the overlap check.
    try:
        target_text = start.getText()
        if target_text is None:
            raise ValueError("Target range has no XText")
    except Exception as rb_err:
        return _overlap_bounds_error("tracked change at index %d" % index, rb_err)

    for i, r in enumerate(objs):
        if i == target_index:
            continue
        try:
            r_start, r_end = redline_endpoints(r)
            r_end = r_end or r_start
            other_text = r_start.getText()
            if other_text is None:
                raise ValueError("Other range has no XText")
            if not uno_same(target_text, other_text):
                continue
            if not (target_text.compareRegionStarts(end, r_start) in (1, 0) or target_text.compareRegionStarts(r_end, start) in (1, 0)):
                return (
                    "Tracked change at index %d overlaps with another change. "
                    "Resolving it via the agent may clobber adjacent changes. "
                    "Please resolve it manually in LibreOffice."
                    % index
                )
        except Exception as rb_err:
            return _overlap_bounds_error("another tracked change", rb_err)
    return None


def _redline_start(redline: Any) -> Any:
    return uno_read(lambda: redline_endpoints(redline)[0], None)


def _tracked_row(start: Any) -> tuple[str, int] | None:
    """(table name, row index) of the tracked row *start* lies in, comparable across redlines."""
    row = tracked_row_of(start)
    return None if row is None else (row[0].getName(), row[1])


def _row_sibling_refusal(index: int, target_index: int, objs: list[Any], start: Any) -> str | None:
    """Refusal when the change at *target_index* of *objs* lies in a tracked row holding other changes too.

    LibreOffice records a tracked row insertion or deletion as one redline per cell; resolving
    one of them by index resolves only that cell and resets the row's tracked state, so the rest
    of the row would stay struck (or inserted) as plain text changes. The message names the
    change by the caller's *index*; the siblings are counted, not listed, because *objs* may be
    in shown-deletions order rather than the order tracking_list reported.
    """
    row = _tracked_row(start)
    if row is None:
        return None
    siblings = sum(1 for i, r in enumerate(objs) if i != target_index and _tracked_row(_redline_start(r)) == row)
    if not siblings:
        return None
    return (
        "Tracked change %d is a change inside a tracked row insertion or deletion (row index %d, "
        "0-based as the table tools count, of table '%s', which holds %d other change(s)). Accepting "
        "or rejecting it alone would leave the rest of the row half-resolved, so nothing was changed. "
        "Ask the user to accept or reject the row (Edit > Track Changes > Manage)."
        % (index, row[1], row[0], siblings)
    )


def _resolve_outcome(index: int, before_keys: list[tuple[Any, ...]], after_keys: list[tuple[Any, ...]]) -> str | None:
    # Resolve success compares redline identity-key counts before and after, not getCount()
    # alone, so silent or wrong-target resolves are reported instead of assumed success.
    before_counts = Counter(before_keys)
    after_counts = Counter(after_keys)
    if before_counts == after_counts:
        return "silent"

    for k, count in before_counts.items():
        if k[2] in AGENT_AUTHORS and after_counts[k] < count:
            return "agent"

    target_key = before_keys[index]
    target_dropped = (after_counts[target_key] == before_counts[target_key] - 1)
    other_dropped = any(k != target_key and after_counts[k] < before_counts[k] for k in before_counts)

    if target_dropped and not other_dropped:
        return None

    return "wrong"


def _with_pending_warning(doc: Any, result: dict[str, Any], setting: str) -> dict[str, Any]:
    """Add a ``warning`` to *result* when the Writer document *doc* holds pending tracked changes.

    Recording and markup display are the user's own settings, not the agent review mode, so
    the model is told to say what it changed. Calc has no redline list and gets no warning.
    """
    if is_writer(doc):
        pending = int(doc.getRedlines().getCount())
        if pending:
            result["warning"] = (
                "This document has %d pending tracked changes, and %s is the user's own setting. "
                "Tell the user what you changed." % (pending, setting)
            )
    return result


def _set_recording(doc: Any, record: bool) -> dict[str, Any]:
    done = "Started" if record else "Stopped"
    doc.setPropertyValue("RecordChanges", record)
    res = _with_pending_warning(
        doc, {"status": "ok", "message": f"{done} recording changes."}, "Track Changes recording"
    )
    if not record and is_writer(doc) and _agent_review_mode() in ("record", "wait"):
        extra = (
            "In Record or Wait review mode, tracking_stop has no effect on agent edits "
            "because the review session turns recording back on."
        )
        res["warning"] = f"{res['warning']} {extra}" if "warning" in res else extra
    return res


_REDLINE_FIELD_UNREADABLE = "tracking_list: redline field unreadable"


def redline_text(redline: Any, bounds: tuple[Any, Any] | None = None) -> str:
    # Text: for an insertion the live span RedlineStart..RedlineEnd holds it; for a
    # deletion that span is collapsed, so fall back to RedlineText (the removed text).
    if bounds is None:
        try:
            bounds = redline_endpoints(redline)
        except Exception:
            log.debug(_REDLINE_FIELD_UNREADABLE, exc_info=True)
    txt = ""
    if bounds is not None and bounds[0] is not None and bounds[1] is not None:
        start, end = bounds
        try:
            stext = start.getText()
            cur = stext.createTextCursorByRange(start)
            cur.gotoRange(end, True)
            txt = cur.getString()
        except Exception:
            log.debug(_REDLINE_FIELD_UNREADABLE, exc_info=True)
    if not txt:
        try:
            rt = redline.getPropertyValue("RedlineText")
            txt = rt.getString() if rt is not None else ""
        except Exception:
            log.debug(_REDLINE_FIELD_UNREADABLE, exc_info=True)
    return (txt if len(txt) <= 300 else txt[:299] + "…") if txt else ""


def _describe_redline(redline: Any, index: int, labeler: LocationLabeler) -> dict[str, Any]:
    entry: dict[str, Any] = {"index": index}
    for prop in ("RedlineType", "RedlineAuthor", "RedlineComment", "RedlineIdentifier"):
        try:
            entry[prop] = redline.getPropertyValue(prop)
        except Exception:
            log.debug(_REDLINE_FIELD_UNREADABLE, exc_info=True)
    try:
        dt = redline.getPropertyValue("RedlineDateTime")
        entry["date"] = "%04d-%02d-%02d %02d:%02d" % (dt.Year, dt.Month, dt.Day, dt.Hours, dt.Minutes)
    except Exception:
        log.debug(_REDLINE_FIELD_UNREADABLE, exc_info=True)
    # Text + location: accept/reject take this index, so the model needs to know WHICH
    # change is which. Without them, mapping "reject the change to clause 4.2" onto an
    # index is guesswork. Redline objects from getRedlines() are property sets (no
    # getAnchor) with RedlineStart/RedlineEnd (XTextRange) and RedlineText (deleted
    # content). Each field is best-effort so one failure never drops the other.
    bounds: tuple[Any, Any] | None = None
    try:
        bounds = redline_endpoints(redline)
    except Exception:
        log.debug(_REDLINE_FIELD_UNREADABLE, exc_info=True)
    if bounds is not None and bounds[0] is not None:
        try:
            entry["location"] = labeler.describe(bounds[0])
        except Exception:
            log.debug(_REDLINE_FIELD_UNREADABLE, exc_info=True)
    txt = redline_text(redline, bounds=bounds)
    if txt:
        entry["text"] = txt
    return entry


class TrackChangesStart(ToolWriterTrackingBase, ToolCalcSpecialTracking):  # type: ignore[misc]
    """Start recording changes."""

    uno_services: list[str] | None = _TRACK_CHANGES_UNO_SERVICES  # type: ignore[assignment]
    name: str | None = "tracking_start"
    description: str = "Start recording changes (track changes) in the document."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return _set_recording(ctx.doc, True)


class TrackChangesStop(ToolWriterTrackingBase, ToolCalcSpecialTracking):  # type: ignore[misc]
    """Stop recording changes."""

    uno_services: list[str] | None = _TRACK_CHANGES_UNO_SERVICES  # type: ignore[assignment]
    name: str | None = "tracking_stop"
    description: str = "Stop recording changes (track changes) in the document."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return _set_recording(ctx.doc, False)


def _agent_review_mode() -> Any | None:
    """Best-effort agent review mode, so 'recording: false' is never read as 'my edits are
    not being tracked' while record/wait mode is active."""
    try:
        return get_agent_edit_review_mode()
    except Exception:
        log.exception("tracking_list: could not read agent review mode")
        return None


REVIEW_RULE_NOTE = (
    "Resolving tracked changes is the user's decision: accept or reject one only when the user "
    "asks you to, never on your own initiative."
)


def _with_review_rule(doc: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Append REVIEW_RULE_NOTE to an ok Writer result's message so MCP clients that never read the manual see the rule."""
    if result.get("status") == "ok" and is_writer(doc):
        msg = result.get("message")
        result["message"] = f"{msg} {REVIEW_RULE_NOTE}" if msg else REVIEW_RULE_NOTE
    return result


class TrackChangesList(ToolWriterTrackingBase, ToolCalcSpecialTracking):  # type: ignore[misc]
    """List all tracked changes (redlines) in the document."""

    uno_services: list[str] | None = _TRACK_CHANGES_UNO_SERVICES  # type: ignore[assignment]
    name: str | None = "tracking_list"
    description: str = (
        "List all tracked changes (redlines) in the document, including type, author, date, text "
        "and location. NOTE the two flags: 'recording' is the DOCUMENT's own track-changes toggle; "
        "'agent_review_mode' (off/record/wait) is the user's review setting for AGENT edits — in "
        "record/wait your edits become redlines even while recording is false. Returns at most "
        "max_changes rows (default 100); page through the rest with start_index when has_more is true."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "start_index": {"type": "integer", "default": 0, "description": "Zero-based row to start this page at."},
            "max_changes": {"type": "integer", "default": 100, "description": "Maximum rows to return."},
        },
        "required": [],
    }

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        try:
            # Unreadable RecordChanges is logged and returned as recording: None so callers
            # cannot treat a read failure as tracking disabled.
            recording = doc.getPropertyValue("RecordChanges")
        except Exception:
            log.exception("tracking_list: could not read RecordChanges")
            recording = None
        agent_mode = _agent_review_mode()

        if not is_writer(doc):
            # Calc has no redline list, so omit an empty change list and set track_changes_list_unsupported
            # so non-Writer documents are not mistaken for a clean tracked-changes doc.
            result: dict[str, Any] = {
                "status": "ok",
                "recording": recording,
                "track_changes_list_unsupported": True,
                "message": (
                    "This document does not expose a redlines API, so this is not an empty change list. "
                    "tracking_start and tracking_stop still control recording."
                ),
            }
            if agent_mode is not None:
                result["agent_review_mode"] = agent_mode
            return result

        redline_objs, total = _enumerate_redlines(doc.getRedlines())
        if len(redline_objs) != total:
            return self._tool_error(
                "Couldn't read every tracked change (saw %d of %d). The list was not returned, so indexes would be wrong. Use Edit > Track Changes > Manage."
                % (len(redline_objs), total)
            )
        start_index = kwargs["start_index"]
        max_changes = kwargs["max_changes"]
        # The model can send 0 or a negative number; clamp instead of failing.
        start_index = max(0, start_index)
        max_changes = max(1, max_changes)
        labeler = LocationLabeler(doc)

        window = redline_objs[start_index:start_index + max_changes]
        changes = [
            _describe_redline(redline, start_index + offset, labeler)
            for offset, redline in enumerate(window)
        ]
        end = start_index + len(changes)
        result = {
            "status": "ok",
            "recording": recording,
            "changes": changes,
            "count": len(changes),
            "has_more": end < total,
        }
        if end < total:
            result["next_index"] = end
        if agent_mode is not None:
            result["agent_review_mode"] = agent_mode
        return _with_review_rule(doc, result)


class TrackChangesShow(ToolWriterTrackingBase, ToolCalcSpecialTracking):  # type: ignore[misc]
    """Show or hide change markup."""

    uno_services: list[str] | None = _TRACK_CHANGES_UNO_SERVICES  # type: ignore[assignment]
    name: str | None = "tracking_show"
    description: str = "Show or hide tracked changes markup in the document view (Writer). On Calc, recording still works; this call returns guidance to use LibreOffice menus for show/hide markup until UNO support is implemented."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"show": {"type": "boolean", "description": "True to show changes, False to hide them."}}, "required": ["show"]}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        show_b: bool = kwargs["show"]
        # Markup visibility is a Writer document property; Calc has no redline list.
        if is_writer(ctx.doc):
            # Markup visibility is set on document RedlineDisplayType, not ShowChangesInMargin
            # (margin layout only). IDL RedlineDisplayType (LO 26.8.1.1 probe):
            # 2 is INSERTED_AND_REMOVED (IsShowChanges), 1 is INSERTED (IsHideChanges).
            # 0 stores as 1 on LO 26.8, 3 is show-original (REMOVED).
            # Boolean ShowChanges False is a no-op while type is 2.
            target_type = 2 if show_b else 1
            ctx.doc.setPropertyValue("RedlineDisplayType", target_type)

            curr_type = ctx.doc.getPropertyValue("RedlineDisplayType")
            curr_sc = ctx.doc.getPropertyValue("ShowChanges")
            success = (curr_type == 2 and curr_sc is True) if show_b else (curr_type == 1 and curr_sc is False)
            if success:
                return _with_pending_warning(
                    ctx.doc,
                    {"status": "ok", "message": f"{'Showing' if show_b else 'Hiding'} tracked changes markup."},
                    "showing or hiding tracked-change markup",
                )
            return self._tool_error(
                "Failed to set tracked-changes markup visibility (requested show=%s, RedlineDisplayType=%r, ShowChanges=%r)."
                % (show_b, curr_type, curr_sc),
                code="TOOL_EXECUTION_ERROR",
            )

        # Calc: show/hide tracked-change markup from tools is deferred (no stable UNO path yet).
        return {
            "status": "ok",
            "message": (
                "Calc: showing or hiding tracked-change markup from WriterAgent is not supported yet—use Edit - Track Changes - Show (or Review in the tabbed UI) in LibreOffice. tracking_start / tracking_stop still control recording."
            ),
            "calc_track_changes_show_unsupported": True,
        }


class ManageTrackedChanges(ToolWriterTrackingBase, ToolCalcSpecialTracking):  # type: ignore[misc]
    """Accept or reject tracked changes: one by index, or all.

    One tool for the four verbs: they share the redline-select and dispatch path
    and differ only by verb and index. On Writer, ok results append REVIEW_RULE_NOTE.
    """

    uno_services: list[str] | None = _TRACK_CHANGES_UNO_SERVICES  # type: ignore[assignment]
    name: str | None = "tracking_manage"
    description: str = (
        "Accept or reject tracked changes. action=accept/reject requires index "
        "(from tracking_list). That index is stale after any resolve; call "
        "tracking_list again before the next accept or reject. Writer refuses accept/reject of one "
        "cell of a tracked row insertion or deletion whose other cells have their own changes. "
        "action=accept_all/reject_all resolves every change."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "action": enum_param(["accept", "reject", "accept_all", "reject_all"], "accept/reject one change by index, or accept_all/reject_all."),
            "index": {
                "type": "integer",
                "description": "Zero-based index from tracking_list (required for accept/reject). Call tracking_list again after each resolve; indexes shift.",
            },
        },
        "required": ["action"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        action = kwargs["action"]
        if action in ("accept_all", "reject_all"):
            return _with_review_rule(ctx.doc, self._execute_all(ctx, is_accept=(action == "accept_all")))
        index = kwargs.get("index")
        if index is None or index < 0:
            return self._tool_error("Valid integer index is required for action='%s'." % action)
        return _with_review_rule(ctx.doc, self._execute_single(ctx, index, is_accept=(action == "accept")))

    def _undo_error(self, ctx: ToolContext, problem: str,
                    log_message: str = "tracking_manage: undo of a bad resolve failed",
                    failed_suffix: str = " Undo failed; the document was still changed.") -> dict[str, Any]:
        """Undo the last resolve, then report *problem* plus whether the undo worked."""
        try:
            ctx.doc.getUndoManager().undo()
        except Exception:
            log.exception(log_message)
            return self._tool_error(problem + failed_suffix)
        return self._tool_error(problem + " The resolve was undone.")

    def _execute_all(self, ctx: ToolContext, is_accept: bool) -> dict[str, Any]:
        # Guard: an agent change is any redline authored WriterAgent or WriterAgent (deletions),
        # tagged or not. Never let the agent bulk-resolve its own edits because they are the
        # user's to review (see agent_self_resolution_block_reason).
        blocked = agent_self_resolution_block_reason(ctx.doc)
        if blocked:
            return self._tool_error(blocked)
        has_redlines = is_writer(ctx.doc)
        before = 0
        if has_redlines:
            before = int(ctx.doc.getRedlines().getCount())

        # Writer shows deleted text before it resolves anything (AcceptRedline in
        # DocumentRedlineManager.cxx); RedlinesShown puts the user's display type back after.
        with RedlinesShown(ctx.doc) if has_redlines else nullcontext():
            cmd = ".uno:AcceptAllTrackedChanges" if is_accept else ".uno:RejectAllTrackedChanges"
            res = execute_dispatch(ctx.ctx, ctx.doc.getCurrentController(), cmd)

            msg = "All tracked changes accepted." if is_accept else "All tracked changes rejected."
            if not has_redlines:
                if res is None:
                    return self._tool_error(
                        "Accepting or rejecting all tracked changes is not supported on this document.",
                        code="UNSUPPORTED",
                        top_level={"tracked_changes_bulk_unsupported": True},
                    )
                return {"status": "ok", "message": msg}

            # Bulk resolve success is judged by redline getCount() before and after dispatch
            # because executeDispatch returns None on success in Writer.
            after = int(ctx.doc.getRedlines().getCount())
            if before == 0 or after == 0:
                return {"status": "ok", "message": msg}
            if after == before:
                return self._tool_error("Failed to resolve all tracked changes.")

            verb_all = "Accept-all" if is_accept else "Reject-all"
            return self._undo_error(
                ctx,
                "%s did not clear every tracked change (left %d)." % (verb_all, after),
            )

    def _execute_single(self, ctx: ToolContext, index: int, is_accept: bool) -> dict[str, Any]:
        if not is_writer(ctx.doc):
            return self._tool_error("Document does not expose redlines API.")

        redlines = ctx.doc.getRedlines()
        objs, total = _enumerate_redlines(redlines)
        if len(objs) != total:
            return self._tool_error(
                "Couldn't read every tracked change (saw %d of %d), so nothing was resolved."
                % (len(objs), total)
            )

        if index >= len(objs):
            return self._tool_error(f"No tracked change found at index {index}.")

        target_redline = objs[index]

        # Guard: an agent change is any redline authored WriterAgent or WriterAgent (deletions),
        # tagged or not. Refuse to resolve the agent's own edit because they are the user's to
        # review; fail closed when metadata can't be read.
        is_agent, readable = redline_is_agent_change(target_redline)
        if not readable:
            return self._tool_error(
                "Couldn't read this change's metadata, so it can't be resolved from here. "
                "Use Edit > Track Changes > Manage in LibreOffice."
            )
        if is_agent:
            return self._tool_error(
                "This is an agent edit awaiting your review (WriterAgent tracked change). The "
                "agent must not accept or reject its own edits -- resolve it in the review popup "
                "or Edit > Track Changes > Manage."
            )

        before_keys = _identity_keys(objs)
        if before_keys is None:
            return self._tool_error(
                "Couldn't read this change's identity, so it can't be resolved from here. "
                "Use Edit > Track Changes > Manage in LibreOffice."
            )

        # Hidden deletions have no span, so the select below would cover only the visible
        # half of a change (see RedlinesShown); resolve with them shown.
        with RedlinesShown(ctx.doc) as shown:
            target_index = index
            if shown.changed:
                # Showing deletions resorts the redline table (SetRedlineFlags), so the change at
                # *index*, read with them hidden, is found again by identity key; messages keep *index*.
                objs, total = _enumerate_redlines(redlines)
                shown_keys = _identity_keys(objs) if len(objs) == total else None
                if shown_keys is None or Counter(shown_keys) != Counter(before_keys):
                    return self._tool_error(
                        "Couldn't find tracked change %d again after showing deleted text (the change list "
                        "differs between hidden and shown markup), so nothing was resolved. Call tracking_list "
                        "again." % index
                    )
                target_key = before_keys[index]
                rank = before_keys[:index].count(target_key)
                target_index = [i for i, k in enumerate(shown_keys) if k == target_key][rank]
                before_keys = shown_keys
                target_redline = objs[target_index]

            # To accept/reject a specific change, we select its text range then use the dispatcher.
            # Redline objects from getRedlines() have no getAnchor() (SwXRedline,
            # sw/inc/unoredline.hxx, is not an XTextContent); they are property sets
            # exposing RedlineStart/RedlineEnd (XTextRange).
            start, end_val = redline_endpoints(target_redline)
            cur = start.getText().createTextCursorByRange(start)
            end = start
            if end_val is not None:
                end = end_val
                cur.gotoRange(end, True)
            else:
                # Collapsed span (e.g. a deletion) or non-text node (SwXRedline::getPropertyValue
                # default); selecting the start point suffices.
                log.debug("tracking_manage: RedlineEnd is None; selecting the start point")

            refusal = _row_sibling_refusal(index, target_index, objs, start) or _overlap_refusal(
                index, target_index, objs, start, end
            )
            if refusal is not None:
                return self._tool_error(refusal)

            controller = ctx.doc.getCurrentController()
            with KeepViewSelection(controller):
                controller.select(cur)
                cmd = ".uno:AcceptTrackedChange" if is_accept else ".uno:RejectTrackedChange"
                execute_dispatch(ctx.ctx, controller, cmd)

                objs2, total2 = _enumerate_redlines(redlines)
                after_keys = _identity_keys(objs2) if len(objs2) == total2 else None
                if after_keys is None:
                    return self._undo_error(ctx, "Couldn't re-read tracked changes after the resolve.")

                outcome = _resolve_outcome(target_index, before_keys, after_keys)
                if outcome == "silent":
                    return self._tool_error("Failed to resolve tracked change: operation silently failed.")

                if outcome == "agent":
                    return self._undo_error(
                        ctx,
                        "Agent edit was resolved, which is forbidden.",
                        "tracking_manage: undo of a forbidden agent resolution failed",
                        " Undo failed; the change is still resolved.",
                    )

                if outcome == "wrong":
                    return self._undo_error(
                        ctx,
                        "Resolved a different tracked change than index %d." % index,
                    )

                action_str = "Accepted" if is_accept else "Rejected"
                return {
                    "status": "ok",
                    "message": (
                        "%s tracked change at index %d. Call tracking_list again before another accept or reject; indexes shift after each resolve."
                        % (action_str, index)
                    ),
                }
