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
"""Writer apply_content tool — write HTML/text content into document."""

from __future__ import annotations

import contextlib
import functools
import html as html_mod
import itertools
import logging
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE
from plugin.framework.queue_executor import main
from plugin.framework.tool import ToolBase
from plugin.writer.edit_review import EditReviewSession
from plugin.writer.recorded_edit import (
    edit_is_recorded,
    edit_review_wait_seconds,
    flag_tracked,
    flag_unrejectable_style,
    get_agent_edit_review_mode,
    review_recording_enabled,
    run_in_undo_group,
)
from plugin.writer.surgical_replace import (
    attach_edited_context,
    collapsed_anchor,
    record_preserve_replace,
)
from plugin.writer.target_resolver import (
    will_open_edge_paragraph,
    covering_cursors,
    leading_tables,
    request_insert_range,
)
from plugin.doc.agent_undo import track_tool_undo
from plugin.doc.compound_undo import commit_or_rollback, next_agent_edit_undo_title
from plugin.draw.tree import iter_shape_addresses
from plugin.draw.undo_helpers import ShapeRef, capture_shape_ref, edit_text_with_undo, resolve_live_shape
from plugin.writer.record_changes import inside_insertion_by, is_recording_changes, redline_spans
from plugin.writer.review_scan import document_has_tracked_deletions
from plugin.writer.shape_text_search import replace_text_in_shape
from plugin.writer.table_redlines import (
    delete_leading_tables,
    record_table_deletions,
    refuse_edit_over_pending_insertion,
    refuse_foreign_leading_tables,
)
from plugin.writer.table_grid import CellValueBackup, TableFormulaRefresh, is_table_cell
from plugin.writer.table_nesting import raise_if_range_hosts_nested_table
from plugin.writer.table_protection import edit_lock, raise_if_protected_cells
from plugin.writer.emptied_tables import table_and_name, table_deletion_result, writer_tables_emptied_by_matches
from plugin.writer.paragraph_edges import fills_paragraphs, grow_to_paragraph_over_edge_space, paragraph_boundary_cursor
from plugin.writer.specialized_base import INSERT_TARGETS, enum_param
from plugin.framework.errors import (
    Diagnostic,
    SuggestedCall,
    ToolExecutionError,
    append_warnings,
    format_error_payload,
    make_tool_error,
    reraise_if_disposed,
    suggest_call,
    uno_read,
)
from plugin.doc.text_helpers import (
    KeepViewSelection,
    TrackedDeletions,
    iter_elements,
    iter_portions,
    range_contains_table,
)
from plugin.framework.uno_context import supports_service, uno_same
from plugin.writer import (
    edit_locks,
    html_export,
    html_import,
    html_import_prep,
    html_import_styles,
    html_insert,
    html_replace,
    image_placeholders,
    match_location,
    replace_refusals,
    review_authors,
    search_find,
    search_miss,
    search_normalize,
    search_options,
    shape_text_search,
    write_report,
)
from plugin.writer.math.html_math_segment import html_fragment_contains_mixed_math
from plugin.writer.heading_links import (
    document_headings,
    has_bare_fragment_links,
    headings_if_touched,
    resolve_heading_links,
    retarget_renamed_links,
)
from plugin.writer.hyperlink_fixup import (
    OutlineSnapshot,
    capture_outline_hyperlinks,
    hyperlink_fields,
    plan_outline_updates,
    public_hyperlink_reports,
    restore_links,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from plugin.framework.tool import ToolContext


log = logging.getLogger("writeragent.writer")


# Result key _edit_search sets when every replaced range lay inside the agent's own pending
# insertion; _do_edit removes it and adds FOLDED_EDIT_NOTE when the edit indeed left no new redline.
_INSIDE_OWN_INSERTION = "_inside_own_insertion"
FOLDED_EDIT_NOTE = (
    "The edited text is part of the agent's own earlier pending insertion, so the change is folded "
    "into that pending tracked change and has no review entry of its own."
)
_PARAGRAPH_FORMAT_ACCEPTED_WARNING = (
    "LibreOffice accepted the pending tracked paragraph-style change of the edited paragraph when "
    "the text was changed, so rejecting the changes no longer restores that paragraph's earlier "
    "style. Tell the user."
)


def _inside_own_insertion(doc: Any, ranges: list[Any], review: bool) -> bool:
    """True when review mode records the edit and every range lies inside one pending agent insertion.

    The edit may then fold into that insertion and leave no redline of its own (see
    ``review_authors.deletion_author``); ``_do_edit`` checks that it did.
    """
    return review and inside_insertion_by(doc, ranges, review_authors.INSERT_AUTHOR, strict=False)


def _flag_replace_result(result: dict[str, Any], own_format: bool, inside_own: bool) -> None:
    if result.get("status") != "ok":
        return
    if own_format:
        flag_unrejectable_style(result, replace_refusals.OWN_FORMAT_CHANGE_WARNING)
    if inside_own:
        result[_INSIDE_OWN_INSERTION] = True


_OVERRIDE_NEEDS_ONE_LINK = (
    "hyperlink_url applies only when the match overlaps exactly one outline hyperlink (|outline)."
)


NUMBERING_LOST = "NUMBERING_LOST"


def _recording_author(ctx: ToolContext, track_reviewable: bool) -> str:
    return review_authors.INSERT_AUTHOR if track_reviewable else review_authors.office_author(ctx.ctx)


def _raise_if_document_index(doc: Any) -> None:
    if match_location.document_has_indexes(doc) is True:
        names = ", ".join(repr(n) for n in doc.getDocumentIndexes().getElementNames())
        raise ToolExecutionError(
            f"Document has a table of contents or other index ({names}) that "
            "target='full_document' would turn into plain text; nothing was changed. "
            "Edit the text around it with target='search' (old_content, or start_anchor "
            "and end_anchor that are both before or both after the index), then refresh "
            "the index with index_update_all.",
            code="DOCUMENT_INDEX",
        )


def _first_label_diff(before: list[str], after: list[str]) -> str:
    for idx, (b_lbl, a_lbl) in enumerate(itertools.zip_longest(before, after, fillvalue=""), 1):
        if b_lbl != a_lbl:
            return f"first change at numbered item {idx}: {b_lbl!r} before, {a_lbl!r} now"
    return ""


def _numbered_paragraph_labels(doc: Any, *, new_only: bool = False) -> list[str]:
    """Return the ``ListLabelString`` values of numbered, non-empty top-level paragraphs in order
    (``FN_UNO_PARA_NUM_STRING``, ``sw/source/core/unocore/unocrsrhelper.cxx``).

    *new_only* stops at the first struck paragraph: a recorded ``full_document`` write puts the
    new text before the struck old text. The HTML's own paragraph count cannot mark that point,
    because the body also gets paragraphs that keep tables apart (``TablesKeptApart``) and
    LibreOffice's import drops an empty ``<p></p>``. Empty paragraphs are left out because
    replacing the user's own pending text can leave one numbered paragraph behind, empty.
    """
    paras: Iterator[Any] = (
        el for el in iter_elements(doc.getText().createEnumeration())
        if not supports_service(el, "com.sun.star.text.TextTable")
    )
    if new_only:
        deletions = TrackedDeletions(doc)
        paras = itertools.takewhile(lambda el: not deletions.state_at(el).in_delete, paras)
    labels: list[str] = []
    for el in paras:
        label = str(uno_read(lambda: el.getPropertyValue("ListLabelString"), "") or "")
        if label and el.getString():
            labels.append(label)
    return labels


def _replace_all_order(doc: Any, ranges: list[Any]) -> list[Any]:
    """The order in which ``all_matches`` edits *ranges*, which are in document order.

    An HTML import at the point where two matches touch pushes the end of an unedited left
    match over the new text, so touching matches are edited first to last. With Track Changes
    off, deleting a note renumbers the later ones, which are read by number, so the runs of
    touching matches are edited last to first. While recording, notes are only struck, and
    every match is edited first to last.
    """
    if is_recording_changes(doc):
        return ranges
    runs: list[list[Any]] = []
    for found in ranges:
        if runs:
            previous = runs[-1][-1]
            text = previous.getText()
            if uno_same(text, found.getText()) and text.compareRegionStarts(found, previous.getEnd()) == 0:
                runs[-1].append(found)
                continue
        runs.append([found])
    return [found for run in reversed(runs) for found in run]


def _refuse_edits_over_pending_insertions(ctx: ToolContext, params: EditParams, ranges: list[Any]) -> None:
    """Refuse recorded replaces of cell matches over another author's pending table or row insertion.

    Runs before the review session opens, so a refusal leaves no undo step and no author switch
    behind; the recording author is therefore decided here the way the session will: WriterAgent
    in Record/Wait, the user's own name while the user records.
    """
    if not edit_is_recorded(ctx.doc, review=params.track_reviewable):
        return
    author = _recording_author(ctx, params.track_reviewable)
    spans = redline_spans(ctx.doc)
    for found in ranges:
        refuse_edit_over_pending_insertion(ctx.doc, found, author, spans)


def build_search_replace_response(
    replaced_count: int,
    *,
    use_preserve: bool = False,
    message: str | None = None,
    report: write_report.WriteReport | None = None,
) -> dict[str, Any]:
    """Standardized search-replace response dictionary.

    A plain replace claims "(formatting preserved)" unless *report* says a whole-range replace
    over several runs flattened the formatting (recorded), remapped it by position (untracked),
    reset a value/formula cell to plain text, or wrote nothing because the visible text was
    already identical.
    """
    if use_preserve and report is not None and report.formatting == write_report.FORMATTING_UNCHANGED:
        return {"status": "ok", "message": write_report.NO_CHANGE_MESSAGE, "replaced_count": 0}
    if message is not None:
        msg = message
    elif replaced_count == 1:
        msg = "Replaced 1 occurrence (by old_content)."
    else:
        msg = f"Replaced {replaced_count} occurrence(s)."
    res: dict[str, Any] = {"status": "ok", "message": msg, "replaced_count": replaced_count}
    outcome = write_report.FORMATTING_KEPT if report is None else report.formatting
    write_report.apply_formatting_outcome(res, outcome, claim_preserved=use_preserve)
    return res


# ------------------------------------------------------------------
# ApplyDocumentContent
# ------------------------------------------------------------------


def _partial_match_style_suggestion(
    doc: Any,
    params: EditParams,
    style_token: str | None,
    total_matches: int,
) -> SuggestedCall | None:
    """Build a suggested_call for apply_style after a partial-match style skip.

    Follows the nine safety rules from section 3.5 of structured-edit-diagnostics-plan.md:
    1. Target new visible text (params.plain), not the original search string.
    2. Single paragraph check: params.plain must be a single paragraph (no newlines).
    3. Exactly one distinct non-empty data-lo-style token.
    4. Resolved style token must not fall back to Standard unless it was Standard.
    5. Exact post-write match count in document matches expected count.
    6. Case sensitivity: case_sensitive=True.
    7. Host paragraph restyling notice: caller's warning message explicitly notifies
       that apply_style restyles the entire host paragraph.
    8. all_matches: True included if params.all_matches is True.
    9. target != "selection": selection cursors do not reliably span the new text afterwards.
    """
    if params.target == "selection":
        return None

    plain = params.plain
    if not plain or "\n" in plain or "\r" in plain:
        return None

    if not style_token:
        return None

    fam = uno_read(lambda: doc.getStyleFamilies().getByName("ParagraphStyles"), None)
    if fam is None:
        # Without the style family we cannot verify the style exists or resolve tokens.
        return None
    element_names: list[str] = uno_read(lambda: list(fam.getElementNames()), [])
    resolved_style, miss = html_import_styles.resolve_paragraph_style_token(
        fam, style_token, element_names=element_names
    )
    if miss is not None:
        return None

    try:
        matches = search_find.find_all_ranges(doc, plain, case_sensitive=True)
        actual_count = len(matches)
    except Exception as exc:
        reraise_if_disposed(exc)
        return None

    expected_count = total_matches if params.all_matches else 1
    if actual_count != expected_count:
        return None

    suggestion_args: dict[str, Any] = {
        "target": "search",
        "old_content": plain,
        "style": resolved_style,
        "case_sensitive": True,
    }
    if params.all_matches:
        suggestion_args["all_matches"] = True
    return suggest_call("apply_style", **suggestion_args)


def _run_on_main_thread(fn: Any) -> Any:
    if main.is_current():
        return fn()
    return main.call(fn, timeout=60.0)


def _search_options(
    ctx: ToolContext,
    kwargs: Any,
    old_raw: str,
    search_string: str,
) -> tuple[bool, bool | None, str, str | None]:
    regex = bool(kwargs.get("regex"))
    cs = search_options.explicit_case_sensitive(kwargs.get("case_sensitive"))
    pattern = old_raw if regex else search_string
    rex_err = search_options.validate_icu_regex(ctx.ctx, old_raw) if regex else None
    return regex, cs, pattern, rex_err


@dataclass(frozen=True)
class AnchorSpec:
    start: str
    end: str
    case_sensitive: bool | None = None


@dataclass(frozen=True)
class EditParams:
    content: str
    plain: str
    use_preserve: bool
    # Value of html_import.content_needs_html_import (includes guarded single-dollar TeX math), not content_has_markup.
    has_markup: bool
    has_table: bool
    target: str
    position: str
    occurrence: int | None
    all_matches: bool
    track_reviewable: bool
    search_string: str = ""
    pattern: str = ""
    regex: bool = False
    case_sensitive: bool | None = None
    old_text: str | None = None
    override: str | None = None
    anchor: AnchorSpec | None = None
    old_is_block: bool = False
    old_html: str = ""
    # How many soft hyphens old_content starts / ends with; search itself ignores them.
    soft_hyphen_lead: int = 0
    soft_hyphen_trail: int = 0

    @property
    def grows_block_over_edge_space(self) -> bool:
        """True when block HTML replaces a search match or anchor span that could split a paragraph at its edges."""
        return (
            not self.use_preserve
            and html_import_styles.content_has_block_markup(self.content)
        )


_ANCHOR_MISS_CODES: dict[search_miss.AnchorMissKind, str] = {
    "start": "ANCHOR_START_NOT_FOUND",
    "end": "ANCHOR_END_NOT_FOUND",
    "different_text": "ANCHOR_TEXT_DIFFERENT",
    "overlap": "ANCHOR_OVERLAP",
}


def _rewrite_value_cell(
    session: EditReviewSession,
    doc: Any,
    uno_ctx: Any,
    cell: Any,
    backup: CellValueBackup,
    report: write_report.WriteReport,
    *,
    original: str,
    plain: str,
) -> None:
    """Validate and rewrite a number or formula cell so .odt reload keeps the edit.

    An in-place replace leaves ``RES_BOXATR_VALUE`` and ``RES_BOXATR_FORMULA`` intact, so an
    ``.odt`` reload would revert to the old number or formula. Runs blocker checks before
    skipping unchanged text so rich content like a same-text hyperlink is still refused.
    """
    # The rewrite keeps AT_PARAGRAPH objects; only in-text content is flattened or refused.
    blockers = edit_locks.plain_text_blockers(
        doc, cell, include_paragraph_anchored=False
    )
    if blockers:
        cell_name = uno_read(lambda: cell.CellName, "")
        label = f"Cell {cell_name}" if cell_name else "This cell"
        raise ToolExecutionError(
            f"{label} holds a number or formula, so Writer can only store plain text there "
            f"(found {', '.join(blockers)}). Nothing was changed; send plain text instead.",
            code="RICH_CONTENT_NOT_SUPPORTED",
        )
    if not backup.text_changed(cell):
        return
    kept_value = session.record_mutation(
        lambda: backup.write(uno_ctx, cell, str(cell.getString())),
        original_preview=original,
        proposed_preview=plain,
    )
    if not kept_value:
        report.note_formatting(write_report.FORMATTING_RESET)


def _edited_match_index(params: EditParams, ranges: list[Any], deletions: TrackedDeletions) -> int:
    """Index in *ranges* of the one match a call without ``all_matches`` edits.

    An ``old_content`` copied as an HTML block names a paragraph, so it takes the first match that
    fills one: ``<p>E-mail:</p>`` is not the start of ``E-mail: name@example.com``.
    """
    if params.occurrence is not None:
        return params.occurrence
    if params.old_is_block and not params.all_matches:
        for index, found in enumerate(ranges):
            if fills_paragraphs(found, deletions):
                return index
    return 0


def _all_matches_block_count(params: EditParams, *, unrecorded_replace: bool) -> int | None:
    """Block count all_matches compares with each match's element count before import.

    None outside an unrecorded all_matches block replace. Content with a table returns 0:
    its table slots cannot be paired with the match's paragraphs before import, so every
    direct paragraph break on element 2+ is pre-skipped rather than aborting the batch
    post-import.
    """
    if not (params.all_matches and unrecorded_replace and not params.use_preserve):
        return None
    if params.has_table:
        return 0
    return html_import_styles.summarize_written_blocks(params.content)["paragraph_count"]


def _search_match_lock(
    doc: Any,
    found: Any,
    params: EditParams,
    *,
    recorded: bool,
    expected_block_count: int | None,
    deletions: TrackedDeletions,
) -> edit_locks.EditLock | None:
    """Return the lock that stops a search edit of one match, or None.

    While recording, an HTML match over a note refuses only when content carries
    the note's read link markup, as with Track Changes off, and refuses an
    uncarried inline or character-anchored text frame because Accept All of the
    struck match would delete it. An HTML literal match refuses, recorded or not,
    when content edits the text inside a field span, because the import rebuilds
    the field and drops that text. Plain-text matches go to
    ``record_preserve_replace``, which keeps inline/character-anchored frames in
    place, strikes a note whose number the new text drops, and refuses at write
    time one whose number it keeps but would strike. ``_edit_search`` and the
    dry_run preview share it, so the preview tags exactly the matches the edit
    refuses, except write-time refusals (notes, other objects and dropped page breaks).
    """
    replacing = params.position == "replace"
    lock = edit_lock(
        doc,
        found,
        replacing=replacing,
        check_enclosed_formatted_sections=replacing and not recorded,
    )
    if lock is not None:
        return lock
    if not replacing:
        return None
    if params.use_preserve:
        return None
    # A literal old_content holds the field's current text, so different text in the carried span is
    # an edit. A regex does not show what the caller read, so a stale time or page number could look like one.
    if not params.regex and (
        field_lock := edit_locks.field_text_lock(doc, found, params.content, deletions)
    ) is not None:
        return field_lock
    if recorded:
        # Track Changes off already refuses the same HTML match via range_replace_lock;
        # surgical plain-text replaces (use_preserve) return above and keep frames in place.
        return edit_locks.recorded_replace_lock(
            doc, [found], content=params.content, delete_notes=True, check_frames=True,
        )
    return edit_locks.range_replace_lock(
        doc,
        [found],
        content=params.content,
        check_sections=False,
        expected_block_count=expected_block_count,
        delete_notes=True,
    )


def _edit_full_document(
    ctx: ToolContext, session: EditReviewSession, params: EditParams,
) -> dict[str, Any]:
    edit_locks.raise_if_hidden_section(ctx.doc)
    edit_locks.raise_if_protected_sections(ctx.doc)
    _raise_if_document_index(ctx.doc)
    raise_if_protected_cells(ctx.doc)
    recorded = edit_is_recorded(ctx.doc, review=params.track_reviewable)
    if recorded:
        refuse_foreign_leading_tables(ctx.doc, _recording_author(ctx, params.track_reviewable))
    content = params.content
    plain = params.plain
    has_table = params.has_table
    # Capture data-less image placeholders BEFORE delete_leading_tables deletes
    # leading tables: with review off (or own pending-insertion tables), deleting
    # the table disposes its pictures so they can no longer be read.
    captured = image_placeholders.capture_placeholder_images(
        ctx.doc, content, ctx=ctx.ctx, full_document=True,
    )
    headings = document_headings(ctx.doc)
    labels_before = _numbered_paragraph_labels(ctx.doc)
    own_format = False

    def replace() -> write_report.WriteReport:
        nonlocal own_format
        # Inside the session: the guard reads live RecordChanges, which record/wait mode turns
        # on in __enter__; and before delete_leading_tables changes anything.
        edit_locks.raise_if_pending_changes_untracked(ctx.doc)
        cursors = list(covering_cursors(ctx.doc.getText()))
        _kept, format_refusal, own_format = replace_refusals.format_change_check(ctx.doc, cursors)
        if format_refusal is not None:
            raise ToolExecutionError(format_refusal["message"], code=format_refusal["code"])
        if not is_recording_changes(ctx.doc):
            obj_lock = edit_locks.range_replace_lock(
                ctx.doc,
                cursors,
                content=content,
                check_sections=True,
                full_document=True,
                recurse_tables=True,
                include_paragraph_anchored=True,
                check_table_formatting=True,
                tables=leading_tables(ctx.doc.getText()),
                newlines_make_blocks=True,
            )
            if obj_lock is not None:
                raise ToolExecutionError(obj_lock.message, code=obj_lock.code)
        elif (rec_lock := edit_locks.recorded_replace_lock(
            ctx.doc, cursors, content=content, full_document=True, check_frames=True,
        )) is not None:
            raise ToolExecutionError(rec_lock.message, code=rec_lock.code)

        # The delete and the import run inside the one run_in_undo_group step
        # opened below, so a failed import or a missing table rolls the cleared
        # document back.
        leading_table_names = delete_leading_tables(session, ctx.doc, ctx.ctx)

        def mutate() -> write_report.WriteReport:
            rep = html_replace.replace_full_document(
                ctx.doc,
                ctx.ctx,
                content,
                kept_images=captured,
                leading_table_names=leading_table_names,
            )
            if has_table:
                html_import.raise_if_no_table_added(rep.tables_added)
            return rep

        rep = session.record_mutation(mutate, proposed_preview=plain)
        rep.links_retargeted, rep.stale_links = retarget_renamed_links(session, ctx.doc, headings)
        return rep

    # One Ctrl+Z for the import and the link rewrite; refuses before the session starts
    # when LibreOffice is not recording undo.
    report = run_in_undo_group(ctx.doc, session, replace)
    summary = html_import_styles.summarize_written_blocks(content)
    res: dict[str, Any] = {
        "status": "ok",
        "message": "Replaced entire document.",
        "paragraph_count": summary["paragraph_count"],
        "headings": summary["headings"],
    }
    if own_format:
        flag_unrejectable_style(res, replace_refusals.OWN_FORMAT_CHANGE_WARNING)
    if labels_before:
        labels_after = _numbered_paragraph_labels(ctx.doc, new_only=True)
        if labels_after != labels_before:
            diff_note = _first_label_diff(labels_before, labels_after)
            append_warnings(res, [{
                "code": NUMBERING_LOST,
                "message": (
                    f"{len(labels_before)} paragraphs had list or clause numbers before this write "
                    f"and {len(labels_after)} have them now ({diff_note}). "
                    "target='full_document' restores paragraph styles but not numbering set on "
                    "the paragraphs themselves, as in Word clause numbering (1.1, 1.2); if this "
                    "renumbering was unintended, use target='search' instead."
                ),
            }])
    return write_report.attach_write_report(res, report)

def _edit_insert_at(
    ctx: ToolContext, session: EditReviewSession, params: EditParams,
) -> dict[str, Any]:
    content = params.content
    plain = params.plain
    has_table = params.has_table
    target = params.target
    if not will_open_edge_paragraph(ctx.doc, target, review=params.track_reviewable):
        edge = ctx.doc.getText().getEnd() if target == "end" else ctx.doc.getText().getStart()
        if (lock := edit_lock(ctx.doc, edge)) is not None:
            return lock.error()
    # The insert can land at the end of a selection at the document edge; Writer
    # stretches the view selection over text inserted at its end, so put it back.
    with KeepViewSelection(uno_read(lambda: ctx.doc.getCurrentController(), None)), session:
        def mutate() -> write_report.WriteReport:
            rep = html_insert.insert_content_at_position(
                ctx.doc, ctx.ctx, content, target
            )
            if has_table:
                html_import.raise_if_no_table_added(rep.tables_added)
            return rep

        report = session.record_mutation(mutate, proposed_preview=plain)
    msg = "Inserted content at end." if target == "end" else "Inserted content at beginning."
    # Re-read the edge after the insert: SwXText::getStart/getEnd return live cursors that shift with edits.
    after = ctx.doc.getText().getEnd() if target == "end" else ctx.doc.getText().getStart()
    res = attach_edited_context(
        {"status": "ok", "message": msg}, ctx.doc, collapsed_anchor(after))
    return write_report.attach_write_report(res, report)

def _cell_untracked_refusal(doc: Any, cell: Any) -> dict[str, Any] | None:
    """Return the pending-change refusal for a whole-cell untracked rewrite of *cell*, or None.

    ``raise_if_pending_changes_untracked`` cannot target an ``SwXCell`` (``_host_text`` walks
    out of it), so this spans the whole cell with a cursor and asks ``replace_refusal``.
    """
    span = cell.createTextCursor()
    span.gotoStart(False)
    span.gotoEnd(True)
    refused, _own = replace_refusals.replace_refusal(doc, span, recorded=False)
    return refused


def _maybe_rewrite_selection_value_cell(
    doc: Any, uno_ctx: Any, cell: Any, backup: CellValueBackup
) -> bool:
    """Rewrite a VALUE/FORMULA cell after an unrecorded selection edit (see ``_rewrite_value_cell``).

    Skips without refusing when recording or blocked by objects or pending tracked changes.
    Returns True when the cell was reset to plain text.
    """
    if is_recording_changes(doc):
        return False
    if edit_locks.plain_text_blockers(doc, cell, include_paragraph_anchored=False):
        return False
    if _cell_untracked_refusal(doc, cell) is not None:
        return False
    return not backup.write(uno_ctx, cell, str(cell.getString()))


def _edit_selection(
    ctx: ToolContext, session: EditReviewSession, params: EditParams,
) -> dict[str, Any]:
    content = params.content
    plain = params.plain
    has_table = params.has_table
    # Anchor BEFORE the edit: the selection insert clears the selection first, so only a
    # collapsed position (not the selection range itself) survives the replace.
    rng, after_object = request_insert_range(ctx)
    # Frame or object selections raise in getText(); let them fall through to SELECTION_NOT_TEXT.
    sel_text = uno_read(lambda: rng.getText(), None) if rng is not None else None
    non_collapsed = (
        rng is not None
        and sel_text is not None
        and uno_read(lambda: sel_text.compareRegionStarts(rng.getStart(), rng.getEnd()) != 0, False)
    )
    trim_boundary = html_import_styles.content_is_block(content)
    check_rng = (
        uno_read(
            lambda: html_insert.without_trailing_break(rng, trim_boundary_breaks=trim_boundary),
            rng,
        )
        if non_collapsed
        else rng
    )
    recorded_sel = edit_is_recorded(ctx.doc) if non_collapsed and check_rng is not None else False
    if sel_text is not None and check_rng is not None:
        if (
            lock := edit_lock(
                ctx.doc,
                check_rng,
                replacing=non_collapsed,
                check_enclosed_formatted_sections=non_collapsed and not recorded_sel,
            )
        ) is not None:
            return lock.error()
    # The selection insert clears a non-collapsed range with setString(""), so unrecorded it
    # erases a struck span, splits another author's pending insertion, or deletes objects in
    # the range. A caret is exempt: overlap checks are half-open and a caret erases nothing.
    own_format = False
    deleted_notes: list[str] = []
    if non_collapsed and check_rng is not None:
        refused, own_format = replace_refusals.replace_refusal(
            ctx.doc,
            check_rng,
            recorded=recorded_sel,
            selection=True,
        )
        if refused is not None:
            return refused
        # With Track Changes off, a selection enclosing a formatted table (borders, heading row,
        # cell styles, merges, formulas) is refused like full_document, plain tables pass,
        # enclosed formatted sections were already checked in edit_lock above, and a covered
        # footnote or endnote is deleted only by HTML content without read note markup (plain
        # selection content refuses it because import cannot tell a kept note number from a
        # dropped one). While recording, the same note rule applies (HTML without read note
        # markup strikes the note as a tracked deletion, while plain selection content or HTML
        # carrying read note markup refuses it), and uncarried inline or character-anchored
        # frames are refused because Accept All of the struck selection would delete them.
        if not recorded_sel and (
            obj_lock := edit_locks.range_replace_lock(
                ctx.doc,
                [check_rng],
                content=content,
                check_sections=False,
                check_table_formatting=True,
                recurse_tables=True,
                newlines_make_blocks=True,
                delete_notes=params.has_markup,
            )
        ) is not None:
            return obj_lock.error()
        if recorded_sel and (
            rec_lock := edit_locks.recorded_replace_lock(
                ctx.doc,
                [check_rng],
                content=content,
                delete_notes=params.has_markup,
                check_frames=True,
            )
        ) is not None:
            return rec_lock.error()
        if not recorded_sel and params.has_markup:
            # The selection clear below deletes every note in the selection.
            deleted_notes = edit_locks.note_labels_in(ctx.doc, check_rng)
    anchor = collapsed_anchor(rng) if rng is not None else None
    in_cell = is_table_cell(sel_text)
    headings = headings_if_touched(ctx.doc, [check_rng]) if check_rng is not None else None

    def _insert_selection() -> write_report.WriteReport:
        # record_mutation's one undo step holds the selection clear and the import,
        # and a failed import rolls both back.
        def mutate() -> write_report.WriteReport:
            backup = (
                CellValueBackup.capture(ctx.doc, sel_text)
                if in_cell and sel_text is not None and not is_recording_changes(ctx.doc)
                else None
            )
            with TableFormulaRefresh(ctx.doc) as refresh:
                if in_cell:
                    raise_if_range_hosts_nested_table(rng)
                    refresh.before_write()
                    if backup is not None:
                        backup.record_undo()
                rep = html_insert.insert_content_at_position(
                    ctx.doc, ctx.ctx, content, "selection", selection=rng
                )
                if has_table:
                    html_import.raise_if_no_table_added(rep.tables_added)
                if (
                    in_cell
                    and sel_text is not None
                    and backup is not None
                    and backup.text_changed(sel_text)
                    and _maybe_rewrite_selection_value_cell(ctx.doc, ctx.ctx, sel_text, backup)
                ):
                    rep.note_formatting(write_report.FORMATTING_RESET)
                return rep

        rep = session.record_mutation(mutate, proposed_preview=plain)
        rep.links_retargeted, rep.stale_links = retarget_renamed_links(session, ctx.doc, headings)
        return rep

    if headings is None:
        with session:
            report = _insert_selection()
    else:
        report = run_in_undo_group(ctx.doc, session, _insert_selection)
    report.deleted_notes.extend(deleted_notes)
    res: dict[str, Any] = {"status": "ok", "message": "Inserted content at selection."}
    if report.snapped_to_paragraph:
        res["message"] = (
            "Inserted content after the paragraph that holds the caret "
            "(block content cannot go mid-paragraph without splitting it)."
        )
        res["snapped_to_paragraph"] = True
    if after_object:
        res["message"] = (
            "An object is selected (or its shape text is being edited), not body text: inserted the content after the paragraph that holds it; the object was not changed."
            if report.snapped_to_paragraph
            else "An object is selected (or its shape text is being edited), not body text: inserted the content after it; the object was not changed."
        )
    res = attach_edited_context(res, ctx.doc, anchor)
    if own_format:
        flag_unrejectable_style(res, replace_refusals.OWN_FORMAT_CHANGE_WARNING)
    write_report.apply_formatting_outcome(res, report.formatting)
    return write_report.attach_write_report(
        res, report,
        suggest_style_fix=functools.partial(_partial_match_style_suggestion, ctx.doc, params))


_HTML_TAG_SPLIT_RE = re.compile(r"(<[^>]+>)")


def _html_visible_text(html: str) -> str:
    """Visible text of *html*, with tags removed and character references decoded."""
    parts: list[str] = []
    for tok in _HTML_TAG_SPLIT_RE.split(html):
        if tok and not tok.startswith("<"):
            parts.append(html_mod.unescape(tok))
    return "".join(parts).strip("\n")


def _edge_blank_count(text: str, *, leading: bool) -> int:
    n = 0
    for ch in text if leading else reversed(text):
        if not search_normalize.is_horizontal_space(ch):
            break
        n += 1
    return n


def _blank_entity_len(token: str, idx: int) -> int:
    """Length of a horizontal-space character reference at *idx*, or 0."""
    if idx >= len(token) or token[idx] != "&":
        return 0
    semi = token.find(";", idx + 1)
    if semi < 0:
        return 0
    decoded = html_mod.unescape(token[idx : semi + 1])
    if len(decoded) == 1 and search_normalize.is_horizontal_space(decoded):
        return semi + 1 - idx
    return 0


def _cut_leading_blanks(token: str, n: int) -> tuple[str, int]:
    idx = 0
    taken = 0
    while taken < n and idx < len(token):
        if search_normalize.is_horizontal_space(token[idx]):
            idx += 1
            taken += 1
            continue
        ent = _blank_entity_len(token, idx)
        if ent:
            idx += ent
            taken += 1
            continue
        break
    return token[idx:], taken


def _cut_trailing_blanks(token: str, n: int) -> tuple[str, int]:
    idx = len(token)
    taken = 0
    while taken < n and idx > 0:
        if search_normalize.is_horizontal_space(token[idx - 1]):
            idx -= 1
            taken += 1
            continue
        if token[idx - 1] == ";":
            amp = token.rfind("&", 0, idx - 1)
            ent = _blank_entity_len(token, amp) if amp >= 0 else 0
            if ent and amp + ent == idx:
                idx = amp
                taken += 1
                continue
        break
    return token[:idx], taken


def _trim_html_edge_blanks(html: str, lead: int, trail: int) -> str:
    """Remove up to *lead* / *trail* visible blanks from *html*, skipping inline tags."""
    if not lead and not trail:
        return html
    tokens = _HTML_TAG_SPLIT_RE.split(html)
    if lead:
        for idx, tok in enumerate(tokens):
            if not tok or tok.startswith("<") or not tok.strip("\n"):
                continue
            tokens[idx], taken = _cut_leading_blanks(tok, lead)
            lead -= taken
            if tokens[idx] or not lead:
                break
    if trail:
        for idx in range(len(tokens) - 1, -1, -1):
            tok = tokens[idx]
            if not tok or tok.startswith("<") or not tok.strip("\n"):
                continue
            tokens[idx], taken = _cut_trailing_blanks(tok, trail)
            trail -= taken
            if tokens[idx] or not trail:
                break
    return "".join(tokens)


def _gap_stopped_by_form_field(found: Any, *, at_start: bool) -> bool:
    """True when *found* stops short of a paragraph edge because a form field sits in the gap.

    Other partial matches keep their edge blanks. The gap may also hold the blanks
    search left beside the field; any other visible text means this is an ordinary
    partial match.
    """
    text = found.getText()
    edge = text.createTextCursorByRange(found.getStart() if at_start else found.getEnd())
    if at_start:
        if edge.isStartOfParagraph():
            return False
        gap = text.createTextCursorByRange(found.getStart())
        gap.gotoStartOfParagraph(True)
    else:
        if edge.isEndOfParagraph():
            return False
        gap = text.createTextCursorByRange(found.getEnd())
        gap.gotoEndOfParagraph(True)
    visible = gap.getString() or ""
    if visible and not search_normalize.is_horizontal_space(visible):
        return False
    gap_start, gap_end = gap.getStart(), gap.getEnd()
    for para in iter_elements(gap.createEnumeration()):
        for portion, kind in iter_portions(para.createEnumeration()):
            if kind not in edit_locks.FORM_FIELD_PORTIONS:
                continue
            if text.compareRegionEnds(portion, gap_start) != -1:
                continue
            if text.compareRegionStarts(portion, gap_end) != 1:
                continue
            return True
    return False


def trim_form_field_search_edge_blanks(found: Any, old_html: str, content: str) -> str:
    """Drop edge blanks that a form-field search match already left in the document.

    ``html_to_plain_text`` strips those blanks from the needle, so the match starts
    after them. Writing the same blanks from *content* would double them. Only as
    many blanks as *old_html* has on that edge are removed, and only when the match
    stops short of the paragraph edge because of a checkbox, drop-down, or text
    form field.
    """
    old_vis = _html_visible_text(old_html)
    lead = _edge_blank_count(old_vis, leading=True) if _gap_stopped_by_form_field(found, at_start=True) else 0
    trail = _edge_blank_count(old_vis, leading=False) if _gap_stopped_by_form_field(found, at_start=False) else 0
    return _trim_html_edge_blanks(content, lead, trail)


def _capture_writer_shape_ref(doc: Any, shape: Any) -> ShapeRef | None:
    page = doc.getDrawPage()
    for addr, candidate, _parent in iter_shape_addresses(page):
        if uno_same(candidate, shape):
            return capture_shape_ref(page, 0, shape, addr)
    return None


class ApplyDocumentContent(ToolBase):
    """Insert or replace content in the document.

    Design notes (important for callers and future maintainers):

    - **Two edit paths**:
      - *Import path* (HTML/markup): for structural rewrites (tables, headings,
        page changes) we prepare HTML in `html_import` and import it via
        ``insertDocumentFromURL``. This is what all of the `insert_*` helpers
        use.
      - *Format‑preserving path* (plain text): for small textual corrections
        we avoid HTML entirely and call `format_preserving_replace.replace_preserving_format`,
        which mutates characters in place so existing character‑level styling
        (bold, colors, background fills, etc.) is preserved even when the
        replacement text length differs.

    - **Decision rule**: we treat content as *plain text* (and thus eligible
      for format‑preserving replacement) only when `content_has_markup` is
      false. Any obvious HTML/Markdown markers force the import path. This
      keeps the heuristic simple and robust: small literal edits naturally
      stay plain text; rich formatting naturally uses HTML.

    - **Search** (``target='search'`` only): ``old_content`` must be a **substring** to find —
      a phrase, sentence, or multi-paragraph **block**, not the entire document. To replace
      **all** document content, you **must** use ``target='full_document'`` with ``content`` only;
      **never** pass the full body as ``old_content``. Search uses ``search_find.find_literal_ranges`` (LO
      regex search, then paragraph chaining, then a whole-paragraph visible-text match). See ``tests/writer/test_content_search_uno.py``.
      A match that sits in an outline hyperlink (``#…|outline``) also updates that
      target when the matched text occurs once in the URL outside that suffix, or
      when ``hyperlink_url`` is passed for that one link. ``content`` may equal
      ``old_content`` when only the URL is stale. A repeated title is left
      unchanged. Bookmark targets are not rewritten. See ``hyperlink_fixup``.
      In ``hyperlinks``, ``hyperlink_url_after`` is empty when the replace left no link.
      To replace a range between landmarks without copying the middle, use
      target='search' with start_anchor and end_anchor instead of old_content.
      The range runs from the start of start_anchor through the end of the first
      end_anchor in the same text that begins at or after start_anchor's start
      and ends at or after start_anchor's end (when both match the exact same
      span, it advances to the next occurrence after start_anchor's end).
      occurrence selects the start match; regex, all_matches, position,
      dry_run, and hyperlink_url do not apply to anchor spans.
      Multi-line plain text becomes new paragraphs; single-line plain text replaces the span
      inline and keeps the host paragraph and its style. A renamed heading's links follow it.
    """

    name: str | None = "apply_content"
    description: str = (
        "Insert or replace content. "
        "To replace the ENTIRE document use target='full_document' with content only. "
        "Use target='beginning', 'end', or 'selection' to insert. "
        "Use target='search' with old_content or both start_anchor and end_anchor for find-and-replace of a specific substring or range. "
        "target='full_document' is refused when the document has a table of contents or other index. "
        "With Track Changes off, editing a number or formula cell converts it to plain text. "
        "An empty replacement that removes the last text in a table deletes that table."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "content": {"type": ["array", "string"], "items": {"type": "string"}, "description": "HTML or plain-text fragments: prefer a list with one HTML block (<p>, <h1>, ...) per item; one string is also accepted and is read the same way (a list is joined with single newlines: in plain text a newline is a line break and a blank line starts a new paragraph, except that with start_anchor/end_anchor every line becomes its own paragraph and an old_content search replace keeps every newline as a line break; use one <p> per item for paragraphs). No Markdown. An empty search replacement deletes the match."},
            "target": enum_param(INSERT_TARGETS, "Where to apply the content."),
            "old_content": {"type": "string", "description": "Substring to find when target='search'; may span paragraphs (newlines). Not for whole-document replace — use target='full_document' instead."},
            "start_anchor": {"type": "string", "description": "Literal substring marking the start of a range to replace (target='search'); requires end_anchor. The replaced range includes both anchors and the text between them, so the middle is not copied into the call; it ends at the first end_anchor match in the same text that begins at or after start_anchor's start and ends at or after start_anchor's end (when both match the exact same span, it advances to the next occurrence after start_anchor's end; an end_anchor ending strictly inside start_anchor is refused with ANCHOR_OVERLAP). Multi-line plain text becomes new paragraphs; single-line plain text replaces the span inline and keeps the host paragraph and its style; a renamed heading's links follow it."},
            "end_anchor": {"type": "string", "description": "Literal substring marking the end of a range to replace; requires start_anchor. Which end_anchor occurrence ends the range is described on start_anchor."},
            "all_matches": {"type": "boolean", "default": False, "description": "Replace all occurrences (true) or first only. Only for target='search' with position='replace' and old_content."},
            "occurrence": {"type": "integer", "minimum": 0, "description": "For target='search': 0-based index into replaceable Writer text matches (body/table/frame) or the start_anchor match (not dry_run shape/comment rows). When only floating shapes match and review mode is off, position='replace' counts matches across those shapes. Index rows (TOC) are not counted, though search lists them; dry_run shows the numbering. Omit for the first match, or, when old_content is an HTML block such as <p>...</p>, the first match that fills a whole paragraph."},
            "position": enum_param(
                ["replace", "before", "after"],
                "For target='search': 'replace' replaces the match; 'before'/'after' INSERT the content next to the match (refused inside table cells and floating shapes) and leave the matched text untouched, so content must not repeat the matched text (result reports inserted=true instead of replaced_count). Inline content (plain text, <b>, <i>, math, ...) goes at the exact match edge; block content (<p>, headings, lists, tables) goes before/after the whole paragraph that holds the match (result reports snapped_to_paragraph=true when that moved it).",
                default="replace",
            ),
            "dry_run": {"type": "boolean", "description": "For target='search' with old_content: do NOT edit. Return replaceable matches (each tagged with occurrence) plus shape/comment previews, so you can check before committing."},
            "regex": {"type": "boolean", "default": False, "description": "For target='search': treat old_content as a regular expression (false = literal). Regex mode is single-paragraph (no cross-paragraph chaining). Patterns use ICU regex syntax (LibreOffice's engine): (?<name>...) for named groups, not (?P<name>...); \\p{Lu} classes are allowed. Floating drawing shapes are matched with Python re instead, so ICU-only syntax does not match inside shapes."},
            "case_sensitive": {"type": "boolean", "description": f"For target='search': {search_options.LADDER_CASE_SENSITIVE_DESCRIPTION}"},
            "hyperlink_url": {"type": "string", "description": "For target='search' with position='replace' when the match overlaps one heading link (an outline hyperlink, #Heading|outline): the exact URL to set on that link. Omitted, the link's URL follows the new text when the matched text appears once in it. content may equal old_content when only the URL is stale."},
        },
        "required": ["content"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    tier: str = "core"
    is_mutation: bool | None = True

    @staticmethod
    def _override_not_replace(override: Any, position: str) -> str | None:
        if override and position != "replace":
            return "hyperlink_url only applies to position='replace'."
        return None

    def _invalid_regex(self, rex_err: str) -> dict[str, Any]:
        return self._tool_error(search_options.invalid_regex_tool_message(rex_err), code="INVALID_REGEX", count=0)

    @staticmethod
    def _parse_occurrence(kwargs: Any, target: str) -> tuple[int | None, str | None]:
        """Validate optional 0-based search occurrence selector."""
        raw = kwargs.get("occurrence")
        if raw is None:
            return None, None
        if target != "search":
            return None, "occurrence only applies to target='search'."
        if kwargs.get("all_matches", False):
            return None, "occurrence cannot be combined with all_matches=true."
        return search_options.parse_non_negative_int(raw, name="occurrence")

    @staticmethod
    def _parse_hyperlink_url(kwargs: Any) -> tuple[str | None, str | None]:
        """Explicit outline-target override. None means use substitution when it applies."""
        raw = kwargs.get("hyperlink_url")
        if not raw or not raw.strip():
            return None, None
        if kwargs.get("all_matches", False):
            return None, "hyperlink_url cannot be combined with all_matches=true."
        return raw, None

    @staticmethod
    def _content_text(content: Any, *, keep_plain_list_literal: bool = False) -> tuple[str, str | None]:
        """Normalize ``content`` (str, list[str], or serialized list) to one string, or ``("", error)``.

        A model sometimes sends the list as a JSON string; without the parse its brackets and commas
        become document text. ``keep_plain_list_literal`` leaves a JSON array of plain strings as typed;
        a list of HTML fragments is still parsed.
        """
        if isinstance(content, str):
            parsed = html_import_prep.parse_html_fragment_list(content)
            if parsed is None and not keep_plain_list_literal:
                parsed = html_import_prep.parse_plain_string_list(content)
            if parsed is not None:
                content = parsed
        if isinstance(content, list):
            if any(not isinstance(x, str) for x in content):
                return "", "content list items must be strings."
            content = "\n".join(content)
        if not isinstance(content, str):
            return "", "content must be a string or a list of strings."
        return content, None

    @staticmethod
    def _replacement_plain(content: str) -> str:
        """Visible text a search replace will insert, for outline-URL substitution."""
        if html_import.content_has_markup(content):
            return html_import.plain_text_if_markup(content)
        return html_import_styles.expand_prose_escapes(content)

    def _read_outline_snapshot(self, found: Any, log_message: str) -> OutlineSnapshot:
        try:
            return capture_outline_hyperlinks(found)
        except Exception as exc:
            reraise_if_disposed(exc)
            log.exception(log_message)
            if isinstance(exc, ToolExecutionError):
                raise
            raise ToolExecutionError(
                "Could not read the outline hyperlink on this match.",
                code="HYPERLINK_UPDATE_FAILED",
            ) from exc

    def _outline_match_fields(self, found: Any, plain: str, override: str | None) -> dict[str, Any]:
        """dry_run fields for one match. Empty fields when the match has no outline link.

        A failed outline read or a rejected override raises; the dry-run branch of `_execute`
        turns it into the error payload. *plain* is the visible replacement text the edit writes
        (`EditParams.plain`). An override on a non-outline match is not previewed as a new link;
        the caller rejects it.
        """
        # Invariant: a failed outline read is HYPERLINK_UPDATE_FAILED (never "no link"); disposal propagates.
        snapshot = self._read_outline_snapshot(found, "apply_content: outline hyperlink preview failed")
        if not snapshot.links:
            if override:
                raise ToolExecutionError(_OVERRIDE_NEEDS_ONE_LINK, code="INVALID_PARAM")
            return {}
        plans = plan_outline_updates(snapshot.links, snapshot.matched, plain, override)
        reports = public_hyperlink_reports(plans)
        if not reports:
            if override:
                raise ToolExecutionError(_OVERRIDE_NEEDS_ONE_LINK, code="INVALID_PARAM")
            return {}
        if override and len(reports) != 1:
            raise ToolExecutionError(_OVERRIDE_NEEDS_ONE_LINK, code="INVALID_PARAM")
        return hyperlink_fields(reports)

    def _outline_undo(self, doc: Any, session: EditReviewSession, run: Any) -> list[dict[str, Any]]:
        """Run *run* inside one undo step so the text replace and the URL write are one Ctrl+Z.

        The HTML path and a surgical review replace each close their own undo context
        before returning. Without this outer step the URL write would be a second undo.
        Raises ToolExecutionError when the URL write fails; the text change is rolled back first
        when possible. Other ToolExecutionErrors from *run* propagate with their own code.
        """
        reports_holder: list[list[dict[str, Any]]] = []

        def mutate() -> None:
            reports = run()
            if reports is not None:
                reports_holder.append(reports)

        outcome = commit_or_rollback(
            doc,
            next_agent_edit_undo_title(),
            mutate,
            what="this outline-link edit",
            session=session,
        )
        if outcome.mutate_error is not None:
            mutate_err = outcome.mutate_error
            # Other coded errors already name what failed and say nothing was changed;
            # only the URL write gets the rolled-back wording (E3: deny-list, not an allow-list).
            if isinstance(mutate_err, ToolExecutionError) and mutate_err.code != "HYPERLINK_UPDATE_FAILED":
                raise mutate_err
            log.error("apply_content: outline hyperlink update failed", exc_info=mutate_err)
            if outcome.deferred:
                msg = f"Outline hyperlink update failed ({mutate_err})."
            else:
                msg = f"Outline hyperlink update failed; the text change was rolled back ({mutate_err})."
            raise ToolExecutionError(msg, code="HYPERLINK_UPDATE_FAILED") from mutate_err

        outcome.raise_failure()

        return reports_holder[0] if reports_holder else []

    def _editable_shape_matches(self, doc: Any, params: EditParams) -> list[tuple[Any, int]]:
        # Only a replace edits shape text here. Review mode cannot track a shape edit, and
        # before/after would overwrite the match instead of inserting beside it, so both get the
        # delegation response naming the matching shape. A failed shape replace is rolled back
        # and gets the same response.
        if params.position != "replace" or params.track_reviewable:
            return []
        shape_cs = search_options.resolve_case_sensitive(params.case_sensitive)
        return shape_text_search.matching_draw_shapes(
            doc, params.pattern, use_regex=params.regex, case_sensitive=shape_cs
        )

    def _finish_search_miss(self, doc: Any, params: EditParams) -> dict[str, Any]:
        shape_cs = search_options.resolve_case_sensitive(params.case_sensitive)
        matches = self._editable_shape_matches(doc, params)
        if matches:
            if params.all_matches:
                targets = [(shape, 0) for shape, _count in matches]
            else:
                hits = [(shape, i) for shape, count in matches for i in range(count)]
                wanted = 0 if params.occurrence is None else params.occurrence
                if wanted >= len(hits):
                    return self._occurrence_oor(wanted, len(hits))
                targets = [hits[wanted]]
            first_name = shape_text_search.shape_display_name(targets[0][0])
            what = (
                f"the edit in drawing shape '{first_name}'"
                if len(targets) == 1
                else "the edit in drawing shapes"
            )
            title = next_agent_edit_undo_title()
            replaced_count = 0
            edited_names: list[str] = []
            skipped_names: list[str] = []

            # LibreOffice records no undo steps for text edits inside a Writer drawing shape,
            # so edit_text_with_undo adds a rich-text snapshot action inside commit_or_rollback.
            # Both normal Undo/Redo and rollback after a partial failure use that action.
            def mutate() -> dict[str, Any] | None:
                nonlocal replaced_count
                for shape, shape_occ in targets:
                    shape_name = shape_text_search.shape_display_name(shape)
                    shape_ref = _capture_writer_shape_ref(doc, shape)
                    if shape_ref is None:
                        skipped_names.append(shape_name)
                        continue
                    count = edit_text_with_undo(
                        doc,
                        title,
                        functools.partial(resolve_live_shape, doc, shape_ref),
                        functools.partial(
                            replace_text_in_shape,
                            shape,
                            params.pattern,
                            params.plain,
                            case_sensitive=shape_cs,
                            use_regex=params.regex,
                            all_matches=params.all_matches,
                            occurrence=shape_occ,
                        ),
                    )
                    if count:
                        replaced_count += count
                        edited_names.append(shape_name)
                    else:
                        skipped_names.append(shape_name)
                if not replaced_count:
                    return {"status": "error", "code": "SHAPE_REPLACE_FAILED"}
                return None

            try:
                outcome = commit_or_rollback(
                    doc,
                    title,
                    mutate,
                    what=what,
                )
                err = outcome.error
                if outcome.mutate_error is not None:
                    exc = outcome.mutate_error
                    return self._tool_error(
                        f"Failed to update shape text: {exc}",
                        code="TOOL_EXECUTION_ERROR",
                    )
                failure = outcome.rollback_failure or outcome.leak_failure
                if failure is not None:
                    return format_error_payload(failure)
                if err is None or err.get("code") != "SHAPE_REPLACE_FAILED":
                    noun = "occurrence" if replaced_count == 1 else "occurrences"
                    if len(edited_names) == 1:
                        shape_label = f"drawing shape '{edited_names[0]}'"
                        where = f"inside {shape_label}"
                        possessive = "the shape's"
                    else:
                        quoted = ", ".join(f"'{n}'" for n in edited_names)
                        shape_label = f"{len(edited_names)} drawing shapes ({quoted})"
                        where = f"across {shape_label}"
                        possessive = "the shapes'"
                    message = (
                        f"Replaced {replaced_count} {noun} {where} (edited {possessive} own "
                        "text directly — NOT a tracked change; surrounding formatting preserved)."
                    )
                    if skipped_names:
                        skipped_quoted = ", ".join(f"'{n}'" for n in skipped_names)
                        message += (
                            f" Matches in drawing shape(s) {skipped_quoted} could not be replaced; "
                            "edit via the shapes toolset (delegate_to_subagent domain='shapes')."
                        )
                    res: dict[str, Any] = {
                        "status": "ok",
                        "message": message,
                        "replaced_count": replaced_count,
                        "review_bypassed": True,
                    }
                    if params.occurrence is not None:
                        res["occurrence"] = params.occurrence
                    if params.has_markup and html_import.content_has_formatting_markup(params.content):
                        append_warnings(res, [{
                            "code": "SHAPE_FORMATTING_DROPPED",
                            "message": (
                                f"Formatting in content was not applied inside {shape_label}; "
                                "plain text was written instead. To format the shape's whole text (not "
                                "part of it), use the shapes toolset (delegate_to_subagent domain='shapes')."
                            ),
                        }])
                    return res
                return search_miss.shape_only_search_response(
                    "old_content", skipped_names[0], review=False
                )
            except ToolExecutionError as exc:
                if exc.code != "UNDO_UNAVAILABLE":
                    raise
                return format_error_payload(exc)

        return search_miss.build_search_not_found_response(
            doc,
            params.pattern,
            case_sensitive=shape_cs,
            use_regex=params.regex,
            all_matches=params.all_matches,
            lenient=not params.regex and params.case_sensitive is None,
            refuse_oversized=True,
            review=params.track_reviewable,
        )

    def _replace_found(self, session: EditReviewSession, doc: Any, found: Any, *,
                       use_preserve: bool, content: Any,
                       ctx: ToolContext, track_reviewable: bool,
                       override: str | None, batch: bool,
                       plain: str,
                       report: write_report.WriteReport,
                       old_text: str | None = None,
                       old_html: str = "",
                       fix_outline: bool = True,
                       break_error_code: str = "OBJECT_IN_REPLACE_RANGE",
                       has_table: bool = False,
                       value_cells: list[tuple[Any, CellValueBackup]] | None = None,
                       refresh: TableFormulaRefresh | None = None) -> list[dict[str, Any]]:
        """Replace one search match and, when it sits in an outline link, fix that URL.

        *batch* is the all_matches loop, which already holds the undo context and the
        session. A single match enters the session here, always inside one outer undo step
        (which refuses when undo is unavailable); an outline URL goes through ``_outline_undo``
        instead. *has_table* verifies that a table import added a table inside the undo group.
        *refresh* is the shared ``TableFormulaRefresh`` from ``all_matches``, entered without
        exiting here so recalculation runs once after the value-cell rewrites that follow the loop;
        when None, this match owns its own refresh.
        Returns the hyperlink reports; failures raise ToolExecutionError with the code the caller publishes.
        """
        # Anchor spans skip this because their text never equals one link's title;
        # renamed headings are handled separately below.
        anchor = None
        snapshot = None
        needs_fix = False
        if fix_outline:
            anchor = collapsed_anchor(found)
            # Invariant: a failed capture refuses the edit (HYPERLINK_UPDATE_FAILED) before any text change; disposal propagates.
            snapshot = self._read_outline_snapshot(found, "apply_content: outline hyperlink capture failed")
            if override and len(snapshot.links) != 1:
                # Before the text edit. One override on two outline links would stamp
                # both with the same target. Zero links would paint a bookmark or plain text.
                raise ToolExecutionError(_OVERRIDE_NEEDS_ONE_LINK, code="INVALID_PARAM")
            # preserve_url: a bookmark target covering the match. An untracked
            # preserve-format replace keeps HyperLinkURL; HTML replaces and
            # recorded replaces can clear it on the new characters, so put that
            # target back unchanged.
            needs_fix = bool(snapshot.links) or bool(snapshot.preserve_url)

        headings = None if batch else headings_if_touched(doc, [found])

        def run() -> list[dict[str, Any]]:
            original = found.getString()
            cell = uno_read(lambda: found.getText(), None)
            in_cell = is_table_cell(cell)
            backup: CellValueBackup | None = None
            if in_cell and cell is not None:
                if batch and value_cells is not None:
                    backup = next((b for c, b in value_cells if uno_same(c, cell)), None)
                if backup is None:
                    backup = CellValueBackup.capture(doc, cell)
            if cell is not None and backup is not None:
                cell_name = uno_read(lambda: cell.CellName, "")
                label = f"Cell {cell_name}" if cell_name else "This cell"
                recording = is_recording_changes(doc)
                edit_locks.guard_value_or_formula_cell(
                    doc,
                    cell,
                    recording=recording,
                    cell_label=label,
                )
                if not recording:
                    refused = _cell_untracked_refusal(doc, cell)
                    if refused is not None:
                        raise ToolExecutionError(
                            f"{label} holds a number or formula, so editing it rewrites the whole cell. "
                            "With Track Changes off, that would remove the pending tracked change in it "
                            "without review. Nothing was changed; ask the user to resolve the pending "
                            "change first.",
                            code=refused["code"],
                        )

            def replace_html() -> None:
                # While recording, struck notes stay pending review (Reject restores them), so
                # deleted_notes reports only unrecorded deletions — matching _edit_selection and
                # record_preserve_replace.
                # html_to_plain_text strips edge blanks from the needle, so a match beside a
                # form field leaves those blanks in the document; writing them again doubles them.
                write_content = (
                    trim_form_field_search_edge_blanks(found, old_html, content) if old_html else content
                )
                gone = [] if is_recording_changes(doc) else edit_locks.note_labels_in(doc, found)
                rep = html_replace.replace_single_range_with_content(
                    doc,
                    found,
                    write_content,
                    ctx.ctx,
                    break_error_code=break_error_code,
                )
                if has_table:
                    html_import.raise_if_no_table_added(rep.tables_added)
                rep.deleted_notes = gone
                report.extend(rep)

            in_note = cell is not None and supports_service(cell, "com.sun.star.text.Footnote")
            had_styled_note_words = in_note and edit_locks.has_styled_note_words(cell)
            fmt = None
            with (
                contextlib.nullcontext(refresh)
                if refresh is not None
                else TableFormulaRefresh(doc)
            ) as cell_refresh:
                def _before_cell_write(ranges: Any = None) -> None:
                    cell_refresh.before_write(ranges)
                    if backup is None:
                        return
                    if batch and value_cells is not None:
                        if not any(uno_same(c, cell) for c, _b in value_cells):
                            backup.record_undo()
                            value_cells.append((cell, backup))
                    else:
                        backup.record_undo()

                if use_preserve:
                    fmt = record_preserve_replace(
                        session, doc, found, content, track_reviewable,
                        old_text=old_text,
                        before_write=_before_cell_write if in_cell else None,
                        deleted_notes=report.deleted_notes,
                    )
                    report.note_formatting(fmt)
                else:
                    if in_cell:
                        raise_if_range_hosts_nested_table(found)
                        _before_cell_write()
                    # The batch loop, _outline_undo, or run_in_undo_group below owns the undo group.
                    session.record_mutation(
                        replace_html,
                        original_preview=original, proposed_preview=plain)
                # Writer extends Word's styled leading space over words inserted after it; see clear_note_number_style_on_words.
                if in_note and not had_styled_note_words:
                    edit_locks.clear_note_number_style_on_words(doc, cell)
                # In all_matches, defer the rewrite until after the loop: a whole-cell write
                # would collapse remaining match ranges in that cell.
                if (
                    cell is not None
                    and backup is not None
                    and fmt != write_report.FORMATTING_UNCHANGED
                    and not batch
                ):
                    _rewrite_value_cell(
                        session,
                        doc,
                        ctx.ctx,
                        cell,
                        backup,
                        report,
                        original=original,
                        plain=plain,
                    )
            reports = (
                restore_links(doc, anchor, snapshot, plain, override)
                if needs_fix and snapshot is not None
                else []
            )
            report.links_retargeted, report.stale_links = retarget_renamed_links(session, doc, headings)
            if use_preserve and (any(r.get("hyperlink_updated") for r in reports) or report.links_retargeted):
                # The text matched but a link was rewritten: that is a change, so do not report no-change.
                report.note_formatting(write_report.FORMATTING_KEPT)
            return reports

        if batch:
            return run()
        if needs_fix:
            def once() -> list[dict[str, Any]]:
                with session:
                    return run()

            return self._outline_undo(doc, session, once)
        # A single match enters the review session here (all_matches enters it around the loop),
        # or record mode would track only replaces that sit in an outline URL. A renamed heading
        # retargets links after the replace's own undo step, and a plain search replace must refuse
        # when undo is unavailable rather than run ungrouped (ungrouped, Ctrl+Z would revert the
        # user's previous edit instead).
        return run_in_undo_group(doc, session, run)

    def _occurrence_oor(self, occurrence: int, count: int, **details: Any) -> dict[str, Any]:
        # LLMs guess 1-based; say the valid 0-based range like apply_style.
        return self._tool_error(
            "occurrence %s out of range (found %d match(es), use 0..%d)." % (
                occurrence, count, count - 1),
            code="OCCURRENCE_OUT_OF_RANGE",
            count=count,
            **details,
        )

    def _review_wait_seconds(self) -> int:
        """Max seconds the edit call should block waiting for review; 0 = don't wait."""
        try:
            return edit_review_wait_seconds()
        except Exception:
            log.exception("apply_content: could not read review wait seconds")
            return 0

    def _wait_enabled_globally(self) -> bool:
        """Config read without a tool context, for long_running/is_async (called by the
        MCP/chat shells before execute)."""
        return self._review_wait_seconds() > 0

    @property
    def long_running(self) -> bool:  # type: ignore[override]  # ty: ignore[invalid-property-type-override]  # pyright: ignore[reportIncompatibleVariableOverride]
        # With review-wait on, MCP must run this call on its HTTP thread so the wait can
        # block there (one request, one response -- the response just comes back after the
        # user reviews). With it off, stay a normal synchronous main-thread tool.
        return self._wait_enabled_globally()

    def is_async(self) -> bool:
        # When review-wait is on, the chat worker / MCP HTTP thread hosts this call (the
        # main-thread guard in execute_safe is bypassed) and every document touch is
        # marshalled via main.call.
        if self._wait_enabled_globally():
            return True
        # Also stay "async" whenever we're ALREADY on a background thread: the chat loop
        # snapshots the async-tool set once per round and MCP reads long_running per call, so
        # review can be toggled OFF between that decision and now. If it was, we're running on a
        # worker thread with the live flag False -- returning True keeps execute_safe's
        # main-thread guard from rejecting us; execute() then runs the (now wait-free) edit on
        # the main thread via marshalling, so the toggle is handled safely instead of erroring.
        return not main.is_current()

    @staticmethod
    def _effective_target(
        target: Any,
        old_content: Any,
        start_anchor: Any = None,
        end_anchor: Any = None,
    ) -> Any:
        if not target and (old_content is not None or start_anchor is not None or end_anchor is not None):
            return "search"
        return target

    def _dry_run_preview(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        """Resolve old_content matches WITHOUT editing, for target='search'. Reports the count and
        each match's location + a short snippet, so the model can check before committing."""
        if kwargs.get("start_anchor") is not None or kwargs.get("end_anchor") is not None:
            rejected = self._reject_unsupported_with_anchors(kwargs)
            assert rejected is not None
            return rejected
        old_content = kwargs.get("old_content")
        if self._effective_target(kwargs.get("target"), old_content) != "search" or old_content is None:
            return self._tool_error("dry_run only applies to target='search' with old_content.", code="INVALID_PARAM")
        # The preview validates and normalizes exactly as the edit does, so a call the edit refuses
        # is refused here, and outline previews use the text the edit writes.
        params = self._parse_edit_params(ctx, kwargs)
        if isinstance(params, dict):
            return params
        # before/after insert beside the match and leave its outline URL alone;
        # empty replacements delete the match without painting a put-back URL.
        rewrites_outline = params.position == "replace" and params.content.strip() != ""
        occurrence = params.occurrence

        try:
            ranges, mode = search_find.find_edit_ranges(
                ctx.doc, params.pattern, params.regex, params.case_sensitive,
                limit=search_options.MAX_SEARCH_REPLACEMENTS,
                lead=params.soft_hyphen_lead, trail=params.soft_hyphen_trail, all_matches=params.all_matches,
            )
        except Exception as e:
            reraise_if_disposed(e)
            log.exception("apply_content dry_run search failed")
            return self._tool_error("dry_run search failed: %s" % e, code="SEARCH_FAILED")
        deletions = TrackedDeletions(ctx.doc)
        edit_idx = _edited_match_index(params, ranges, deletions)
        labeler = match_location.LocationLabeler(ctx.doc)
        recorded = edit_is_recorded(ctx.doc)
        replacing_preview = params.position == "replace"
        refuse_unrecorded = replacing_preview and not recorded
        expected_block_count = _all_matches_block_count(params, unrecorded_replace=refuse_unrecorded)
        replaceable: list[dict[str, Any]] = []

        def _match_snippet(found: Any) -> tuple[str, str]:
            loc = uno_read(lambda: labeler.describe(found), "body")
            text = uno_read(lambda: (deletions.text_of(found) or "")[:160], "")
            return loc, text

        def _edit_refusals(found_ranges: list[Any]) -> list[str | None]:
            """Per range, the error code the edit refuses it with, or None.

            The first refusal wins, in the order the edit checks them: pending deletions and other
            authors' insertions (Track Changes off), protection, an HTML literal match whose content
            edits the text inside a field span, then objects an unrecorded HTML replace would destroy,
            or, while recording, a footnote or endnote under HTML content that carries its read note
            link markup. Another author's pending Format change (any replace) comes last.
            """
            codes: list[str | None] = (
                replace_refusals.unrecorded_replace_refusals(ctx.doc, deletions, found_ranges)
                if refuse_unrecorded
                else [None] * len(found_ranges)
            )
            for idx, found in enumerate(found_ranges):
                if codes[idx] is None and (
                    lock := _search_match_lock(
                        ctx.doc,
                        found,
                        params,
                        recorded=recorded,
                        expected_block_count=expected_block_count,
                        deletions=deletions,
                    )
                ) is not None:
                    codes[idx] = lock.code
            if replacing_preview:
                kept_fmt, _refusal, _own = replace_refusals.format_change_check(
                    ctx.doc, found_ranges, skip_crossing=True
                )
                kept_ids = {id(r) for r in kept_fmt}
                codes = [
                    code if code is not None or id(r) in kept_ids else "MATCH_CROSSES_FORMAT_CHANGE"
                    for r, code in zip(found_ranges, codes)
                ]
            return codes

        # occurrence is the index into the same body, table, and frame ranges the
        # edit path uses. Shape and comment previews sit in not_replaceable, so a
        # position in that list is not an occurrence.
        shown = ranges[: search_options.DEFAULT_SEARCH_RESULTS]
        row_codes = _edit_refusals(shown)
        for idx, found in enumerate(shown):
            loc, text = _match_snippet(found)
            row: dict[str, Any] = {"occurrence": idx, "location": loc, "text": text}
            if row_codes[idx] is not None:
                row["edit_refused"] = row_codes[idx]
            if rewrites_outline:
                # The override is one destination for the match execute would edit.
                # Other rows show automatic substitution only.
                row_override = params.override if idx == edit_idx else None
                row.update(self._outline_match_fields(found, params.plain, row_override))
            replaceable.append(row)
        shape_comment_warning = shape_text_search.shape_sweep_skip_reason(params.pattern, params.regex)
        if shape_comment_warning is not None:
            shape_hits = []
            comment_hits = []
        else:
            shape_hits = shape_text_search.sweep_draw_shape_preview_matches(
                ctx.doc, params.pattern, params.regex, mode.case_sensitive, limit=search_options.MAX_SEARCH_HITS
            )
            comment_hits = shape_text_search.sweep_comment_preview_matches(
                ctx.doc, params.pattern, params.regex, mode.case_sensitive, limit=search_options.MAX_SEARCH_HITS
            )
        not_replaceable: list[dict[str, Any]] = []
        for item in shape_hits + comment_hits:
            if len(replaceable) + len(not_replaceable) >= search_options.DEFAULT_SEARCH_RESULTS:
                break
            not_replaceable.append({"location": item["location"], "text": item["text"][:160]})
        total = len(ranges) + len(shape_hits) + len(comment_hits)
        if occurrence is not None and ranges and occurrence >= len(ranges):
            oor = self._occurrence_oor(
                occurrence, len(ranges),
                replaceable_count=len(ranges),
                replaceable=replaceable,
                not_replaceable=not_replaceable,
            )
            oor.update(mode.result_fields())
            return oor
        if occurrence is not None and not ranges:
            shape_matches = self._editable_shape_matches(ctx.doc, params)
            shape_match_count = sum(count for _shape, count in shape_matches)
            if shape_match_count and occurrence >= shape_match_count:
                oor = self._occurrence_oor(
                    occurrence, shape_match_count,
                    replaceable_count=0,
                    replaceable=replaceable,
                    not_replaceable=not_replaceable,
                )
                oor.update(mode.result_fields())
                return oor
        result: dict[str, object] = {
            "status": "ok",
            "dry_run": True,
            "count": total,
            "replaceable_count": len(ranges),
            "replaceable": replaceable,
            "not_replaceable": not_replaceable,
            "edit_reach_note": (
                "count includes body, table, frame, shapes, and comments. replaceable is the edit-path preview. "
                "replaceable_count is the full index space and can exceed the preview. not_replaceable is the "
                "shape and comment preview. search uses the same split. Only floating shapes are "
                "replaceable in review-off mode, or editable via the shapes toolset."
            ),
        }
        result.update(mode.result_fields())
        if shape_comment_warning is not None:
            result["warning"] = shape_comment_warning
        if not ranges:
            res = search_miss.build_search_not_found_response(
                ctx.doc,
                params.pattern,
                case_sensitive=mode.case_sensitive,
                use_regex=params.regex,
                lenient=not params.regex and params.case_sensitive is None,
                refuse_oversized=True,
            )
            result.update({k: res[k] for k in ("message", "closest_match", "diff_at") if k in res})
        result["normalized_old_content"] = params.search_string
        if params.old_is_block and occurrence is None and ranges:
            result["selected_occurrence"] = edit_idx
        if occurrence is not None and ranges:
            selected = ranges[occurrence]
            selected_location, selected_text = _match_snippet(selected)
            result["selected_occurrence"] = occurrence
            selected_match: dict[str, Any] = {
                "location": selected_location,
                "text": selected_text,
            }
            code = row_codes[occurrence] if occurrence < len(shown) else _edit_refusals([selected])[0]
            if code is not None:
                selected_match["edit_refused"] = code
            if rewrites_outline:
                selected_match.update(self._outline_match_fields(selected, params.plain, params.override))
            result["selected_match"] = selected_match
        return result

    def _resolve_heading_links(
        self, doc: Any, params: EditParams
    ) -> tuple[EditParams, list[Diagnostic]]:
        """Resolve bare heading links in written HTML against document headings."""
        if not has_bare_fragment_links(params.content):
            return params, []

        doc_headings: list[str] = (
            []
            if params.target == "full_document"
            else [text for _level, text in document_headings(doc)]
        )

        def is_bookmark(name: str) -> bool:
            return bool(uno_read(lambda: doc.getBookmarks().hasByName(name), False))

        new_content, diags = resolve_heading_links(
            params.content,
            doc_headings,
            is_bookmark=is_bookmark,
        )
        return replace(params, content=new_content), diags

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        result = self._execute(ctx, **kwargs)
        if self._effective_target(kwargs.get("target"), kwargs.get("old_content"), kwargs.get("start_anchor"), kwargs.get("end_anchor")) == "search":
            result.setdefault("matched_case_sensitive", search_options.resolve_case_sensitive(kwargs.get("case_sensitive")))
        if kwargs.get("target") == "search" and "normalized_old_content" not in result:
            result["normalized_old_content"] = search_normalize.prepare_old_content(kwargs.get("old_content"))
        return result

    def _execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        on_main = main.is_current()

        if kwargs.get("dry_run"):
            # The preview reads ranges and text through UNO, so a worker-thread call
            # (tool-sync-apply_content) marshals it like the edit path does.
            # The preview's outline helpers raise like the edit path; this is the one
            # place the dry-run turns them into the payload.
            try:
                return _run_on_main_thread(lambda: self._dry_run_preview(ctx, **kwargs))
            except ToolExecutionError as e:
                return self._tool_error(str(e), code=e.code)
        wait_seconds = self._review_wait_seconds()

        def _do_edit() -> tuple[dict[str, Any], Any, bool]:
            with track_tool_undo(ctx.doc):
                return _do_edit_body()

        def _do_edit_body() -> tuple[dict[str, Any], Any, bool]:
            parsed = self._parse_edit_params(ctx, kwargs)
            if isinstance(parsed, dict):
                return parsed, None, False
            parsed, diags = self._resolve_heading_links(ctx.doc, parsed)
            # Only left_tracked_changes and accepted_paragraph_formats read the inert-session snapshot.
            session = EditReviewSession(
                ctx.doc, ctx.ctx, enabled=parsed.track_reviewable, track_inert_snapshot=True
            )
            result = self._dispatch_edit(ctx, session, parsed)
            result = append_warnings(result, diags)
            if result.get("status") == "ok" and session.accepted_paragraph_formats():
                flag_unrejectable_style(result, _PARAGRAPH_FORMAT_ACCEPTED_WARNING)
            pending = result.get("status") == "ok" and session.left_tracked_changes()
            if result.pop(_INSIDE_OWN_INSERTION, False) and not pending:
                result["message"] = (result.get("message") or "").rstrip() + " " + FOLDED_EDIT_NOTE
            return result, session, pending

        if get_agent_edit_review_mode() != "wait" or on_main:
            # No review-wait: review is off, it was toggled off after this call was dispatched
            # to a worker thread, or we ARE the main thread (where blocking would freeze the UI
            # and the user could never click accept/reject). Edit once, don't wait -- but UNO is
            # not thread-safe, so when we're on a worker thread (the toggled-off case) the edit
            # runs on the main thread via marshalling rather than here.
            try:
                result, _session, pending = _run_on_main_thread(_do_edit)
                if pending:
                    flag_tracked(result)
                return result
            except ToolExecutionError as e:
                return self._tool_error(str(e), code=e.code)

        # Review-wait path, on a background (MCP HTTP / chat worker) thread: run the edit
        # on the main thread, then block HERE until the user reviews the tracked changes.
        try:
            # 60s edit budget: matches the synchronous MCP path's processing timeout; the
            # default 30s marshalling timeout would reject large full-document replaces that
            # are fine without review mode.
            result, session, pending = _run_on_main_thread(_do_edit)
        except ToolExecutionError as e:
            return self._tool_error(str(e), code=e.code)
        if session is None or not session.changes or result.get("status") != "ok":
            if pending:
                flag_tracked(result)
            return result

        # In-app chat: surface a sidebar status while we block (MCP has no sidebar -> None, no-op).
        # The callback marshals onto the chat drain queue, so it is safe from this worker thread.
        status_cb = ctx.status_callback
        if callable(status_cb):
            try:
                status_cb("Review the agent's changes in the document — accept or reject the tracked changes.")
            except Exception:
                log.debug("apply_content: status_callback failed", exc_info=True)

        # Stop comes from ctx.send_cancellation; ToolContext has no stop_checker. MCP has no scope (None).
        # still_reviewing: review mode toggled off aborts the wait; that is not a user Stop.
        scope = ctx.send_cancellation

        review = session.wait_for_review(
            timeout=wait_seconds,
            uno_runner=main.call,
            cancel=scope,
            still_reviewing=lambda: get_agent_edit_review_mode() == "wait",
        )
        result = dict(result)
        result["review"] = review
        if review.get("changes_protected"):
            result["message"] = (result.get("message") or "") + (
                " The document's tracked changes are password-protected (Edit > Track Changes >"
                " Protect), so the user must remove that protection before they can accept or"
                " reject these changes."
            )
        elif not review.get("complete"):
            result["message"] = (result.get("message") or "") + (
                " The user has not finished reviewing these tracked changes; ask them to"
                " accept or reject the changes in the document, then continue."
            )
        return result

    def _reject_unsupported_with_anchors(self, kwargs: Any) -> dict[str, Any] | None:
        """Reject parameters that are incompatible with start_anchor/end_anchor range replacement."""
        if kwargs.get("regex"):
            return self._tool_error("regex does not apply to start_anchor and end_anchor.", code="INVALID_PARAM")
        if kwargs.get("all_matches"):
            return self._tool_error("all_matches cannot be combined with start_anchor and end_anchor.", code="INVALID_PARAM")
        if kwargs.get("dry_run"):
            return self._tool_error("dry_run does not apply to start_anchor and end_anchor.", code="INVALID_PARAM")
        if kwargs.get("position") in ("before", "after"):
            return self._tool_error("position='before'/'after' does not apply to an anchor range.", code="INVALID_PARAM")
        if kwargs.get("hyperlink_url") is not None:
            return self._tool_error("hyperlink_url does not apply to start_anchor and end_anchor.", code="INVALID_PARAM")
        return None

    def _parse_anchor_params(
        self, kwargs: Any, start_anchor: Any, end_anchor: Any
    ) -> AnchorSpec | dict[str, Any]:
        """Validate and normalize start_anchor and end_anchor; returns AnchorSpec or error dict."""
        unsupported = self._reject_unsupported_with_anchors(kwargs)
        if unsupported is not None:
            return unsupported

        if start_anchor is None or end_anchor is None:
            return self._tool_error("start_anchor and end_anchor are both required.", code="INVALID_PARAM")
        norm_start = search_normalize.normalize_search_string_for_find(html_import.plain_text_if_markup(start_anchor))
        if not norm_start:
            return self._tool_error("start_anchor is empty after normalization.", code="INVALID_PARAM")
        norm_end = search_normalize.normalize_search_string_for_find(html_import.plain_text_if_markup(end_anchor))
        if not norm_end:
            return self._tool_error("end_anchor is empty after normalization.", code="INVALID_PARAM")
        cs = search_options.explicit_case_sensitive(kwargs.get("case_sensitive"))
        return AnchorSpec(start=norm_start, end=norm_end, case_sensitive=cs)

    def _parse_edit_params(self, ctx: ToolContext, kwargs: Any) -> EditParams | dict[str, Any]:
        content = kwargs.get("content", "")
        old_content = kwargs.get("old_content")
        start_anchor = kwargs.get("start_anchor")
        end_anchor = kwargs.get("end_anchor")
        has_anchors = start_anchor is not None or end_anchor is not None

        if old_content is not None and has_anchors:
            return self._tool_error("Pass old_content or start_anchor and end_anchor, not both.", code="INVALID_PARAM")

        target = self._effective_target(kwargs.get("target"), old_content, start_anchor, end_anchor)
        if not target:
            return self._tool_error(
                "Provide a target ('beginning', 'end', 'selection', 'full_document', 'search') "
                "or old_content for find-and-replace.",
                code="INVALID_PARAM")

        if target != "search" and has_anchors:
            return self._tool_error("start_anchor and end_anchor require target='search'.", code="INVALID_PARAM")

        if target == "search" and old_content is None and not has_anchors:
            return self._tool_error("target='search' requires old_content or start_anchor and end_anchor.", code="INVALID_PARAM")

        anchor: AnchorSpec | None = None
        if has_anchors:
            anchor_res = self._parse_anchor_params(kwargs, start_anchor, end_anchor)
            if isinstance(anchor_res, dict):
                return anchor_res
            anchor = anchor_res

        occurrence, occurrence_error = self._parse_occurrence(kwargs, target)
        if occurrence_error:
            return self._tool_error(occurrence_error, code="INVALID_PARAM")

        # position is a search-only refinement; validate it up front (silently ignoring it on an
        # insert target would teach the model a parameter that "works" by accident).
        position = kwargs.get("position") or "replace"
        if position != "replace" and target != "search":
            return self._tool_error(
                "position='before'/'after' requires target='search' "
                "(it inserts next to an old_content match).",
                code="INVALID_PARAM")
        if position != "replace" and kwargs.get("all_matches", False):
            return self._tool_error(
                "position='before'/'after' inserts at a single match; drop all_matches "
                "or use position='replace'.",
                code="INVALID_PARAM")

        # When the text being replaced is itself a JSON string list ('["a"]'), a list in content is
        # document text. A placeholder such as '[TBD]' is not one, and in a regex brackets are syntax.
        keep_literal = (
            not kwargs.get("regex")
            and html_import_prep.parse_plain_string_list(str(old_content or "")) is not None
        )
        content, content_err = self._content_text(content, keep_plain_list_literal=keep_literal)
        if content_err:
            return self._tool_error(content_err, code="INVALID_PARAM")

        if target in ("beginning", "end", "selection") and content.strip() == "":
            return self._tool_error("content is empty; nothing was inserted.", code="INVALID_PARAM")

        if target == "search" and position == "replace" and old_content and not kwargs.get("regex"):
            content = html_import_styles.protect_existing_escapes(content, str(old_content))

        needs_import = html_import.content_needs_html_import(content)
        # Refuse HTML from the legacy StarWriter fallback (FALLBACKS-01/-02, D8): import does not map
        # its shapes (<sdfield>, sdfootnoteanc, -western classes, untokenized <p>) back, so writing it
        # restyles paragraphs, splits named lists, and duplicates notes and pictures.
        if needs_import and html_export.is_legacy_fallback_html(content):
            return self._tool_error(
                "content came from the legacy HTML fallback export and cannot be written back; "
                "use plain text with target='search', or read a smaller part with scope='range'.",
                code="INVALID_PARAM",
            )

        # Plain anchor text with newlines is imported as new paragraphs so existing character-level
        # styles and headings across the span do not bleed into the new text. Single-line plain
        # anchor text remains unwrapped so mid-paragraph edits stay on the inline path without splitting
        # the host paragraph. Entities are left intact here because the HTML parser decodes them during import.
        if needs_import:
            content = html_import_prep.strip_export_heading_numbers(content)
        use_preserve = (not needs_import) and anchor is None
        decoded = ""

        if not needs_import:
            content = html_import_styles.expand_escapes(content)
            if anchor is not None and not html_fragment_contains_mixed_math(content):
                if "\n" in content:
                    lines = [line for line in content.split("\n") if line.strip()]
                    content = "\n".join("<p>%s</p>" % line for line in lines)
            elif use_preserve:
                # Decode complete references once for plain text: literal search-replace
                # writes via setString (no HTML parser), while other targets go through
                # html_import where < > & " ' must stay escaped so they are not parsed as markup.
                decoded = html_import_styles.decode_complete_character_references(content)
                if target == "search" and position == "replace":
                    content = decoded
                else:
                    content = html_import_styles.normalize_character_references(content)

        # Opt-in review mode: when doc.agent_edit_review_mode is record/wait, EditReviewSession turns on
        # recording under WriterAgent's author and tags each logical change so its outcome can be
        # reported. When off, the session is inert (does not enable recording or switch the author),
        # while still noting redlines from the user's own recording so the result reports them.
        # review_recording_enabled tolerates the flag not being registered yet (returns False).
        track_reviewable = review_recording_enabled()

        old_raw = ""
        search_string = ""
        pattern = ""
        regex = False
        cs = anchor.case_sensitive if anchor is not None else None
        old_text: str | None = None
        override: str | None = None
        soft_hyphen_lead = soft_hyphen_trail = 0

        if target == "search" and not has_anchors:
            assert old_content is not None
            old_raw = str(old_content)
            search_string = search_normalize.prepare_old_content(old_content)
            if not search_string:
                # old_content was only whitespace or markup: a parameter error, not a search no-op,
                # so there is no replaced_count to report.
                return self._tool_error("old_content is empty after normalization.", code="INVALID_PARAM")

        plain = decoded if use_preserve else self._replacement_plain(content)
        has_table = not use_preserve and bool(re.search(r"<table\b", content, re.IGNORECASE))
        all_matches = bool(kwargs.get("all_matches", False))

        if target == "search" and not has_anchors:
            regex, cs, pattern, rex_err = _search_options(ctx, kwargs, old_raw, search_string)
            if rex_err:
                return self._invalid_regex(rex_err)
            if not regex:
                plain_old = search_normalize.plain_old_content_for_diff(old_content)
                soft_hyphen_lead = len(plain_old) - len(plain_old.lstrip(search_normalize.SOFT_HYPHEN))
                soft_hyphen_trail = len(plain_old) - len(plain_old.rstrip(search_normalize.SOFT_HYPHEN))
                if use_preserve:
                    old_text = plain_old

            override, override_error = self._parse_hyperlink_url(kwargs)
            if override_error:
                return self._tool_error(override_error, code="INVALID_PARAM")
            override_err = self._override_not_replace(override, position)
            if override_err:
                return self._tool_error(override_err, code="INVALID_PARAM")

        return EditParams(
            content=content,
            plain=plain,
            use_preserve=use_preserve,
            has_markup=needs_import,
            has_table=has_table,
            target=target,
            position=position,
            occurrence=occurrence,
            all_matches=all_matches,
            track_reviewable=track_reviewable,
            search_string=search_string,
            pattern=pattern,
            regex=regex,
            case_sensitive=cs,
            old_text=old_text,
            soft_hyphen_lead=soft_hyphen_lead,
            soft_hyphen_trail=soft_hyphen_trail,
            override=override,
            anchor=anchor,
            old_is_block=target == "search" and not regex and html_import_styles.content_has_block_markup(old_raw),
            old_html=old_raw if target == "search" and not regex else "",
        )

    def _dispatch_edit(
        self, ctx: ToolContext, session: EditReviewSession, params: EditParams,
    ) -> dict[str, Any]:
        if params.target == "full_document":
            return _edit_full_document(ctx, session, params)
        if params.target in ("end", "beginning"):
            return _edit_insert_at(ctx, session, params)
        if params.target == "selection":
            return _edit_selection(ctx, session, params)
        res = self._edit_search(ctx, session, params)
        res["normalized_old_content"] = params.search_string
        return res

    def _edit_replace_all(
        self,
        ctx: ToolContext,
        session: EditReviewSession,
        params: EditParams,
        ranges: list[Any],
        *,
        max_limit_hit: bool,  # computed before skipping crossing matches so the cap note reflects all found hits
    ) -> dict[str, Any]:
        doc = ctx.doc
        # replaced_count is the machine-readable replacement count: 0 with status "error" on a
        # search miss, 0 with status "ok" when visible text already matches, and N>0 with "ok" when
        # edits landed. No matched_count/warning/partial-replace: if a replace raises mid-all_matches
        # the existing abort behavior stands.
        # Decide before any replace. An empty replacement that is the last text
        # in a table deletes the table instead of leaving an empty shell; those
        # matches are not also cleared as text (that would add a second redline).
        doomed = writer_tables_emptied_by_matches(ranges, params.content)
        doomed_names = {name for _table, name in doomed}
        if doomed_names:
            anchor_range = next((item for item in ranges if table_and_name(item)[1] not in doomed_names), None)
            anchor = collapsed_anchor(anchor_range) if anchor_range is not None else None
        else:
            anchor = collapsed_anchor(ranges[0])
        _refuse_edits_over_pending_insertions(
            ctx, params, [item for item in ranges if table_and_name(item)[1] not in doomed_names]
        )
        count = 0
        report = write_report.WriteReport(
            formatting=(
                write_report.FORMATTING_UNCHANGED
                if params.use_preserve
                else write_report.FORMATTING_KEPT
            )
        )
        link_reports: list[dict[str, Any]] = []
        tracked_delete = False
        headings = headings_if_touched(doc, ranges)

        def mutate() -> None:
            nonlocal count, tracked_delete
            with session:
                grow_block = params.grows_block_over_edge_space
                value_cells: list[tuple[Any, CellValueBackup]] = []
                with TableFormulaRefresh(doc) as refresh:
                    for found in _replace_all_order(doc, ranges):
                        if doomed_names and table_and_name(found)[1] in doomed_names:
                            continue
                        if grow_block:
                            found = grow_to_paragraph_over_edge_space(found, spaces=params.anchor is None)
                        # batch=True: this loop already holds the undo context, so the
                        # outline URL write stays in the same Ctrl+Z as the text.
                        reports = self._replace_found(
                            session, doc, found, use_preserve=params.use_preserve,
                            content=params.content, ctx=ctx,
                            track_reviewable=params.track_reviewable, override=params.override, batch=True,
                            plain=params.plain, report=report, old_text=params.old_text,
                            old_html=params.old_html,
                            has_table=params.has_table, value_cells=value_cells,
                            refresh=refresh)
                        link_reports.extend(reports)
                        count += 1
                    # Rewrite once per cell after the loop: a whole-cell write would collapse
                    # the remaining match ranges in that cell.
                    for cell, backup in value_cells:
                        _rewrite_value_cell(
                            session,
                            doc,
                            ctx.ctx,
                            cell,
                            backup,
                            report,
                            original=backup.before_text,
                            plain=params.plain,
                        )
                if doomed:
                    tracked_delete = record_table_deletions(session, doc, ctx, doomed)
                # The same content goes into every match, so a match cannot reorder headings without repeating their titles.
                report.links_retargeted, report.stale_links = retarget_renamed_links(
                    session, doc, headings, edits=len(ranges),
                )

        try:
            outcome = commit_or_rollback(
                doc,
                next_agent_edit_undo_title(),
                mutate,
                what="all_matches",
                session=session,
            )
        except ToolExecutionError as exc:
            if exc.code != "UNDO_UNAVAILABLE":
                raise
            return format_error_payload(exc)
        if outcome.rollback_failure is not None:
            payload = format_error_payload(outcome.rollback_failure)
            payload.update(replaced_count=count, partial_failure=True, attempted=count)
            return payload
        if outcome.mutate_error is not None:
            e = outcome.mutate_error
            log.error("apply_content all_matches failed mid-batch", exc_info=e)
            payload_err: dict[str, Any]
            if isinstance(e, ToolExecutionError):
                payload_err = format_error_payload(e)
            else:
                payload_err = {"status": "error", "code": "TOOL_EXECUTION_ERROR"}
            if outcome.deferred:
                payload_err["message"] = "all_matches aborted after %d replacement(s) (%s)." % (count, e)
            else:
                payload_err["message"] = "all_matches aborted after %d replacement(s); document rolled back (%s)." % (count, e)
            payload_err["replaced_count"] = 0
            payload_err["partial_failure"] = True
            payload_err["attempted"] = count
            return payload_err
        if outcome.leak_failure is not None:
            payload = format_error_payload(outcome.leak_failure)
            payload.update(replaced_count=count, attempted=count)
            return payload

        if doomed and count == 0:
            resp = table_deletion_result([name for _table, name in doomed], tracked_delete)
        else:
            resp = build_search_replace_response(count, use_preserve=params.use_preserve, report=report)
            if max_limit_hit:
                resp["message"] += f" Note: Replacement stopped at the safety limit of {search_options.MAX_SEARCH_REPLACEMENTS} to avoid excessive document changes. The document is not fully updated."
            if count > 1 and resp["replaced_count"] > 0:
                resp["message"] += " edited_context shows the first occurrence's neighborhood."
            if doomed:
                deletion = table_deletion_result([name for _table, name in doomed], tracked_delete)
                resp["table_deleted"] = deletion["table_deleted"]
                resp["message"] = resp["message"].rstrip() + " " + deletion["message"]
        write_report.attach_write_report(
            resp, report, total_matches=count,
            suggest_style_fix=functools.partial(_partial_match_style_suggestion, doc, params))
        resp.update(hyperlink_fields(link_reports))
        return attach_edited_context(resp, doc, anchor)

    def _anchor_miss(
        self, doc: Any, anchor: AnchorSpec, miss_kind: search_miss.AnchorMissKind
    ) -> dict[str, Any]:
        # Anchors spanning text across document structure cannot be applied as shape-text
        # replacements, so matches found in drawing shapes are only reported to the user
        # without mutating shape text. Review-mode wording is omitted because shapes are
        # never edited on the anchor path.
        if miss_kind in ("start", "end"):
            anchor_text = anchor.start if miss_kind == "start" else anchor.end
            subject = "start_anchor" if miss_kind == "start" else "end_anchor"
            cs = search_options.resolve_case_sensitive(anchor.case_sensitive)
            shape_name = shape_text_search.drawing_shape_containing(doc, anchor_text, case_sensitive=cs)
            if shape_name:
                return search_miss.shape_only_search_response(subject, shape_name)
        return {
            "status": "error",
            "code": _ANCHOR_MISS_CODES[miss_kind],
            "message": search_miss.anchor_miss_message(
                miss_kind, tracked_deletions=document_has_tracked_deletions(doc)
            ),
            "replaced_count": 0,
        }

    def _edit_search(
        self, ctx: ToolContext, session: EditReviewSession, params: EditParams,
    ) -> dict[str, Any]:
        doc = ctx.doc
        recorded = edit_is_recorded(doc)
        if params.anchor is not None:
            try:
                found, miss_kind, mode = search_find.find_anchor_span(
                    doc,
                    params.anchor.start,
                    params.anchor.end,
                    occurrence=0 if params.occurrence is None else params.occurrence,
                    case_sensitive=params.anchor.case_sensitive,
                )
            except search_find.OccurrenceOutOfRange as e:
                res = self._tool_error(str(e), code="OCCURRENCE_OUT_OF_RANGE")
                res.update(e.mode.result_fields())
                return res
            except IndexError as e:
                return self._tool_error(str(e), code="OCCURRENCE_OUT_OF_RANGE")
            if found is None:
                assert miss_kind is not None
                res = self._anchor_miss(doc, params.anchor, miss_kind)
            elif range_contains_table(found):
                res = self._tool_error(
                    "The range from start_anchor through end_anchor contains a table; delete the table first with table_delete.",
                    code="TABLE_IN_ANCHOR_RANGE",
                )
            elif not recorded and (
                code := replace_refusals.unrecorded_replace_refusals(doc, TrackedDeletions(doc), [found])[0]
            ) is not None:
                res = make_tool_error(replace_refusals.UNRECORDED_REFUSAL_MESSAGES[code], code=code)
            elif (
                lock := edit_lock(
                    doc,
                    found,
                    replacing=True,
                    check_enclosed_formatted_sections=not recorded,
                )
            ) is not None:
                res = lock.error()
            elif not recorded and (
                obj_lock := edit_locks.range_replace_lock(
                    doc,
                    [found],
                    content=params.content,
                    code="OBJECT_IN_ANCHOR_RANGE",
                    check_sections=False,
                    delete_notes=params.has_markup,
                )
            ) is not None:
                res = obj_lock.error()
            elif recorded and (
                rec_lock := edit_locks.recorded_replace_lock(
                    doc,
                    [found],
                    code="OBJECT_IN_ANCHOR_RANGE",
                    content=params.content,
                    delete_notes=params.has_markup,
                    check_frames=True,
                )
            ) is not None:
                res = rec_lock.error()
            else:
                _kept, format_refusal, own_format = replace_refusals.format_change_check(doc, [found])
                if format_refusal is not None:
                    res = format_refusal
                else:
                    inside_own = _inside_own_insertion(doc, [found], params.track_reviewable)
                    res = self._edit_replace_one(ctx, session, params, found)
                    _flag_replace_result(res, own_format, inside_own)
            res.update(mode.result_fields())
            return res

        many = params.all_matches or params.occurrence is not None or params.old_is_block
        ranges, mode = search_find.find_edit_ranges(
            doc,
            params.pattern,
            params.regex,
            params.case_sensitive,
            limit=search_options.MAX_SEARCH_REPLACEMENTS if many else 1,
            lead=params.soft_hyphen_lead,
            trail=params.soft_hyphen_trail,
            all_matches=params.all_matches,
        )
        if mode.decoded_entities and params.old_text:
            params = replace(
                params,
                old_text=html_import_styles.decode_complete_character_references(params.old_text),
            )
        replacing = params.position == "replace"
        deletions = TrackedDeletions(doc)
        first = _edited_match_index(params, ranges, deletions)
        picked = ranges if params.all_matches else ranges[first : first + 1]
        # A match that crosses a deletion, overlaps another author's pending insertion (when
        # unrecorded), sits in protected or linked content, or, while recording, holds a footnote
        # or endnote under HTML content that carries its read note link markup is not edited.
        # all_matches skips it and edits the rest; a single match is refused with its reason.
        # Crossing matches are refused only when the edit is not recorded, whether found literally or
        # by regex (a regex runs over raw text, so a pattern such as ``.*`` can take in struck text);
        # inserting beside a match leaves it untouched.
        refusals = (
            replace_refusals.unrecorded_replace_refusals(doc, deletions, picked)
            if replacing and not recorded
            else [None] * len(picked)
        )
        all_matches_block_count = _all_matches_block_count(
            params, unrecorded_replace=replacing and not recorded
        )
        uncrossed: list[Any] = []
        refused: list[str] = []
        locks: list[edit_locks.EditLock] = []
        for r, code in zip(picked, refusals):
            if code is not None:
                refused.append(code)
            elif (
                lock := _search_match_lock(
                    doc,
                    r,
                    params,
                    recorded=recorded,
                    expected_block_count=all_matches_block_count,
                    deletions=deletions,
                )
            ) is not None:
                locks.append(lock)
            else:
                uncrossed.append(r)
        crossing = refused.count("MATCH_CROSSES_DELETION")
        inserted = refused.count("MATCH_IN_PENDING_INSERTION")
        # A match over another author's pending formatting change is skipped the same way (all_matches)
        # or refused (a single match), whether or not Track Changes is recording.
        if replacing:
            editable, format_refusal, own_format = replace_refusals.format_change_check(
                doc, uncrossed, skip_crossing=params.all_matches
            )
        else:
            editable, format_refusal, own_format = uncrossed, None, False
        inside_own = _inside_own_insertion(doc, editable, params.track_reviewable and replacing)
        # Empty ranges fall through to the existing miss / drawing-shape path (models often send occurrence=0).
        if picked and not uncrossed and locks:
            res = make_tool_error(locks[0].message, code=locks[0].code, top_level={"replaced_count": 0})
        elif picked and not uncrossed:
            code = refused[0]
            res = make_tool_error(
                replace_refusals.UNRECORDED_REFUSAL_MESSAGES[code],
                code=code,
                top_level={"replaced_count": 0},
            )
        elif format_refusal is not None:
            res = format_refusal
        elif not ranges:
            res = self._finish_search_miss(doc, params)
        elif params.all_matches:
            res = self._edit_replace_all(
                ctx,
                session,
                params,
                editable,
                max_limit_hit=len(ranges) >= search_options.MAX_SEARCH_REPLACEMENTS,
            )
            if res.get("status") == "ok":
                replace_refusals.append_skipped_crossing_note(res, crossing)
            if res.get("status") == "ok" and inserted:
                res["message"] = (
                    res["message"].rstrip()
                    + f" {inserted} more match(es) are part of another author's pending tracked insertion and were not changed."
                )
            edit_locks.append_locked_matches_note(res, locks)
            if res.get("status") == "ok" and len(editable) < len(uncrossed):
                skipped = len(uncrossed) - len(editable)
                res["message"] = (
                    res["message"].rstrip()
                    + f" {skipped} more match(es) carry another author's pending tracked formatting change"
                    " and were not changed."
                )
        elif params.occurrence is not None and params.occurrence >= len(ranges):
            res = self._occurrence_oor(params.occurrence, len(ranges))
        else:
            found = ranges[first]
            if params.position in ("before", "after"):
                res = self._edit_insert_next_to_match(ctx, session, params, found)
            else:
                res = self._edit_replace_one(ctx, session, params, found)
        _flag_replace_result(res, own_format, inside_own)
        res.update(mode.result_fields())
        return res

    def _edit_insert_next_to_match(
        self, ctx: ToolContext, session: EditReviewSession, params: EditParams, found: Any,
    ) -> dict[str, Any]:
        doc = ctx.doc
        plain = params.plain
        use_preserve = params.use_preserve
        # Plain content was normalized in _parse_edit_params. Markup is normalized here, before the
        # math guard and the block test, because the inserts below do not decode HTML5-only names.
        content = (
            params.content if use_preserve
            else html_import_styles.normalize_character_references(params.content)
        )
        has_table = params.has_table
        occurrence = params.occurrence
        position = params.position
        # INSERT beside the match collapses a cursor at the match edge and runs HTML import
        # there so review mode records only new text, not a tracked delete+reinsert of the
        # unchanged clause.
        #
        # One guarded gap remains: the HTML import path is not cell-safe (same nested-XText
        # hazard the replace path detects), so a match in a table cell is refused below.
        # TextTable is None outside a cell. A throw is a closed document;
        # do not treat it as "not a cell" and run the cell-unsafe import.
        in_cell = found.getText().createTextCursorByRange(
            found.getStart()).getPropertyValue("TextTable") is not None
        if in_cell:
            return self._tool_error(
                "position='before'/'after' next to a match inside a table cell is not "
                "supported yet; use position='replace' with plain text, or rewrite the "
                "cell content.",
                code="INVALID_PARAM")
        # Inline content goes in at the exact match edge without a <p>.
        # Block content (<p>, headings, tables) imported mid-paragraph
        # splits the host paragraph, and LibreOffice merges the first
        # imported block into the text before the cursor: anchoring on
        # the end of "4. CABIMENTO ... EM DOBRO" leaves "4. CABIMENTO
        # NOVA SECAO A" / "NOVA SECAO B" / "EM DOBRO", and even
        # position='after' on the last words of a paragraph glues the
        # new paragraph onto it. Plain text wrapped in <p> first splits
        # the paragraph too. Block content goes between paragraphs --
        # before the anchor's paragraph, or into a fresh paragraph
        # opened right after it. A line break is a paragraph too: plain
        # "Novo A\n\nNovo B" on the inline path goes in as manual line
        # breaks glued onto the matched paragraph.
        if use_preserve:
            is_block = "\n" in content
        else:
            is_block = html_import_styles.content_is_block(content)
        text_obj = found.getText()
        if is_block:
            insert_cursor, snapped = paragraph_boundary_cursor(text_obj, found, position)
        else:
            edge = found.getStart() if position == "before" else found.getEnd()
            insert_cursor, snapped = text_obj.createTextCursorByRange(edge), False

        report = write_report.WriteReport()

        def _insert_next_to_match() -> None:
            if not is_block:
                report.extend(html_insert.insert_inline_at_cursor(doc, ctx.ctx, insert_cursor, content))
            elif position != "after":
                # A block import at the start of the match's paragraph adds paragraphs before it
                # without merging, the same as target='beginning'.
                rep = html_insert.insert_html_at_cursor(
                    doc, ctx.ctx, insert_cursor, content, exit_list=True
                )
                if has_table:
                    html_import.raise_if_no_table_added(rep.tables_added)
                report.extend(rep)
            else:
                # Importing at a paragraph end merges into it; insert_html_after_paragraph
                # opens a fresh paragraph after it and cleans up the leftover break.
                rep = html_insert.insert_html_after_paragraph(
                    doc, ctx.ctx, text_obj, insert_cursor, content, apply_styles=True
                )
                if has_table:
                    html_import.raise_if_no_table_added(rep.tables_added)
                report.extend(rep)

        anchor = collapsed_anchor(found)
        # The insert lands at the end of a match the user often has selected; Writer
        # stretches the view selection over text inserted at its end, so put it back.
        with KeepViewSelection(uno_read(lambda: doc.getCurrentController(), None)), session:
            session.record_mutation(_insert_next_to_match, proposed_preview=plain)
        where = ("%s the paragraph that contains the match (block content cannot go mid-paragraph "
                 "without splitting it)" % position) if snapped else "%s the old_content match" % position
        insert_resp: dict[str, object] = {
            "status": "ok",
            "message": "Inserted content %s (matched text left untouched)." % where,
            "inserted": True,
            "position": position,
        }
        if snapped:
            insert_resp["snapped_to_paragraph"] = True
        if occurrence is not None:
            insert_resp["occurrence"] = occurrence
        write_report.attach_write_report(insert_resp, report)
        return attach_edited_context(insert_resp, doc, anchor)

    def _edit_replace_one(
        self, ctx: ToolContext, session: EditReviewSession, params: EditParams, found: Any,
    ) -> dict[str, Any]:
        doc = ctx.doc
        if params.grows_block_over_edge_space:
            found = grow_to_paragraph_over_edge_space(found, spaces=params.anchor is None)
        # Anchor BEFORE the mutation: the found range's content is replaced (HTML path even
        # deletes-then-imports). edited_context uses this collapsed start.
        # replace_preserving_format pushes a cursor saved here forward, so the
        # outline URL is located through the paragraph's portions (_select_replacement),
        # not from this anchor. Outline capture happens inside _replace_found, also before that delete.
        anchor = collapsed_anchor(found)
        # An empty replacement that is the last text in a table deletes
        # the table. Clearing only that text and returning success leaves
        # the empty shell: the table's name is a CSS class in the HTML,
        # and the agent edited text instead of calling table_delete. A
        # partial cell clear (other cells still have text, or the match
        # is only part of its cell) falls through to the text replace
        # below. Same delete path as table_delete, inside this edit's
        # review session.
        doomed = writer_tables_emptied_by_matches([found], params.content)
        if doomed:
            tracked_delete = run_in_undo_group(
                doc, session, lambda: record_table_deletions(session, doc, ctx, doomed)
            )
            return table_deletion_result([name for _table, name in doomed], tracked_delete)
        _refuse_edits_over_pending_insertions(ctx, params, [found])
        report = write_report.WriteReport(
            formatting=(
                write_report.FORMATTING_UNCHANGED
                if params.use_preserve
                else write_report.FORMATTING_KEPT
            )
        )
        # A refused import (a table into a cell) is rolled back by Undo, which leaves the view
        # cursor at the match; put the user's selection back, as the insert paths do.
        with KeepViewSelection(uno_read(lambda: doc.getCurrentController(), None)):
            reports = self._replace_found(
                session, doc, found, use_preserve=params.use_preserve,
                content=params.content, ctx=ctx,
                track_reviewable=params.track_reviewable, override=params.override, batch=False,
                plain=params.plain, report=report,
                old_text=params.old_text,
                old_html=params.old_html,
                fix_outline=params.anchor is None,
                break_error_code="OBJECT_IN_ANCHOR_RANGE" if params.anchor is not None else "OBJECT_IN_REPLACE_RANGE",
                has_table=params.has_table)
        if params.anchor is not None:
            resp = build_search_replace_response(
                1,
                use_preserve=params.use_preserve,
                message="Replaced the range from start_anchor through end_anchor.",
                report=report,
            )
        else:
            resp = build_search_replace_response(1, use_preserve=params.use_preserve, report=report)
        if params.occurrence is not None:
            resp["occurrence"] = params.occurrence
        write_report.attach_write_report(
            resp, report, total_matches=1,
            suggest_style_fix=functools.partial(_partial_match_style_suggestion, doc, params))
        resp.update(hyperlink_fields(reports))
        return attach_edited_context(resp, doc, anchor)
