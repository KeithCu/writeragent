# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""What an HTML or plain-text write could not apply (``WriteReport``), how it is turned into
``warnings`` on the tool result (``attach_write_report``), and the shared formatting-outcome
policy for plain-text writers (``FormattingOutcome``, ``apply_formatting_outcome``,
``raise_if_formatting_remapped``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from plugin.framework.errors import Diagnostic, ToolExecutionError, append_warnings

from .hyperlink_fixup import StaleReason

if TYPE_CHECKING:
    from collections.abc import Callable
    from plugin.framework.errors import SuggestedCall


class StyleTokenMiss(NamedTuple):
    """One unresolved ``data-lo-style`` or ``data-lo-list`` token recorded during block style apply."""

    attr: Literal["data-lo-style", "data-lo-list"]
    token: str
    code: Literal["STYLE_NOT_FOUND", "AMBIGUOUS_NAME"]
    # Close names (STYLE_NOT_FOUND) or the styles an ambiguous compact token matches.
    names: tuple[str, ...]


MATH_IMPORT_FAILED = "MATH_IMPORT_FAILED"
# Set as ``error`` on math_objects entries whose placeholder was not found after import,
# so nothing stands for them in the document.
MATH_POSITION_LOST = "formula position lost in the HTML import"

StyleSkipCode = Literal["STYLE_IGNORED_PARTIAL_MATCH"]
FormattingOutcome = Literal["kept", "flattened", "remapped", "reset", "unchanged"]

FORMATTING_KEPT: FormattingOutcome = "kept"  # new text has the old runs' formatting
FORMATTING_FLATTENED: FormattingOutcome = "flattened"  # recorded range struck whole over several runs: one run's look after Accept
FORMATTING_REMAPPED: FormattingOutcome = "remapped"  # untracked whole-range replace over differently formatted runs: run boundaries stay at old offsets
FORMATTING_RESET: FormattingOutcome = "reset"  # SwXCell::setString cleared a number/formula cell to plain text, flattening inline runs
FORMATTING_UNCHANGED: FormattingOutcome = "unchanged"  # visible text already matched; nothing was written
# The whole answer of a replace whose outcome is FORMATTING_UNCHANGED.
NO_CHANGE_MESSAGE: str = "No change needed (visible text is already identical)."
# Shared warnings when a replace could not preserve character run formatting.
FLATTENED_WARNING: str = (
    " It was recorded as one tracked replacement, so the new text has the formatting of one"
    " part of the old text; bold, italic or links on the rest of it are gone after Accept."
)
REMAPPED_WARNING: str = (
    " The replacement rewrote most of a multi-run text with Track Changes off, so character"
    " formatting boundaries stayed at their old positions and may have shifted onto different words."
)
CELL_RESET_WARNING: str = (
    " The cell held a number or formula and was reset to plain text, which flattens inline"
    " character formatting in the cell."
)
_FORMATTING_LOSS_WARNINGS: dict[FormattingOutcome, str] = {
    FORMATTING_FLATTENED: FLATTENED_WARNING,
    FORMATTING_REMAPPED: REMAPPED_WARNING,
    FORMATTING_RESET: CELL_RESET_WARNING,
}


def raise_if_formatting_remapped(
    outcome: FormattingOutcome,
    *,
    subject: str,
    tool_name: str,
    keep_hint: str,
) -> None:
    """Raise ``RICH_CONTENT_NOT_SUPPORTED`` when an untracked whole-range replace remapped runs.

    Call inside the edit's undo group so raising rolls back the write untouched. This is the
    only refusal path for ``FORMATTING_REMAPPED``; every writer that allows a remapped or
    flattened edit reports it through ``apply_formatting_outcome``.
    """
    if outcome == FORMATTING_REMAPPED:
        raise ToolExecutionError(
            f"Cannot rewrite {subject} with {tool_name}: the new text changes most of it, "
            "and parts of it are formatted differently (for example an italic case name), "
            "so with Track Changes off that formatting would land on the wrong words. "
            f"Nothing was changed. {keep_hint} or edit part of it with apply_content "
            "target='search' and old_content.",
            code="RICH_CONTENT_NOT_SUPPORTED",
        )


def apply_formatting_outcome(
    result: dict[str, Any],
    outcome: FormattingOutcome,
    *,
    claim_preserved: bool = False,
) -> dict[str, Any]:
    """Single owner of FormattingOutcome reporting across plain-text writers.

    - ``flattened``, ``remapped``, ``reset``: appends the matching warning to
      ``result["message"]`` when present, otherwise via ``append_warnings``.
    - ``kept``: appends ``" (formatting preserved)"`` to ``result["message"]`` when
      *claim_preserved* is True.
    """
    if result.get("status") != "ok":
        return result
    warning = _FORMATTING_LOSS_WARNINGS.get(outcome)
    if warning is not None:
        if "message" in result:
            result["message"] = result["message"] + warning
        else:
            append_warnings(result, [warning.strip()])
    elif outcome == FORMATTING_KEPT and claim_preserved and "message" in result:
        result["message"] = result["message"] + " (formatting preserved)"
    return result


@dataclass
class WriteReport:
    """What one HTML write could not apply, reported on the tool result as ``warnings``.

    Every write function in ``html_import`` returns one. ``unapplied_para`` holds the
    data-lo-para property names that were not applied. ``style_skips`` holds one code per
    write whose data-lo-style (and data-lo-para) was skipped because the replaced range was
    not whole paragraphs. ``style_tokens`` and ``list_style_tokens`` are the distinct
    non-empty ``data-lo-style`` and ``data-lo-list`` tokens in the content, each in
    first-seen order; a skip with neither still explains the ``data-lo-para`` skip but
    emits no ``STYLE_IGNORED_PARTIAL_MATCH``. ``style_misses`` holds unknown or ambiguous
    ``data-lo-style`` and unknown ``data-lo-list`` tokens that were not applied.
    ``math`` is one entry per formula conversion attempt.
    ``snapped_to_paragraph`` is True when a collapsed-caret insert moved to after the caret's
    paragraph because the content was block-level. ``added_content`` is False when the import
    added nothing (e.g. ``<p></p>``); ``_edit_insert_next_to_match`` and ``_edit_insert_at``
    report it as ``inserted``, and ``_replace_whole_paragraphs`` uses it to keep the emptied
    paragraph. ``kept_table_tail`` is internal
    (not reported): True when ``drop_leftover_paragraph`` kept the leftover empty paragraph as
    the last paragraph of the text after a table. ``links_retargeted`` counts
    outline hyperlinks updated after a heading rename, and ``stale_links`` maps
    each ``|outline`` URL still naming an old title to its reason. ``tables_added``
    is internal (not reported): tables the import added, or None when not measured.
    ``bookmark_markers`` is internal (not reported): cursors over the marker span the write
    gave each bookmark still on struck text.
    ``formatting`` says how a plain replace treated character formatting: ``kept``,
    ``flattened`` (a recorded whole-range replace over several runs gave the new text one
    run's look), ``remapped`` (an untracked whole-range replace over several runs kept
    run boundaries at their old offsets), ``reset`` (``SwXCell::setString`` cleared a
    number/formula cell to plain text, flattening inline runs), or ``unchanged`` (visible
    text already matched and nothing was written); ``apply_formatting_outcome`` appends
    "(formatting preserved)" for ``kept`` and the matching loss warning for ``flattened``,
    ``remapped``, and ``reset``. ``deleted_notes`` names each footnote or endnote the write
    deleted (``edit_locks.note_label``, read before the delete); all_matches lists them in the
    order the matches were written (last match first, but touching matches in document
    order). ``removed_shapes`` names the watermarks,
    frames and shapes a blank header or footer write removed, and ``moved_shapes`` those a
    header or footer write or a whole-text HTML search replace kept but anchored to a different
    paragraph. ``missing_pictures``
    holds the addresses of picture files an ``<img>`` pointed at that could not be loaded.
    ``dropped_datetimes`` holds unusable ``data-datetime`` values dropped from fixed
    date/time field spans so the caller warns that LibreOffice filled in today's date/time.
    all_matches merges one report per match with ``extend``.
    """

    unapplied_para: list[str] = field(default_factory=list)
    style_skips: list[StyleSkipCode] = field(default_factory=list)
    style_tokens: list[str] = field(default_factory=list)
    list_style_tokens: list[str] = field(default_factory=list)
    style_misses: list[StyleTokenMiss] = field(default_factory=list)
    math: list[dict[str, Any]] = field(default_factory=list)
    snapped_to_paragraph: bool = False
    added_content: bool = True
    kept_table_tail: bool = False
    links_retargeted: int = 0
    stale_links: dict[str, StaleReason] = field(default_factory=dict)
    duplicate_bookmarks: list[str] = field(default_factory=list)
    unplaced_bookmarks: list[str] = field(default_factory=list)
    removed_shapes: list[str] = field(default_factory=list)
    moved_shapes: list[str] = field(default_factory=list)
    bookmark_markers: dict[str, Any] = field(default_factory=dict)
    tables_added: int | None = None
    formatting: FormattingOutcome = FORMATTING_KEPT
    deleted_notes: list[str] = field(default_factory=list)
    missing_pictures: list[str] = field(default_factory=list)
    dropped_datetimes: list[str] = field(default_factory=list)
    restored_flat_fields: list[tuple[str, str]] = field(default_factory=list)
    unplaced_controls: list[str] = field(default_factory=list)

    def note_formatting(self, outcome: FormattingOutcome) -> None:
        """Record the strongest formatting outcome: loss (flattened/remapped/reset) > kept > unchanged."""
        if outcome == FORMATTING_UNCHANGED:
            return
        if self.formatting == FORMATTING_UNCHANGED or (
            self.formatting == FORMATTING_KEPT and outcome in _FORMATTING_LOSS_WARNINGS
        ):
            self.formatting = outcome

    def extend(self, other: WriteReport) -> None:
        self.unapplied_para.extend(other.unapplied_para)
        self.style_skips.extend(other.style_skips)
        self.style_tokens = list(dict.fromkeys(self.style_tokens + other.style_tokens))
        self.list_style_tokens = list(dict.fromkeys(self.list_style_tokens + other.list_style_tokens))
        self.style_misses.extend(other.style_misses)
        self.math.extend(other.math)
        self.duplicate_bookmarks = list(dict.fromkeys(self.duplicate_bookmarks + other.duplicate_bookmarks))
        self.unplaced_bookmarks = list(dict.fromkeys(self.unplaced_bookmarks + other.unplaced_bookmarks))
        self.moved_shapes = list(dict.fromkeys(self.moved_shapes + other.moved_shapes))
        self.snapped_to_paragraph = self.snapped_to_paragraph or other.snapped_to_paragraph
        self.deleted_notes.extend(other.deleted_notes)
        self.missing_pictures.extend(other.missing_pictures)
        self.dropped_datetimes.extend(other.dropped_datetimes)
        self.restored_flat_fields.extend(other.restored_flat_fields)
        self.unplaced_controls.extend(other.unplaced_controls)
        self.note_formatting(other.formatting)


def attach_write_report(
    result: dict[str, Any],
    report: WriteReport,
    *,
    total_matches: int = 1,
    suggest_style_fix: Callable[[str, int], SuggestedCall | None] | None = None,
) -> dict[str, Any]:
    """Turn one WriteReport into warnings (and math_objects) on a successful edit result.

    Every write tool that takes formatted HTML reports through here, so the model sees one
    message shape. Order: STYLE_IGNORED_* (emitted when ``style_skips`` has ``style_tokens``
    or ``list_style_tokens``, and also appended to message), PARA_* (deduped names,
    reason from the first style skip), STYLE_NOT_FOUND / AMBIGUOUS_NAME (deduped style or
    list token misses), math_objects + MATH_IMPORT_FAILED, LINK_TARGET_STALE,
    BOOKMARK_DUPLICATE_IGNORED, BOOKMARK_RANGE_LOST, FIELD_DATETIME_INVALID, IMAGE_FILE_MISSING, SHAPES_REMOVED, SHAPES_MOVED, CONTROL_NOT_RESTORED, then deleted_notes + NOTES_DELETED.
    suggest_style_fix(token, total_matches) is called only for a partial-match skip with
    exactly one data-lo-style token.

    math_objects is only published when the edit succeeded (``status == "ok"``) and attempted
    at least one formula conversion. Empty attempts or error results are returned unchanged
    because a failed or rolled-back edit left none of these objects in the document. ``ok``
    means a Math object was inserted into the document, not accepted in review; the review
    outcome is reported separately under ``review``. If any formula was not converted or
    not placed, a ``MATH_IMPORT_FAILED`` diagnostic is added to ``warnings`` while
    preserving the overall ``ok`` status, so review workflows and surrounding edit metadata
    (counts, edited context) remain intact.
    """
    if result.get("status") != "ok":
        return result

    diags: list[Diagnostic] = []

    if report.style_skips and (report.style_tokens or report.list_style_tokens):
        style_tokens = report.style_tokens
        list_tokens = report.list_style_tokens
        token = style_tokens[0] if len(style_tokens) == 1 else None
        subject_parts = [
            f"{attr}='{tokens[0]}'" if len(tokens) == 1 else attr
            for attr, tokens in (("data-lo-style", style_tokens), ("data-lo-list", list_tokens))
            if tokens
        ]
        subject = " and ".join(subject_parts)
        verb = "were" if len(subject_parts) > 1 else "was"

        partial_count = len(report.style_skips)
        scope_clause = (
            f" to {partial_count} of {total_matches} matches because they do not cover whole paragraphs"
            if total_matches > 1
            else " because the replaced range does not cover a whole paragraph"
        )
        if style_tokens:
            remedy = (
                "apply_style restyles the whole paragraph containing the match. "
                "Restyle with apply_style(target='search', old_content=...)."
            )
        else:
            remedy = (
                "Set it with style_format_text("
                "target='search', old_content=..., properties={'NumberingStyleName': ...})."
            )
        msg = (
            f"{subject} {verb} not applied{scope_clause}; "
            "applying it would restyle neighboring text in the host paragraph. "
            f"{remedy}"
        )
        partial_diag: Diagnostic = {
            "code": "STYLE_IGNORED_PARTIAL_MATCH",
            "message": msg,
            "matches_skipped": partial_count,
            "matches_total": total_matches,
        }
        if token is not None and suggest_style_fix is not None:
            suggested = suggest_style_fix(token, total_matches)
            if suggested is not None:
                partial_diag["suggested_call"] = suggested
        diags.append(partial_diag)
        existing_message = result.get("message") or ""
        result["message"] = f"{existing_message} {msg}" if existing_message else msg

    if report.unapplied_para:
        deduped = list(dict.fromkeys(report.unapplied_para))
        skip_reason = report.style_skips[0] if report.style_skips else None
        if skip_reason == "STYLE_IGNORED_PARTIAL_MATCH":
            para_code = "PARA_IGNORED_PARTIAL_MATCH"
            para_suffix = " because the replaced range does not cover a whole paragraph"
        else:
            para_code = "PARA_PROPERTY_UNSUPPORTED"
            para_suffix = ""

        for name in deduped:
            diags.append({
                "code": para_code,
                "message": f"data-lo-para property '{name}' was not applied{para_suffix}",
            })

    for miss in dict.fromkeys(report.style_misses):
        if miss.code == "AMBIGUOUS_NAME":
            quoted = ", ".join(f"'{n}'" for n in miss.names)
            msg = (
                f"{miss.attr}='{miss.token}' matches several paragraph styles ({quoted}), "
                "so it was not applied and the paragraph has 'Standard'. Use the exact style name."
            )
        else:
            if miss.attr == "data-lo-style":
                msg = (
                    f"No paragraph style is named data-lo-style='{miss.token}', "
                    "so it was not applied and the paragraph has 'Standard'."
                )
            else:
                msg = f"No numbering style is named data-lo-list='{miss.token}', so it was not applied."
            if miss.names:
                close = ", ".join(f"'{n}'" for n in miss.names)
                msg = f"{msg} Close names: {close}."
        diags.append({"code": miss.code, "message": msg})

    if report.math:
        # Math objects are published only on successful edits (status == "ok"); a failed
        # or rolled-back edit left none of these objects in the document. MATH_IMPORT_FAILED
        # remains a warning so review workflows and surrounding edit metadata stay intact.
        result["math_objects"] = list(report.math)
        failed = [m for m in report.math if not m.get("ok")]
        if failed:
            total = len(report.math)
            lost = [m for m in failed if m.get("error") == MATH_POSITION_LOST]
            marked = [m for m in failed if m.get("error") != MATH_POSITION_LOST]
            parts: list[str] = []
            if marked:
                listing = "; ".join(
                    f"{m.get('snippet', '')}: {m.get('error') or 'conversion failed'}"
                    for m in marked
                )
                parts.append(
                    f"{len(marked)} of {total} formula(s) could not be converted to a Math object and stand in the "
                    f"document as literal '[Math import failed] <formula>' text: {listing}. "
                    "Correct the formula and replace that literal text with target='search'."
                )
            if lost:
                listing = "; ".join(m.get("snippet", "") for m in lost)
                parts.append(
                    f"{len(lost)} of {total} formula(s) were not inserted because their position was lost in the "
                    f"HTML import: {listing}. Insert each one again where it belongs."
                )
            diags.append({"code": MATH_IMPORT_FAILED, "message": "The content was written, but " + " ".join(parts)})

    if report.links_retargeted:
        result["links_retargeted"] = report.links_retargeted
    for url, reason in report.stale_links.items():
        cause = (
            "they hold a field, which cannot be rewritten as a tracked change."
            if reason == "field"
            else "the edit removed that heading, or changed headings in a way that does not show which one replaces it. "
            "Point them at the right heading or remove them."
        )
        diags.append({
            "code": "LINK_TARGET_STALE",
            "link_target": url,
            "message": f'Links to "{url}" still use the old heading title: {cause}',
        })

    if report.duplicate_bookmarks:
        deduped_bms = list(dict.fromkeys(report.duplicate_bookmarks))
        names = ", ".join(repr(n) for n in deduped_bms)
        diags.append({
            "code": "BOOKMARK_DUPLICATE_IGNORED",
            "message": (
                f"Ignored bookmark id(s) {names} because they already exist elsewhere in the document "
                "or repeat an id used earlier in this write "
                "(otherwise LibreOffice would create 'Copy 1' duplicate bookmarks)."
            ),
        })

    if report.unplaced_bookmarks:
        deduped_lost = list(dict.fromkeys(report.unplaced_bookmarks))
        names = ", ".join(repr(n) for n in deduped_lost)
        diags.append({
            "code": "BOOKMARK_RANGE_LOST",
            "message": (
                f"Could not place range bookmark(s) {names} after HTML import "
                "(start or end marker was missing or crossed text boundaries)."
            ),
        })

    if report.dropped_datetimes:
        values = ", ".join(repr(v) for v in dict.fromkeys(report.dropped_datetimes))
        diags.append({
            "code": "FIELD_DATETIME_INVALID",
            "message": (
                f"The content was written, but fixed date/time value(s) {values} are not valid, "
                "so LibreOffice filled in the current date/time. "
                "Use YYYY-MM-DDTHH:MM:SS (or YYYY-MM-DD for a date field)."
            ),
        })

    if report.missing_pictures:
        names = ", ".join(repr(n) for n in dict.fromkeys(report.missing_pictures))
        diags.append({
            "code": "IMAGE_FILE_MISSING",
            "message": (
                f"The content was written, but these picture files could not be loaded: {names}. "
                "The document only holds a broken link for each. Replace it with a readable picture, or remove it."
            ),
        })

    if report.removed_shapes:
        diags.append({
            "code": "SHAPES_REMOVED",
            "message": f"Clearing the region also removed: {', '.join(repr(n) for n in report.removed_shapes)}.",
        })

    if report.moved_shapes:
        diags.append({
            "code": "SHAPES_MOVED",
            "message": (
                f"Kept {', '.join(repr(n) for n in report.moved_shapes)}, now anchored to a different paragraph. "
                "The position is measured from the anchor, so check it."
            ),
        })

    if report.unplaced_controls:
        names = ", ".join(repr(n) for n in dict.fromkeys(report.unplaced_controls))
        diags.append({
            "code": "CONTROL_NOT_RESTORED",
            "message": (
                "The content was written, but these content controls could not be put back: %s. "
                "To change text and keep them, use page_replace_header_footer_text."
            ) % names,
        })

    if report.deleted_notes:
        result["deleted_notes"] = list(report.deleted_notes)
        diags.append({
            "code": "NOTES_DELETED",
            "message": (
                f"The edit deleted {len(report.deleted_notes)} footnote(s) or endnote(s) that were inside "
                f"the replaced text: {', '.join(report.deleted_notes)}."
            ),
        })

    return append_warnings(result, diags)
